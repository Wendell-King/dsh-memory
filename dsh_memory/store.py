"""Core memory store: SQLite persistence, hybrid retrieval, lifecycle heat."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from . import config, db, persona, textutil, voice
from .embed import blob_to_vec, get_embedder, vec_to_blob

MS_DAY = 86_400_000
KINDS = ("core", "fact", "decision", "todo", "procedure", "episode", "doc")
STATES = ("normal", "pending", "scar", "promise")
BLOCKS = ("core", "working", "episodic", "reference")
OWNER_TYPES = ("user", "agent")
LAYERS = ("self", "user", "episodic", "procedural", "working", "relationship", "reference")
VISIBILITIES = ("private", "user_visible", "shared")
MAIN_AGENT = "main"
BLOCK_ALIASES = {
    "long": "core",
    "static": "core",
    "dynamic": "working",
    "working": "working",
    "episode": "episodic",
    "episodic": "episodic",
    "doc": "reference",
    "reference": "reference",
}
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


def block_for_kind(kind: str | None) -> str:
    k = canonical_kind(kind)
    if k == "core":
        return "core"
    if k == "episode":
        return "episodic"
    if k == "doc":
        return "reference"
    return "working"


def canonical_block(block: str | None, kind: str | None = None) -> str:
    b = (block or "").strip().lower()
    b = BLOCK_ALIASES.get(b, b)
    return b if b in BLOCKS else block_for_kind(kind)


def canonical_owner(owner_type: str | None, owner_id: str | None = None) -> tuple[str, str]:
    t = (owner_type or "user").strip().lower()
    if t not in OWNER_TYPES:
        t = "user"
    i = (owner_id or ("user" if t == "user" else MAIN_AGENT)).strip()
    return t, i or ("user" if t == "user" else MAIN_AGENT)


def layer_for(owner_type: str, kind: str | None, block: str | None = None, layer: str | None = None) -> str:
    if layer:
        l = layer.strip().lower()
        if l in LAYERS:
            return l
    k = canonical_kind(kind)
    if owner_type == "agent":
        if block == "core" or k == "core":
            return "self"
        if k == "episode":
            return "episodic"
        if k == "procedure":
            return "procedural"
        if k == "todo":
            return "working"
        return "working"
    if k == "episode":
        return "episodic"
    if k == "procedure":
        return "procedural"
    if k == "todo":
        return "working"
    if k == "doc":
        return "reference"
    return "user"


def canonical_layer(layer: str | None, owner_type: str, kind: str | None, block: str | None) -> str:
    return layer_for(owner_type, kind, block, layer)


REPLACEMENT_RE = re.compile(
    r"(改成|改为|不再|现在用|换成|更新为|以后用|替换|替代|不再使用|不用了|"
    r"instead\b|no longer|switch to|replace(?:d)? with|now use)",
    re.I,
)


def quality_default(kind: str, source_role: str = "") -> float:
    """Fallback write-time quality when a caller does not supply a score."""
    k = canonical_kind(kind)
    if k == "core":
        return 0.78
    if k in ("decision", "procedure"):
        return 0.72
    if k == "episode":
        return 0.55
    if k == "doc":
        return 0.62
    if source_role in ("llm-distill", "mcp-tool", "dashboard"):
        return 0.68
    if source_role in ("assistant", "auto"):
        return 0.58
    return 0.65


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
        if db.meta_get(self.conn, "entities_backfilled") is None:
            self.backfill_entities()
            db.meta_set(self.conn, "entities_backfilled", "1")
            self.conn.commit()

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

    # ---------------------------------------------------------------- agent profile
    def get_agent_profile(self, agent_id: str = MAIN_AGENT) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM agent_profiles WHERE agent_id=?", (agent_id,)
        ).fetchone()
        if row is None:
            return {
                "agent_id": agent_id,
                "name": "主 Agent",
                "role": "本地记忆管家",
                "persona": persona.CORE_PERSONA,
                "persona_source": "manual",
                "version": 1,
                "created_at": now_ms(),
                "updated_at": now_ms(),
            }
        return dict(row)

    def update_agent_profile(
        self,
        agent_id: str = MAIN_AGENT,
        name: str | None = None,
        role: str | None = None,
        persona: str | None = None,
        reason: str = "",
        source: str = "manual",
    ) -> dict[str, Any]:
        old = self.get_agent_profile(agent_id)
        if source == "auto" and old.get("persona_source") == "manual":
            return old
        new_name = (name if name is not None else old.get("name") or "主 Agent").strip()[:80] or "主 Agent"
        new_role = (role if role is not None else old.get("role") or "").strip()[:160]
        new_persona = textutil.clean_text(
            persona if persona is not None else old.get("persona") or ""
        )[:6000]
        if (
            new_name == (old.get("name") or "")
            and new_role == (old.get("role") or "")
            and new_persona == (old.get("persona") or "")
            and (source != "manual" or old.get("persona_source") == "manual")
        ):
            return old
        new_source = "manual" if source != "auto" else (old.get("persona_source") or "auto")
        now = now_ms()
        version = int(old.get("version") or 1) + 1
        # Keep the previous snapshot before writing the new one.
        self.conn.execute(
            "INSERT OR IGNORE INTO agent_profile_versions"
            "(agent_id, version, name, role, persona, reason, created_at) VALUES(?,?,?,?,?,?,?)",
            (
                agent_id, int(old.get("version") or 1), old.get("name") or "主 Agent",
                old.get("role") or "", old.get("persona") or "", "snapshot", now,
            ),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO agent_profile_versions"
            "(agent_id, version, name, role, persona, reason, created_at) VALUES(?,?,?,?,?,?,?)",
            (agent_id, version, new_name, new_role, new_persona, reason[:240], now),
        )
        self.conn.execute(
            "UPDATE agent_profiles SET name=?, role=?, persona=?, persona_source=?, version=?, updated_at=? "
            "WHERE agent_id=?",
            (new_name, new_role, new_persona, new_source, version, now, agent_id),
        )
        self.conn.execute(
            "INSERT INTO activity(kind, detail_json, created_at) VALUES('agent_profile_updated', ?, ?)",
            (json.dumps({"agent_id": agent_id, "version": version, "reason": reason[:240]}, ensure_ascii=False), now),
        )
        self.conn.commit()
        return self.get_agent_profile(agent_id)

    def agent_profile_versions(self, agent_id: str = MAIN_AGENT, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM agent_profile_versions WHERE agent_id=? "
            "ORDER BY version DESC LIMIT ?",
            (agent_id, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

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

    def _link_entities(self, memory_id: int, tags: list[str], content: str, now: int) -> list[int]:
        entities: list[tuple[str, str]] = [(str(t).strip().lstrip("#"), "tag") for t in tags[:16]]
        entities.extend(textutil.extract_entities(content))
        seen: set[tuple[str, str]] = set()
        linked: list[int] = []
        for name, kind in entities:
            name = str(name).strip().lstrip("#")
            if not name or (name.lower(), kind) in seen:
                continue
            seen.add((name.lower(), kind))
            self.conn.execute(
                "INSERT OR IGNORE INTO entities(name, kind, created_at) VALUES(?, ?, ?)",
                (name, kind, now),
            )
            row = self.conn.execute(
                "SELECT id FROM entities WHERE lower(name)=lower(?) AND kind=?",
                (name, kind),
            ).fetchone()
            if row:
                self.conn.execute(
                    "INSERT OR IGNORE INTO memory_entities(memory_id, entity_id) VALUES(?, ?)",
                    (memory_id, row["id"]),
                )
                linked.append(int(row["id"]))
        return linked

    def _link_entity_neighbors(
        self, memory_id: int, entity_ids: list[int], scope: str, now: int,
        owner_type: str = "user", owner_id: str = "user", limit: int = 5
    ) -> None:
        generic = {
            "auto", "llm", "explicit", "preference", "identity", "assistant",
            "identifier", "session-summary",
        }
        useful = [
            eid for eid in entity_ids
            if self.conn.execute(
                "SELECT name FROM entities WHERE id=?", (eid,)
            ).fetchone()["name"].lower() not in generic
        ]
        if not useful:
            return
        qmarks = ",".join("?" for _ in useful)
        rows = self.conn.execute(
            f"SELECT me.memory_id AS id, COUNT(*) AS n FROM memory_entities me "
            f"JOIN memories m ON m.id=me.memory_id "
            f"WHERE me.entity_id IN ({qmarks}) AND me.memory_id!=? "
            f"AND m.deleted_at IS NULL AND m.scope=? AND m.owner_type=? AND m.owner_id=? "
            f"AND m.valid_from<=? AND (m.valid_until IS NULL OR m.valid_until>?) "
            f"GROUP BY me.memory_id ORDER BY n DESC, m.updated_at DESC LIMIT ?",
            [*useful, memory_id, scope, owner_type, owner_id, now, now, limit],
        ).fetchall()
        for row in rows:
            other = int(row["id"])
            self.conn.execute(
                "INSERT OR IGNORE INTO memory_links(from_id, to_id, relation, created_at) "
                "VALUES(?, ?, 'entity_related', ?)",
                (memory_id, other, now),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO memory_links(from_id, to_id, relation, created_at) "
                "VALUES(?, ?, 'entity_related', ?)",
                (other, memory_id, now),
            )

    def _entity_ids_for_query(self, query: str) -> set[int]:
        names = {n.lower() for n, _ in textutil.extract_entities(query)}
        # Query terms can also be plain tags without an explicit entity syntax.
        names.update(t.lower() for t in textutil.fts_tokens(query) if len(t) > 1)
        if not names:
            return set()
        qmarks = ",".join("?" for _ in names)
        rows = self.conn.execute(
            f"SELECT id FROM entities WHERE lower(name) IN ({qmarks})",
            list(names),
        ).fetchall()
        return {int(r["id"]) for r in rows}

    def _entity_overlap(self, memory_id: int, entity_ids: set[int]) -> float:
        if not entity_ids:
            return 0.0
        qmarks = ",".join("?" for _ in entity_ids)
        row = self.conn.execute(
            f"SELECT COUNT(*) AS n FROM memory_entities WHERE memory_id=? AND entity_id IN ({qmarks})",
            [memory_id, *entity_ids],
        ).fetchone()
        return min(1.0, float(row["n"] or 0) / max(1.0, float(min(4, len(entity_ids)))))

    def _neighbors(
        self, memory_id: int, vector: np.ndarray, scope: str, now: int,
        owner_type: str = "user", owner_id: str = "user", limit: int = 5
    ) -> None:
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
                "SELECT scope, owner_type, owner_id FROM memories WHERE id=? AND deleted_at IS NULL",
                (other,),
            ).fetchone()
            if (
                other_row is None or other_row["scope"] != scope
                or other_row["owner_type"] != owner_type or other_row["owner_id"] != owner_id
            ):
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

    def _supersede_pair(self, old_id: int, new_id: int, now: int, reason: str = "replacement") -> None:
        self.conn.execute(
            "UPDATE memories SET valid_until=?, superseded_by=?, updated_at=? "
            "WHERE id=? AND deleted_at IS NULL",
            (now, new_id, now, old_id),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO memory_links(from_id, to_id, relation, created_at) "
            "VALUES(?, ?, 'supersedes', ?)",
            (new_id, old_id, now),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO memory_links(from_id, to_id, relation, created_at) "
            "VALUES(?, ?, 'superseded_by', ?)",
            (old_id, new_id, now),
        )
        self.conn.execute(
            "INSERT INTO activity(kind, detail_json, created_at) VALUES('memory_superseded', ?, ?)",
            (json.dumps({"old_id": old_id, "new_id": new_id, "reason": reason}, ensure_ascii=False), now),
        )

    def _maybe_supersede(
        self, memory_id: int, content: str, kind: str, scope: str, vector: np.ndarray, now: int,
        owner_type: str = "user", owner_id: str = "user"
    ) -> list[int]:
        """Mark an older, highly similar fact as replaced when the new text
        contains an explicit replacement cue ("改成", "no longer", ...).

        The cue is what keeps this from being an aggressive near-duplicate
        merge: merely talking about the same topic never invalidates history.
        """
        if not REPLACEMENT_RE.search(content):
            return []
        candidates: dict[int, float] = {}
        ids, mat = self._vectors()
        if ids.size and mat.size and mat.shape[1] == vector.shape[0]:
            sims = mat @ vector
            for idx in np.argsort(-sims)[:8]:
                candidates[int(ids[idx])] = float(sims[idx])
        for other, _rank in list(self._lexical_ranking(content).items())[:8]:
            candidates.setdefault(int(other), 0.0)
        new_terms = set(textutil.fts_tokens(content))
        replaced: list[int] = []
        for other, sim in sorted(candidates.items(), key=lambda kv: -kv[1])[:12]:
            if other == memory_id:
                continue
            row = self.conn.execute(
                "SELECT id, kind, block, content, valid_until, superseded_by FROM memories "
                "WHERE id=? AND deleted_at IS NULL AND scope=? AND owner_type=? AND owner_id=?",
                (other, scope, owner_type, owner_id),
            ).fetchone()
            if row is None or row["valid_until"] is not None or row["superseded_by"] is not None:
                continue
            if row["kind"] != kind and row["block"] != canonical_block(None, kind):
                continue
            old_terms = set(textutil.fts_tokens(row["content"] or ""))
            overlap = len(old_terms & new_terms) / max(1, len(new_terms))
            if sim < 0.86 and overlap < 0.45:
                continue
            self._supersede_pair(other, memory_id, now)
            replaced.append(other)
            if len(replaced) >= 3:
                break
        return replaced

    def supersede(self, old_id: int, new_id: int, reason: str = "manual") -> bool:
        if old_id == new_id:
            return False
        old = self.conn.execute(
            "SELECT id, valid_until, superseded_by FROM memories WHERE id=? AND deleted_at IS NULL",
            (old_id,),
        ).fetchone()
        new = self.conn.execute(
            "SELECT id FROM memories WHERE id=? AND deleted_at IS NULL", (new_id,)
        ).fetchone()
        if old is None or new is None:
            return False
        self._supersede_pair(old_id, new_id, now_ms(), reason)
        self.conn.commit()
        self._vec_dirty = True
        return True

    def backfill_entities(self) -> int:
        """Re-extract graph entities for memories created before graph support."""
        rows = self.conn.execute(
            "SELECT id, tags_json, content, scope, owner_type, owner_id "
            "FROM memories WHERE deleted_at IS NULL"
        ).fetchall()
        now = now_ms()
        count = 0
        for row in rows:
            ids = self._link_entities(
                int(row["id"]), _json_loads(row["tags_json"], []), row["content"], now
            )
            if ids:
                self._link_entity_neighbors(
                    int(row["id"]), ids, row["scope"], now,
                    row["owner_type"] or "user", row["owner_id"] or "user",
                )
            count += 1
        self.conn.commit()
        self.log_activity("entities_backfilled", {"count": count})
        return count

    def add_memory(
        self,
        content: str,
        kind: str = "fact",
        owner_type: str = "user",
        owner_id: str | None = None,
        layer: str | None = None,
        visibility: str | None = None,
        scope: str = "global",
        scope_label: str | None = None,
        summary: str | None = None,
        tags: Iterable[str] | None = None,
        source: dict[str, Any] | None = None,
        importance: float = 0.6,
        block: str | None = None,
        quality: float | None = None,
        confidence: float = 0.7,
        state: str = "normal",
        due_at: int | None = None,
        pinned: bool = False,
        half_life_days: float = 30.0,
        extra: dict[str, Any] | None = None,
        dedupe: bool = True,
        dedupe_sim: float = 0.96,
        supersede: bool = True,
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
        source = source or {}
        source_role = str(source.get("role") or "")
        owner_type, owner_id = canonical_owner(owner_type, owner_id)
        block_explicit = block is not None
        block = canonical_block(block, kind)
        layer = canonical_layer(layer, owner_type, kind, block)
        if owner_type == "agent" and layer == "self" and not block_explicit:
            block = "core"
        if visibility is None:
            visibility = "private" if owner_type == "agent" else "user_visible"
        visibility = visibility if visibility in VISIBILITIES else ("private" if owner_type == "agent" else "user_visible")
        if quality is None:
            quality = quality_default(kind, source_role)
        quality = max(0.0, min(1.0, float(quality)))
        confidence = max(0.0, min(1.0, float(confidence)))
        tags = [str(t).strip().lstrip("#") for t in (tags or []) if str(t).strip()]
        for t in textutil.hashtags(content):
            if t not in tags:
                tags.append(t)
        owner_key = f"{owner_type}:{owner_id}:{scope}"
        chash = textutil.content_hash(owner_key, content)
        if dedupe:
            legacy_hash = textutil.content_hash(scope, content) if owner_type == "user" and owner_id == "user" else None
            hash_clause = "content_hash=? OR content_hash=?" if legacy_hash else "content_hash=?"
            hash_args = [chash, legacy_hash] if legacy_hash else [chash]
            row = self.conn.execute(
                f"SELECT * FROM memories WHERE ({hash_clause}) AND deleted_at IS NULL "
                "AND owner_type=? AND owner_id=? ORDER BY id LIMIT 1",
                [*hash_args, owner_type, owner_id],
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
                    if (
                        row and row["scope"] == scope
                        and row["owner_type"] == owner_type and row["owner_id"] == owner_id
                    ):
                        out = row_to_dict(row)
                        out["duplicate"] = True
                        return out
        summary = textutil.truncate(summary or textutil.first_line(content, 120), 160)
        extra = extra or {}
        emb_model = getattr(self.embedder, "name", None) if vec is not None else None
        emb_dim = int(vec.shape[0]) if vec is not None else None
        cur = self.conn.execute(
            """
            INSERT INTO memories(
                kind, owner_type, owner_id, layer, visibility, scope, scope_label,
                content, summary, tags_json, source_json, importance, block, quality,
                confidence, state, due_at, pinned, valid_from, created_at, updated_at,
                content_hash, embedding, embed_model, embed_dim, token_count,
                half_life_days, extra_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                kind, owner_type, owner_id, layer, visibility, scope, scope_label, content,
                summary, json.dumps(tags, ensure_ascii=False), json.dumps(source, ensure_ascii=False),
                float(max(0.0, min(1.0, importance))), block, quality, confidence, state,
                due_at, 1 if pinned else 0, now, now, now, chash,
                vec_to_blob(vec) if vec is not None else None, emb_model, emb_dim,
                textutil.estimate_tokens(content), float(half_life_days),
                json.dumps(extra, ensure_ascii=False),
            ),
        )
        mid = int(cur.lastrowid)
        self._insert_fts(mid, content, summary, tags)
        entity_ids = self._link_entities(mid, tags, content, now)
        if vec is not None:
            self._neighbors(mid, vec, scope, now, owner_type, owner_id)
            if supersede:
                self._maybe_supersede(mid, content, kind, scope, vec, now, owner_type, owner_id)
        if entity_ids:
            self._link_entity_neighbors(mid, entity_ids, scope, now, owner_type, owner_id)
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
            "block", "layer", "visibility", "quality", "confidence", "state", "due_at", "pinned",
            "archived", "half_life_days", "tags", "extra",
        }
        sets, args = [], []
        now = now_ms()
        content = fields.get("content")
        tags = fields.get("tags")
        if content is not None:
            content = textutil.clean_text(content)
            fields["content"] = content
            sets.append("content_hash=?")
            owner_type, owner_id = self._get_owner(memory_id)
            owner_scope = fields.get("scope") or self._get_scope(memory_id)
            args.append(textutil.content_hash(f"{owner_type}:{owner_id}:{owner_scope}", content))
        if "kind" in fields:
            fields["kind"] = canonical_kind(fields["kind"])
        if "block" in fields:
            fields["block"] = canonical_block(fields["block"], fields.get("kind"))
        if "layer" in fields:
            owner_type, _owner_id = self._get_owner(memory_id)
            fields["layer"] = canonical_layer(
                fields["layer"], owner_type, fields.get("kind"), fields.get("block")
            )
        if "visibility" in fields and fields["visibility"] not in VISIBILITIES:
            fields.pop("visibility", None)
        for numeric, lo, hi in (("quality", 0.0, 1.0), ("confidence", 0.0, 1.0)):
            if numeric in fields:
                try:
                    fields[numeric] = max(lo, min(hi, float(fields[numeric])))
                except (TypeError, ValueError):
                    fields.pop(numeric, None)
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
        if content is not None or "summary" in fields or "tags" in fields:
            row = self.conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
            if row:
                self._insert_fts(
                    memory_id, row["content"], row["summary"], _json_loads(row["tags_json"], [])
                )
                if content is not None:
                    self.conn.execute(
                        "DELETE FROM memory_entities WHERE memory_id=?", (memory_id,)
                    )
                    self._link_entities(
                        memory_id, _json_loads(row["tags_json"], []), row["content"], now
                    )
        self.conn.commit()
        self._vec_dirty = True
        return self.get(memory_id)

    def _get_scope(self, memory_id: int) -> str:
        row = self.conn.execute("SELECT scope FROM memories WHERE id=?", (memory_id,)).fetchone()
        return row["scope"] if row else "global"

    def _get_owner(self, memory_id: int) -> tuple[str, str]:
        row = self.conn.execute(
            "SELECT owner_type, owner_id FROM memories WHERE id=?", (memory_id,)
        ).fetchone()
        if row is None:
            return "user", "user"
        return canonical_owner(row["owner_type"], row["owner_id"])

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
        owner_type: str | None = None,
        owner_id: str | None = None,
        layer: str | None = None,
        scope: str | None = None,
        kind: str | None = None,
        block: str | None = None,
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
        if owner_type:
            where.append("owner_type=?")
            args.append(canonical_owner(owner_type, owner_id)[0])
        if owner_id:
            where.append("owner_id=?")
            args.append(owner_id)
        if layer:
            where.append("layer=?")
            args.append(layer)
        if scope:
            where.append("scope=?")
            args.append(scope)
        if kind:
            where.append("kind=?")
            args.append(canonical_kind(kind))
        if block:
            where.append("block=?")
            args.append(canonical_block(block))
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
        block: str | None = None,
        owner_type: str | None = None,
        owner_id: str | None = None,
        layer: str | None = None,
        current_scope: str | None = None,
        include_archived: bool = False,
        include_other_scopes: bool = True,
        min_similarity: float | None = None,
        min_relevance: float | None = None,
        mmr_lambda: float = 0.0,
        now: int | None = None,
        as_of: int | None = None,
    ) -> list[dict[str, Any]]:
        query = (query or "").strip()
        if not query:
            return []
        now = as_of or now or now_ms()
        top_k = max(1, min(50, int(top_k)))
        qterms = textutil.query_terms(query)
        qentities = self._entity_ids_for_query(query)
        query_norm = re.sub(r"\s+", "", query.lower())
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
            "AND valid_from <= ? AND (valid_until IS NULL OR valid_until > ?)",
            [*cand_ids, now, now],
        ).fetchall()
        results: list[dict[str, Any]] = []
        kind_set = {canonical_kind(k) for k in kinds} if kinds else None
        block_filter = canonical_block(block) if block else None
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
            if block_filter and d.get("block") != block_filter:
                continue
            if owner_type and d.get("owner_type") != owner_type:
                continue
            if owner_id and d.get("owner_id") != owner_id:
                continue
            if layer and d.get("layer") != layer:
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
            doc_terms = set(
                textutil.fts_tokens(
                    " ".join([d.get("content") or "", d.get("summary") or "", " ".join(d.get("tags") or [])])
                )
            )
            coverage = (len(qterms & doc_terms) / len(qterms)) if qterms else 0.0
            exact = bool(query_norm and query_norm in re.sub(r"\s+", "", (d.get("content") or "").lower()))
            semantic_floor = self.setting_float("search_min_semantic", 0.45)
            entity_overlap = self._entity_overlap(d["id"], qentities)
            doc_text = " ".join([
                d.get("content") or "", d.get("summary") or "",
                " ".join(d.get("tags") or []),
            ]).lower()
            specific_tokens = {
                t for t in qterms
                if t.isascii() and len(t) >= 3 and t not in textutil.STOP_WORDS
            }
            specific_hit = any(t in doc_text for t in specific_tokens)
            if (
                not exact
                and sim < semantic_floor
                and coverage < 0.25
                and entity_overlap <= 0
                and not specific_hit
            ):
                # A dense ranking always has a "top" item, even when every
                # embedding is a poor match.  Do not let rank alone turn a
                # low-similarity, low-overlap item into a recalled memory.
                continue
            quality = float(d.get("quality") or 0.6)
            confidence = float(d.get("confidence") or 0.7)
            block_mult = {"core": 1.08, "working": 1.0, "episodic": 0.93, "reference": 0.95}.get(
                d.get("block") or "working", 1.0
            )
            sw = self._scope_weight(d["scope"], current_scope)
            state_mult = 1.15 if d["pinned"] else (1.1 if d["state"] == "scar" else (1.05 if d["state"] == "pending" else 1.0))
            heat = self.heat(d, now)
            heat_mult = 0.85 + 0.15 * min(1.5, heat / 2.5)
            rerank = (
                0.55 * min(1.0, base)
                + 0.25 * coverage
                + 0.12 * entity_overlap
                + 0.05 * quality
                + 0.03 * confidence
                + (0.06 if exact else 0.0)
            )
            score = rerank * sw * state_mult * heat_mult * block_mult
            d.update(
                {
                    "score": round(score, 4),
                    "rrf": round(base, 4),
                    "rerank": round(rerank, 4),
                    "dense_sim": round(sim, 4),
                    "lex_rank": lr,
                    "dense_rank": dr,
                    "lexical_coverage": round(coverage, 4),
                    "entity_overlap": round(entity_overlap, 4),
                    "specific_hit": specific_hit,
                    "exact_match": exact,
                    "block": d.get("block") or "working",
                    "heat": round(heat, 3),
                }
            )
            results.append(d)
        results.sort(key=lambda x: x["score"], reverse=True)
        floor = min_relevance if min_relevance is not None else self.setting_float("search_min_relevance", 0.28)
        if floor > 0:
            results = [r for r in results if r["score"] >= floor or r.get("exact_match") or r["pinned"]]
        # One-hop graph expansion from the strongest seeds.  This is deliberately
        # shallow and low-weight: it improves recall for linked project facts
        # without letting similarity neighbors dominate the ranking.
        if results:
            existing = {r["id"] for r in results}
            extra: list[dict[str, Any]] = []
            for seed in results[:3]:
                links = self.conn.execute(
                    "SELECT to_id, relation FROM memory_links WHERE from_id=? "
                    "AND relation IN ('similar','related','entity_related','supersedes') LIMIT 3",
                    (seed["id"],),
                ).fetchall()
                for link in links:
                    other = int(link["to_id"])
                    if other in existing:
                        continue
                    row = self.conn.execute(
                        "SELECT * FROM memories WHERE id=? AND deleted_at IS NULL "
                        "AND valid_from<=? AND (valid_until IS NULL OR valid_until>?)",
                        (other, now, now),
                    ).fetchone()
                    if row is None:
                        continue
                    d = row_to_dict(row)
                    if d["archived"] and not include_archived:
                        continue
                    if scope and d["scope"] != scope:
                        continue
                    if not include_other_scopes and current_scope and d["scope"] not in (current_scope, "global"):
                        continue
                    if kind_set and d["kind"] not in kind_set:
                        continue
                    if block_filter and d.get("block") != block_filter:
                        continue
                    if owner_type and d.get("owner_type") != owner_type:
                        continue
                    if owner_id and d.get("owner_id") != owner_id:
                        continue
                    if layer and d.get("layer") != layer:
                        continue
                    score = seed["score"] * 0.38
                    if floor > 0 and score < floor:
                        continue
                    d.update(
                        {
                            "score": round(score, 4),
                            "via_graph": True,
                            "graph_from": seed["id"],
                            "graph_relation": link["relation"],
                            "rerank": round(score, 4),
                            "rrf": 0.0,
                            "dense_sim": 0.0,
                            "lex_rank": None,
                            "dense_rank": None,
                            "lexical_coverage": 0.0,
                            "entity_overlap": 0.0,
                            "exact_match": False,
                            "block": d.get("block") or "working",
                            "heat": round(self.heat(d, now), 3),
                        }
                    )
                    extra.append(d)
                    existing.add(other)
                    if len(extra) >= 2:
                        break
                if len(extra) >= 2:
                    break
            results.extend(extra)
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
        agent_id: str = MAIN_AGENT,
        include_agent: bool = True,
    ) -> dict[str, Any]:
        requested_budget = int(budget_tokens or self.setting_int("inject_budget_tokens", 450))
        requested_budget = max(32, requested_budget)
        hard_max = self.setting_int("inject_max_tokens", 600)
        raw_query = query
        query = textutil.clean_query(query)
        if not query:
            query = raw_query
        specific_query = textutil.query_has_specific_terms(query)
        query_terms = textutil.query_terms(query)
        strict_terms = {
            t.lower() for t in query_terms if t.isascii() and len(t) >= 3
        } | {name.lower() for name, _ in textutil.extract_entities(query)}
        mode = persona.select_mode(query)
        top_k = top_k or self.setting_int("inject_top_k", 5)
        min_score = self.setting_float("inject_min_score", 0.35)
        min_sim = self.setting_float("inject_min_sim", 0.5)
        results = self.search(query, top_k=max(top_k * 2, 8), current_scope=current_scope)
        exclude_ids = exclude_ids or set()
        now = now_ms()
        lines: list[str] = []
        self_lines: list[str] = []
        used: list[dict[str, Any]] = []
        profile = self.get_agent_profile(agent_id) if include_agent else None
        core_tokens = 0
        if include_agent and profile is not None:
            identity = f"你是{profile.get('name') or '主 Agent'}"
            if profile.get("role"):
                identity += f"（{profile['role']}）"
            identity += "。"
            persona_text = textutil.truncate(profile.get("persona") or "", 500)
            self_lines.append(
                identity
                + (("\n" + persona_text) if persona_text else "")
                + "\n" + persona.mode_line(mode)
            )
            core_tokens = textutil.estimate_tokens(self_lines[0])
        # The stable persona core is not squeezed out by dynamic memory.
        # If a very small budget is requested, raise it to fit the core; the
        # hard ceiling is raised accordingly for this request only.
        budget = max(requested_budget, core_tokens + 32) if core_tokens else requested_budget
        budget = max(32, min(budget, max(hard_max, budget)))
        tokens_used = core_tokens
        voice_block: dict[str, Any] = {"text": "", "tokens": 0, "version": 0}
        if include_agent and self.setting_int("inject_voice_enabled", 1):
            remaining = max(0, budget - core_tokens)
            voice_budget = max(0, min(
                self.setting_int("inject_voice_budget_tokens", 160),
                int(remaining * 0.45),
            ))
            if voice_budget >= 24:
                voice_block = voice.render_context(
                    self,
                    budget_tokens=voice_budget,
                    max_examples=self.setting_int("inject_voice_examples", 3),
                )
                if voice_block.get("text"):
                    vtok = int(voice_block.get("tokens") or 0)
                    tokens_used += vtok
        memory_budget = max(0, budget - tokens_used)
        if include_agent and profile is not None:
            self_budget = max(0, min(memory_budget, int(memory_budget * 0.35)))
            self_used = 0
            self_rows = self.conn.execute(
                "SELECT * FROM memories WHERE deleted_at IS NULL AND archived=0 AND "
                "(valid_until IS NULL OR valid_until > ?) AND owner_type='agent' "
                "AND owner_id=? AND layer='self' AND (pinned=1 OR block='core') "
                "ORDER BY pinned DESC, importance DESC LIMIT 4",
                (now, agent_id),
            ).fetchall()
            for row in self_rows:
                r = row_to_dict(row)
                if r["id"] in exclude_ids:
                    continue
                line = f"- [self] {textutil.truncate(r.get('summary') or r.get('content') or '', 110)}"
                t = textutil.estimate_tokens(line)
                if self_used + t > self_budget:
                    continue
                self_lines.append(line)
                self_used += t
                tokens_used += t
                used.append(r)
            memory_budget = max(0, budget - tokens_used)
        core_budget = min(
            memory_budget,
            max(24, int(memory_budget * (0.35 if include_agent else 0.45))),
        )
        # Stable core block: pinned/core memories in global + current project.
        core_rows = self.conn.execute(
            "SELECT * FROM memories WHERE deleted_at IS NULL AND archived=0 AND "
            "(valid_until IS NULL OR valid_until > ?) AND (pinned=1 OR block='core') AND "
            "owner_type='user' AND owner_id='user' AND "
            "(scope='global' OR scope=?) ORDER BY pinned DESC, importance DESC LIMIT 6",
            (now, current_scope or ""),
        ).fetchall()
        core_items = [row_to_dict(r) for r in core_rows]
        core_items.sort(key=lambda m: (m["pinned"], self.heat(m, now)), reverse=True)
        for r in core_items[:3]:
            if r["id"] in exclude_ids:
                continue
            if "identity" in (r.get("tags") or []):
                hay = ((r.get("summary") or "") + " " + (r.get("content") or "")).lower()
                if specific_query:
                    if not any(t in hay for t in strict_terms):
                        continue
                elif not any(t in hay for t in query_terms if len(t) > 1):
                    continue
            line = f"- [user·core·{r['scope_label'] or r['scope']}] {textutil.truncate(r['summary'] or r['content'], 110)}"
            t = textutil.estimate_tokens(line)
            if t > core_budget:
                continue
            lines.append(line)
            used.append(r)
            tokens_used += t
            core_budget -= t
        for r in results:
            if r["id"] in exclude_ids:
                continue
            if any(u["id"] == r["id"] for u in used):
                continue
            if r["score"] < min_score:
                continue
            # With the real embedding model, a weak dense score should not be
            # rescued by an incidental lexical overlap. Exact whole-query
            # matches remain allowed. The hashing test embedder has no useful
            # semantic scale, so keep tests lexical-only.
            semantic_floor = getattr(self.embedder, "name", "") not in ("", "hash-256")
            if semantic_floor and r["dense_sim"] < min_sim and not r.get("exact_match"):
                continue
            if r["dense_sim"] < min_sim and r["lex_rank"] is None and not r.get("via_graph"):
                continue
            # Entity/identifier queries should not pull in generic preferences
            # just because a vector happens to be nearby.  Require a lexical,
            # entity, or graph hit for these queries.
            if specific_query and not r.get("specific_hit") and not r.get("entity_overlap"):
                continue
            owner_label = r.get("owner_type") or "user"
            layer_label = r.get("layer") or "user"
            line = (
                f"- [{owner_label}·{layer_label}·{r.get('scope_label') or r['scope']}] "
                + textutil.truncate(r["summary"] or r["content"], 110)
            )
            t = textutil.estimate_tokens(line)
            if tokens_used + t > budget:
                continue
            lines.append(line)
            used.append(r)
            tokens_used += t
            if len(used) >= top_k:
                break
        parts: list[str] = []
        if self_lines:
            parts.append("<agent-self>\n" + "\n".join(self_lines) + "\n</agent-self>")
        if voice_block.get("text"):
            parts.append(voice_block["text"])
        if lines:
            parts.append(
                "<memory-index>\n"
                "以下是本地长期记忆的索引（按相关性检索，可能过时；需要细节时调用 memory_search/memory_get 工具）：\n"
                + "\n".join(lines)
                + "\n</memory-index>"
            )
        used_ids = {r["id"] for r in used}
        debug: list[dict[str, Any]] = []
        for r in results[:12]:
            if r["id"] in exclude_ids:
                reason = "excluded"
            elif r["id"] in used_ids:
                reason = "injected"
            elif r["score"] < min_score:
                reason = "below_score"
            elif r["dense_sim"] < min_sim and r.get("lex_rank") is None and not r.get("via_graph"):
                reason = "below_semantic"
            elif specific_query and not r.get("specific_hit") and not r.get("entity_overlap"):
                reason = "specific_miss"
            else:
                reason = "budget_or_not_selected"
            debug.append({
                "id": r["id"], "score": r.get("score"), "dense_sim": r.get("dense_sim"),
                "lex_rank": r.get("lex_rank"), "entity_overlap": r.get("entity_overlap"),
                "specific_hit": bool(r.get("specific_hit")), "reason": reason,
            })
        return {
            "text": "\n".join(parts),
            "memories": used,
            "tokens": tokens_used,
            "budget": budget,
            "agent_profile": profile,
            "mode": mode,
            "mode_label": persona.MODES[mode]["label"],
            "voice": voice_block,
            "query_used": query,
            "specific_query": specific_query,
            "debug": debug,
        }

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
        by_block = {r["block"]: r["n"] for r in c.execute(
            "SELECT block, COUNT(*) AS n FROM memories WHERE deleted_at IS NULL GROUP BY block"
        )}
        by_owner = {
            f"{r['owner_type']}:{r['owner_id']}": r["n"] for r in c.execute(
                "SELECT owner_type, owner_id, COUNT(*) AS n FROM memories "
                "WHERE deleted_at IS NULL GROUP BY owner_type, owner_id"
            )
        }
        by_layer = {r["layer"]: r["n"] for r in c.execute(
            "SELECT layer, COUNT(*) AS n FROM memories WHERE deleted_at IS NULL GROUP BY layer"
        )}
        superseded = c.execute(
            "SELECT COUNT(*) AS n FROM memories WHERE deleted_at IS NULL AND superseded_by IS NOT NULL"
        ).fetchone()["n"]
        quality_avg = c.execute(
            "SELECT COALESCE(AVG(quality),0) AS q FROM memories WHERE deleted_at IS NULL"
        ).fetchone()["q"]
        entity_count = c.execute("SELECT COUNT(*) AS n FROM entities").fetchone()["n"]
        link_count = c.execute("SELECT COUNT(*) AS n FROM memory_links").fetchone()["n"]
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
            "by_block": by_block,
            "by_owner": by_owner,
            "by_layer": by_layer,
            "superseded": superseded,
            "quality_avg": round(float(quality_avg or 0), 3),
            "entities": entity_count,
            "links": link_count,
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
                   memory_ids: list[int], tokens: int, ratio: float | None = None,
                   query: str = "", specific_query: bool = False,
                   debug: list[dict[str, Any]] | None = None) -> None:
        qhash = hashlib.sha256((query or "").encode("utf-8")).hexdigest()[:16] if query else None
        qterms = sorted(textutil.query_terms(query))[:24] if query else []
        self.conn.execute(
            "INSERT INTO inject_log(session_id, turn, step, memory_ids, tokens, ratio, "
            "query_hash, query_terms, specific_query, debug_json, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                session_id, turn, step, json.dumps(memory_ids), int(tokens), ratio,
                qhash, json.dumps(qterms, ensure_ascii=False), 1 if specific_query else 0,
                json.dumps(debug or [], ensure_ascii=False), now_ms(),
            ),
        )
        self.conn.commit()

    def log_activity(self, kind: str, detail: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO activity(kind, detail_json, created_at) VALUES(?,?,?)",
            (kind, json.dumps(detail, ensure_ascii=False), now_ms()),
        )
        self.conn.commit()
