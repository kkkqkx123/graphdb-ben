"""Neug/Ladybug parity runner for LSQB projected-fk.

Parses the same `.benchmark` files as linkrs-parity-bench so all engines share
one query definition. Every run records the CPU affinity, NUMA policy, thread
model and buffer configuration alongside the timings.

Timing:
  * neug    -- no internal timer; wall-clock via perf_counter around full
               result materialization. AP queries are single-threaded
               (`max_thread_num` only caps TP slots).
  * ladybug -- QueryResult.get_execution_time() (internal), same as the LSQB
               runner.

Usage:
  numactl --cpunodebind=1 --membind=1 taskset -c 8-15,24-31 \
    .venv-bench/bin/python neug_runner.py --engine ladybug \
      --data /data/kkkqkx/graphdb-ben/data/social-network-sf0.1-projected-fk \
      --queries /data/kkkqkx/linkrs/repo/benches/parity/queries/lsqb/operators \
      --out results/resource-aligned/lbug-ops.json --threads 16 \
      --ladybug-buffer-mb 64
"""
import argparse
import glob
import importlib.metadata
import json
import os
import sys
import time

DATA_DEFAULT = "/data/kkkqkx/graphdb-ben/data/social-network-sf0.1-projected-fk"

# Parity schema: q1-q9 only count vertices/edges, so node tables carry just
# the `id` key and rel tables are bare endpoint pairs (mirrors
# benches/parity/schema/lsqb.cypher; one rel table per endpoint pair).
NODES = ["Person", "Comment", "Post", "Forum"]
RELS = [
    ("KNOWS", "Person", "Person", "Person_knows_Person.csv"),
    ("HASCREATOR_COMMENT", "Comment", "Person", "Comment_hasCreator_Person.csv"),
    ("HASCREATOR_POST", "Post", "Person", "Post_hasCreator_Person.csv"),
    ("REPLYOF_COMMENT", "Comment", "Comment", "Comment_replyOf_Comment.csv"),
    ("REPLYOF_POST", "Comment", "Post", "Comment_replyOf_Post.csv"),
    ("CONTAINEROF", "Forum", "Post", "Forum_containerOf_Post.csv"),
]


def parse_benchmark(path):
    blocks = {}
    key = None
    with open(path) as handle:
        for line in handle:
            line = line.rstrip("\n")
            if line.startswith("----"):
                key = line[4:].strip()
                blocks[key] = []
            elif key is not None:
                blocks[key].append(line)
    return {
        "name": "\n".join(blocks.get("name", [])).strip(),
        "query": "\n".join(blocks.get("query", [])).strip(),
        "expected": "\n".join(blocks.get("expected", [])).strip(),
    }


def load_queries(queries_dir):
    out = []
    pattern = os.path.join(queries_dir, "**", "*.benchmark")
    for path in sorted(glob.glob(pattern, recursive=True)):
        query = parse_benchmark(path)
        query["file"] = os.path.relpath(path, queries_dir)
        out.append(query)
    return out


def cpu_affinity():
    try:
        return ",".join(str(cpu) for cpu in sorted(os.sched_getaffinity(0)))
    except AttributeError:
        return "unknown"


def package_version(name):
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def ddl_ladybug(data):
    stmts = [f"CREATE NODE TABLE {n} (id INT64, PRIMARY KEY(id))" for n in NODES]
    stmts += [
        f"CREATE REL TABLE {name} (FROM {src} TO {dst})" for name, src, dst, _ in RELS
    ]
    stmts += [
        f"COPY {n} FROM '{os.path.join(data, n + '.csv')}' (HEADER=true, DELIM='|')"
        for n in NODES
    ]
    stmts += [
        f"COPY {name} FROM '{os.path.join(data, csv)}' (HEADER=true, DELIM='|')"
        for name, _, _, csv in RELS
    ]
    return stmts


def ddl_neug(data):
    stmts = [f"CREATE NODE TABLE {n} (id INT64, PRIMARY KEY(id))" for n in NODES]
    stmts += [
        f"CREATE REL TABLE {name} (FROM {src} TO {dst})" for name, src, dst, _ in RELS
    ]
    stmts += [
        f"COPY {n} FROM '{os.path.join(data, n + '.csv')}' (DELIMITER='|', HEADER=true)"
        for n in NODES
    ]
    stmts += [
        f"COPY {name} FROM '{os.path.join(data, csv)}' (DELIMITER='|', HEADER=true)"
        for name, _, _, csv in RELS
    ]
    return stmts


def materialize_ladybug(res):
    rows = []
    while res.has_next():
        rows.append(res.get_next())
    return rows


def run_engine(args, queries):
    engine = args.engine
    result = {
        "engine": engine,
        "engine_version": package_version("ladybug" if engine == "ladybug" else "neug"),
        "database": args.db,
        "cpu_binding": args.cpu_binding,
        "numa_policy": args.numa_policy,
        "cpu_affinity": cpu_affinity(),
        "threads": args.threads,
        "warmup": args.warmup,
        "runs": args.run,
        "date": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "queries": {},
    }
    if engine == "neug":
        import neug

        db = neug.Database(
            args.db,
            max_thread_num=args.threads,
            buffer_strategy=args.neug_buffer_strategy,
        )
        conn = db.connect()
        stmts = ddl_neug(args.data)
        result["engine_thread_model"] = "AP single-thread (max_thread_num caps TP only)"
        result["buffer_strategy"] = args.neug_buffer_strategy
        result["buffer_pool_bytes"] = None

        def execute(query):
            start = time.perf_counter()
            res = conn.execute(query)
            rows = [row for row in res]
            return rows, (time.perf_counter() - start) * 1000.0
    elif engine == "ladybug":
        import ladybug as lb

        buffer_bytes = args.ladybug_buffer_mb * 1024 * 1024
        db = lb.Database(args.db, buffer_pool_size=buffer_bytes)
        conn = lb.Connection(db, num_threads=args.threads)
        stmts = ddl_ladybug(args.data)
        result["engine_thread_model"] = f"{args.threads} connection threads"
        result["buffer_strategy"] = "explicit buffer_pool_size"
        result["buffer_pool_bytes"] = buffer_bytes

        def execute(query):
            res = conn.execute(query)
            rows = materialize_ladybug(res)
            return rows, float(res.get_execution_time())
    else:
        raise ValueError(f"unknown engine {engine}")

    result["timing_basis"] = (
        "wall-clock full materialization"
        if engine == "neug"
        else "get_execution_time (internal)"
    )

    load_ms = []
    for stmt in stmts:
        start = time.perf_counter()
        conn.execute(stmt)
        load_ms.append((time.perf_counter() - start) * 1000.0)
    result["load_statements_ms"] = load_ms
    result["load_total_ms"] = sum(load_ms)

    for query in queries:
        entry = {
            "file": query["file"],
            "name": query["name"],
            "query": query["query"],
        }
        # `Comment_` is a Linkrs-only reserved-word rewrite; both competitors
        # accept `Comment` directly.
        text = query["query"].replace("Comment_", "Comment")
        try:
            for _ in range(args.warmup):
                execute(text)
            runs = []
            for _ in range(args.run):
                rows, ms = execute(text)
                runs.append(ms)
            kept = list(runs)
            if len(kept) > 1:
                kept.remove(max(kept))
            entry["status"] = "ok"
            entry["runs_ms"] = runs
            entry["avg_ms"] = sum(kept) / len(kept)
            entry["value"] = rows[0][0] if rows else None
            entry["expected"] = query["expected"]
            entry["match"] = str(entry["value"]) == query["expected"]
        except Exception as exc:  # noqa: BLE001 - record and continue
            entry["status"] = "error"
            entry["error"] = repr(exc)
        result["queries"][query["file"]] = entry
        status = (
            f"{entry.get('value')} match={entry.get('match')} "
            f"avg={entry.get('avg_ms', float('nan')):.3f}ms"
            if entry["status"] == "ok"
            else f"ERROR {entry.get('error')}"
        )
        print(f"[{engine}] {query['file']}: {status}", flush=True)

    conn.close()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", choices=["neug", "ladybug"], required=True)
    parser.add_argument("--data", default=DATA_DEFAULT)
    parser.add_argument("--queries", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--threads", type=int, default=16)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--run", type=int, default=3)
    parser.add_argument("--ladybug-buffer-mb", type=int, default=64)
    parser.add_argument("--neug-buffer-strategy", default="M_FULL")
    parser.add_argument(
        "--cpu-binding",
        default=os.environ.get("BENCH_CPU_BINDING", "unknown"),
    )
    parser.add_argument(
        "--numa-policy",
        default=os.environ.get("BENCH_NUMA_POLICY", "unknown"),
    )
    parser.add_argument("--db", required=True)
    args = parser.parse_args()

    queries = load_queries(args.queries)
    if not queries:
        sys.exit(f"no *.benchmark files under {args.queries}")

    result = run_engine(args, queries)
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2)
    print(f"results -> {args.out}", flush=True)


if __name__ == "__main__":
    main()
