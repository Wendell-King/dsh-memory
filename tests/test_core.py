import json
import os
import tempfile
import unittest
from pathlib import Path

from dsh_memory import extract, resources, textutil
from dsh_memory.ingest import chunk_text
from dsh_memory.mcp_server import McpServer, TOOLS
from dsh_memory.store import MemoryStore


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_home = os.environ.get("DSH_MEMORY_HOME")
        self.prev_embed = os.environ.get("DSH_MEMORY_EMBED")
        os.environ["DSH_MEMORY_HOME"] = self.tmp.name
        os.environ["DSH_MEMORY_EMBED"] = "hash"
        self.store = MemoryStore()

    def tearDown(self):
        self.store.conn.close()
        if self.prev_home is None:
            os.environ.pop("DSH_MEMORY_HOME", None)
        else:
            os.environ["DSH_MEMORY_HOME"] = self.prev_home
        if self.prev_embed is None:
            os.environ.pop("DSH_MEMORY_EMBED", None)
        else:
            os.environ["DSH_MEMORY_EMBED"] = self.prev_embed
        self.tmp.cleanup()

    def test_add_search_and_dedupe(self):
        a = self.store.add_memory("用户喜欢简洁直接的答案。", kind="preference", importance=0.9)
        self.assertFalse(a["duplicate"])
        b = self.store.add_memory("用户喜欢简洁直接的答案。", kind="preference")
        self.assertTrue(b["duplicate"])
        self.assertEqual(a["id"], b["id"])
        self.store.add_memory("看板端口是 3847。", kind="fact", scope="project:abc")
        results = self.store.search("看板端口", top_k=3, current_scope="project:abc")
        self.assertTrue(results)
        self.assertEqual(results[0]["kind"], "fact")
        self.assertIn("score", results[0])
        self.assertGreater(results[0]["score"], 0)

    def test_forget_and_stats(self):
        a = self.store.add_memory("临时记忆", kind="fact")
        self.assertEqual(self.store.stats()["total"], 1)
        self.assertTrue(self.store.forget(a["id"]))
        self.assertEqual(self.store.stats()["total"], 0)
        self.assertIsNone(self.store.search("临时记忆", top_k=3)[0] if self.store.search("临时记忆", top_k=3) else None)

    def test_heat_lifecycle(self):
        now = 1_800_000_000_000
        base = {"created_at": now - 30 * 86400000, "importance": 0.8, "use_count": 0, "state": "normal", "half_life_days": 30}
        normal = dict(base)
        pending = dict(base, state="pending")
        scar = dict(base, state="scar")
        self.assertAlmostEqual(self.store.heat(normal, now), 0.8 * 2.5 * 0.5, places=4)
        self.assertGreater(self.store.heat(pending, now), self.store.heat(normal, now))
        self.assertGreaterEqual(self.store.heat(scar, now), 3.0)

    def test_context_budget_and_core(self):
        self.store.set_setting("inject_budget_tokens", "90")
        self.store.add_memory("用户偏好简洁直接的回复。", kind="core", importance=0.9, pinned=True)
        for i in range(20):
            self.store.add_memory(f"记笔记样本 {i}：这是一条用于测试预算裁剪的记忆内容。", kind="fact")
        res = self.store.build_context("记笔记样本", budget_tokens=90, top_k=8)
        self.assertLessEqual(res["tokens"], 90)
        self.assertIn("用户偏好简洁直接的回复", res["text"])

    def test_extraction_precision(self):
        noisy = "把后两期，第三和第四期的相关所有信息，复习一下包括我们之前最早的时候聊的，所有的都复习一下。"
        self.assertEqual(extract.extract_candidates(noisy, include_assistant=False), [])
        c = extract.extract_candidates("我喜欢简洁直接的答案。记住看板端口是 3847。", include_assistant=False)
        self.assertEqual(c[0]["kind"], "core")
        self.assertGreaterEqual(c[0]["importance"], 0.8)
        todo = extract.extract_candidates("下一步把历史会话回填完。", include_assistant=False)
        self.assertEqual(todo[0]["kind"], "todo")
        self.assertEqual(todo[0]["state"], "pending")

    def test_extraction_quality_and_identifiers(self):
        self.assertEqual(extract.extract_candidates("很复杂吗，需要我手动操作吗", include_assistant=False), [])
        self.assertEqual(
            extract.extract_candidates(
                "好的。", "最省事的做法是：如果你平时用 Clash Meta，就把它开成全局。", include_assistant=True
            ),
            [],
        )
        c = extract.extract_candidates(
            "记住项目仓库是 https://github.com/example/demo。", include_assistant=False
        )
        self.assertEqual(len(c), 1)
        self.assertTrue(c[0]["pinned"])
        self.assertIn("identifier", c[0]["tags"])
        self.assertIn("github.com/example/demo", c[0]["content"])

    def test_blocks_and_supersede(self):
        core = self.store.add_memory("用户偏好简洁直接的回答。", kind="core", importance=0.9)
        old = self.store.add_memory("项目使用 SQLite 存储记忆。", kind="fact", scope="project:demo")
        new = self.store.add_memory(
            "项目不再使用 SQLite，改用 PostgreSQL 存储记忆。", kind="fact", scope="project:demo"
        )
        self.assertEqual(core["block"], "core")
        self.assertEqual(old["block"], "working")
        old_now = self.store.get(old["id"])
        self.assertEqual(old_now["superseded_by"], new["id"])
        self.assertIsNotNone(old_now["valid_until"])
        self.assertEqual(self.store.stats()["superseded"], 1)
        results = self.store.search("项目使用什么数据库", scope="project:demo", top_k=5)
        self.assertIn(new["id"], [r["id"] for r in results])
        self.assertNotIn(old["id"], [r["id"] for r in results])

    def test_retrieval_precision_and_graph(self):
        self.store.add_memory("用户偏好简洁直接的回答。", kind="core")
        self.store.add_memory("项目仓库是 https://github.com/example/demo，端口 3847。", kind="fact", scope="project:demo")
        self.store.add_memory("演示仓库 github.com/example/demo 使用 bge-m3。", kind="fact", scope="project:demo")
        self.assertEqual(self.store.search("马斯克 发股份", top_k=5), [])
        hits = self.store.search("github.com/example/demo", scope="project:demo", top_k=5)
        self.assertTrue(hits)
        self.assertTrue(any(r["id"] for r in hits))
        rows = self.store.conn.execute(
            "SELECT relation FROM memory_links WHERE relation='entity_related'"
        ).fetchall()
        self.assertTrue(rows)

    def test_agent_profile_and_self_memory(self):
        profile = self.store.update_agent_profile(
            name="贾维斯", role="本地管家", persona="沉稳、直接，先确认事实再行动。"
        )
        self.assertEqual(profile["version"], 2)
        self.assertEqual(profile["name"], "贾维斯")
        self.store.add_memory("我负责长期维护用户的本地记忆。", kind="core", owner_type="agent", layer="self", block="core", pinned=True)
        self.store.add_memory("用户偏好简洁回答。", kind="core", owner_type="user", layer="user")
        ctx = self.store.build_context("我负责什么", budget_tokens=220, top_k=5)
        self.assertIn("<agent-self>", ctx["text"])
        self.assertIn("贾维斯", ctx["text"])
        self.assertIn("我负责长期维护用户的本地记忆", ctx["text"])
        self.assertEqual(self.store.get_agent_profile()["version"], 2)
        self.assertTrue(self.store.agent_profile_versions())
        # The same text in two subjects is not deduplicated across owners.
        a = self.store.add_memory("同一条内容", kind="fact", owner_type="user", scope="global")
        b = self.store.add_memory("同一条内容", kind="fact", owner_type="agent", scope="global")
        self.assertNotEqual(a["id"], b["id"])

    def test_agent_auto_extraction(self):
        cands = extract.extract_agent_candidates(
            "以后你负责本地记忆。", "我已经完成数据库迁移，并验证了结果。"
        )
        layers = {c["layer"] for c in cands}
        self.assertIn("self", layers)
        self.assertIn("episodic", layers)
        added = extract.apply_agent_candidates(self.store, cands, source={"role": "agent-auto"})
        self.assertTrue(added)
        rows = self.store.list_memories(owner_type="agent", limit=10)["items"]
        self.assertTrue(rows)
        self.assertTrue(all(r["owner_type"] == "agent" for r in rows))

    def test_agent_persona_auto_and_manual_override(self):
        p = self.store.update_agent_profile(persona="自动人格一", source="auto")
        self.assertEqual(p["persona_source"], "auto")
        self.assertEqual(p["version"], 2)
        p = self.store.update_agent_profile(persona="自动人格二", source="auto")
        self.assertEqual(p["version"], 3)
        p = self.store.update_agent_profile(persona="手动人格", source="manual")
        self.assertEqual(p["persona_source"], "manual")
        v = p["version"]
        p = self.store.update_agent_profile(persona="自动覆盖", source="auto")
        self.assertEqual(p["persona"], "手动人格")
        self.assertEqual(p["version"], v)

    def test_llm_resource_gate(self):
        ok, _ = resources.evaluate(
            {"cpu_percent": 20.0, "memory_available_mb": 2400.0},
            cpu_max_percent=60, mem_min_mb=1200,
        )
        self.assertTrue(ok)
        ok, reason = resources.evaluate(
            {"cpu_percent": 80.0, "memory_available_mb": 2400.0},
            cpu_max_percent=60, mem_min_mb=1200,
        )
        self.assertFalse(ok)
        self.assertIn("cpu", reason)
        ok, _ = resources.evaluate(
            {"cpu_percent": 20.0, "memory_available_mb": 500.0},
            cpu_max_percent=60, mem_min_mb=1200,
        )
        self.assertFalse(ok)
        ok, _ = resources.evaluate(
            {"cpu_percent": 95.0, "memory_available_mb": 1200.0},
            cpu_max_percent=60, mem_min_mb=1200, hard_mem_min_mb=900, force=True,
        )
        self.assertTrue(ok)

    def test_chunking_keeps_heading(self):
        text = "# 标题\n\n段落一\n\n## 子节\n\n" + ("内容" * 500)
        chunks = chunk_text(text, max_chars=300)
        self.assertGreater(len(chunks), 1)
        self.assertIn("标题", chunks[0]["content"])
        self.assertTrue(all(len(c["content"]) <= 520 for c in chunks))

    def test_session_summary(self):
        short = extract.session_summary([{"user_text": "在吗", "assistant_text": "在"}])
        self.assertIsNone(short)
        turns = [
            {"user_text": "请帮我设计一套本地记忆系统。" * 3, "assistant_text": "好的，先讨论架构和预算。"},
            {"user_text": "决定采用 SQLite 加 bge-m3。" * 3, "assistant_text": "结论是使用混合检索。"},
        ]
        s = extract.session_summary(turns)
        self.assertIsNotNone(s)
        self.assertEqual(s["kind"], "episode")
        self.assertIn("会话摘要", s["content"])

    def test_textutil_fts(self):
        toks = textutil.fts_tokens("记忆系统 Memory")
        self.assertIn("记忆", toks)
        self.assertIn("memory", toks)
        self.assertTrue(textutil.looks_secret("password=abc123"))
        self.assertFalse(textutil.looks_secret("普通的一句话"))

    def test_mcp_handshake(self):
        srv = McpServer(self.store)
        r = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(r["result"]["serverInfo"]["name"], "dsh-memory")
        tools = srv.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        self.assertIn("memory_search", [t["name"] for t in tools])
        self.assertEqual(len(tools), len(TOOLS))
        add = srv.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                          "params": {"name": "memory_add", "arguments": {"content": "用户喜欢深色主题。"}}})
        self.assertFalse(add["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
