"""Optional local LLM distillation using llama.cpp (no external API calls).

The model is loaded only for background jobs and can be released after idle
periods. All external token usage stays at zero; cost is local CPU/RAM only.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any

from . import config, textutil
from .store import canonical_kind

SYSTEM_PROMPT = (
    "你是一个本地离线长期记忆整理器。你只输出 JSON，不输出解释、Markdown 或多余文字。"
    "你从对话中提炼稳定、可复用、对以后有帮助的信息；绝不编造对话中没有的内容，"
    "绝不输出密码、密钥、验证码、令牌等凭据。"
)


def transcript_for_llm(turns: list[dict[str, Any]], max_chars: int = 2000) -> str:
    parts: list[str] = []
    for t in turns:
        u = textutil.clean_text(t.get("user_text") or "")
        a = textutil.clean_text(t.get("assistant_text") or "")
        chunk = ""
        if u and not textutil.is_automated_text(u):
            chunk += "用户：" + textutil.truncate(u, 400) + "\n"
        if a:
            chunk += "助手：" + textutil.truncate(a, 500) + "\n"
        if chunk:
            parts.append(chunk)
    text = "\n".join(parts)
    if len(text) > max_chars:
        text = text[-max_chars:]
    return text


def extract_json_object(raw: str) -> Any:
    s = (raw or "").strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    try:
        return json.loads(s)
    except Exception:
        pass
    # Find the outermost object or array by bracket balance.
    for start_ch, end_ch in (("{", "}"), ("[", "]")):
        start = s.find(start_ch)
        if start < 0:
            continue
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(s)):
            ch = s[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == start_ch:
                depth += 1
            elif ch == end_ch:
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(s[start : i + 1])
                    except Exception:
                        break
    raise ValueError("no valid JSON found in model output")


def build_prompt(turns: list[dict[str, Any]], current_scope: str, current_label: str) -> str:
    transcript = transcript_for_llm(turns)
    return f"""当前项目作用域：{current_scope}（{current_label}）。

以下是本次会话（只保留最终对话，不含工具原始输出）：
---BEGIN---
{transcript}
---END---

请输出一个紧凑的 JSON 对象，结构如下：
{{"summary":"80字以内的会话摘要，说明用户想做什么、结论/决定/待办", "memories":[{{"kind":"core|fact|decision|todo|procedure","content":"一条独立成句、以后脱离本会话也能看懂的长期记忆","importance":0.0到1.0,"confidence":0.0到1.0,"scope":"global|project","state":"normal|pending|scar|promise"}}], "agent_memories":[{{"layer":"self|episodic|procedural|working|relationship","kind":"core|fact|decision|todo|procedure|episode","content":"主 Agent 自己的经历、习惯、承诺或工作记忆","importance":0.0到1.0,"confidence":0.0到1.0,"state":"normal|pending|scar|promise"}}], "agent_persona":"仅当用户明确表达稳定人格/风格/边界时填写，200字以内；没有就留空"}}

规则：
1. 只收录长期有用、明确、稳定的信息：用户身份与偏好、事实、决定、待办、经验/流程。
2. 不收录闲聊、临时上下文、一次性的工具输出、稍后就会失效的信息。
3. scope：跨项目通用的偏好/身份用 global；与当前项目配置、路径、决策相关的用 project。
4. state：普通为 normal；明确未完成的待办为 pending；不可再犯的教训为 scar；有明确承诺/到期的为 promise。
5. 每条 content 独立成句，不要用"他/这个/上面"等依赖上下文的指代；最多 4 条，只保留最有长期价值的。
6. 如果没有任何值得记忆的内容，memories 输出空数组。
7. 绝不输出任何密钥、令牌、密码、验证码。
8. 只记录用户明确表达或确认的长期事实/偏好/决定；不要记录助手自己的建议、推测、过程叙述、反问或“你可以……”之类的话。
9. 如果信息包含 URL、仓库名、文件路径、端口、版本号、命令等硬标识符，必须在 content 中完整保留，不要只写概括。
10. 对一次性的新闻、股价、临时问答不要建立长期记忆；无法确定是否稳定时降低 confidence，宁缺毋滥。
11. agent_memories 是主 Agent 自己的记忆，不是用户记忆：self 只收稳定的人格/风格/职责，episodic 收它做过什么及结果，procedural 收学到的流程，working 收当前目标，relationship 收与用户的承诺/关系；最多 3 条，不要重复用户记忆。
12. 如果用户明确要求“你以后/你要/你负责”这类人格或关系约定，可写入 self 或 relationship；不要因为一次寒暄就改变人格。
13. agent_persona 只做稳定人格的压缩摘要，必须基于用户明确要求或长期稳定表现；没有新变化就留空。"""


class LocalLLM:
    def __init__(self, model_path: str | os.PathLike | None = None, n_ctx: int = 4096, n_threads: int = 6):
        self.model_path = str(model_path or config.llm_model_path())
        self.n_ctx = n_ctx
        self.n_threads = n_threads
        self._llm = None
        self._lock = threading.Lock()
        self.last_used = 0.0

    def available(self) -> bool:
        return os.path.exists(self.model_path) and os.path.getsize(self.model_path) > 100_000_000

    def _ensure(self):
        if self._llm is not None:
            return self._llm
        from llama_cpp import Llama

        self._llm = Llama(
            model_path=self.model_path,
            n_ctx=self.n_ctx,
            n_threads=self.n_threads,
            n_threads_batch=self.n_threads,
            n_batch=256,
            n_gpu_layers=0,
            verbose=False,
            logits_all=False,
        )
        return self._llm

    def chat(self, messages: list[dict[str, str]], max_tokens: int = 1200, temperature: float = 0.2) -> str:
        with self._lock:
            llm = self._ensure()
            self.last_used = time.time()
            out = llm.create_chat_completion(
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                top_p=0.9,
                repeat_penalty=1.05,
            )
            try:
                return out["choices"][0]["message"]["content"] or ""
            except Exception:
                return ""

    def close(self) -> None:
        with self._lock:
            if self._llm is not None:
                try:
                    self._llm.close()
                except Exception:
                    pass
                self._llm = None

    def maybe_unload(self, idle_seconds: float = 300.0) -> None:
        if self._llm is not None and time.time() - self.last_used > idle_seconds:
            self.close()

    def distill_session(self, turns: list[dict[str, Any]], current_scope: str, current_label: str) -> dict[str, Any]:
        prompt = build_prompt(turns, current_scope, current_label)
        raw = self.chat(
            [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
            max_tokens=700,
            temperature=0.2,
        )
        data = extract_json_object(raw)
        if isinstance(data, list):
            data = {"memories": data}
        if not isinstance(data, dict):
            raise ValueError("model did not return a JSON object")
        summary = data.get("summary")
        summary = textutil.clean_text(summary) if isinstance(summary, str) else ""
        memories_in = data.get("memories") if isinstance(data.get("memories"), list) else []
        memories: list[dict[str, Any]] = []
        for m in memories_in[:5]:
            if not isinstance(m, dict):
                continue
            content = textutil.clean_text(str(m.get("content") or ""))
            if len(content) < 5 or len(content) > 500 or textutil.looks_secret(content):
                continue
            kind = canonical_kind(str(m.get("kind") or "fact").split("|")[0])
            if kind == "episode" or kind == "doc":
                kind = "fact"
            state = str(m.get("state") or "normal").split("|")[0]
            if state not in ("normal", "pending", "scar", "promise"):
                state = "normal"
            try:
                importance = float(m.get("importance", 0.6))
            except (TypeError, ValueError):
                importance = 0.6
            importance = max(0.0, min(1.0, importance))
            try:
                confidence = float(m.get("confidence", 0.7))
            except (TypeError, ValueError):
                confidence = 0.7
            confidence = max(0.0, min(1.0, confidence))
            scope = str(m.get("scope") or "global")
            if scope.startswith("project:"):
                final_scope, label = scope, current_label
            elif scope == "project":
                final_scope, label = current_scope, current_label
            elif scope == "session":
                final_scope, label = current_scope, current_label
            else:
                final_scope, label = "global", "global"
            tags = ["auto", "llm"]
            memories.append(
                {
                    "kind": kind,
                    "content": content,
                    "summary": textutil.truncate(content, 120),
                    "scope": final_scope,
                    "scope_label": label,
                    "importance": importance,
                    "quality": 0.68,
                    "confidence": confidence,
                    "pinned": False,
                    "state": state,
                    "tags": tags,
                }
            )
        agent_in = data.get("agent_memories") if isinstance(data.get("agent_memories"), list) else []
        agent_memories: list[dict[str, Any]] = []
        for m in agent_in[:4]:
            if not isinstance(m, dict):
                continue
            content = textutil.clean_text(str(m.get("content") or ""))
            if len(content) < 5 or len(content) > 500 or textutil.looks_secret(content):
                continue
            layer = str(m.get("layer") or "episodic").split("|")[0].strip().lower()
            if layer not in ("self", "episodic", "procedural", "working", "relationship"):
                layer = "episodic"
            kind = canonical_kind(str(m.get("kind") or "fact").split("|")[0])
            state = str(m.get("state") or "normal").split("|")[0]
            if state not in ("normal", "pending", "scar", "promise"):
                state = "normal"
            try:
                importance = float(m.get("importance", 0.6))
            except (TypeError, ValueError):
                importance = 0.6
            try:
                confidence = float(m.get("confidence", 0.7))
            except (TypeError, ValueError):
                confidence = 0.7
            importance = max(0.0, min(1.0, importance))
            confidence = max(0.0, min(1.0, confidence))
            if layer in ("working", "procedural", "episodic") and current_scope != "global":
                final_scope, label = current_scope, current_label
            else:
                final_scope, label = "global", "global"
            agent_memories.append(
                {
                    "owner_type": "agent",
                    "owner_id": "main",
                    "layer": layer,
                    "kind": kind,
                    "content": content,
                    "summary": textutil.truncate(content, 120),
                    "scope": final_scope,
                    "scope_label": label,
                    "importance": importance,
                    "quality": 0.68,
                    "confidence": confidence,
                    "pinned": False,
                    "state": state,
                    "tags": ["auto", "llm", "agent", layer],
                }
            )
        return {
            "summary": textutil.truncate(summary, 600),
            "memories": memories,
            "agent_memories": agent_memories,
            "agent_persona": textutil.truncate(
                textutil.clean_text(str(data.get("agent_persona") or "")), 1000
            ),
        }


_default: LocalLLM | None = None
_default_lock = threading.Lock()


def get_llm() -> LocalLLM:
    global _default
    with _default_lock:
        if _default is None:
            _default = LocalLLM()
        return _default
