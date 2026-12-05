"""LDBC-SF1 bulk-import timer for ladybug / neug.

Same staging CSVs linkrs loaded (149 files, headers, '|' delimited).
One CREATE per node/edge type, one COPY per file, per-statement wall ms.
Column types mirror linkrs' schema (id INT64, dates typed); a table whose
typed DDL the engine rejects is retried all-STRING and the fallback logged.

Usage:
  .venv-bench/bin/python sf1_import.py --engine ladybug \
      --staging /data/kkkqkx/graphdb-ben/data/ldbc-sf1-staging \
      --db /data/kkkqkx/linkrs/work/lbug-sf1/db \
      --out /data/kkkqkx/linkrs/work/sf1-lbug.json --threads 8
"""

import argparse
import glob
import json
import os
import re
import time

DATE_COLS = {"creationdate": "TIMESTAMP", "joinDate": "TIMESTAMP",
             "birthday": "DATE"}
INT_COLS = {"id", "length", "workfrom", "classyear"}


def col_type(name):
    low = name.lower()
    if low in INT_COLS:
        return "INT64"
    if low in {k.lower() for k in DATE_COLS}:
        for k, v in DATE_COLS.items():
            if low == k.lower():
                return v
    return "STRING"


def cap(s):
    return s[0].upper() + s[1:] if s else s


# Authoritative file -> edge mapping: linkrs loads every edge file under
# the edge label named in full_clean.cypher and maps columns positionally,
# ignoring the file's own header line (several big-file headers name the
# wrong endpoint type). Competitor tables must use the same mapping, or
# rows route to the wrong table and COPY fails on missing primary keys.
EDGE_LABEL_ENDPOINTS = {
    # label: (src, dst, [props]) — mirrors linkrs schema/ldbc.cypher.
    "CONTAINEROF": ("Forum", "Post", []),
    "COMMENT_HASCREATOR": ("Comment", "Person", []),
    "POST_HASCREATOR": ("Post", "Person", []),
    "HASINTEREST": ("Person", "Tag", []),
    "HASMEMBER": ("Forum", "Person", ["joinDate"]),
    "HASMODERATOR": ("Forum", "Person", []),
    "COMMENT_HASTAG": ("Comment", "Tag", []),
    "FORUM_HASTAG": ("Forum", "Tag", []),
    "POST_HASTAG": ("Post", "Tag", []),
    "HASTYPE": ("Tag", "TagClass", []),
    "COMMENT_ISLOCATEDIN": ("Comment", "Place", []),
    "ORGANISATION_ISLOCATEDIN": ("Organisation", "Place", []),
    "PERSON_ISLOCATEDIN": ("Person", "Place", []),
    "POST_ISLOCATEDIN": ("Post", "Place", []),
    "ISPARTOF": ("Place", "Place", []),
    "ISSUBCLASSOF": ("TagClass", "TagClass", []),
    "KNOWS": ("Person", "Person", ["creationDate"]),
    "LIKES_COMMENT": ("Person", "Comment", ["creationDate"]),
    "LIKES_POST": ("Person", "Post", ["creationDate"]),
    "REPLYOF_COMMENT": ("Comment", "Comment", []),
    "REPLYOF_POST": ("Comment", "Post", []),
    "STUDYAT": ("Person", "Organisation", ["classYear"]),
    "WORKAT": ("Person", "Organisation", ["workFrom"]),
}


def load_file_label_map(staging):
    """Parse every *.cypher in staging: CSV basename -> edge label.
    full_clean.cypher holds the small chunks, resume*.cypher the big
    files; together they cover all 149 CSVs."""
    mapping = {}
    for cypher in sorted(glob.glob(os.path.join(staging, "*.cypher"))):
        with open(cypher, "r") as f:
            for line in f:
                m = re.search(r"COPY EDGE (\w+) FROM '([^']+)'", line)
                if m:
                    mapping[os.path.basename(m.group(2))] = m.group(1)
    return mapping


def scan(staging):
    """Return (nodes, edges): nodes[name] = [(col, type)], edges[key] =
    (rel_name, src, dst, [(col, type)], [files]). Edge files are routed by
    full_clean.cypher (authoritative), never by their header line."""
    nodes = {}
    edges = {}
    file_labels = load_file_label_map(staging)
    for path in sorted(glob.glob(os.path.join(staging, "*.csv"))):
        base = os.path.basename(path)
        label = file_labels.get(base)
        if label is not None:
            src, dst, prop_names = EDGE_LABEL_ENDPOINTS[label]
            props = [(c, col_type(c)) for c in prop_names]
            key = (src, dst, tuple(prop_names))
            rel = label.title().replace("_", "")
            if key not in edges:
                edges[key] = [rel, src, dst, props, []]
            edges[key][4].append(path)
        else:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                header = f.readline().rstrip("\n").rstrip("\r").split("|")
            if "." in header[0]:
                raise RuntimeError(
                    f"edge file {base} missing from full_clean.cypher; "
                    "add its label mapping instead of guessing"
                )
            # Vertex file: name is the leading token.
            name = cap(base.split("_0_0")[0])
            cols = [(c, col_type(c)) for c in header]
            if name not in nodes:
                nodes[name] = cols
            files = nodes.setdefault(name + "_files", [])
            files.append(path)
    node_files = {k[:-6]: v for k, v in nodes.items() if k.endswith("_files")}
    nodes = {k: v for k, v in nodes.items() if not k.endswith("_files")}
    return nodes, edges, node_files


def stmts_ladybug(nodes, edges, node_files):
    out = []
    for name, cols in nodes.items():
        defs = ", ".join(f"{c} {t}" for c, t in cols)
        out.append((f"NODE {name}",
                    f"CREATE NODE TABLE {name} ({defs}, PRIMARY KEY(id))",
                    None))
    for _key, (rel, src, dst, props, _files) in edges.items():
        pdefs = "".join(f", {c} {t}" for c, t in props)
        out.append((f"REL {rel}",
                    f"CREATE REL TABLE {rel} (FROM {src} TO {dst}{pdefs})",
                    None))
    for name in nodes:
        for path in node_files[name]:
            out.append((f"COPY {name} {os.path.basename(path)}",
                        f"COPY {name} FROM '{path}' (HEADER=true, DELIM='|')",
                        None))
    for _key, (rel, _s, _d, _p, files) in edges.items():
        for path in files:
            out.append((f"COPY {rel} {os.path.basename(path)}",
                        f"COPY {rel} FROM '{path}' (HEADER=true, DELIM='|')",
                        (rel, path)))
    return out


def stmts_neug(nodes, edges, node_files):
    out = []
    for name, cols in nodes.items():
        defs = ", ".join(f"{c} {t}" for c, t in cols)
        out.append((f"NODE {name}",
                    f"CREATE NODE TABLE {name} ({defs}, PRIMARY KEY(id))",
                    None))
    for _key, (rel, src, dst, props, _files) in edges.items():
        pdefs = "".join(f", {c} {t}" for c, t in props)
        out.append((f"REL {rel}",
                    f"CREATE REL TABLE {rel} (FROM {src} TO {dst}{pdefs})",
                    None))
    for name in nodes:
        for path in node_files[name]:
            out.append((f"COPY {name} {os.path.basename(path)}",
                        f"COPY {name} FROM '{path}' (DELIMITER='|', HEADER=true)",
                        None))
    for _key, (rel, _s, _d, _p, files) in edges.items():
        for path in files:
            out.append((f"COPY {rel} {os.path.basename(path)}",
                        f"COPY {rel} FROM '{path}' (DELIMITER='|', HEADER=true)",
                        (rel, path)))
    return out


def fix_edge_headers(stmts, edges, staging):
    """Some big files carry a header line whose width differs from the
    uniform data rows. Rewrite just the header into a sibling-dir copy
    (staging stays read-only) and repoint the COPY statement. Returns
    the number of files fixed."""
    label_spec = {}
    for _key, (rel, src, dst, props, _files) in edges.items():
        label_spec[rel] = (src, dst, [c for c, _ in props])
    fixed_dir = os.path.join(os.path.dirname(staging.rstrip("/")),
                             "ldbc-sf1-fixed")
    fixed = 0
    out = []
    for label, stmt, ref in stmts:
        spec = label_spec.get(ref[0]) if ref else None
        if spec is not None:
            _rel, src_path = ref
            src, dst, prop_names = spec
            expect = 2 + len(prop_names)
            with open(src_path, encoding="utf-8",
                       errors="replace") as f:
                header = f.readline().rstrip("\n").rstrip("\r")
            if len(header.split("|")) != expect:
                os.makedirs(fixed_dir, exist_ok=True)
                dst_path = os.path.join(
                    fixed_dir, os.path.basename(src_path))
                if not os.path.exists(dst_path):
                    good = "|".join([f"{src}.id", f"{dst}.id"]
                                      + prop_names)
                    with open(src_path, encoding="utf-8",
                               errors="replace") as fin, open(
                            dst_path, "w", encoding="utf-8") as fout:
                        fin.readline()
                        fout.write(good + "\n")
                        for line in fin:
                            fout.write(line)
                stmt = stmt.replace(src_path, dst_path)
                fixed += 1
        out.append((label, stmt, ref))
    return out, fixed


def string_fallback(stmt):
    m = re.match(r"CREATE (NODE|REL) TABLE (\S+) \((.*)\)$", stmt)
    if not m:
        return None
    kind, name, body = m.groups()
    if kind == "NODE":
        cols = [c.strip().split()[0] for c in body.split(",") if c.strip()]
        new = ", ".join("id INT64" if c == "id" else f"{c} STRING" for c in cols)
        return f"CREATE NODE TABLE {name} ({new}, PRIMARY KEY(id))"
    m2 = re.match(r"FROM (\S+) TO (\S+)(.*)$", body)
    src, dst, rest = m2.groups()
    cols = [c.strip().split()[0] for c in rest.split(",") if c.strip()]
    new = "".join(f", {c} STRING" for c in cols)
    return f"CREATE REL TABLE {name} (FROM {src} TO {dst}{new})"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True, choices=["ladybug", "neug"])
    ap.add_argument("--staging", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--ladybug-buffer-mb", type=int, default=8192)
    args = ap.parse_args()

    nodes, edges, node_files = scan(args.staging)
    n_files = sum(len(v) for v in node_files.values())
    n_efiles = sum(len(v[4]) for v in edges.values())
    print(f"tables: {len(nodes)} node + {len(edges)} edge; "
          f"files: {n_files} node + {n_efiles} edge", flush=True)

    if args.engine == "ladybug":
        import ladybug as lb
        db = lb.Database(args.db,
                         buffer_pool_size=args.ladybug_buffer_mb * 1024 * 1024)
        conn = lb.Connection(db, num_threads=args.threads)
        stmts = stmts_ladybug(nodes, edges, node_files)
        stmts, n_fixed = fix_edge_headers(stmts, edges, args.staging)
        print(f"header-fixed edge files: {n_fixed}", flush=True)

        def execute(s):
            conn.execute(s)
    else:
        import neug
        db = neug.Database(args.db, max_thread_num=args.threads)
        conn = db.connect()
        stmts = stmts_neug(nodes, edges, node_files)
        stmts, n_fixed = fix_edge_headers(stmts, edges, args.staging)
        print(f"header-fixed edge files: {n_fixed}", flush=True)

        def execute(s):
            res = conn.execute(s)
            if res is not None:
                for _row in res:
                    pass

    per_stmt = []
    fallbacks = []
    failed = []
    for label, stmt in [(a, b) for a, b, _ in stmts]:
        start = time.perf_counter()
        try:
            execute(stmt)
        except Exception as e:  # noqa: BLE001 - record and degrade
            fb = string_fallback(stmt) if stmt.startswith("CREATE") else None
            if fb is not None:
                try:
                    execute(fb)
                    fallbacks.append(label)
                except Exception as e2:  # noqa: BLE001
                    failed.append({"stmt": label, "error": str(e2)[:200]})
            else:
                failed.append({"stmt": label, "error": str(e)[:200]})
        ms = (time.perf_counter() - start) * 1000.0
        per_stmt.append({"stmt": label, "ms": round(ms, 1)})
        if label.startswith("COPY"):
            print(f"{label}: {ms / 1000:.1f}s", flush=True)
    total_s = round(sum(s["ms"] for s in per_stmt) / 1000.0, 1)
    print(f"TOTAL {total_s}s over {len(per_stmt)} statements; "
          f"fallbacks={len(fallbacks)} failed={len(failed)}", flush=True)
    with open(args.out, "w") as f:
        json.dump({"engine": args.engine, "threads": args.threads,
                   "total_s": total_s, "statements": per_stmt,
                   "fallbacks": fallbacks, "failed": failed}, f)


if __name__ == "__main__":
    main()
