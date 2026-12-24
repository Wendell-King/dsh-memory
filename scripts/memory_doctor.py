#!/usr/bin/env python3
"""Read-only memory health report: near duplicates, low-value, stale, voice."""
from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from dsh_memory.store import MemoryStore, now_ms, row_to_dict  # noqa: E402


def near_duplicates(store: MemoryStore, limit: int = 20) -> list[dict]:
    rows = store.conn.execute(
        "SELECT * FROM memories WHERE deleted_at IS NULL AND archived=0"
    ).fetchall()
    mems = [row_to_dict(r) for r in rows]
    ids, mat = store._vectors()
    if ids.size == 0 or mat.shape[0] != len(mems):
        return []
    index = {int(mid): i for i, mid in enumerate(ids.tolist())}
    out = []
    for i, a in enumerate(mems):
        if a["id"] not in index:
            continue
        for b in mems[i + 1:]:
            if b["id"] not in index:
                continue
            if a.get("owner_type") != b.get("owner_type"):
                continue
            if a.get("owner_id") != b.get("owner_id"):
                continue
            ia, ib = index[a["id"]], index[b["id"]]
            va, vb = mat[ia], mat[ib]
            denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
            sim = float(np.dot(va, vb) / denom) if denom else 0.0
            if sim >= 0.93:
                out.append({
                    "sim": round(sim, 3), "a": a["id"], "b": b["id"],
                    "a_summary": (a.get("summary") or "")[:70],
                    "b_summary": (b.get("summary") or "")[:70],
                })
    out.sort(key=lambda x: x["sim"], reverse=True)
    return out[:limit]


def low_value(mems: list[dict], limit: int = 20) -> list[dict]:
    generic = (
        "保持良好沟通", "确保用户满意", "记录并总结", "根据用户要求",
        "整理和归档", "明确了下一步", "助手已按用户要求",
    )
    out = []
    for m in mems:
        text = (m.get("summary") or m.get("content") or "").strip()
        if len(text) < 28 or any(g in text for g in generic):
            if m.get("owner_type") == "agent" or m.get("layer") in ("user", "working"):
                out.append({
                    "id": m["id"], "owner": f'{m.get("owner_type")}:{m.get("owner_id")}',
                    "layer": m.get("layer"), "text": text[:90],
                })
    return out[:limit]


def main() -> int:
    store = MemoryStore()
    now = now_ms()
    rows = store.conn.execute(
        "SELECT * FROM memories WHERE deleted_at IS NULL AND archived=0"
    ).fetchall()
    mems = [row_to_dict(r) for r in rows]
    report = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "active": len(mems),
        "near_duplicates": near_duplicates(store),
        "low_value": low_value(mems),
        "expired": [
            {"id": m["id"], "summary": (m.get("summary") or "")[:80],
             "valid_until": m.get("valid_until")}
            for m in mems if m.get("valid_until") and m["valid_until"] <= now
        ][:20],
        "voice": {
            "active_examples": store.conn.execute(
                "SELECT COUNT(*) FROM agent_voice_examples WHERE agent_id='main' AND active=1"
            ).fetchone()[0],
            "feedback": store.conn.execute(
                "SELECT COUNT(*) FROM agent_voice_feedback WHERE agent_id='main'"
            ).fetchone()[0],
        },
    }
    out_path = Path.home() / ".dsh/memory/reviews" / "memory-doctor-latest.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "report": str(out_path), "active": report["active"],
        "near_duplicates": len(report["near_duplicates"]),
        "low_value": len(report["low_value"]), "expired": len(report["expired"]),
        "voice": report["voice"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
