"""Core memory store: SQLite persistence, hybrid retrieval, lifecycle heat."""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from . import config, db, textutil
from .embed import blob_to_vec, get_embedder, vec_to_blob

MS_DAY = 86_400_000
KINDS = ("core", "fact", "decision", "todo", "procedure", "episode", "doc")
STATES = ("normal", "pending", "scar", "promise")
KIND_ALIASES = {
    "preference": "core",
    "identity": "core",
    "soul": "core",
    "user": "core",
    "note": "fact",
    "knowledge": "doc",
    "lesson": "procedure",
    "event": "episode",
    "session": "episode",
}


def now_ms() -> int:
    return int(time.time() * 1000)


def project_scope(cwd: str | None) -> tuple[str, str]:
    """Return (scope, label) for a working directory."""
    if not cwd:
        return "global", "global"
    real = os.path.realpath(os.path.expanduser(cwd))
    pid = hashlib.sha1(real.encode("utf-8")).hexdigest()[:12]
    label = os.path.basename(real.rstrip("/")) or real
    return f"project:{pid}", label


def canonical_kind(kind: str | None) -> str:
    k = (kind or "fact").strip().lower()
    k = KIND_ALIASES.get(k, k)
    if k not in KINDS:
        k = "fact"
    return k


def _json_loads(s: str | None, default):
    try:
        return json.loads(s) if s else default
    except Exception:
        return default


def row_to_dict(row, with_vector: bool = False) -> dict[str, Any]:
    d = dict(row)
    d["tags"] = _json_loads(d.pop("tags_json", "[]"), [])
    d["source"] = _json_loads(d.pop("source_json", "{}"), {})
    d["extra"] = _json_loads(d.pop("extra_json", "{}"), {})
    blob = d.pop("embedding", None)
    d["has_vector"] = blob is not None
    if with_vector and blob is not None:
        d["vector"] = blob_to_vec(blob)
    return d


class MemoryStore:
    def __init__(self, path: str | Path | None = None, embedder=None, lazy_embedder: bool = True):
        self.path = Path(path) if path else config.db_path()
        self.conn = db.connect(self.path)
        db.init_db(self.conn)
        self._embedder = embedder
        self._embedder_checked = embedder is not None
        self._lazy_embedder = lazy_embedder
        self._vec_ids: np.ndarray | None = None
        self._vec_mat: np.ndarray | None = None
        self._vec_data_version: int | None = None
        self._vec_dirty = True
        self._last_errors: list[str] = []

    # ---------------------------------------------------------------- settings
    def setting(self, key: str, default: str | None = None) -> str | None:
        return db.meta_get(self.conn, key, config.DEFAULT_SETTINGS.get(key, default))

    def setting_int(self, key: str, default: int) -> int:
        try:
            return int(self.setting(key) or default)
        except (TypeError, ValueError):
            return default

    def setting_float(self, key: str, default: float) -> float:
        try:
            return float(self.setting(key) or default)
        except (TypeError, ValueError):
            return default

    def set_setting(self, key: str, value: str) -> None:
        db.meta_set(self.conn, key, str(value))
        self.conn.commit()

    # ---------------------------------------------------------------- embedder
    @property
    def embedder(self):
        if self._embedder is None and not self._embedder_checked:
            self._embedder_checked = True
            try:
                self._embedder = get_embedder()
            except Exception as exc:  # lexical-only mode until the model exists
                self._last_errors.append(f"embedder unavailable: {exc}")
                self._embedder = None
        return self._embedder

    def embed_one(self, text: str) -> np.ndarray | None:
        emb = self.embedder
        if emb is None:
            return None
        try:
            return emb.encode_one(text)
        except Exception as exc:
            self._last_errors.append(f"embed failed: {exc}")
            return None

    # ---------------------------------------------------------------- vectors
    def _data_version(self) -> int:
        try:
            return int(self.conn.execute("PRAGMA data_version").fetchone()[0])
        except Exception:
            return 0

    def _vectors(self) -> tuple[np.ndarray, np.ndarray]:
        dv = self._data_version()
        if self._vec_dirty or self._vec_mat is None or dv != self._vec_data_version:
            rows = self.conn.execute(
                "SELECT id, embedding FROM memories "
                "WHERE embedding IS NOT NULL AND deleted_at IS NULL"
            ).fetchall()
            if not rows:
                self._vec_ids = np.zeros(0, dtype=np.int64)
                self._vec_mat = np.zeros((0, 0), dtype=np.float32)
            else:
                self._vec_ids = np.array([r["id"] for r in rows], dtype=np.int64)
                mats = [blob_to_vec(r["embedding"]) for r in rows]
                self._vec_mat = np.vstack(mats).astype(np.float32)
            self._vec_data_version = dv
            self._vec_dirty = False
        return self._vec_ids, self._vec_mat

    # ---------------------------------------------------------------- lifecycle
    def heat(self, row: dict[str, Any], now: int | None = None, days_ahead: float = 0.0) -> float:
        """Retention strength (roughly 0..4). Mirrors the galaxy forgetting model."""
        now = now or now_ms()
        t = now + days_ahead * MS_DAY
        age_days = max(0.0, (t - float(row["created_at"])) / MS_DAY)
        hits = int(row.get("use_count") or 0)
        base = float(row.get("importance") or 0.6) * 2.5 * (1.0 + 0.5 * math.log1p(hits))
        state = row.get("state") or "normal"
        if state == "scar":
            return max(base, 3.0)
        if state == "pending":
            return base * (1.0 + 0.25 * age_days)
        if state == "promise":
            due = row.get("due_at")
            if due and t > float(due):
                return base * (1.0 + 0.25 * (t - float(due)) / MS_DAY)
            return base
        half = float(row.get("half_life_days") or 30)
        return base * (0.5 ** (age_days / max(1.0, half)))

    @staticmethod
    def _scope_weight(scope: str, current_scope: str | None) -> float:
        if current_scope and scope == current_scope:
            return 1.25
        if scope == "global":
            return 1.0
        if scope.startswith("session:"):
            return 0.6
        return 0.9

    # ---------------------------------------------------------------- writes
    def _insert_fts(self, memory_id: int, content: str, summary: str, tags: list[str]) -> None:
        tokens = textutil.fts_tokens(" ".join([summary, content, " ".join(tags)]))
        self.conn.execute("DELETE FROM memory_fts WHERE rowid=?", (memory_id,))
        self.conn.execute(
            "INSERT INTO memory_fts(rowid, tokens) VALUES(?, ?)",
            (memory_id, " ".join(tokens)),
        )

    def _link_entities(self, memory_id: int, tags: list[str], now: int) -> None:
        for tag in tags[:12]:
            name = str(tag).strip().lstrip("#")
            if not name:
                continue
            self.conn.execute(
                "INSERT OR IGNORE INTO entities(name, kind, created_at) VALUES(?, 'tag', ?)",
                (name, now),
            )
            row = self.conn.execute(
                "SELECT id FROM entities WHERE name=? AND kind='tag'", (name,)
            ).fetchone()
            if row:
                self.conn.execute(
                    "INSERT OR IGNORE INTO memory_entities(memory_id, entity_id) VALUES(?, ?)",
                    (memory_id, row["id"]),
                )

    def _neighbors(self, memory_id: int, vector: np.ndarray, scope: str, now: int, limit: int = 5) -> None:
        ids, mat = self._vectors()
        if ids.size == 0 or mat.size == 0:
            return
        sims = mat @ vector
        order = np.argsort(-sims)
        added = 0
        for idx in order:
            other = int(ids[idx])
            if other == memory_id:
                continue
            sim = float(sims[idx])
            if sim < 0.80:
                break
            other_row = self.conn.execute(
                "SELECT scope FROM memories WHERE id=? AND deleted_at IS NULL", (other,)
            ).fetchone()
            if other_row is None or other_row["scope"] != scope:
                continue
            rel = "related" if sim < 0.92 else "similar"
            self.conn.execute(
                "INSERT OR IGNORE INTO memory_links(from_id, to_id, relation, created_at) "
                "VALUES(?, ?, ?, ?)",
                (memory_id, other, rel, now),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO memory_links(from_id, to_id, relation, created_at) "
                "VALUES(?, ?, ?, ?)",
                (other, memory_id, rel, now),
            )
            added += 1
            if added >= limit:
                break

    def add_memory(
        self,
        content: str,
        kind: str = "fact",
        scope: str = "global",
        scope_label: str | None = None,
        summary: str | None = None,
        tags: Iterable[str] | None = None,
        source: dict[str, Any] | None = None,
        importance: float = 0.6,
        state: str = "normal",
        due_at: int | None = None,
        pinned: bool = False,
        half_life_days: float = 30.0,
        extra: dict[str, Any] | None = None,
        dedupe: bool = True,
        dedupe_sim: float = 0.96,
    ) -> dict[str, Any]:
        content = textutil.clean_text(content)
        if not content:
            raise ValueError("content is empty")
        kind = canonical_kind(kind)
        scope = (scope or "global").strip()
        if not (scope == "global" or scope.startswith("project:") or scope.startswith("session:")):
            scope = "global"
        if scope_label is None:
            scope_label = "global" if scope == "global" else scope.split(":", 1)[1][:32]
        if state not in STATES:
            state = "normal"
        now = now_ms()
        tags = [str(t).strip().lstrip("#") for t in (tags or []) if str(t).strip()]
        for t in textutil.hashtags(content):
            if t not in tags:
                tags.append(t)
        chash = textutil.content_hash(scope, content)
        if dedupe:
            row = self.conn.execute(
                "SELECT * FROM memories WHERE content_hash=? AND deleted_at IS NULL "
                "ORDER BY id LIMIT 1",
                (chash,),
            ).fetchone()
            if row:
                out = row_to_dict(row)
                out["duplicate"] = True
                return out
        vec = self.embed_one(content)
        if vec is not None and dedupe:
            ids, mat = self._vectors()
            if ids.size and mat.shape[1] == vec.shape[0]:
                sims = mat @ vec
                best = int(np.argmax(sims))
                if float(sims[best]) >= dedupe_sim:
                    row = self.conn.execute(
                        "SELECT * FROM memories WHERE id=? AND deleted_at IS NULL",
                        (int(ids[best]),),
                    ).fetchone()
                    if row and row["scope"] == scope:
                        out = row_to_dict(row)
                        out["duplicate"] = True
                        return out
        summary = textutil.truncate(summary or textutil.first_line(content, 120), 160)
        source = source or {}
        extra = extra or {}
        emb_model = getattr(self.embedder, "name", None) if vec is not None else None
        emb_dim = int(vec.shape[0]) if vec is not None else None
        cur = self.conn.execute(
            """
            INSERT INTO memories(
                kind, scope, scope_label, content, summary, tags_json, source_json,
                importance, state, due_at, pinned, valid_from, created_at, updated_at,
                content_hash, embedding, embed_model, embed_dim, token_count,
                half_life_days, extra_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                kind, scope, scope_label, content, summary, json.dumps(tags, ensure_ascii=False),
                json.dumps(source, ensure_ascii=False), float(max(0.0, min(1.0, importance))),
                state, due_at, 1 if pinned else 0, now, now, now, chash,
                vec_to_blob(vec) if vec is not None else None, emb_model, emb_dim,
                textutil.estimate_tokens(content), float(half_life_days),
                json.dumps(extra, ensure_ascii=False),
            ),
        )
        mid = int(cur.lastrowid)
        self._insert_fts(mid, content, summary, tags)
        self._link_entities(mid, tags, now)
        if vec is not None:
            self._neighbors(mid, vec, scope, now)
        self.conn.execute(
            "INSERT INTO activity(kind, detail_json, created_at) VALUES('memory_added', ?, ?)",
            (json.dumps({"id": mid, "kind": kind, "scope": scope}, ensure_ascii=False), now),
        )
        self.conn.commit()
        self._vec_dirty = True
        row = self.conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
        out = row_to_dict(row)
        out["duplicate"] = False
        return out

    def forget(self, memory_id: int, reason: str = "user") -> bool:
        now = now_ms()
        row = self.conn.execute(
            "SELECT id FROM memories WHERE id=? AND deleted_at IS NULL", (memory_id,)
        ).fetchone()
        if row is None:
            return False
        self.conn.execute(
            "UPDATE memories SET deleted_at=?, valid_until=?, updated_at=? WHERE id=?",
            (now, now, now, memory_id),
        )
        self.conn.execute("DELETE FROM memory_fts WHERE rowid=?", (memory_id,))
        self.conn.execute(
            "INSERT INTO activity(kind, detail_json, created_at) VALUES('memory_forgotten', ?, ?)",
            (json.dumps({"id": memory_id, "reason": reason}, ensure_ascii=False), now),
        )
        self.conn.commit()
        self._vec_dirty = True
        return True

    def update_memory(self, memory_id: int, **fields) -> dict[str, Any] | None:
        allowed = {
            "content", "summary", "kind", "scope", "scope_label", "importance",
            "state", "due_at", "pinned", "archived", "half_life_days", "tags", "extra",
        }
        sets, args = [], []
        now = now_ms()
        content = fields.get("content")
        tags = fields.get("tags")
        if content is not None:
            content = textutil.clean_text(content)
            fields["content"] = content
            sets.append("content_hash=?")
            args.append(textutil.content_hash(fields.get("scope") or self._get_scope(memory_id), content))
        if "kind" in fields:
            fields["kind"] = canonical_kind(fields["kind"])
        if "tags" in fields:
            tags = [str(t).strip().lstrip("#") for t in (tags or []) if str(t).strip()]
            fields["tags_json"] = json.dumps(tags, ensure_ascii=False)
            sets.append("tags_json=?")
            args.append(fields["tags_json"])
        if "extra" in fields:
            fields["extra_json"] = json.dumps(fields.pop("extra") or {}, ensure_ascii=False)
            sets.append("extra_json=?")
            args.append(fields["extra_json"])
        for key, val in fields.items():
            if key not in allowed or key in ("tags", "extra"):
                continue
            sets.append(f"{key}=?")
            args.append(val)
        if content is not None:
            vec = self.embed_one(content)
            if vec is not None:
                sets += ["embedding=?", "embed_model=?", "embed_dim=?"]
                args += [vec_to_blob(vec), getattr(self.embedder, "name", None), int(vec.shape[0])]
                sets.append("token_count=?")
                args.append(textutil.estimate_tokens(content))
        if not sets:
            return self.get(memory_id)
        sets.append("updated_at=?")
        args.append(now)
        args.append(memory_id)
        self.conn.execute(f"UPDATE memories SET {', '.join(sets)} WHERE id=?", args)
        if content is not None:
            row = self.conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
            if row:
                self._insert_fts(memory_id, row["content"], row["summary"], _json_loads(row["tags_json"], []))
        self.conn.commit()
        self._vec_dirty = True
        return self.get(memory_id)

    def _get_scope(self, memory_id: int) -> str:
        row = self.conn.execute("SELECT scope FROM memories WHERE id=?", (memory_id,)).fetchone()
        return row["scope"] if row else "global"

    def touch(self, ids: Iterable[int]) -> None:
        ids = [int(i) for i in ids]
        if not ids:
            return
        now = now_ms()
        q = ",".join("?" for _ in ids)
        self.conn.execute(
            f"UPDATE memories SET use_count=use_count+1, last_used_at=? WHERE id IN ({q})",
            [now, *ids],
        )
        self.conn.commit()

    def set_state(self, memory_id: int, state: str, **extra) -> dict[str, Any] | None:
        if state not in STATES:
            raise ValueError(f"unknown state {state}")
        return self.update_memory(memory_id, state=state, **extra)

    # ---------------------------------------------------------------- reads
    def get(self, memory_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        return row_to_dict(row) if row else None

    def get_many(self, ids: Iterable[int]) -> list[dict[str, Any]]:
        ids = [int(i) for i in ids]
        if not ids:
            return []
        q = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"SELECT * FROM memories WHERE id IN ({q})", ids
        ).fetchall()
        by_id = {r["id"]: row_to_dict(r) for r in rows}
        return [by_id[i] for i in ids if i in by_id]

    def list_memories(
        self,
        limit: int = 50,
        offset: int = 0,
        scope: str | None = None,
        kind: str | None = None,
        state: str | None = None,
        query: str | None = None,
        include_archived: bool = True,
        include_deleted: bool = False,
        pinned: bool | None = None,
    ) -> dict[str, Any]:
        where, args = ["1=1"], []
        if not include_deleted:
            where.append("deleted_at IS NULL")
        if not include_archived:
            where.append("archived=0")
        if scope:
            where.append("scope=?")
            args.append(scope)
        if kind:
            where.append("kind=?")
            args.append(canonical_kind(kind))
        if state:
            where.append("state=?")
            args.append(state)
        if pinned is not None:
            where.append("pinned=?")
            args.append(1 if pinned else 0)
        if query:
            like = f"%{query}%"
            where.append("(content LIKE ? OR summary LIKE ? OR tags_json LIKE ?)")
            args += [like, like, like]
        wsql = " AND ".join(where)
        total = self.conn.execute(f"SELECT COUNT(*) AS n FROM memories WHERE {wsql}", args).fetchone()["n"]
        rows = self.conn.execute(
            f"SELECT * FROM memories WHERE {wsql} ORDER BY pinned DESC, created_at DESC LIMIT ? OFFSET ?",
            [*args, int(limit), int(offset)],
        ).fetchall()
        items = [row_to_dict(r) for r in rows]
        now = now_ms()
        for item in items:
            item["heat"] = round(self.heat(item, now), 3)
        return {"total": total, "items": items, "limit": limit, "offset": offset}

    # ---------------------------------------------------------------- search
    def _lexical_ranking(self, query: str, limit: int = 120) -> dict[int, int]:
        q = textutil.fts_query(query)
        if not q:
            return {}
        try:
            rows = self.conn.execute(
                "SELECT rowid AS id, bm25(memory_fts) AS score FROM memory_fts "
                "WHERE memory_fts MATCH ? ORDER BY score LIMIT ?",
                (q, limit),
            ).fetchall()
        except Exception as exc:
            self._last_errors.append(f"fts failed: {exc}")
            return {}
        return {int(r["id"]): i + 1 for i, r in enumerate(rows)}

    def search(
        self,
        query: str,
        top_k: int = 8,
        scope: str | None = None,
        kinds: list[str] | None = None,
        current_scope: str | None = None,
        include_archived: bool = False,
        include_other_scopes: bool = True,
        min_similarity: float | None = None,
        mmr_lambda: float = 0.0,
        now: int | None = None,
    ) -> list[dict[str, Any]]:
        query = (query or "").strip()
        if not query:
            return []
        now = now or now_ms()
        top_k = max(1, min(50, int(top_k)))
        vec = self.embed_one(query)
        dense_rank: dict[int, int] = {}
        dense_sim: dict[int, float] = {}
        if vec is not None:
            ids, mat = self._vectors()
            if ids.size and mat.shape[1] == vec.shape[0]:
                sims = mat @ vec
                order = np.argsort(-sims)[: max(120, top_k * 10)]
                for rank, idx in enumerate(order, 1):
                    mid = int(ids[idx])
                    dense_rank[mid] = rank
                    dense_sim[mid] = float(sims[idx])
        lex_rank = self._lexical_ranking(query)
        cand_ids = set(dense_rank) | set(lex_rank)
        if not cand_ids:
            return []
        qmarks = ",".join("?" for _ in cand_ids)
        rows = self.conn.execute(
            f"SELECT * FROM memories WHERE id IN ({qmarks}) AND deleted_at IS NULL "
            "AND (valid_until IS NULL OR valid_until > ?)",
            [*cand_ids, now],
        ).fetchall()
        results: list[dict[str, Any]] = []
        kind_set = {canonical_kind(k) for k in kinds} if kinds else None
        for row in rows:
            d = row_to_dict(row)
            if d["archived"] and not include_archived:
                continue
            if scope and d["scope"] != scope:
                continue
            if not include_other_scopes and current_scope and d["scope"] not in (current_scope, "global"):
                continue
            if kind_set and d["kind"] not in kind_set:
                continue
            dr = dense_rank.get(d["id"])
            lr = lex_rank.get(d["id"])
            sim = dense_sim.get(d["id"], 0.0)
            if min_similarity is not None and (dr is None or sim < min_similarity):
                # lexical hits still pass when they have a strong exact overlap
                if lr is None:
                    continue
            rrf = 0.0
            if dr:
                rrf += 1.0 / (60 + dr)
            if lr:
                rrf += 0.65 / (60 + lr)
            base = (rrf / 0.027) * 1.0  # rank-1 in both lists ≈ 1.0
            sw = self._scope_weight(d["scope"], current_scope)
            state_mult = 1.15 if d["pinned"] else (1.1 if d["state"] == "scar" else (1.05 if d["state"] == "pending" else 1.0))
            heat = self.heat(d, now)
            heat_mult = 0.85 + 0.15 * min(1.5, heat / 2.5)
            score = base * sw * state_mult * heat_mult
            d.update(
                {
                    "score": round(score, 4),
                    "rrf": round(base, 4),
                    "dense_sim": round(sim, 4),
                    "lex_rank": lr,
                    "dense_rank": dr,
                    "heat": round(heat, 3),
                }
            )
            results.append(d)
        results.sort(key=lambda x: x["score"], reverse=True)
        if len(results) > 1 and mmr_lambda > 0:
            results = self._mmr(results, vec, top_k, mmr_lambda)
        else:
            results = results[:top_k]
        return results

    def _mmr(self, results: list[dict[str, Any]], qvec: np.ndarray | None, top_k: int, lam: float) -> list[dict[str, Any]]:
        pool = results[: max(top_k * 4, 20)]
        vectors: dict[int, np.ndarray] = {}
        for r in pool:
            if r.get("has_vector"):
                row = self.conn.execute("SELECT embedding FROM memories WHERE id=?", (r["id"],)).fetchone()
                if row and row["embedding"] is not None:
                    vectors[r["id"]] = blob_to_vec(row["embedding"])
        selected: list[dict[str, Any]] = []
        remaining = pool[:]
        while remaining and len(selected) < top_k:
            best_i, best_val = 0, -1e9
            for i, cand in enumerate(remaining):
                val = cand["score"]
                if selected and cand["id"] in vectors:
                    cv = vectors[cand["id"]]
                    maxsim = 0.0
                    for s in selected:
                        sv = vectors.get(s["id"])
                        if sv is not None and sv.shape == cv.shape:
                            maxsim = max(maxsim, float(np.dot(cv, sv)))
                    val = lam * val - (1 - lam) * maxsim
                if val > best_val:
                    best_i, best_val = i, val
            selected.append(remaining.pop(best_i))
        return selected

    # ---------------------------------------------------------------- context
    def build_context(
        self,
        query: str,
        budget_tokens: int | None = None,
        top_k: int | None = None,
        current_scope: str | None = None,
        exclude_ids: set[int] | None = None,
    ) -> dict[str, Any]:
        budget = int(budget_tokens or self.setting_int("inject_budget_tokens", 450))
        budget = max(32, min(budget, self.setting_int("inject_max_tokens", 600)))
        top_k = top_k or self.setting_int("inject_top_k", 5)
        min_score = self.setting_float("inject_min_score", 0.35)
        min_sim = self.setting_float("inject_min_sim", 0.5)
        results = self.search(query, top_k=max(top_k * 2, 8), current_scope=current_scope)
        exclude_ids = exclude_ids or set()
        lines: list[str] = []
        used: list[dict[str, Any]] = []
        tokens_used = 0
        # Stable core block: pinned/core memories in global + current project.
        # These are the smallest, most stable part of the injected index.
        now = now_ms()
        core_rows = self.conn.execute(
            "SELECT * FROM memories WHERE deleted_at IS NULL AND archived=0 AND "
            "(valid_until IS NULL OR valid_until > ?) AND (pinned=1 OR kind='core') AND "
            "(scope='global' OR scope=?) ORDER BY pinned DESC, importance DESC LIMIT 6",
            (now, current_scope or ""),
        ).fetchall()
        core_items = [row_to_dict(r) for r in core_rows]
        core_items.sort(key=lambda m: (m["pinned"], self.heat(m, now)), reverse=True)
        for r in core_items[:3]:
            if r["id"] in exclude_ids:
                continue
            line = f"- [core·{r['scope_label'] or r['scope']}] {textutil.truncate(r['summary'] or r['content'], 110)}"
            t = textutil.estimate_tokens(line)
            if tokens_used + t > budget:
                continue
            lines.append(line)
            used.append(r)
            tokens_used += t
        for r in results:
            if r["id"] in exclude_ids:
                continue
            if any(u["id"] == r["id"] for u in used):
                continue
            if r["score"] < min_score:
                continue
            if r["dense_sim"] < min_sim and r["lex_rank"] is None:
                continue
            line = f"- [{r['kind']}·{r['scope_label'] or r['scope']}] {textutil.truncate(r['summary'] or r['content'], 110)}"
            t = textutil.estimate_tokens(line)
            if tokens_used + t > budget:
                continue
            lines.append(line)
            used.append(r)
            tokens_used += t
            if len(used) >= top_k:
                break
        text = ""
        if lines:
            text = (
                "<memory-index>\n"
                "以下是本地长期记忆的索引（按相关性检索，可能过时；需要细节时调用 memory_search/memory_get 工具）：\n"
                + "\n".join(lines)
                + "\n</memory-index>"
            )
        return {"text": text, "memories": used, "tokens": tokens_used, "budget": budget}

    # ---------------------------------------------------------------- stats
    def stats(self) -> dict[str, Any]:
        c = self.conn
        now = now_ms()
        total = c.execute("SELECT COUNT(*) AS n FROM memories WHERE deleted_at IS NULL").fetchone()["n"]
        active = c.execute(
            "SELECT COUNT(*) AS n FROM memories WHERE deleted_at IS NULL AND archived=0 AND (valid_until IS NULL OR valid_until > ?)",
            (now,),
        ).fetchone()["n"]
        by_kind = {r["kind"]: r["n"] for r in c.execute(
            "SELECT kind, COUNT(*) AS n FROM memories WHERE deleted_at IS NULL GROUP BY kind"
        )}
        by_scope = {r["scope"]: r["n"] for r in c.execute(
            "SELECT scope, COUNT(*) AS n FROM memories WHERE deleted_at IS NULL GROUP BY scope"
        )}
        by_state = {r["state"]: r["n"] for r in c.execute(
            "SELECT state, COUNT(*) AS n FROM memories WHERE deleted_at IS NULL GROUP BY state"
        )}
        vecs = c.execute(
            "SELECT COUNT(*) AS n FROM memories WHERE embedding IS NOT NULL AND deleted_at IS NULL"
        ).fetchone()["n"]
        pinned = c.execute(
            "SELECT COUNT(*) AS n FROM memories WHERE pinned=1 AND deleted_at IS NULL"
        ).fetchone()["n"]
        archived = c.execute(
            "SELECT COUNT(*) AS n FROM memories WHERE archived=1 AND deleted_at IS NULL"
        ).fetchone()["n"]
        jobs = {r["status"]: r["n"] for r in c.execute(
            "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
        )}
        inject = c.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(tokens),0) AS t FROM inject_log"
        ).fetchone()
        sessions = c.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"]
        turns = c.execute("SELECT COUNT(*) AS n FROM turns").fetchone()["n"]
        db_size = self.path.stat().st_size if self.path.exists() else 0
        try:
            wal = self.path.with_suffix(self.path.suffix + "-wal")
            if wal.exists():
                db_size += wal.stat().st_size
        except Exception:
            pass
        emb = self.embedder
        return {
            "total": total,
            "active": active,
            "archived": archived,
            "pinned": pinned,
            "with_vector": vecs,
            "by_kind": by_kind,
            "by_scope": by_scope,
            "by_state": by_state,
            "jobs": jobs,
            "inject_calls": inject["n"],
            "inject_tokens": inject["t"],
            "sessions": sessions,
            "turns": turns,
            "db_bytes": db_size,
            "embed_model": getattr(emb, "name", None) if emb is not None else None,
            "embed_dim": getattr(emb, "dim", None) if emb is not None else None,
            "errors": self._last_errors[-5:],
        }

    def log_inject(self, session_id: str | None, turn: int | None, step: int | None,
                   memory_ids: list[int], tokens: int, ratio: float | None = None) -> None:
        self.conn.execute(
            "INSERT INTO inject_log(session_id, turn, step, memory_ids, tokens, ratio, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (session_id, turn, step, json.dumps(memory_ids), int(tokens), ratio, now_ms()),
        )
        self.conn.commit()

    def log_activity(self, kind: str, detail: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO activity(kind, detail_json, created_at) VALUES(?,?,?)",
            (kind, json.dumps(detail, ensure_ascii=False), now_ms()),
        )
        self.conn.commit()
