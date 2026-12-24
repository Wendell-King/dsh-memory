"""Long-lived local memory worker: Unix-socket RPC for the dsh plugin,
HTTP dashboard/API, and a persistent background job queue."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__, config, db, extract, persona, resources, textutil, voice
from .store import MemoryStore, now_ms, project_scope

MS_DAY = 86_400_000
DASH_DIR = Path(__file__).parent / "dashboard"
MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def _ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class Service:
    def __init__(self, http_host: str, http_port: int, no_auth: bool = False):
        self.store = MemoryStore()
        self.lock = threading.RLock()
        self.started = time.time()
        self.http_host = http_host
        self.http_port = http_port
        self.no_auth = no_auth
        self.stop_event = threading.Event()
        self.token = self._ensure_token(no_auth)
        self._last_housekeeping = 0.0
        self._llm_last_defer_log = 0.0
        self.worker_version = __version__
        self._ensure_defaults()
        self._recover_jobs()
        self._maybe_backfill_voice()

    def _ensure_defaults(self) -> None:
        for k, v in config.DEFAULT_SETTINGS.items():
            if db.meta_get(self.store.conn, k) is None:
                db.meta_set(self.store.conn, k, v)
        self.store.conn.commit()

    def _maybe_backfill_voice(self) -> None:
        if db.meta_get(self.store.conn, "voice_backfilled_at") is not None:
            return
        row = self.store.conn.execute(
            "SELECT COUNT(*) AS n FROM turns WHERE user_text != ''"
        ).fetchone()
        if not row or not int(row["n"] or 0):
            return
        db.meta_set(self.store.conn, "voice_backfilled_at", str(now_ms()))
        self.store.conn.commit()
        self.enqueue("voice_backfill", {"limit": 500}, priority=-5)

    def _recover_jobs(self) -> None:
        """A previous worker may have died while a job was marked running."""
        now = now_ms()
        with self.lock:
            self.store.conn.execute(
                "UPDATE jobs SET status='pending', run_after=?, updated_at=? "
                "WHERE status='running' AND attempts < max_attempts",
                (now, now),
            )
            self.store.conn.execute(
                "UPDATE jobs SET status='failed', last_error='worker restarted while job was running', "
                "updated_at=? WHERE status='running' AND attempts >= max_attempts",
                (now,),
            )
            self.store.conn.commit()

    def _ensure_token(self, no_auth: bool) -> str:
        if no_auth:
            return ""
        tok = db.meta_get(self.store.conn, "dashboard_token") or ""
        if not tok:
            tok = secrets.token_urlsafe(18)
            db.meta_set(self.store.conn, "dashboard_token", tok)
            self.store.conn.commit()
        try:
            f = config.home() / "dashboard-token"
            f.write_text(tok + "\n", encoding="utf-8")
            os.chmod(f, 0o600)
        except Exception:
            pass
        return tok

    # ------------------------------------------------------------- jobs
    def enqueue(self, kind: str, payload: dict[str, Any], priority: int = 0, max_attempts: int = 3) -> int:
        now = now_ms()
        with self.lock:
            cur = self.store.conn.execute(
                "INSERT INTO jobs(kind, payload_json, status, priority, max_attempts, created_at, updated_at) "
                "VALUES(?,?,'pending',?,?,?,?)",
                (kind, json.dumps(payload, ensure_ascii=False), priority, max_attempts, now, now),
            )
            self.store.conn.commit()
            return int(cur.lastrowid)

    def _claim_job(self, only_kind: str | None = None, exclude_kind: str | None = None):
        now = now_ms()
        with self.lock:
            sql = "SELECT * FROM jobs WHERE status='pending' AND run_after<=?"
            args: list[Any] = [now]
            if only_kind:
                sql += " AND kind=?"
                args.append(only_kind)
            if exclude_kind:
                sql += " AND kind!=?"
                args.append(exclude_kind)
            sql += " ORDER BY priority DESC, id ASC LIMIT 1"
            row = self.store.conn.execute(sql, args).fetchone()
            if row is None:
                return None
            self.store.conn.execute(
                "UPDATE jobs SET status='running', attempts=attempts+1, updated_at=? WHERE id=?",
                (now, row["id"]),
            )
            self.store.conn.commit()
            return dict(row)

    def _finish_job(self, job_id: int, error: str | None = None, attempts: int = 1, max_attempts: int = 3) -> None:
        now = now_ms()
        with self.lock:
            if error is None:
                self.store.conn.execute(
                    "UPDATE jobs SET status='done', last_error=NULL, updated_at=? WHERE id=?",
                    (now, job_id),
                )
            elif attempts >= max_attempts:
                self.store.conn.execute(
                    "UPDATE jobs SET status='failed', last_error=?, updated_at=? WHERE id=?",
                    (error[:1000], now, job_id),
                )
            else:
                delay = min(300_000, 2000 * (2 ** max(0, attempts - 1)))
                self.store.conn.execute(
                    "UPDATE jobs SET status='pending', last_error=?, run_after=?, updated_at=? WHERE id=?",
                    (error[:1000], now + delay, now, job_id),
                )
            self.store.conn.commit()

    def _run_job(self, job: dict[str, Any]) -> None:
        kind = job["kind"]
        try:
            payload = json.loads(job["payload_json"] or "{}")
        except Exception:
            payload = {}
        if kind == "extract_turn":
            with self.lock:
                self._job_extract_turn(payload)
        elif kind == "session_summary":
            with self.lock:
                self._job_session_summary(payload)
        elif kind == "reindex":
            self._job_reindex(payload)
        elif kind == "llm_distill_session":
            self._job_llm_distill_session(payload)
        elif kind == "voice_backfill":
            result = voice.backfill(
                self.store, limit_turns=int(payload.get("limit") or 500)
            )
            self.store.log_activity("voice_backfilled", result)
        elif kind == "housekeeping":
            self._housekeeping()
        else:
            raise ValueError(f"unknown job kind {kind}")

    def _job_extract_turn(self, payload: dict[str, Any]) -> None:
        session_id = str(payload.get("session_id") or "unknown")
        turn = int(payload.get("turn") or 0)
        user_text = str(payload.get("user_text") or "")
        assistant_text = str(payload.get("assistant_text") or "")
        cwd = payload.get("cwd")
        if not user_text and not assistant_text:
            return
        added = extract.extract_from_turn(
            self.store, session_id, turn, user_text, assistant_text, cwd=cwd
        )
        agent_added = extract.extract_agent_from_turn(
            self.store, session_id, turn, user_text, assistant_text, cwd=cwd
        )
        voice_result = {}
        if not textutil.is_automated_text(user_text):
            try:
                voice_result = voice.observe_turn(self.store, session_id, turn, user_text)
            except Exception as exc:
                self.store.log_activity(
                    "voice_observe_failed",
                    {"session_id": session_id, "turn": turn, "error": str(exc)[:200]},
                )
        self.store.conn.execute(
            "UPDATE turns SET processed=1 WHERE session_id=? AND turn=?",
            (session_id, turn),
        )
        self.store.conn.commit()
        self.store.log_activity(
            "turn_extracted",
            {
                "session_id": session_id, "turn": turn, "added": len(added),
                "ids": [a["id"] for a in added],
                "agent_added": len(agent_added), "agent_ids": [a["id"] for a in agent_added],
                "voice": voice_result,
            },
        )
        self._maybe_enqueue_llm(session_id, cwd, turn)

    def _job_session_summary(self, payload: dict[str, Any]) -> None:
        session_id = str(payload.get("session_id") or "")
        if not session_id:
            return
        rows = self.store.conn.execute(
            "SELECT turn, user_text, assistant_text, cwd FROM turns WHERE session_id=? ORDER BY turn",
            (session_id,),
        ).fetchall()
        turns = [dict(r) for r in rows]
        cwd = payload.get("cwd") or next((t.get("cwd") for t in turns if t.get("cwd")), None)
        summ = extract.session_summary(turns, cwd=cwd)
        if summ:
            self.store.add_memory(
                content=summ["content"], kind="episode", scope=summ["scope"],
                scope_label=summ["scope_label"], summary=summ["summary"], tags=summ["tags"],
                source={"session_id": session_id, "role": "session-summary"},
                importance=0.5, dedupe=True, dedupe_sim=0.97,
            )
            self.store.conn.execute(
                "UPDATE sessions SET summary=?, updated_at=? WHERE session_id=?",
                (summ["summary"], now_ms(), session_id),
            )
            self.store.conn.commit()
        self.store.log_activity("session_summarized", {"session_id": session_id})
        total_chars = sum(len((t.get("user_text") or "") + (t.get("assistant_text") or "")) for t in turns)
        if len(turns) >= 2 or total_chars > 300:
            self._enqueue_llm(session_id, cwd, up_to_turn=None)

    def _llm_available(self) -> bool:
        if not config.llm_enabled():
            return False
        if (self.store.setting("llm_enabled", "1") or "1").lower() in ("0", "false", "off"):
            return False
        try:
            p = config.llm_model_path()
            return p.exists() and p.stat().st_size > 100_000_000
        except Exception:
            return False

    def _llm_pending(self, session_id: str | None = None) -> bool:
        with self.lock:
            if session_id:
                row = self.store.conn.execute(
                    "SELECT 1 FROM jobs WHERE kind='llm_distill_session' "
                    "AND status IN ('pending','running') AND payload_json LIKE ? LIMIT 1",
                    (f'%"session_id": "{session_id}"%',),
                ).fetchone()
            else:
                row = self.store.conn.execute(
                    "SELECT 1 FROM jobs WHERE kind='llm_distill_session' "
                    "AND status IN ('pending','running') LIMIT 1"
                ).fetchone()
        return row is not None

    def _last_distilled_turn(self, session_id: str) -> int:
        with self.lock:
            row = self.store.conn.execute(
                "SELECT meta_json FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
        if not row:
            return 0
        try:
            meta = json.loads(row["meta_json"] or "{}")
            return int(meta.get("last_distilled_turn") or 0)
        except Exception:
            return 0

    def _enqueue_llm(self, session_id: str, cwd: str | None, up_to_turn: int | None = None) -> int | None:
        if not session_id or not self._llm_available() or self._llm_pending(session_id):
            return None
        return self.enqueue(
            "llm_distill_session",
            {"session_id": session_id, "up_to_turn": up_to_turn, "cwd": cwd},
            priority=-1, max_attempts=1,
        )

    def _maybe_enqueue_llm(self, session_id: str, cwd: str | None, turn: int) -> int | None:
        if turn <= 0:
            return None
        trigger = max(1, self.store.setting_int("llm_trigger_turns", 8))
        if turn - self._last_distilled_turn(session_id) < trigger:
            return None
        return self._enqueue_llm(session_id, cwd, up_to_turn=turn)

    def _job_llm_distill_session(self, payload: dict[str, Any]) -> None:
        from .llm import get_llm

        session_id = str(payload.get("session_id") or "")
        if not session_id:
            return
        with self.lock:
            sess = self.store.conn.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            meta = {}
            if sess:
                try:
                    meta = json.loads(sess["meta_json"] or "{}")
                except Exception:
                    meta = {}
            last = int(meta.get("last_distilled_turn") or 0)
            maxrow = self.store.conn.execute(
                "SELECT COALESCE(MAX(turn),0) AS m FROM turns WHERE session_id=?", (session_id,)
            ).fetchone()
            end = payload.get("up_to_turn")
            end = int(end) if end is not None else int(maxrow["m"])
            rows = self.store.conn.execute(
                "SELECT turn, user_text, assistant_text, cwd FROM turns "
                "WHERE session_id=? AND turn>? AND turn<=? ORDER BY turn",
                (session_id, last, end),
            ).fetchall()
            turns = [dict(r) for r in rows]
            cwd = payload.get("cwd") or next((t.get("cwd") for t in turns if t.get("cwd")), None)
            scope, label = project_scope(cwd)
        if not turns:
            return
        llm = get_llm()
        if not llm.available():
            return
        result = llm.distill_session(turns, scope, label)
        added = []
        with self.lock:
            for cand in result.get("memories", []):
                try:
                    row = self.store.add_memory(
                        content=cand["content"], kind=cand["kind"], scope=cand["scope"],
                        scope_label=cand.get("scope_label"), summary=cand.get("summary"),
                        tags=cand.get("tags"), source={
                            "session_id": session_id, "role": "llm-distill",
                            "source_kind": "llm-user", "review_state": "auto",
                        },
                        importance=cand.get("importance", 0.6), state=cand.get("state", "normal"),
                        quality=cand.get("quality"), confidence=cand.get("confidence", 0.7),
                        pinned=bool(cand.get("pinned", False)),
                        dedupe=True, dedupe_sim=0.90,
                    )
                    if not row.get("duplicate"):
                        added.append(row)
                except Exception as exc:
                    self.store.log_activity("llm_item_failed", {"session_id": session_id, "error": str(exc)[:200]})
            agent_added = []
            for cand in result.get("agent_memories", []):
                try:
                    row = self.store.add_memory(
                        content=cand["content"], kind=cand.get("kind", "fact"),
                        owner_type="agent", owner_id="main", layer=cand.get("layer"),
                        scope=cand.get("scope", "global"), scope_label=cand.get("scope_label"),
                        summary=cand.get("summary"), tags=cand.get("tags"),
                        source={
                            "session_id": session_id, "role": "llm-agent-distill",
                            "source_kind": "llm-agent", "review_state": "auto",
                        },
                        importance=cand.get("importance", 0.6), quality=cand.get("quality"),
                        confidence=cand.get("confidence", 0.7), state=cand.get("state", "normal"),
                        pinned=bool(cand.get("pinned", False)),
                        dedupe=True, dedupe_sim=0.90,
                    )
                    if not row.get("duplicate"):
                        agent_added.append(row)
                except Exception as exc:
                    self.store.log_activity(
                        "llm_agent_item_failed",
                        {"session_id": session_id, "error": str(exc)[:200]},
                    )
            persona_candidate = str(result.get("agent_persona") or "").strip()
            if persona_candidate:
                # Reflection may propose a persona core, but never rewrites
                # "who I am" automatically.  It is kept for audit/review.
                self.store.log_activity(
                    "agent_persona_candidate",
                    {
                        "session_id": session_id,
                        "candidate": persona_candidate[:600],
                    },
                )
            summary = result.get("summary") or ""
            srow = self.store.conn.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            try:
                smeta = json.loads(srow["meta_json"] or "{}") if srow else {}
            except Exception:
                smeta = {}
            smeta["last_distilled_turn"] = end
            if summary:
                content = f"会话摘要 · {summary}"
                self.store.add_memory(
                    content=textutil.truncate(content, 800), kind="episode", scope=scope,
                    scope_label=label, summary=textutil.truncate(summary, 140),
                    tags=["auto", "llm", "session-summary"],
                    source={
                        "session_id": session_id, "role": "llm-summary",
                        "source_kind": "llm-summary", "review_state": "auto",
                    },
                    importance=0.5, dedupe=True, dedupe_sim=0.9,
                )
                self.store.conn.execute(
                    "UPDATE sessions SET summary=?, meta_json=?, updated_at=? WHERE session_id=?",
                    (textutil.truncate(summary, 600), json.dumps(smeta, ensure_ascii=False), now_ms(), session_id),
                )
            else:
                self.store.conn.execute(
                    "UPDATE sessions SET meta_json=?, updated_at=? WHERE session_id=?",
                    (json.dumps(smeta, ensure_ascii=False), now_ms(), session_id),
                )
            self.store.conn.commit()
        self.store.log_activity(
            "llm_distilled",
            {
                "session_id": session_id, "turns": len(turns),
                "added": len(added), "ids": [a["id"] for a in added],
                "agent_added": len(agent_added), "agent_ids": [a["id"] for a in agent_added],
            },
        )
        try:
            llm.maybe_unload(300)
            self._llm_last_unload = time.time()
        except Exception:
            pass

    def _job_reindex(self, payload: dict[str, Any]) -> None:
        force = bool(payload.get("force"))
        emb = self.store.embedder
        if emb is None:
            raise RuntimeError("embedder unavailable")
        if force:
            rows = self.store.conn.execute(
                "SELECT id, content FROM memories WHERE deleted_at IS NULL"
            ).fetchall()
        else:
            rows = self.store.conn.execute(
                "SELECT id, content FROM memories WHERE deleted_at IS NULL AND "
                "(embedding IS NULL OR embed_model != ?)",
                (getattr(emb, "name", "unknown"),),
            ).fetchall()
        for i, r in enumerate(rows):
            vec = emb.encode_one(r["content"])
            with self.lock:
                self.store.conn.execute(
                    "UPDATE memories SET embedding=?, embed_model=?, embed_dim=?, token_count=? WHERE id=?",
                    (
                        vec.tobytes(), getattr(emb, "name", None), int(vec.shape[0]),
                        textutil.estimate_tokens(r["content"]), r["id"],
                    ),
                )
                if (i + 1) % 25 == 0:
                    self.store.conn.commit()
        with self.lock:
            self.store.conn.commit()
            self.store._vec_dirty = True
        self.store.log_activity("reindexed", {"count": len(rows), "force": force})

    def _housekeeping(self) -> None:
        now = now_ms()
        after_days = self.store.setting_float("archive_after_days", 14)
        below = self.store.setting_float("archive_below_heat", 0.6)
        with self.lock:
            rows = self.store.conn.execute(
                "SELECT * FROM memories WHERE deleted_at IS NULL AND pinned=0 AND archived=0 "
                "AND state='normal' AND kind!='core' AND created_at < ?",
                (now - int(after_days * MS_DAY),),
            ).fetchall()
            archived = 0
            for r in rows:
                d = dict(r)
                if self.store.heat(d, now) < below:
                    self.store.conn.execute("UPDATE memories SET archived=1, updated_at=? WHERE id=?", (now, r["id"]))
                    archived += 1
            revived = 0
            rows2 = self.store.conn.execute(
                "SELECT * FROM memories WHERE deleted_at IS NULL AND archived=1 AND pinned=0"
            ).fetchall()
            for r in rows2:
                d = dict(r)
                if self.store.heat(d, now) >= below * 1.5:
                    self.store.conn.execute("UPDATE memories SET archived=0, updated_at=? WHERE id=?", (now, r["id"]))
                    revived += 1
            self.store.conn.commit()
        if archived or revived:
            self.store.log_activity("housekeeping", {"archived": archived, "revived": revived})

    def job_loop(self) -> None:
        while not self.stop_event.is_set():
            job = self._claim_job(exclude_kind="llm_distill_session")
            if job:
                try:
                    self._run_job(job)
                    self._finish_job(job["id"], None, job["attempts"], job["max_attempts"])
                except Exception as exc:
                    tb = traceback.format_exc(limit=4)
                    sys.stderr.write(f"[dsh-memory] job {job['id']} {job['kind']} failed: {exc}\n{tb}\n")
                    self._finish_job(job["id"], f"{type(exc).__name__}: {exc}", job["attempts"], job["max_attempts"])
            else:
                now = time.time()
                if now - self._last_housekeeping > 600:
                    self._last_housekeeping = now
                    self.enqueue("housekeeping", {}, priority=-10)
                self.stop_event.wait(0.5)

    def llm_loop(self) -> None:
        """Separate queue so slow local-LLM distillation never blocks capture."""
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except Exception:
            pass
        while not self.stop_event.is_set():
            if not self._llm_pending():
                self.stop_event.wait(1.0)
                continue
            metrics = resources.snapshot(0.2)
            with self.lock:
                pending_row = self.store.conn.execute(
                    "SELECT MIN(created_at) AS t FROM jobs WHERE kind='llm_distill_session' "
                    "AND status='pending'"
                ).fetchone()
            pending_age = (
                max(0.0, (now_ms() - int(pending_row["t"])) / 1000.0)
                if pending_row and pending_row["t"] else 0.0
            )
            force = pending_age >= self.store.setting_float("llm_max_defer_seconds", 600)
            ok, reason = resources.evaluate(
                metrics,
                cpu_max_percent=self.store.setting_float("llm_cpu_max_percent", 60),
                mem_min_mb=self.store.setting_float("llm_mem_min_available_mb", 1200),
                hard_mem_min_mb=self.store.setting_float("llm_hard_mem_min_mb", 900),
                force=force,
            )
            if not ok:
                now = time.time()
                if now - getattr(self, "_llm_last_defer_log", 0.0) > 60:
                    self._llm_last_defer_log = now
                    self.store.log_activity(
                        "llm_deferred",
                        {
                            "reason": reason,
                            "cpu_percent": metrics.get("cpu_percent"),
                            "memory_available_mb": metrics.get("memory_available_mb"),
                            "pending_age_seconds": round(pending_age, 1),
                            "force": force,
                        },
                    )
                self.stop_event.wait(
                    max(1.0, self.store.setting_float("llm_check_interval_seconds", 5))
                )
                continue
            job = self._claim_job(only_kind="llm_distill_session")
            if job:
                try:
                    self._run_job(job)
                    self._finish_job(job["id"], None, job["attempts"], job["max_attempts"])
                except Exception as exc:
                    sys.stderr.write(f"[dsh-memory] llm job {job['id']} failed: {type(exc).__name__}: {exc}\n")
                    self._finish_job(job["id"], f"{type(exc).__name__}: {exc}", job["attempts"], job["max_attempts"])
            else:
                self.stop_event.wait(1.0)
            try:
                if time.time() - getattr(self, "_llm_last_unload", 0) > 60:
                    from .llm import get_llm

                    get_llm().maybe_unload(300)
                    self._llm_last_unload = time.time()
            except Exception:
                pass

    # ------------------------------------------------------------- RPC
    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            return {"ok": True, "result": self._rpc(method, params or {})}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _rpc(self, method: str, p: dict[str, Any]) -> Any:
        if method == "ping":
            return {
                "ok": True, "pid": os.getpid(), "version": self.worker_version,
                "started": self.started, "embed_model": getattr(self.store.embedder, "name", None),
                "http_port": self.http_port, "http_host": self.http_host,
            }
        if method == "retrieve":
            query = str(p.get("query") or "")
            exclude = {int(i) for i in (p.get("exclude_ids") or [])}
            ctx_tokens = p.get("context_tokens")
            budget = p.get("budget_tokens") or self.store.setting_int("inject_budget_tokens", 450)
            ratio_target = self.store.setting_float("inject_ratio", 0.08)
            if ctx_tokens and ratio_target > 0:
                # Keep short conversations from paying a fixed 450-token tax:
                # budget grows with the context, with a 100-token floor.
                budget = min(int(budget), max(100, int(float(ctx_tokens) * ratio_target)))
            budget = min(int(budget), self.store.setting_int("inject_max_tokens", 600))
            with self.lock:
                res = self.store.build_context(
                    query, budget_tokens=budget,
                    top_k=p.get("top_k"), current_scope=p.get("current_scope"),
                    exclude_ids=exclude,
                )
                ids = [m["id"] for m in res["memories"]]
                tokens = res["tokens"]
                context_tokens = ctx_tokens
                ratio = (tokens / context_tokens) if context_tokens and context_tokens >= 400 else None
                self.store.log_inject(
                    p.get("session_id"), p.get("turn"), p.get("step"), ids, tokens, ratio,
                    query=query, specific_query=bool(res.get("specific_query")),
                    debug=res.get("debug") or [],
                )
                if ids:
                    self.store.touch(ids)
            return {
                "text": res["text"], "ids": ids, "tokens": tokens,
                "budget": res["budget"], "ratio": ratio,
            }
        if method == "capture_turn":
            session_id = str(p.get("session_id") or "unknown")
            cwd = p.get("cwd")
            turn = p.get("turn")
            if turn is None:
                row = self.store.conn.execute(
                    "SELECT COALESCE(MAX(turn),0) AS m FROM turns WHERE session_id=?", (session_id,)
                ).fetchone()
                turn = int(row["m"]) + 1
            turn = int(turn)
            scope, _ = project_scope(cwd)
            now = now_ms()
            with self.lock:
                self.store.conn.execute(
                    """
                    INSERT INTO turns(session_id, turn, user_text, assistant_text, scope, cwd, created_at)
                    VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(session_id, turn) DO UPDATE SET
                        user_text=CASE WHEN length(excluded.user_text) >= length(turns.user_text)
                                       THEN excluded.user_text ELSE turns.user_text END,
                        assistant_text=CASE WHEN length(excluded.assistant_text) >= length(turns.assistant_text)
                                            THEN excluded.assistant_text ELSE turns.assistant_text END,
                        cwd=COALESCE(excluded.cwd, turns.cwd)
                    """,
                    (session_id, turn, p.get("user_text") or "", p.get("assistant_text") or "",
                     scope, cwd, p.get("time") or now),
                )
                self.store.conn.execute(
                    """
                    INSERT INTO sessions(session_id, title, scope, cwd, started_at, last_turn, updated_at)
                    VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        cwd=COALESCE(excluded.cwd, sessions.cwd), scope=COALESCE(excluded.scope, sessions.scope),
                        last_turn=MAX(COALESCE(sessions.last_turn,0), excluded.last_turn),
                        updated_at=excluded.updated_at
                    """,
                    (session_id, textutil.truncate((p.get("user_text") or "").split("\n")[0], 80),
                     scope, cwd, p.get("time") or now, turn, now),
                )
                self.store.conn.commit()
            job_id = self.enqueue(
                "extract_turn",
                {"session_id": session_id, "turn": turn, "user_text": p.get("user_text") or "",
                 "assistant_text": p.get("assistant_text") or "", "cwd": cwd},
                priority=5 if p.get("urgent") else 0,
            )
            return {"session_id": session_id, "turn": turn, "job_id": job_id}
        if method == "session_end":
            session_id = str(p.get("session_id") or "")
            cwd = p.get("cwd")
            with self.lock:
                self.store.conn.execute(
                    "UPDATE sessions SET ended_at=?, updated_at=? WHERE session_id=?",
                    (now_ms(), now_ms(), session_id),
                )
                self.store.conn.commit()
            return {"job_id": self.enqueue("session_summary", {"session_id": session_id, "cwd": cwd})}
        if method == "search":
            with self.lock:
                res = self.store.search(
                    str(p.get("query") or ""), top_k=int(p.get("top_k") or 6),
                    scope=p.get("scope") or None, kinds=p.get("kinds") or None,
                    block=p.get("block") or None,
                    current_scope=p.get("current_scope"), include_archived=bool(p.get("include_archived")),
                )
            return {"results": res}
        if method == "stats":
            with self.lock:
                return self.store.stats()
        if method == "tool_call":
            from .mcp_server import _dispatch

            with self.lock:
                return _dispatch(self.store, str(p.get("name")), p.get("arguments") or {})
        if method == "shutdown":
            self.stop_event.set()
            return {"stopping": True}
        raise ValueError(f"unknown method {method}")

    # ------------------------------------------------------------- HTTP helpers
    def dashboard_url(self) -> str:
        host = self.http_host
        if host in ("0.0.0.0", "::"):
            host = _ip()
        suffix = f"/?token={self.token}" if self.token else "/"
        return f"http://{host}:{self.http_port}{suffix}"


class UnixHandler(socketserver.StreamRequestHandler):
    def handle(self):
        svc: Service = self.server.svc  # type: ignore[attr-defined]
        for line in self.rfile:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                resp = svc.rpc(req.get("method"), req.get("params") or {})
            except Exception as exc:
                resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            try:
                self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8") + b"\n")
                self.wfile.flush()
            except BrokenPipeError:
                return


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class HttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class HttpHandler(BaseHTTPRequestHandler):
    server_version = "dsh-memory"
    protocol_version = "HTTP/1.1"

    @property
    def svc(self) -> Service:
        return self.server.svc  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):
        sys.stderr.write("[dsh-memory-http] " + fmt % args + "\n")

    # ------------------------------------------------------------- responses
    def _send(self, status: int, body: bytes, ctype: str = "application/json; charset=utf-8", headers: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, status: int = 200):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _error(self, status: int, msg: str):
        self._json({"error": msg}, status)

    def _cookies(self) -> dict[str, str]:
        raw = self.headers.get("Cookie", "")
        out = {}
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def _authed(self) -> bool:
        if self.svc.no_auth or not self.svc.token:
            return True
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if (qs.get("token") or [None])[0] == self.svc.token:
            return True
        if self.headers.get("X-Memory-Token") == self.svc.token:
            return True
        return self._cookies().get("dshmem_token") == self.svc.token

    def _require(self) -> bool:
        if self._authed():
            return True
        if self.path.startswith("/api/"):
            self._error(401, "unauthorized")
        else:
            self._send(401, LOGIN_HTML.encode("utf-8"), "text/html; charset=utf-8")
        return False

    # ------------------------------------------------------------- GET
    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        qs = urllib.parse.parse_qs(url.query)
        if path == "/health":
            self._json({"ok": True, "pid": os.getpid(), "version": __version__, "uptime": time.time() - self.svc.started})
            return
        if (
            not path.startswith("/api/")
            and not self.svc.no_auth
            and self.svc.token
            and (qs.get("token") or [None])[0] == self.svc.token
        ):
            self._send(302, b"", "text/plain", {
                "Set-Cookie": f"dshmem_token={self.svc.token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000",
                "Location": path,
            })
            return
        if path == "/auth":
            tok = (qs.get("token") or [""])[0]
            if tok == self.svc.token or self.svc.no_auth:
                self._send(302, b"", "text/plain", {
                    "Set-Cookie": f"dshmem_token={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000",
                    "Location": "/",
                })
            else:
                self._error(401, "invalid token")
            return
        if path == "/api/events":
            if not self._require():
                return
            self._sse()
            return
        if not self._require():
            return
        if path in ("/", "/index.html"):
            self._serve_file("index.html")
            return
        if path.startswith("/static/"):
            self._serve_file(path[len("/static/"):])
            return
        if path.startswith("/api/"):
            try:
                self._api_get(path, qs)
            except Exception as exc:
                self._error(500, f"{type(exc).__name__}: {exc}")
            return
        self._error(404, "not found")

    def _serve_file(self, rel: str):
        rel = rel.lstrip("/")
        if ".." in Path(rel).parts:
            self._error(400, "bad path")
            return
        fp = (DASH_DIR / rel).resolve()
        if not str(fp).startswith(str(DASH_DIR.resolve())) or not fp.is_file():
            self._error(404, "not found")
            return
        data = fp.read_bytes()
        self._send(200, data, MIME.get(fp.suffix.lower(), "application/octet-stream"))

    def _api_get(self, path: str, qs: dict[str, list[str]]):
        svc = self.svc
        s = svc.store

        def q1(name: str, default=None):
            v = qs.get(name)
            return v[0] if v else default

        with svc.lock:
            if path == "/api/stats":
                st = s.stats()
                st.update({
                    "uptime": round(time.time() - svc.started, 1),
                    "pid": os.getpid(),
                    "http_port": svc.http_port,
                    "lan_url": svc.dashboard_url() if not svc.no_auth else f"http://{_ip()}:{svc.http_port}/",
                    "token_required": bool(svc.token) and not svc.no_auth,
                    "home": str(config.home()),
                    "llm_model": str(config.llm_model_path()),
                    "llm_model_exists": config.llm_model_path().exists(),
                })
                self._json(st)
                return
            if path == "/api/agent":
                profile = s.get_agent_profile()
                st = s.stats()
                self._json({
                    "profile": profile,
                    "versions": s.agent_profile_versions(limit=10),
                    "by_layer": st.get("by_layer", {}),
                    "by_owner": st.get("by_owner", {}),
                })
                return
            if path == "/api/voice":
                self._json(voice.profile_snapshot(s))
                return
            if path == "/api/resources":
                metrics = resources.snapshot(0.2)
                ok, reason = resources.evaluate(
                    metrics,
                    cpu_max_percent=s.setting_float("llm_cpu_max_percent", 60),
                    mem_min_mb=s.setting_float("llm_mem_min_available_mb", 1200),
                    hard_mem_min_mb=s.setting_float("llm_hard_mem_min_mb", 900),
                )
                self._json({
                    "metrics": metrics,
                    "thresholds": {
                        "llm_trigger_turns": s.setting_int("llm_trigger_turns", 8),
                        "llm_cpu_max_percent": s.setting_float("llm_cpu_max_percent", 60),
                        "llm_mem_min_available_mb": s.setting_float("llm_mem_min_available_mb", 1200),
                        "llm_max_defer_seconds": s.setting_float("llm_max_defer_seconds", 600),
                    },
                    "ok": ok,
                    "reason": reason,
                })
                return
            if path == "/api/memories":
                res = s.list_memories(
                    limit=int(q1("limit", "50")), offset=int(q1("offset", "0")),
                    owner_type=q1("owner_type"), owner_id=q1("owner_id"),
                    layer=q1("layer"),
                    scope=q1("scope"), kind=q1("kind"), block=q1("block"),
                    state=q1("state"),
                    query=q1("q"), include_archived=q1("archived", "1") != "0",
                    include_deleted=q1("deleted", "0") == "1",
                    pinned=True if q1("pinned", "0") == "1" else None,
                )
                self._json(res)
                return
            if path.startswith("/api/memory/"):
                mid = int(path.rsplit("/", 1)[1])
                row = s.get(mid)
                if not row:
                    self._error(404, "not found")
                    return
                row["heat"] = round(s.heat(row), 3)
                links = s.conn.execute(
                    "SELECT l.relation, m.id, m.kind, m.summary FROM memory_links l "
                    "JOIN memories m ON m.id=l.to_id WHERE l.from_id=? AND m.deleted_at IS NULL",
                    (mid,),
                ).fetchall()
                row["links"] = [dict(x) for x in links]
                ents = s.conn.execute(
                    "SELECT e.name, e.kind FROM memory_entities me "
                    "JOIN entities e ON e.id=me.entity_id WHERE me.memory_id=? "
                    "ORDER BY e.kind, e.name LIMIT 40",
                    (mid,),
                ).fetchall()
                row["entities"] = [dict(x) for x in ents]
                self._json(row)
                return
            if path == "/api/search":
                query = q1("q", "")
                kinds = [k.strip() for k in (q1("kinds", "") or "").split(",") if k.strip()] or None
                res = s.search(
                    query, top_k=int(q1("top_k", "8")), kinds=kinds, scope=q1("scope"),
                    block=q1("block"),
                    owner_type=q1("owner_type"), owner_id=q1("owner_id"),
                    layer=q1("layer"),
                    current_scope=q1("current_scope"), include_archived=q1("archived", "0") == "1",
                    mmr_lambda=0.0,
                )
                self._json({"query": query, "results": res})
                return
            if path == "/api/context":
                query = q1("q", "")
                res = s.build_context(
                    query,
                    budget_tokens=int(q1("budget", "450")),
                    top_k=int(q1("top_k", "5")),
                    current_scope=q1("current_scope"),
                )
                self._json({
                    "query": query, "text": res["text"], "tokens": res["tokens"],
                    "budget": res["budget"],
                    "query_used": res.get("query_used"),
                    "specific_query": res.get("specific_query"),
                    "mode": res.get("mode"), "mode_label": res.get("mode_label"),
                    "voice": res.get("voice"),
                    "memories": [
                        {"id": m["id"], "kind": m["kind"], "summary": m["summary"],
                         "block": m.get("block"), "quality": m.get("quality"),
                         "score": m.get("score", 0.0), "dense_sim": m.get("dense_sim", 0.0)}
                        for m in res["memories"]
                    ],
                })
                return
            if path == "/api/graph":
                limit = int(q1("limit", "6000"))
                now = now_ms()
                rows = s.conn.execute(
                    "SELECT id,kind,owner_type,owner_id,layer,scope,scope_label,summary,importance,"
                    "block,quality,confidence,state,pinned,created_at,"
                    "use_count,archived,valid_until,half_life_days,due_at FROM memories WHERE deleted_at IS NULL "
                    "AND (valid_until IS NULL OR valid_until > ?) ORDER BY created_at DESC LIMIT ?",
                    (now, limit),
                ).fetchall()
                nodes = []
                ids = set()
                for r in rows:
                    d = dict(r)
                    d["heat"] = round(s.heat(d, now), 3)
                    ids.add(d["id"])
                    nodes.append(d)
                edges = []
                if ids:
                    idlist = list(ids)
                    # SQLite variable limit: query in chunks
                    for i in range(0, len(idlist), 500):
                        chunk = idlist[i:i + 500]
                        qmarks = ",".join("?" for _ in chunk)
                        for e in s.conn.execute(
                            f"SELECT from_id,to_id,relation FROM memory_links WHERE from_id IN ({qmarks}) LIMIT 20000",
                            chunk,
                        ):
                            if e["to_id"] in ids:
                                edges.append(dict(e))
                self._json({"nodes": nodes, "edges": edges, "now": now})
                return
            if path == "/api/sessions":
                rows = s.conn.execute(
                    "SELECT s.*, (SELECT COUNT(*) FROM turns t WHERE t.session_id=s.session_id) AS turns "
                    "FROM sessions s ORDER BY COALESCE(s.updated_at,0) DESC LIMIT ?",
                    (int(q1("limit", "100")),),
                ).fetchall()
                self._json({"sessions": [dict(r) for r in rows]})
                return
            if path.startswith("/api/session/"):
                sid = urllib.parse.unquote(path[len("/api/session/"):])
                sess = s.conn.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone()
                turns = s.conn.execute(
                    "SELECT id,turn,user_text,assistant_text,scope,cwd,created_at,processed FROM turns "
                    "WHERE session_id=? ORDER BY turn",
                    (sid,),
                ).fetchall()
                inj = s.conn.execute(
                    "SELECT * FROM inject_log WHERE session_id=? ORDER BY id DESC LIMIT 100", (sid,)
                ).fetchall()
                self._json({
                    "session": dict(sess) if sess else None,
                    "turns": [dict(t) for t in turns],
                    "injections": [dict(i) for i in inj],
                })
                return
            if path == "/api/jobs":
                rows = s.conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 100").fetchall()
                self._json({"jobs": [dict(r) for r in rows]})
                return
            if path == "/api/activity":
                rows = s.conn.execute("SELECT * FROM activity ORDER BY id DESC LIMIT 200").fetchall()
                out = []
                for r in rows:
                    d = dict(r)
                    try:
                        d["detail"] = json.loads(d.pop("detail_json") or "{}")
                    except Exception:
                        d["detail"] = {}
                    out.append(d)
                self._json({"activity": out})
                return
            if path == "/api/injections":
                rows = s.conn.execute("SELECT * FROM inject_log ORDER BY id DESC LIMIT 200").fetchall()
                out = []
                for r in rows:
                    d = dict(r)
                    try:
                        d["memory_ids"] = json.loads(d["memory_ids"] or "[]")
                    except Exception:
                        pass
                    out.append(d)
                self._json({"injections": out})
                return
            if path == "/api/settings":
                settings = {k: s.setting(k) for k in config.DEFAULT_SETTINGS}
                settings["dashboard_token"] = "***" if svc.token else ""
                self._json({
                    "settings": settings,
                    "home": str(config.home()),
                    "db": str(s.path),
                    "embed_model": getattr(s.embedder, "name", None),
                    "llm_model": str(config.llm_model_path()),
                    "llm_model_exists": config.llm_model_path().exists(),
                    "dashboard_url": svc.dashboard_url(),
                })
                return
            if path == "/api/export":
                rows = s.list_memories(limit=1000000, include_archived=True, include_deleted=True)["items"]
                for r in rows:
                    r.pop("heat", None)
                self._json({"version": 1, "exported_at": now_ms(), "memories": rows})
                return
        self._error(404, "not found")

    # ------------------------------------------------------------- POST
    def do_POST(self):
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        qs = urllib.parse.parse_qs(url.query)
        if path == "/auth":
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(min(length, 4096)).decode("utf-8", errors="replace")
            form = urllib.parse.parse_qs(body)
            tok = (form.get("token") or [""])[0]
            if tok == self.svc.token or self.svc.no_auth:
                self._send(302, b"", "text/plain", {
                    "Set-Cookie": f"dshmem_token={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000",
                    "Location": "/",
                })
            else:
                self._error(401, "invalid token")
            return
        if not self._require():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(length, 10_000_000))
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as exc:
            self._error(400, f"bad json: {exc}")
            return
        try:
            with self.svc.lock:
                if path == "/api/add":
                    row = self.svc.store.add_memory(
                        content=str(body.get("content") or ""), kind=body.get("kind") or "fact",
                        owner_type=body.get("owner_type") or "user",
                        owner_id=body.get("owner_id") or None,
                        layer=body.get("layer") or None,
                        visibility=body.get("visibility") or None,
                        scope=body.get("scope") or "global", scope_label=body.get("scope_label"),
                        summary=body.get("summary"), tags=body.get("tags") or [],
                        source={"role": "dashboard"},
                        importance=float(body.get("importance", 0.7)),
                        block=body.get("block") or None,
                        quality=body.get("quality"),
                        confidence=float(body.get("confidence", 0.7)),
                        state=body.get("state") or "normal",
                        pinned=bool(body.get("pinned", False)),
                    )
                    self._json({"id": row["id"], "duplicate": row.get("duplicate", False)})
                    return
                if path == "/api/agent/profile":
                    row = self.svc.store.update_agent_profile(
                        name=body.get("name"),
                        role=body.get("role"),
                        persona=body.get("persona"),
                        reason=str(body.get("reason") or "dashboard"),
                        source="manual",
                    )
                    self._json({"profile": row})
                    return
                if path == "/api/agent/persona/reset":
                    row = self.svc.store.update_agent_profile(
                        persona=persona.CORE_PERSONA,
                        reason="reset to built-in persona core",
                        source="manual",
                    )
                    self._json({"profile": row})
                    return
                if path == "/api/voice/feedback":
                    self._json(voice.add_manual_feedback(
                        self.svc.store, str(body.get("text") or ""),
                        session_id=str(body.get("session_id") or "manual"),
                        turn=int(body.get("turn") or 0),
                    ))
                    return
                if path.startswith("/api/voice/example/"):
                    payload = path.rsplit("/", 1)[1]
                    if payload.endswith("/active"):
                        eid = int(payload.rsplit("/", 2)[-2])
                        self._json(voice.set_example_active(
                            self.svc.store, eid, bool(body.get("active", True))
                        ))
                    else:
                        self._json(voice.delete_example(self.svc.store, int(payload)))
                    return
                if path == "/api/voice/rollback":
                    self._json(voice.rollback(self.svc.store, int(body.get("version") or 1)))
                    return
                if path.startswith("/api/memory/"):
                    mid = int(path.rsplit("/", 1)[1])
                    fields = {k: v for k, v in body.items() if k in (
                        "content", "kind", "scope", "scope_label", "summary", "importance",
                        "block", "quality", "confidence", "state", "due_at", "pinned",
                        "archived", "half_life_days", "tags", "layer", "visibility",
                    )}
                    row = self.svc.store.update_memory(mid, **fields)
                    if not row:
                        self._error(404, "not found")
                        return
                    self._json({"id": mid, "updated": True})
                    return
                if path == "/api/settings":
                    for k, v in body.items():
                        if k in config.DEFAULT_SETTINGS and k != "dashboard_token":
                            self.svc.store.set_setting(k, str(v))
                    self._json({"saved": True})
                    return
                if path == "/api/reindex":
                    job = self.svc.enqueue("reindex", {"force": bool(body.get("force"))}, priority=1)
                    self._json({"job_id": job})
                    return
                if path == "/api/housekeeping":
                    self.svc._housekeeping()
                    self._json({"done": True})
                    return
                if path == "/api/backup":
                    bdir = config.home() / "backups"
                    bdir.mkdir(exist_ok=True)
                    target = bdir / f"memory-{time.strftime('%Y%m%d-%H%M%S')}.db"
                    dest = sqlite3.connect(str(target))
                    with dest:
                        self.svc.store.conn.backup(dest)
                    dest.close()
                    self._json({"path": str(target), "bytes": target.stat().st_size})
                    return
            self._error(404, "not found")
        except Exception as exc:
            self._error(500, f"{type(exc).__name__}: {exc}")

    def do_DELETE(self):
        url = urllib.parse.urlsplit(self.path)
        if not self._require():
            return
        if url.path.startswith("/api/memory/"):
            try:
                mid = int(url.path.rsplit("/", 1)[1])
                with self.svc.lock:
                    ok = self.svc.store.forget(mid)
                self._json({"id": mid, "forgotten": ok})
            except Exception as exc:
                self._error(500, str(exc))
            return
        self._error(404, "not found")

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            last = int(self.svc.store.conn.execute("SELECT COALESCE(MAX(id),0) AS m FROM activity").fetchone()["m"])
            deadline = time.time() + 900
            while time.time() < deadline and not self.svc.stop_event.is_set():
                with self.svc.lock:
                    rows = self.svc.store.conn.execute(
                        "SELECT id, kind, created_at FROM activity WHERE id>? ORDER BY id LIMIT 50", (last,)
                    ).fetchall()
                for r in rows:
                    last = r["id"]
                    self.wfile.write(f"event: change\ndata: {json.dumps({'id': r['id'], 'kind': r['kind']})}\n\n".encode())
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                time.sleep(1.0)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


LOGIN_HTML = """<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>dsh 记忆库 · 登录</title>
<style>body{background:#050816;color:#dbe6ff;font-family:system-ui;display:grid;place-items:center;min-height:100vh;margin:0}
form{background:#0d1530;border:1px solid #23305a;border-radius:16px;padding:28px;width:min(90vw,360px)}
h1{font-size:18px;margin:0 0 6px}p{color:#8ea2c9;font-size:13px;margin:0 0 18px}
input{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:10px;border:1px solid #2c3b66;background:#070d1e;color:#e6eeff}
button{margin-top:12px;width:100%;padding:10px;border:0;border-radius:10px;background:#5b8cff;color:#fff;font-size:14px}</style>
<form method="post" action="/auth"><h1>dsh 记忆库</h1><p>输入 ~/.dsh/memory/dashboard-token 里的访问令牌</p>
<input name="token" autocomplete="off" placeholder="access token" autofocus><button>进入</button></form></html>"""


def _write_runtime_files(svc: Service, socket_path: Path) -> None:
    try:
        (config.home() / "worker.pid").write_text(str(os.getpid()), encoding="utf-8")
        (config.home() / "dashboard-url.txt").write_text(svc.dashboard_url() + "\n", encoding="utf-8")
        os.chmod(config.home() / "dashboard-url.txt", 0o600)
        (config.home() / "worker.json").write_text(
            json.dumps({"pid": os.getpid(), "socket": str(socket_path), "http_port": svc.http_port,
                        "http_host": svc.http_host, "started": svc.started}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


def serve(socket_path: Path, http_host: str, http_port: int, no_auth: bool = False, no_http: bool = False) -> None:
    svc = Service(http_host, http_port, no_auth=no_auth)
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if socket_path.exists():
        try:
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(1.0)
            probe.connect(str(socket_path))
            probe.close()
            sys.stderr.write("[dsh-memory] worker already running; exiting\n")
            return
        except Exception:
            try:
                socket_path.unlink()
            except OSError:
                pass
    unix = UnixServer(str(socket_path), UnixHandler)
    unix.svc = svc  # type: ignore[attr-defined]
    os.chmod(socket_path, 0o600)
    httpd = None
    if not no_http:
        httpd = HttpServer((http_host, http_port), HttpHandler)
        httpd.svc = svc  # type: ignore[attr-defined]
        threading.Thread(target=httpd.serve_forever, name="dsh-memory-http", daemon=True).start()
    threading.Thread(target=unix.serve_forever, name="dsh-memory-unix", daemon=True).start()
    threading.Thread(target=svc.job_loop, name="dsh-memory-jobs", daemon=True).start()
    threading.Thread(target=svc.llm_loop, name="dsh-memory-llm", daemon=True).start()
    _write_runtime_files(svc, socket_path)
    sys.stderr.write(f"[dsh-memory] worker {os.getpid()} ready; socket={socket_path} "
                     f"dashboard={svc.dashboard_url()}\n")
    sys.stderr.flush()

    def _stop(_signum=None, _frame=None):
        svc.stop_event.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        while not svc.stop_event.wait(0.5):
            pass
    finally:
        try:
            unix.shutdown()
        except Exception:
            pass
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
        try:
            socket_path.unlink()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="dsh-memory-worker")
    p.add_argument("--socket", default=str(config.socket_path()))
    p.add_argument("--http-host", default=os.environ.get("DSH_MEMORY_HTTP_HOST", "0.0.0.0"))
    p.add_argument("--http-port", type=int, default=int(os.environ.get("DSH_MEMORY_HTTP_PORT", "3847")))
    p.add_argument("--no-auth", action="store_true")
    p.add_argument("--no-http", action="store_true")
    p.add_argument("--detach", action="store_true")
    args = p.parse_args(argv)
    if args.detach:
        log = open(config.home() / "logs" / "worker.log", "ab")
        subprocess.Popen(
            [sys.executable, "-m", "dsh_memory", "worker", "--socket", args.socket,
             "--http-host", args.http_host, "--http-port", str(args.http_port)]
            + (["--no-auth"] if args.no_auth else []) + (["--no-http"] if args.no_http else []),
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
        )
        return
    serve(Path(args.socket), args.http_host, args.http_port, no_auth=args.no_auth, no_http=args.no_http)


if __name__ == "__main__":
    main()
