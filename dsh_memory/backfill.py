"""Backfill memories from existing DSH session logs (session.v4.jsonl.zstd)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Iterator

from . import extract
from .store import MemoryStore, now_ms, project_scope

try:
    import zstandard
except ImportError:  # pragma: no cover
    zstandard = None


def _read_session_text(path: Path) -> str:
    raw = path.read_bytes()
    if path.suffix == ".zstd":
        if zstandard is None:
            raise RuntimeError("zstandard is required for .zstd sessions")
        with zstandard.ZstdDecompressor().stream_reader(path.open("rb")) as r:
            return r.read().decode("utf-8", errors="replace")
    return raw.decode("utf-8", errors="replace")


def iter_session_files(sessions_root: str | Path) -> list[Path]:
    root = Path(sessions_root).expanduser()
    if not root.exists():
        return []
    files: list[Path] = []
    files.extend(root.glob("*/session-*/session.v4.jsonl.zstd"))
    files.extend(root.glob("*/session-*/session.v4.jsonl"))
    files.extend(root.glob("*/session-*/session.jsonl.zstd"))
    files.extend(root.glob("*/session-*/session.jsonl"))
    # Also tolerate a flat sessions directory of files.
    files.extend(root.glob("session-*.jsonl.zstd"))
    files.extend(root.glob("session-*.jsonl"))
    return sorted(set(files), key=lambda p: p.stat().st_mtime, reverse=True)


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text":
            parts.append(str(part.get("text") or ""))
    return "\n".join(p for p in parts if p).strip()


def parse_session(path: Path) -> dict[str, Any]:
    """Return {meta, turns: [{turn, user, assistant, time}], title}."""
    text = _read_session_text(path)
    lines = text.splitlines()
    meta: dict[str, Any] = {}
    events: list[dict[str, Any]] = []
    for i, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        if i == 0 and e.get("type") == "session":
            meta = e
        else:
            events.append(e)
    cwd = meta.get("cwd")
    title = None
    turns: dict[int, dict[str, Any]] = {}
    current_turn = 0
    last_completed = None

    def ensure(turn: int) -> dict[str, Any]:
        return turns.setdefault(turn, {"turn": turn, "user": [], "assistant": [], "time": 0})

    for e in events:
        typ = e.get("type")
        data = e.get("data") or {}
        ts = e.get("time") or 0
        if typ == "session/title":
            title = data.get("title") or title
        elif typ == "workspace-root/change" and data.get("cwd"):
            cwd = data.get("cwd")
        elif typ == "turn/start":
            current_turn = int(data.get("turn") or current_turn + 1)
            ensure(current_turn)
        elif typ == "user/message":
            src = (data.get("source") or {}).get("kind")
            if src != "user":
                continue
            txt = _message_text(data.get("content"))
            if not txt:
                continue
            t = ensure(current_turn)
            t["user"].append(txt)
            t["time"] = t["time"] or ts
        elif typ == "assistant/message":
            msg = data.get("message") or {}
            txt = _message_text(msg.get("content"))
            if txt:
                t = ensure(int(data.get("turn") or current_turn))
                t["assistant"].append(txt)
        elif typ == "turn/end":
            tn = int(data.get("turn") or current_turn)
            if tn in turns:
                turns[tn]["ended"] = True
            last_completed = tn
    out_turns = []
    for tn in sorted(turns):
        t = turns[tn]
        user_text = "\n\n".join(t["user"]).strip()
        assistant_text = "\n\n".join(t["assistant"]).strip()
        if not user_text and not assistant_text:
            continue
        out_turns.append(
            {
                "turn": tn,
                "user_text": user_text,
                "assistant_text": assistant_text,
                "time": t["time"] or meta.get("createdAt") or int(path.stat().st_mtime * 1000),
            }
        )
    if not title:
        first_user = next((t["user_text"] for t in out_turns if t["user_text"]), "")
        title = (first_user.splitlines()[0][:80] if first_user else path.parent.name)
    return {
        "meta": meta,
        "session_id": meta.get("id") or path.parent.name,
        "cwd": cwd,
        "title": title,
        "turns": out_turns,
        "path": str(path),
    }


def _upsert_session(store: MemoryStore, parsed: dict[str, Any]) -> None:
    now = now_ms()
    scope, _label = project_scope(parsed.get("cwd"))
    store.conn.execute(
        """
        INSERT INTO sessions(session_id, title, scope, cwd, started_at, ended_at, last_turn,
                             updated_at, meta_json, source)
        VALUES(?,?,?,?,?,?,?,?,?, 'dsh')
        ON CONFLICT(session_id) DO UPDATE SET
            title=COALESCE(excluded.title, sessions.title),
            scope=COALESCE(excluded.scope, sessions.scope),
            cwd=COALESCE(excluded.cwd, sessions.cwd),
            last_turn=MAX(COALESCE(sessions.last_turn,0), excluded.last_turn),
            updated_at=excluded.updated_at
        """,
        (
            parsed["session_id"], parsed["title"], scope, parsed.get("cwd"),
            parsed["turns"][0]["time"] if parsed["turns"] else parsed["meta"].get("createdAt"),
            parsed["turns"][-1]["time"] if parsed["turns"] else None,
            parsed["turns"][-1]["turn"] if parsed["turns"] else 0,
            now, json.dumps({"path": parsed["path"]}, ensure_ascii=False),
        ),
    )
    for t in parsed["turns"]:
        store.conn.execute(
            """
            INSERT OR IGNORE INTO turns(session_id, turn, user_text, assistant_text, scope, cwd, created_at, processed)
            VALUES(?,?,?,?,?,?,?,0)
            """,
            (
                parsed["session_id"], t["turn"], t["user_text"], t["assistant_text"],
                scope, parsed.get("cwd"), t["time"] or now,
            ),
        )
    store.conn.commit()


def backfill(
    store: MemoryStore,
    sessions_root: str | Path = "~/.dsh/sessions",
    limit_sessions: int | None = None,
    since_days: float | None = None,
    include_assistant: bool = False,
    process: bool = True,
    max_turns_per_session: int | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    files = iter_session_files(sessions_root)
    if since_days:
        cutoff = time.time() - since_days * 86400
        files = [f for f in files if f.stat().st_mtime >= cutoff]
    if limit_sessions:
        files = files[:limit_sessions]
    stat = {"sessions": 0, "turns": 0, "memories": 0, "errors": 0, "updated": 0}
    for f in files:
        try:
            parsed = parse_session(f)
        except Exception as exc:
            stat["errors"] += 1
            if verbose:
                print(f"skip {f}: {exc}")
            continue
        if not parsed["turns"]:
            continue
        _upsert_session(store, parsed)
        stat["sessions"] += 1
        stat["turns"] += len(parsed["turns"])
        if not process:
            continue
        rows = store.conn.execute(
            "SELECT id, turn, user_text, assistant_text, cwd, processed FROM turns "
            "WHERE session_id=? ORDER BY turn",
            (parsed["session_id"],),
        ).fetchall()
        if max_turns_per_session:
            rows = rows[: max_turns_per_session]
        before = store.conn.execute(
            "SELECT COUNT(*) AS n FROM memories WHERE deleted_at IS NULL"
        ).fetchone()["n"]
        for r in rows:
            if r["processed"]:
                continue
            if not r["user_text"] and not r["assistant_text"]:
                store.conn.execute("UPDATE turns SET processed=1 WHERE id=?", (r["id"],))
                continue
            if include_assistant:
                added = extract.extract_from_turn(
                    store, parsed["session_id"], r["turn"], r["user_text"], r["assistant_text"],
                    cwd=r["cwd"] or parsed.get("cwd"),
                )
            elif r["user_text"]:
                cands = extract.extract_candidates(r["user_text"], "", cwd=r["cwd"] or parsed.get("cwd"), include_assistant=False)
                added = extract.apply_candidates(
                    store, cands,
                    source={"session_id": parsed["session_id"], "turn": r["turn"], "role": "auto"},
                )
            else:
                added = []
            store.conn.execute("UPDATE turns SET processed=1 WHERE id=?", (r["id"],))
            store.conn.commit()
            stat["memories"] += len(added)
            if verbose and added:
                print(f"  {parsed['session_id'][:18]} t{r['turn']}: +{len(added)}")
        # Session episode summary (extractive).
        turn_dicts = [
            {"user_text": r["user_text"], "assistant_text": r["assistant_text"] if include_assistant else ""}
            for r in rows
        ]
        summ = extract.session_summary(turn_dicts, cwd=parsed.get("cwd"))
        if summ:
            row = store.add_memory(
                content=summ["content"], kind="episode", scope=summ["scope"],
                scope_label=summ["scope_label"], summary=summ["summary"], tags=summ["tags"],
                source={"session_id": parsed["session_id"], "path": parsed["path"], "role": "session-summary"},
                importance=0.5, dedupe=True, dedupe_sim=0.97,
            )
            if not row.get("duplicate"):
                stat["memories"] += 1
        after = store.conn.execute(
            "SELECT COUNT(*) AS n FROM memories WHERE deleted_at IS NULL"
        ).fetchone()["n"]
        stat["updated"] += max(0, after - before)
    return stat
