"""SQLite schema and connection helpers."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .persona import CORE_PERSONA

SCHEMA_VERSION = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    owner_type TEXT NOT NULL DEFAULT 'user',
    owner_id TEXT NOT NULL DEFAULT 'user',
    layer TEXT NOT NULL DEFAULT 'user',
    visibility TEXT NOT NULL DEFAULT 'user_visible',
    scope TEXT NOT NULL DEFAULT 'global',
    scope_label TEXT,
    content TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    source_json TEXT NOT NULL DEFAULT '{}',
    importance REAL NOT NULL DEFAULT 0.6,
    block TEXT NOT NULL DEFAULT 'working',
    quality REAL NOT NULL DEFAULT 0.6,
    confidence REAL NOT NULL DEFAULT 0.7,
    state TEXT NOT NULL DEFAULT 'normal',
    due_at INTEGER,
    pinned INTEGER NOT NULL DEFAULT 0,
    valid_from INTEGER NOT NULL,
    valid_until INTEGER,
    superseded_by INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_used_at INTEGER,
    use_count INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT NOT NULL,
    embedding BLOB,
    embed_model TEXT,
    embed_dim INTEGER,
    token_count INTEGER NOT NULL DEFAULT 0,
    half_life_days REAL NOT NULL DEFAULT 30,
    archived INTEGER NOT NULL DEFAULT 0,
    deleted_at INTEGER,
    extra_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_mem_scope ON memories(scope, deleted_at, valid_until);
CREATE INDEX IF NOT EXISTS idx_mem_kind ON memories(kind, deleted_at);
CREATE INDEX IF NOT EXISTS idx_mem_hash ON memories(content_hash);
CREATE INDEX IF NOT EXISTS idx_mem_created ON memories(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_mem_state ON memories(state, archived);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    tokens,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS memory_links (
    from_id INTEGER NOT NULL,
    to_id INTEGER NOT NULL,
    relation TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (from_id, to_id, relation)
);
CREATE INDEX IF NOT EXISTS idx_links_to ON memory_links(to_id);

CREATE TABLE IF NOT EXISTS entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'topic',
    created_at INTEGER NOT NULL,
    UNIQUE(name, kind)
);
CREATE TABLE IF NOT EXISTS memory_entities (
    memory_id INTEGER NOT NULL,
    entity_id INTEGER NOT NULL,
    PRIMARY KEY (memory_id, entity_id)
);

CREATE TABLE IF NOT EXISTS agent_profiles (
    agent_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    persona TEXT NOT NULL DEFAULT '',
    persona_source TEXT NOT NULL DEFAULT 'auto',
    version INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_profile_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    persona TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    UNIQUE(agent_id, version)
);

CREATE TABLE IF NOT EXISTS agent_voice_profiles (
    agent_id TEXT PRIMARY KEY,
    profile_json TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'auto',
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_voice_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    profile_json TEXT NOT NULL DEFAULT '{}',
    source TEXT NOT NULL DEFAULT 'auto',
    reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    UNIQUE(agent_id, version)
);
CREATE TABLE IF NOT EXISTS agent_voice_examples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    session_id TEXT,
    turn INTEGER,
    text TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 0.5,
    active INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    UNIQUE(agent_id, session_id, turn, text)
);
CREATE TABLE IF NOT EXISTS agent_voice_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    session_id TEXT,
    turn INTEGER,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    applied_version INTEGER,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT,
    scope TEXT,
    cwd TEXT,
    started_at INTEGER,
    ended_at INTEGER,
    last_turn INTEGER,
    summary TEXT,
    source TEXT NOT NULL DEFAULT 'dsh',
    meta_json TEXT NOT NULL DEFAULT '{}',
    updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    turn INTEGER NOT NULL,
    user_text TEXT NOT NULL DEFAULT '',
    assistant_text TEXT NOT NULL DEFAULT '',
    scope TEXT,
    cwd TEXT,
    created_at INTEGER NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(session_id, turn)
);
CREATE INDEX IF NOT EXISTS idx_turns_processed ON turns(processed, created_at);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    priority INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    run_after INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, run_after, priority);

CREATE TABLE IF NOT EXISTS inject_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    turn INTEGER,
    step INTEGER,
    memory_ids TEXT NOT NULL DEFAULT '[]',
    tokens INTEGER NOT NULL DEFAULT 0,
    ratio REAL,
    query_hash TEXT,
    query_terms TEXT NOT NULL DEFAULT '[]',
    specific_query INTEGER NOT NULL DEFAULT 0,
    debug_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inject_created ON inject_log(created_at DESC);

CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activity_created ON activity(created_at DESC);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
    for name, ddl in (
        ("block", "TEXT NOT NULL DEFAULT 'working'"),
        ("quality", "REAL NOT NULL DEFAULT 0.6"),
        ("confidence", "REAL NOT NULL DEFAULT 0.7"),
        ("owner_type", "TEXT NOT NULL DEFAULT 'user'"),
        ("owner_id", "TEXT NOT NULL DEFAULT 'user'"),
        ("layer", "TEXT NOT NULL DEFAULT 'user'"),
        ("visibility", "TEXT NOT NULL DEFAULT 'user_visible'"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {ddl}")
    pcols = {r[1] for r in conn.execute("PRAGMA table_info(agent_profiles)")}
    if "persona_source" not in pcols:
        conn.execute(
            "ALTER TABLE agent_profiles ADD COLUMN persona_source TEXT NOT NULL DEFAULT 'auto'"
        )
    icols = {r[1] for r in conn.execute("PRAGMA table_info(inject_log)")}
    for name, ddl in (
        ("query_hash", "TEXT"),
        ("query_terms", "TEXT NOT NULL DEFAULT '[]'"),
        ("specific_query", "INTEGER NOT NULL DEFAULT 0"),
        ("debug_json", "TEXT NOT NULL DEFAULT '{}'"),
    ):
        if name not in icols:
            conn.execute(f"ALTER TABLE inject_log ADD COLUMN {name} {ddl}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mem_block ON memories(block, archived, deleted_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mem_owner "
        "ON memories(owner_type, owner_id, layer, deleted_at)"
    )
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
    else:
        old = int(row["value"])
        if old < 2:
            # Existing memories get a useful default block and quality before
            # the retrieval layer starts ranking on those fields.
            conn.execute(
                "UPDATE memories SET block = CASE "
                "WHEN pinned=1 OR kind='core' THEN 'core' "
                "WHEN kind='episode' THEN 'episodic' "
                "WHEN kind='doc' THEN 'reference' "
                "ELSE 'working' END"
            )
            conn.execute(
                "UPDATE memories SET quality = CASE "
                "WHEN kind='core' THEN 0.75 "
                "WHEN kind='episode' THEN 0.55 "
                "ELSE 0.6 END"
            )
            conn.execute(
                "UPDATE memories SET confidence = CASE "
                "WHEN kind='core' THEN 0.8 ELSE 0.7 END"
            )
        if old < 3:
            conn.execute(
                "UPDATE memories SET owner_type='user', owner_id='user', "
                "visibility='user_visible', layer = CASE "
                "WHEN kind='episode' THEN 'episodic' "
                "WHEN kind='procedure' THEN 'procedural' "
                "WHEN kind='todo' THEN 'working' "
                "WHEN kind='doc' THEN 'reference' "
                "ELSE 'user' END"
            )
        if old < 5:
            # Persona core + voice layer need room to coexist with memory.
            for key, old_default, new_default in (
                ("inject_budget_tokens", "300", "450"),
                ("inject_max_tokens", "400", "600"),
            ):
                mrow = conn.execute(
                    "SELECT value FROM meta WHERE key=?", (key,)
                ).fetchone()
                if mrow is not None and str(mrow["value"]) == old_default:
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES(?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, new_default),
                    )
            prow = conn.execute(
                "SELECT * FROM agent_profiles WHERE agent_id='main'"
            ).fetchone()
            if prow is not None and (
                not (prow["persona"] or "").strip()
                or (prow["persona_source"] or "auto") != "manual"
            ):
                now5 = int(time.time() * 1000)
                conn.execute(
                    "INSERT OR IGNORE INTO agent_profile_versions"
                    "(agent_id, version, name, role, persona, reason, created_at) "
                    "VALUES('main', ?, ?, ?, ?, ?, ?)",
                    (
                        int(prow["version"] or 1), prow["name"], prow["role"] or "",
                        prow["persona"] or "", "snapshot before persona core", now5,
                    ),
                )
                conn.execute(
                    "UPDATE agent_profiles SET persona=?, persona_source='manual', "
                    "version=version+1, updated_at=? WHERE agent_id='main'",
                    (CORE_PERSONA, now5),
                )
        if old < SCHEMA_VERSION:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
    now = int(time.time() * 1000)
    conn.execute(
        "INSERT OR IGNORE INTO agent_profiles"
        "(agent_id, name, role, persona, persona_source, version, created_at, updated_at) "
        "VALUES('main', '主 Agent', '本地记忆管家', ?, 'manual', 1, ?, ?)",
        (CORE_PERSONA, now, now),
    )
    row = conn.execute(
        "SELECT persona FROM agent_profiles WHERE agent_id='main'"
    ).fetchone()
    if row is not None and not (row["persona"] or "").strip():
        conn.execute(
            "UPDATE agent_profiles SET persona=?, persona_source='manual', updated_at=? "
            "WHERE agent_id='main'",
            (CORE_PERSONA, now),
        )
    conn.commit()


def meta_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
