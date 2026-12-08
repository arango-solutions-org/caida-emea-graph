#!/usr/bin/env python3
"""Run an .aql file from queries/ and print the result as a table.

  python scripts/run_query.py queries/04_neighbourhood.aql asn=2856
  python scripts/run_query.py queries/08_top_pagerank.aql attr=pagerank_gae limit=50

Bind variables are key=value pairs; numbers are passed as numbers. Defaults declared in the
query header (lines like `// @default asn=3320`) are used when you don't pass a value.
Env: ARANGO_HOST, ARANGO_USER, ARANGO_PASSWORD, ARANGO_DB (default caida_emea)
"""
from __future__ import annotations

import json
import os
import re
import sys


def _cast(v: str):
    for t in (int, float):
        try:
            return t(v)
        except ValueError:
            pass
    return v


def parse_query(path: str) -> tuple[str, dict]:
    with open(path, encoding="utf-8") as f:
        text = f.read()
    defaults = {k: _cast(v) for k, v in re.findall(r"^//\s*@default\s+(\w+)=(\S+)", text, re.MULTILINE)}
    return text, defaults


def needed_bind_vars(aql: str) -> set[str]:
    code = re.sub(r"//.*", "", aql)
    return set(re.findall(r"(?<!@)@(\w+)", code))


def fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:.6g}"
    if isinstance(v, (list, dict)):
        s = json.dumps(v)
        return s if len(s) <= 60 else s[:57] + "..."
    return "" if v is None else str(v)


def print_table(rows: list) -> None:
    if not rows:
        print("(no rows)")
        return
    if not isinstance(rows[0], dict):
        for r in rows:
            print(fmt(r))
        return
    cols = list(dict.fromkeys(c for r in rows for c in r))
    cells = [[fmt(r.get(c)) for c in cols] for r in rows]
    widths = [max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(cols)]
    print("  ".join(c.ljust(w) for c, w in zip(cols, widths)))
    print("  ".join("-" * w for w in widths))
    for row in cells:
        print("  ".join(v.ljust(w) for v, w in zip(row, widths)))


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    from arango import ArangoClient

    aql, binds = parse_query(sys.argv[1])
    binds.update({k: _cast(v) for k, v in (a.split("=", 1) for a in sys.argv[2:])})
    binds = {k: v for k, v in binds.items() if k in needed_bind_vars(aql)}

    db = ArangoClient(hosts=os.environ["ARANGO_HOST"]).db(
        os.environ.get("ARANGO_DB", "caida_emea"),
        username=os.environ["ARANGO_USER"],
        password=os.environ["ARANGO_PASSWORD"],
    )
    cursor = db.aql.execute(aql, bind_vars=binds, profile=True)
    rows = list(cursor)
    print_table(rows)
    stats = cursor.statistics() or {}
    print(f"\n{len(rows)} rows, {stats.get('execution_time', 0):.3f}s")


if __name__ == "__main__":
    main()
