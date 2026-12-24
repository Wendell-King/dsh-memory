#!/usr/bin/env python3
"""Evaluate injection quality on a local JSONL case file.

Case format (one JSON object per line; example IDs are fictional):
  {"query": "example query", "expect": [1, 2], "scope": null, "type": "project"}

`expect` contains memory ids that should be injected; use [] for a query that
should not inject memory.  Cases should stay local and use synthetic queries.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dsh_memory.store import MemoryStore  # noqa: E402


def load_cases(path: str) -> list[dict]:
    cases = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            cases.append(json.loads(line))
    return cases


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", required=True)
    parser.add_argument("--budget", type=int, default=450)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    store = MemoryStore()
    rows = []
    for case in load_cases(args.cases):
        res = store.build_context(
            case["query"], budget_tokens=args.budget, top_k=args.top_k,
            current_scope=case.get("scope"),
        )
        ids = [
            m["id"] for m in res["memories"]
            if not (m.get("owner_type") == "agent" and m.get("layer") == "self")
        ]
        expect = [int(x) for x in (case.get("expect") or [])]
        hits = set(ids) & set(expect)
        precision = (len(hits) / len(ids)) if ids else (1.0 if not expect else 0.0)
        recall = (len(hits) / len(expect)) if expect else (1.0 if not ids else 0.0)
        rows.append({
            "query": case["query"], "type": case.get("type", "general"),
            "ids": ids, "expect": expect, "hits": sorted(hits),
            "precision": round(precision, 3), "recall": round(recall, 3),
            "empty": len(ids) == 0, "tokens": res["tokens"],
            "specific": bool(res.get("specific_query")),
            "debug": res.get("debug") or [],
        })
    n = len(rows)
    avg_p = sum(r["precision"] for r in rows) / n if n else 0
    avg_r = sum(r["recall"] for r in rows) / n if n else 0
    empty = sum(1 for r in rows if r["empty"])
    summary = {
        "cases": n, "avg_precision": round(avg_p, 3), "avg_recall": round(avg_r, 3),
        "empty_cases": empty, "avg_tokens": round(sum(r["tokens"] for r in rows) / n, 1) if n else 0,
    }
    if args.json:
        print(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(summary, ensure_ascii=False))
        for r in rows:
            print(
                f'{r["type"]:9} P={r["precision"]:.2f} R={r["recall"]:.2f} '
                f'ids={r["ids"]} expect={r["expect"]} :: {r["query"][:48]}'
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
