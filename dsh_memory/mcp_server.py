"""Minimal MCP stdio server (newline-delimited JSON-RPC 2.0) for dsh-memory."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from typing import Any

from . import __version__, config, textutil
from .store import MemoryStore, canonical_kind, now_ms

INSTRUCTIONS = (
    "本地离线长期记忆库。回答涉及用户偏好、历史决策、项目配置或过往结论时，"
    "先调用 memory_search；用户要求记住某事，或出现明确的长期偏好/决策/待办时调用 memory_add。"
    "检索结果可能过时或冲突，重要信息请与用户确认。不要写入密码、密钥、验证码等敏感凭据。"
)

TOOLS = [
    {
        "name": "memory_search",
        "description": "在本地长期记忆库中做向量+关键词+实体重排检索。返回相关记忆及分数、记忆块、质量、来源、作用域。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要检索的内容"},
                "top_k": {"type": "integer", "default": 6, "minimum": 1, "maximum": 20},
                "kinds": {"type": "array", "items": {"type": "string"}, "description": "可选类别过滤：core/fact/decision/todo/procedure/episode/doc"},
                "block": {"type": "string", "description": "可选记忆块过滤：core/working/episodic/reference"},
                "owner_type": {"type": "string", "description": "记忆主体：user 或 agent"},
                "owner_id": {"type": "string", "description": "主体 id；主 Agent 为 main"},
                "layer": {"type": "string", "description": "记忆层：self/user/episodic/procedural/working/relationship/reference"},
                "scope": {"type": "string", "description": "可选精确作用域过滤，如 global 或 project:<id>"},
                "include_archived": {"type": "boolean", "default": False},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_add",
        "description": "写入一条长期记忆。用于用户明确要求记住、偏好、事实、决策、待办、经验流程或知识笔记。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "kind": {"type": "string", "enum": ["core", "fact", "decision", "todo", "procedure", "episode", "doc"], "default": "fact"},
                "block": {"type": "string", "description": "记忆块：core/working/episodic/reference；省略时按 kind 推断"},
                "owner_type": {"type": "string", "enum": ["user", "agent"], "default": "user"},
                "owner_id": {"type": "string"},
                "layer": {"type": "string"},
                "visibility": {"type": "string", "enum": ["private", "user_visible", "shared"]},
                "scope": {"type": "string", "default": "global"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "importance": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.7},
                "quality": {"type": "number", "minimum": 0, "maximum": 1},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.7},
                "state": {"type": "string", "enum": ["normal", "pending", "scar", "promise"], "default": "normal"},
                "pinned": {"type": "boolean", "default": False},
                "summary": {"type": "string"},
            },
            "required": ["content"],
        },
    },
    {
        "name": "memory_get",
        "description": "按 id 读取一条记忆的完整内容与元数据。",
        "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
    },
    {
        "name": "memory_update",
        "description": "更新一条记忆（内容、类别、重要度、状态、钉住、标签等）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "content": {"type": "string"},
                "kind": {"type": "string"},
                "block": {"type": "string"},
                "layer": {"type": "string"},
                "visibility": {"type": "string"},
                "importance": {"type": "number"},
                "quality": {"type": "number"},
                "confidence": {"type": "number"},
                "state": {"type": "string"},
                "pinned": {"type": "boolean"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["id"],
        },
    },
    {
        "name": "memory_forget",
        "description": "按 id 软删除一条记忆（保留审计痕迹，不再被检索）。",
        "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
    },
    {
        "name": "memory_stats",
        "description": "查看记忆库统计：总数、类别、作用域、向量模型、注入 token 等。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "memory_ingest",
        "description": "把本地文件或目录（Markdown/文本/PDF等）分块导入知识库。路径需为绝对路径。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "scope": {"type": "string", "default": "global"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["path"],
        },
    },
]


def _json_text(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _dispatch(store: MemoryStore, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "memory_search":
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("query is required")
        results = store.search(
            query,
            top_k=int(args.get("top_k") or 6),
            kinds=args.get("kinds") or None,
            block=args.get("block") or None,
            owner_type=args.get("owner_type") or None,
            owner_id=args.get("owner_id") or None,
            layer=args.get("layer") or None,
            scope=args.get("scope") or None,
            include_archived=bool(args.get("include_archived", False)),
            min_similarity=0.35,
        )
        out = []
        for r in results:
            out.append(
                {
                    "id": r["id"],
                    "kind": r["kind"],
                    "scope": r["scope"],
                    "scope_label": r.get("scope_label"),
                    "content": r["content"],
                    "summary": r.get("summary"),
                    "tags": r.get("tags", []),
                    "importance": r["importance"],
                    "block": r.get("block"),
                    "owner_type": r.get("owner_type"),
                    "owner_id": r.get("owner_id"),
                    "layer": r.get("layer"),
                    "visibility": r.get("visibility"),
                    "quality": r.get("quality"),
                    "confidence": r.get("confidence"),
                    "superseded_by": r.get("superseded_by"),
                    "lexical_coverage": r.get("lexical_coverage"),
                    "entity_overlap": r.get("entity_overlap"),
                    "state": r["state"],
                    "pinned": bool(r["pinned"]),
                    "use_count": r["use_count"],
                    "heat": r.get("heat"),
                    "score": r["score"],
                    "dense_sim": r.get("dense_sim"),
                    "created_at": r["created_at"],
                    "source": r.get("source", {}),
                }
            )
        return {"results": out}
    if name == "memory_add":
        content = str(args.get("content") or "").strip()
        if not content:
            raise ValueError("content is required")
        if textutil.looks_secret(content):
            raise ValueError("refusing to store a value that looks like a credential")
        row = store.add_memory(
            content=content,
            kind=canonical_kind(args.get("kind") or "fact"),
            block=args.get("block") or None,
            owner_type=str(args.get("owner_type") or "user"),
            owner_id=args.get("owner_id") or None,
            layer=args.get("layer") or None,
            visibility=args.get("visibility") or None,
            scope=str(args.get("scope") or "global"),
            summary=args.get("summary"),
            tags=args.get("tags") or [],
            source={"role": "mcp-tool"},
            importance=float(args.get("importance", 0.7)),
            quality=args.get("quality"),
            confidence=float(args.get("confidence", 0.7)),
            state=str(args.get("state") or "normal"),
            pinned=bool(args.get("pinned", False)),
        )
        return {
            "id": row["id"], "duplicate": row.get("duplicate", False),
            "kind": row["kind"], "scope": row["scope"], "summary": row["summary"],
        }
    if name == "memory_get":
        row = store.get(int(args["id"]))
        if not row:
            raise ValueError("memory not found")
        return row
    if name == "memory_update":
        mid = int(args["id"])
        fields = {k: v for k, v in args.items() if k != "id"}
        row = store.update_memory(mid, **fields)
        if not row:
            raise ValueError("memory not found")
        return {"id": mid, "updated": True}
    if name == "memory_forget":
        ok = store.forget(int(args["id"]))
        return {"id": int(args["id"]), "forgotten": ok}
    if name == "memory_stats":
        return store.stats()
    if name == "memory_ingest":
        from .ingest import ingest_path

        path = str(args.get("path") or "")
        if not path:
            raise ValueError("path is required")
        res = ingest_path(
            store, path, scope=str(args.get("scope") or "global"),
            tags=args.get("tags") or [],
        )
        res.pop("results", None)
        return res
    raise ValueError(f"unknown tool {name}")


class McpServer:
    def __init__(self, store: MemoryStore | None = None):
        self.store = store or MemoryStore()

    def handle(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        mid = msg.get("id")
        params = msg.get("params") or {}
        if mid is None:
            return None  # notification
        if method == "initialize":
            proto = params.get("protocolVersion") or "2025-06-18"
            return {
                "jsonrpc": "2.0", "id": mid,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "dsh-memory", "version": __version__},
                    "instructions": INSTRUCTIONS,
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": mid, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"resources": []}}
        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"prompts": []}}
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                args = args if isinstance(args, dict) else {}
                if hasattr(self.store, "remote_call"):
                    result = self.store.remote_call(str(name), args)  # type: ignore[attr-defined]
                else:
                    result = _dispatch(self.store, str(name), args)
                return {
                    "jsonrpc": "2.0", "id": mid,
                    "result": {
                        "content": [{"type": "text", "text": _json_text(result)}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0", "id": mid,
                    "result": {
                        "content": [{"type": "text", "text": f"error: {exc}"}],
                        "isError": True,
                    },
                }
        return {
            "jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }

    def run(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            try:
                resp = self.handle(msg)
            except Exception as exc:
                if "id" in msg:
                    resp = {"jsonrpc": "2.0", "id": msg.get("id"),
                            "error": {"code": -32603, "message": str(exc)}}
                else:
                    resp = None
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()


def main() -> None:
    store = open_store()
    McpServer(store).run()


def open_store():
    """Prefer the shared local worker (one model load, one dashboard)."""
    proxy = WorkerProxy()
    try:
        proxy.request("ping", {}, timeout=2.0)
        return proxy
    except Exception:
        pass
    try:
        start_worker()
        for _ in range(60):
            time.sleep(0.25)
            try:
                proxy.request("ping", {}, timeout=1.0)
                return proxy
            except Exception:
                continue
    except Exception as exc:
        sys.stderr.write(f"[dsh-memory] worker start failed, using local store: {exc}\n")
    return MemoryStore()


def start_worker() -> None:
    logs = config.home() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = open(logs / "worker.log", "ab")
    subprocess.Popen(
        [sys.executable, "-m", "dsh_memory", "worker"],
        stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
    )


class WorkerProxy:
    def __init__(self, path=None):
        self.path = str(path or config.socket_path())

    def request(self, method: str, params: dict[str, Any], timeout: float = 120.0) -> Any:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(self.path)
        try:
            f = s.makefile("rwb")
            f.write((json.dumps({"method": method, "params": params}, ensure_ascii=False) + "\n").encode("utf-8"))
            f.flush()
            line = f.readline()
            if not line:
                raise RuntimeError("worker closed connection")
            resp = json.loads(line.decode("utf-8"))
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error") or "worker error")
            return resp.get("result")
        finally:
            s.close()

    def remote_call(self, name: str, args: dict[str, Any]) -> Any:
        return self.request("tool_call", {"name": name, "arguments": args})


if __name__ == "__main__":
    main()
