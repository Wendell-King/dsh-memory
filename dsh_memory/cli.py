"""Command line interface for dsh-memory."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__, config, db, extract, textutil
from .embed import blob_to_vec, get_embedder, vec_to_blob
from .store import MemoryStore, now_ms, project_scope


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _store() -> MemoryStore:
    return MemoryStore()


def _parse_time_arg(s: str | None) -> int | None:
    if not s:
        return None
    s = s.strip()
    if s.isdigit():
        n = int(s)
        return n * 1000 if n < 10_000_000_000 else n
    try:
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except Exception:
        raise SystemExit(f"cannot parse time: {s}")


def cmd_init(_args) -> None:
    s = _store()
    for k, v in config.DEFAULT_SETTINGS.items():
        if db.meta_get(s.conn, k) is None:
            db.meta_set(s.conn, k, v)
    s.conn.commit()
    st = s.stats()
    print(f"memory home: {config.home()}")
    print(f"database:    {s.path}")
    print(f"memories:    {st['total']}  embedder: {st['embed_model'] or 'unavailable (lexical only)'}")


def cmd_add(args) -> None:
    s = _store()
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
    scope = args.scope
    label = args.label
    if args.project and not args.scope:
        scope, label = project_scope(args.project)
    elif not scope:
        scope = "global"
    if args.secret_ok is False and textutil.looks_secret(args.content):
        raise SystemExit("content looks like a credential; pass --secret-ok to store anyway")
    row = s.add_memory(
        content=args.content, kind=args.kind, scope=scope, scope_label=label,
        summary=args.summary, tags=tags, importance=args.importance, state=args.state,
        due_at=_parse_time_arg(args.due), pinned=args.pin, half_life_days=args.half_life,
        source={"role": "cli"},
    )
    _print_json({
        "id": row["id"], "duplicate": row.get("duplicate", False),
        "kind": row["kind"], "scope": row["scope"], "summary": row["summary"],
        "heat": round(s.heat(row), 3),
    })


def cmd_search(args) -> None:
    s = _store()
    if args.context:
        res = s.build_context(args.query, budget_tokens=args.budget, top_k=args.top,
                              current_scope=args.current_scope)
        print(res["text"] or "(no memories above threshold)")
        print(f"\n>> {len(res['memories'])} memories, ~{res['tokens']} tokens / budget {res['budget']}")
        if args.json:
            _print_json({"tokens": res["tokens"], "ids": [m["id"] for m in res["memories"]]})
        return
    kinds = [k.strip() for k in args.kinds.split(",") if k.strip()] if args.kinds else None
    results = s.search(
        args.query, top_k=args.top, kinds=kinds, scope=args.scope,
        current_scope=args.current_scope, include_archived=args.archived,
        include_other_scopes=not args.only_scope,
    )
    if args.json:
        _print_json([
            {k: r.get(k) for k in ("id", "kind", "scope", "scope_label", "content", "summary",
                                   "tags", "score", "dense_sim", "heat", "state", "use_count", "source")}
            for r in results
        ])
        return
    for r in results:
        print(f"#{r['id']} [{r['kind']}/{r['scope_label'] or r['scope']}] score={r['score']:.3f} "
              f"sim={r['dense_sim']:.2f} heat={r['heat']:.2f} {r.get('state')}")
        print("   " + textutil.truncate(r["content"].replace("\n", " "), 220))
        if args.details:
            print("   source:", json.dumps(r.get("source", {}), ensure_ascii=False))
            print("   tags:", r.get("tags"), " created:", datetime.fromtimestamp(r["created_at"] / 1000).isoformat(timespec="seconds"))


def cmd_list(args) -> None:
    s = _store()
    res = s.list_memories(
        limit=args.limit, offset=args.offset, scope=args.scope, kind=args.kind,
        state=args.state, query=args.query, include_archived=not args.active,
        include_deleted=args.deleted, pinned=True if args.pinned else None,
    )
    if args.json:
        _print_json(res)
        return
    print(f"total {res['total']} (showing {len(res['items'])})")
    for m in res["items"]:
        flags = "".join(["P" if m["pinned"] else "-", "A" if m["archived"] else "-", "D" if m["deleted_at"] else "-"])
        print(f"#{m['id']} [{flags}] {m['kind']}/{m['scope_label'] or m['scope']} heat={m.get('heat')} :: "
              f"{textutil.truncate((m['summary'] or m['content']).replace(chr(10), ' '), 140)}")


def cmd_get(args) -> None:
    s = _store()
    row = s.get(args.id)
    if not row:
        raise SystemExit("not found")
    row["heat"] = round(s.heat(row), 3)
    _print_json(row)


def cmd_forget(args) -> None:
    s = _store()
    ok = s.forget(args.id)
    print(json.dumps({"id": args.id, "forgotten": ok}))


def cmd_stats(args) -> None:
    s = _store()
    st = s.stats()
    _print_json(st)


def cmd_ingest(args) -> None:
    from .ingest import ingest_path

    s = _store()
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
    res = ingest_path(s, args.path, scope=args.scope, tags=tags, max_files=args.max_files)
    res.pop("results", None)
    _print_json(res)


def cmd_backfill(args) -> None:
    from .backfill import backfill

    s = _store()
    res = backfill(
        s, sessions_root=args.sessions_dir, limit_sessions=args.limit_sessions,
        since_days=args.since_days, include_assistant=args.assistant,
        process=not args.index_only, verbose=args.verbose,
        max_turns_per_session=args.max_turns,
    )
    _print_json(res)


def cmd_export(args) -> None:
    s = _store()
    rows = s.list_memories(limit=10_000_000, include_archived=True, include_deleted=True)["items"]
    for r in rows:
        r.pop("heat", None)
    data = {"version": 1, "exported_at": now_ms(), "memories": rows}
    out = json.dumps(data, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(out, encoding="utf-8")
        print(f"exported {len(rows)} memories -> {args.out}")
    else:
        print(out)


def cmd_import(args) -> None:
    s = _store()
    data = json.loads(Path(args.file).read_text(encoding="utf-8"))
    rows = data.get("memories", data if isinstance(data, list) else [])
    n = 0
    for r in rows:
        if not isinstance(r, dict) or not r.get("content"):
            continue
        s.add_memory(
            content=r["content"], kind=r.get("kind", "fact"), scope=r.get("scope", "global"),
            owner_type=r.get("owner_type", "user"), owner_id=r.get("owner_id"),
            layer=r.get("layer"), visibility=r.get("visibility"),
            scope_label=r.get("scope_label"), summary=r.get("summary"), tags=r.get("tags"),
            source=r.get("source"), importance=r.get("importance", 0.6),
            block=r.get("block"), quality=r.get("quality"),
            confidence=float(r.get("confidence", 0.7)),
            state=r.get("state", "normal"), due_at=r.get("due_at"),
            pinned=bool(r.get("pinned")), half_life_days=r.get("half_life_days", 30),
        )
        n += 1
    print(f"imported {n} memories")


def cmd_reindex(args) -> None:
    s = _store()
    emb = get_embedder()
    rows = s.conn.execute(
        "SELECT id, content FROM memories WHERE deleted_at IS NULL AND (embedding IS NULL OR embed_model != ?)",
        (getattr(emb, "name", "unknown"),),
    ).fetchall() if not args.force else s.conn.execute(
        "SELECT id, content FROM memories WHERE deleted_at IS NULL"
    ).fetchall()
    print(f"reindexing {len(rows)} rows with {getattr(emb, 'name', '?')} ...", flush=True)
    n = 0
    for r in rows:
        vec = emb.encode_one(r["content"])
        s.conn.execute(
            "UPDATE memories SET embedding=?, embed_model=?, embed_dim=?, token_count=? WHERE id=?",
            (vec_to_blob(vec), getattr(emb, "name", None), int(vec.shape[0]),
             textutil.estimate_tokens(r["content"]), r["id"]),
        )
        n += 1
        if n % 50 == 0:
            s.conn.commit()
            print(f"  {n}/{len(rows)}", flush=True)
    s.conn.commit()
    s._vec_dirty = True
    print(f"done: {n} rows")


def cmd_embed_test(args) -> None:
    t0 = time.time()
    emb = get_embedder()
    t1 = time.time()
    v = emb.encode(["记忆系统测试", "本地向量检索"])
    t2 = time.time()
    print(json.dumps({
        "model": getattr(emb, "name", "?"), "dim": int(v.shape[1]),
        "load_s": round(t1 - t0, 2), "encode2_s": round(t2 - t1, 2),
        "norm": [round(float((v[i] ** 2).sum() ** 0.5), 4) for i in range(len(v))],
    }, ensure_ascii=False))


def cmd_mcp(_args) -> None:
    from .mcp_server import main as mcp_main

    mcp_main()


def cmd_worker(args) -> None:
    from .worker import main as worker_main

    worker_main(
        ["--socket", args.socket, "--http-host", args.http_host, "--http-port", str(args.http_port)]
        + (["--no-auth"] if args.no_auth else []) + (["--no-http"] if args.no_http else [])
        + (["--detach"] if args.detach else [])
    )


def cmd_dashboard(args) -> None:
    import socket as _socket

    sock_path = config.socket_path()
    running = False
    try:
        s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        s.settimeout(1.0)
        s.connect(str(sock_path))
        s.close()
        running = True
    except Exception:
        pass
    if not running:
        from .mcp_server import start_worker

        start_worker()
        for _ in range(60):
            time.sleep(0.25)
            try:
                s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
                s.settimeout(1.0)
                s.connect(str(sock_path))
                s.close()
                running = True
                break
            except Exception:
                continue
    port = args.port or int(os.environ.get("DSH_MEMORY_HTTP_PORT", "3847"))
    token = ""
    tok_file = config.home() / "dashboard-token"
    if tok_file.exists() and not args.no_token:
        token = tok_file.read_text(encoding="utf-8").strip()
    ip = _lan_ip()
    url = f"http://{ip}:{port}/" + (f"?token={token}" if token else "")
    print("dashboard:", url)
    print("local:    ", f"http://127.0.0.1:{port}/" + (f"?token={token}" if token else ""))
    if not running:
        raise SystemExit("worker did not start; see ~/.dsh/memory/logs/worker.log")


def _lan_ip() -> str:
    import socket as _socket

    try:
        s = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dsh-memory", description="Local offline memory for dsh")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="initialize database and default settings").set_defaults(fn=cmd_init)

    a = sub.add_parser("add", help="add a memory")
    a.add_argument("content")
    a.add_argument("--kind", default="fact")
    a.add_argument("--scope", default=None)
    a.add_argument("--project", default=None, help="derive project scope from this cwd")
    a.add_argument("--label", default=None)
    a.add_argument("--tags", default="")
    a.add_argument("--summary", default=None)
    a.add_argument("--importance", type=float, default=0.7)
    a.add_argument("--state", default="normal", choices=["normal", "pending", "scar", "promise"])
    a.add_argument("--due", default=None)
    a.add_argument("--pin", action="store_true")
    a.add_argument("--half-life", type=float, default=30.0)
    a.add_argument("--secret-ok", action="store_true", default=False)
    a.set_defaults(fn=cmd_add)

    a = sub.add_parser("search", help="hybrid search")
    a.add_argument("query")
    a.add_argument("--top", type=int, default=6)
    a.add_argument("--scope", default=None)
    a.add_argument("--current-scope", default=None)
    a.add_argument("--kinds", default=None)
    a.add_argument("--archived", action="store_true")
    a.add_argument("--only-scope", action="store_true")
    a.add_argument("--context", action="store_true", help="print injection-style memory index")
    a.add_argument("--budget", type=int, default=None)
    a.add_argument("--json", action="store_true")
    a.add_argument("--details", action="store_true")
    a.set_defaults(fn=cmd_search)

    a = sub.add_parser("list", help="list memories")
    a.add_argument("--limit", type=int, default=30)
    a.add_argument("--offset", type=int, default=0)
    a.add_argument("--scope", default=None)
    a.add_argument("--kind", default=None)
    a.add_argument("--state", default=None)
    a.add_argument("--query", default=None)
    a.add_argument("--active", action="store_true", help="hide archived memories")
    a.add_argument("--pinned", action="store_true")
    a.add_argument("--deleted", action="store_true")
    a.add_argument("--json", action="store_true")
    a.set_defaults(fn=cmd_list)

    a = sub.add_parser("get", help="get a memory")
    a.add_argument("id", type=int)
    a.set_defaults(fn=cmd_get)

    a = sub.add_parser("forget", help="soft-delete a memory")
    a.add_argument("id", type=int)
    a.set_defaults(fn=cmd_forget)

    sub.add_parser("stats", help="show statistics").set_defaults(fn=cmd_stats)

    a = sub.add_parser("ingest", help="ingest documents")
    a.add_argument("path")
    a.add_argument("--scope", default="global")
    a.add_argument("--tags", default="")
    a.add_argument("--max-files", type=int, default=500)
    a.set_defaults(fn=cmd_ingest)

    a = sub.add_parser("backfill", help="import memories from existing dsh sessions")
    a.add_argument("--sessions-dir", default="~/.dsh/sessions")
    a.add_argument("--limit-sessions", type=int, default=None)
    a.add_argument("--since-days", type=float, default=None)
    a.add_argument("--assistant", action="store_true")
    a.add_argument("--index-only", action="store_true")
    a.add_argument("--max-turns", type=int, default=None)
    a.add_argument("--verbose", action="store_true")
    a.set_defaults(fn=cmd_backfill)

    a = sub.add_parser("export", help="export memories as JSON")
    a.add_argument("--out", default=None)
    a.set_defaults(fn=cmd_export)

    a = sub.add_parser("import", help="import memories from JSON")
    a.add_argument("file")
    a.set_defaults(fn=cmd_import)

    a = sub.add_parser("reindex", help="re-embed memories")
    a.add_argument("--force", action="store_true")
    a.set_defaults(fn=cmd_reindex)

    sub.add_parser("embed-test", help="test the embedding model").set_defaults(fn=cmd_embed_test)
    sub.add_parser("mcp", help="run the MCP stdio server").set_defaults(fn=cmd_mcp)
    a = sub.add_parser("worker", help="run the shared worker (memory + dashboard + jobs)")
    a.add_argument("--socket", default=str(config.socket_path()))
    a.add_argument("--http-host", default=os.environ.get("DSH_MEMORY_HTTP_HOST", "0.0.0.0"))
    a.add_argument("--http-port", type=int, default=int(os.environ.get("DSH_MEMORY_HTTP_PORT", "3847")))
    a.add_argument("--no-auth", action="store_true")
    a.add_argument("--no-http", action="store_true")
    a.add_argument("--detach", action="store_true")
    a.set_defaults(fn=cmd_worker)
    a = sub.add_parser("dashboard", help="print the dashboard URL, starting the worker if needed")
    a.add_argument("--port", type=int, default=None)
    a.add_argument("--no-token", action="store_true")
    a.set_defaults(fn=cmd_dashboard)
    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
