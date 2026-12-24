"""Zero-LLM memory extraction: trigger patterns, sentence scoring, session summaries.

A local model can refine these candidates later, but the rule layer alone is
enough to capture explicit preferences, decisions, todos and project facts.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from . import textutil
from .store import MemoryStore, project_scope

_CJK = r"\u3400-\u4dbf\u4e00-\u9fff"

EXPLICIT_RE = re.compile(r"(记住|帮我记|记一下|记下来|不要忘|remember\b|keep in mind)", re.I)
PREFERENCE_RE = re.compile(
    rf"(我(?:喜欢|偏好|习惯|不喜欢|讨厌|希望|常用|总是|一般不|通常)|"
    rf"我一般|默认(?:用|是|走)|以后(?:都|不要|别|用|请)|下次(?:不要|别|用)|"
    rf"不要用|别用|以后别|永远不要|我讨厌|我希望你)"
)
IDENTITY_RE = re.compile(
    rf"(我是|我叫|我住|我在.{{0,14}}(?:工作|生活|上学|读书)|我的.{{0,14}}是|我今年|我的生日)"
)
DECISION_RE = re.compile(
    r"(决定(?:采用|使用|用|改|把|不|都)|结论是|最终(?:方案|决定)|敲定|定为|改用|采用)"
)
TODO_RE = re.compile(
    r"(待办|TODO|下一步|回头|记得要|还没(?:做|弄|处理|完成)|未完成|下次要|稍后要|需要去|抽空)"
)
PROCEDURE_RE = re.compile(
    r"(流程是|步骤是|操作步骤|做法是|以后遇到|下次遇到|教训是|经验是|注意(?:不要|别))"
)
PROJECT_SIGNAL_RE = re.compile(
    r"(/[\w.@-]+/|~/|[A-Za-z]:\\|端口|port\b|localhost|127\.0\.0\.1|"
    r"\b\w+\.(?:py|js|ts|tsx|json|yml|yaml|md|sh|toml|ini|conf|db|sqlite)\b|"
    r"仓库|项目|代码|命令|git\b|npm\b|pip\b|python\b|node\b|dsh\b|"
    r"工作区|工作目录|配置文件|服务|接口|数据库)",
    re.I,
)
SCAR_RE = re.compile(r"(教训|再也别|不要再犯|记住这次|疤痕|踩坑)")
PROMISE_RE = re.compile(r"(答应|承诺|保证|我会在|我会把|到.{0,8}(?:前|之前).{0,8}(?:完成|给你|发你))")
QUESTION_TAIL_RE = re.compile(r"[?？]\s*$")
QUESTION_RE = re.compile(
    r"(吗|呢|什么|怎么|如何|哪些|哪个|为什么|是否|能不能|可不可以|是不是|有没有)"
)
ASSISTANT_META_RE = re.compile(
    r"(我会|我可以|接下来|让我|正在|已经|需要先|现在|建议你|你可以|你可以先|"
    r"最省事|不妨|试试|如果|比如|例如|建议|可以先|可以再)"
)
AGENT_IDENTITY_RE = re.compile(
    r"(你(?:叫|的名字是|的角色是|的性格|的风格|的语气|的职责|的边界)|"
    r"你的(?:名字|角色|性格|风格|职责|边界)|"
    r"以后你(?:要|请|负责|不要|记得)|"
    r"从现在起你(?:要|请|负责|不要)|"
    r"你以后(?:要|请|负责|不要))"
)
AGENT_RELATION_RE = re.compile(
    r"(我们(?:约定|说好|以后)|你(?:答应|承诺|负责)|以后你|你和我)"
)
AGENT_ACTION_RE = re.compile(
    r"(我(?:已经|刚刚|刚)?(?:完成|修复|部署|创建|写入|更新|验证|发现|决定|"
    r"学到|总结|处理|跑完|改好)|本助手(?:完成|修复|部署|创建|更新|验证))"
)
AGENT_LESSON_RE = re.compile(
    r"(教训是|以后遇到|下次遇到|流程是|步骤是|注意不要|我学到了|下次我会|以后我会)"
)
AGENT_PROMISE_RE = re.compile(r"(我(?:答应|承诺|保证)|下次我会|以后我会)")
AGENT_META_RE = re.compile(r"(你是说|你是想|你是问|你觉得|我建议|你可以|如果|比如|例如)")
NOISE_RE = re.compile(
    r"(这个|那个|这里|那里|上面|下面|前面|后面|刚才|刚刚|画面|截图|评论区|你刚才|"
    r"继续这样|先这样|原文|第.{1,3}期|视频|封面|字幕|剪辑|"
    r"贯彻|落实|全会|二十大|党中央|国务院|全国人大|省委|市委|政府工作报告|记者|通讯员|发布会|常委会|办公厅|总书记|主席)"
)


def _classify(sentence: str, explicit: bool) -> tuple[str, float, str] | None:
    s = sentence.strip()
    if not s:
        return None
    if SCAR_RE.search(s):
        return "procedure", 0.85, "scar"
    if TODO_RE.search(s):
        return "todo", 0.8, "pending"
    if DECISION_RE.search(s):
        return "decision", 0.78, "normal"
    if PREFERENCE_RE.search(s) or IDENTITY_RE.search(s):
        return "core", 0.82, "normal"
    if PROCEDURE_RE.search(s):
        return "procedure", 0.68, "normal"
    if explicit:
        return "core", 0.85, "normal"
    return None


def _scope_for(kind: str, cwd: str | None, text: str) -> tuple[str, str]:
    if kind == "core" and not PROJECT_SIGNAL_RE.search(text):
        return "global", "global"
    if cwd:
        return project_scope(cwd)
    return "global", "global"


def extract_candidates(
    user_text: str,
    assistant_text: str = "",
    cwd: str | None = None,
    include_assistant: bool = True,
) -> list[dict[str, Any]]:
    """Return candidate memories from one turn. Pure rules, no model calls."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    user_text = textutil.clean_text(user_text or "")
    explicit_msg = bool(EXPLICIT_RE.search(user_text))
    for sent in textutil.split_sentences(user_text):
        s = sent.strip()
        if len(s) < 5 or len(s) > 500:
            continue
        if textutil.looks_secret(s):
            continue
        explicit = bool(EXPLICIT_RE.search(s))
        if QUESTION_TAIL_RE.search(s) and not explicit:
            continue
        if QUESTION_RE.search(s) and not explicit:
            continue
        if NOISE_RE.search(s) and not explicit:
            continue
        kind_info = _classify(s, explicit or explicit_msg)
        if kind_info is None:
            continue
        kind, importance, state = kind_info
        if explicit:
            importance = max(importance, 0.88)
        content = textutil.truncate(re.sub(r"^(请|帮我|麻烦)?(记住|记一下|记下来)[:：,，]?\s*", "", s), 260)
        if len(content) < 5 or textutil.looks_secret(content):
            continue
        h = content.lower()
        if h in seen:
            continue
        seen.add(h)
        scope, label = _scope_for(kind, cwd, content)
        has_identifier = bool(
            any(k in ("url", "repo", "path", "file", "port") for _, k in textutil.extract_entities(content))
        )
        tags = ["auto"] + (["explicit"] if explicit else [])
        if has_identifier:
            tags.append("identifier")
        if kind == "core":
            if IDENTITY_RE.search(content):
                tags.append("identity")
            else:
                tags.append("preference")
        out.append(
            {
                "kind": kind,
                "content": content,
                "summary": textutil.truncate(content, 120),
                "scope": scope,
                "scope_label": label,
                "importance": importance,
                "quality": min(1.0, (0.82 if explicit else 0.7) + (0.08 if has_identifier else 0.0)),
                "confidence": 0.85 if explicit else 0.72,
                "pinned": bool(EXPLICIT_RE.search(s)),
                "state": state,
                "tags": tags,
            }
        )
    if include_assistant and assistant_text:
        # Assistant conclusions are noisier; keep only strong decision/lesson lines.
        for sent in textutil.split_sentences(assistant_text):
            s = sent.strip()
            if len(s) < 8 or len(s) > 300 or textutil.looks_secret(s):
                continue
            if QUESTION_TAIL_RE.search(s):
                continue
            if not (DECISION_RE.search(s) or SCAR_RE.search(s)):
                continue
            if ASSISTANT_META_RE.search(s):
                continue
            # Skip lines that are clearly meta narration about the assistant itself.
            if re.search(r"(我会|我可以|接下来|让我|正在|已经|需要先|现在)", s):
                continue
            if s.lower() in seen:
                continue
            seen.add(s.lower())
            kind = "decision" if DECISION_RE.search(s) else "procedure"
            scope, label = _scope_for(kind, cwd, s)
            out.append(
                {
                    "kind": kind,
                    "content": textutil.truncate(s, 300),
                    "summary": textutil.truncate(s, 120),
                    "scope": scope,
                    "scope_label": label,
                    "importance": 0.62,
                    "quality": 0.58,
                    "confidence": 0.62,
                    "pinned": False,
                    "state": "normal",
                    "tags": ["auto", "assistant"],
                }
            )
    return out


def apply_candidates(
    store: MemoryStore,
    candidates: Iterable[dict[str, Any]],
    source: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    added: list[dict[str, Any]] = []
    for c in candidates:
        try:
            row = store.add_memory(
                content=c["content"],
                kind=c["kind"],
                scope=c["scope"],
                scope_label=c.get("scope_label"),
                summary=c.get("summary"),
                tags=c.get("tags"),
                source=source or {},
                importance=c.get("importance", 0.6),
                quality=c.get("quality"),
                confidence=c.get("confidence", 0.7),
                state=c.get("state", "normal"),
                pinned=bool(c.get("pinned", False)),
                dedupe=True,
                dedupe_sim=0.95,
            )
            if not row.get("duplicate"):
                added.append(row)
        except Exception:
            continue
    return added


def session_summary(turns: list[dict[str, Any]], cwd: str | None = None) -> dict[str, Any] | None:
    """Extractive session summary: opening request + closing request + assistant ending."""
    if not turns:
        return None
    if sum(len((t.get("user_text") or "") + (t.get("assistant_text") or "")) for t in turns) < 80:
        return None
    user_lines: list[str] = []
    assistant_last = ""
    for t in turns:
        u = textutil.clean_text(t.get("user_text") or "")
        if u and not textutil.looks_secret(u):
            line = textutil.truncate(textutil.first_line(u, 150), 150)
            if line:
                user_lines.append(line)
        a = textutil.clean_text(t.get("assistant_text") or "")
        if a and not textutil.looks_secret(a):
            assistant_last = textutil.truncate(textutil.first_line(a, 180), 180)
    decisions: list[str] = []
    for t in turns:
        for sent in textutil.split_sentences(t.get("user_text") or "") + textutil.split_sentences(t.get("assistant_text") or ""):
            s = sent.strip()
            if 8 <= len(s) <= 200 and not textutil.looks_secret(s) and not NOISE_RE.search(s) and (
                DECISION_RE.search(s) or SCAR_RE.search(s)
            ):
                if s not in decisions:
                    decisions.append(s)
    if not user_lines and not decisions and not assistant_last:
        return None
    parts: list[str] = []
    if user_lines:
        parts.append("开场：" + textutil.truncate(user_lines[0], 120))
        if len(user_lines) > 1:
            parts.append("收尾：" + textutil.truncate(user_lines[-1], 110))
    if assistant_last:
        parts.append("助手结论：" + assistant_last)
    if decisions:
        parts.append("要点：" + "；".join(textutil.truncate(x, 100) for x in decisions[:3]))
    content = "会话摘要 · " + " | ".join(parts)
    scope, label = (project_scope(cwd) if cwd else ("global", "global"))
    return {
        "kind": "episode",
        "content": textutil.truncate(content, 800),
        "summary": textutil.truncate(content, 140),
        "scope": scope,
        "scope_label": label,
        "importance": 0.5,
        "state": "normal",
        "tags": ["auto", "session-summary"],
    }


def extract_from_turn(
    store: MemoryStore,
    session_id: str,
    turn: int,
    user_text: str,
    assistant_text: str = "",
    cwd: str | None = None,
) -> list[dict[str, Any]]:
    if textutil.is_automated_text(user_text):
        return []
    # User memory must come from the user's own words.  Assistant conclusions
    # belong to the Agent's episodic/procedural memory, not the user profile.
    cands = extract_candidates(user_text, assistant_text, cwd=cwd, include_assistant=False)
    return apply_candidates(
        store,
        cands,
        source={
            "session_id": session_id, "turn": turn, "role": "auto",
            "source_kind": "user", "review_state": "auto",
        },
    )


def _agent_scope(layer: str, cwd: str | None) -> tuple[str, str]:
    if layer in ("self", "relationship"):
        return "global", "global"
    if cwd:
        return project_scope(cwd)
    return "global", "global"


def extract_agent_candidates(
    user_text: str,
    assistant_text: str = "",
    cwd: str | None = None,
) -> list[dict[str, Any]]:
    """Rules for the main Agent's own memory.

    This is intentionally separate from user memory: the same sentence can
    mean "the user prefers X" and "the Agent learned Y", and those belong to
    different memory subjects.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(
        content: str,
        layer: str,
        kind: str,
        importance: float,
        quality: float,
        confidence: float,
        *,
        state: str = "normal",
        pinned: bool = False,
    ) -> None:
        content = textutil.truncate(textutil.clean_text(content), 320)
        if len(content) < 5 or len(content) > 320 or textutil.looks_secret(content):
            return
        key = layer + "\x00" + content.lower()
        if key in seen:
            return
        seen.add(key)
        scope, label = _agent_scope(layer, cwd)
        out.append(
            {
                "owner_type": "agent",
                "owner_id": "main",
                "layer": layer,
                "kind": kind,
                "content": content,
                "summary": textutil.truncate(content, 120),
                "scope": scope,
                "scope_label": label,
                "importance": importance,
                "quality": quality,
                "confidence": confidence,
                "pinned": pinned,
                "state": state,
                "tags": ["auto", "agent", layer],
            }
        )

    # User-authored instructions about the Agent's identity and relationship.
    for sent in textutil.split_sentences(user_text or ""):
        s = sent.strip()
        if len(s) < 5 or len(s) > 500 or textutil.looks_secret(s):
            continue
        if QUESTION_TAIL_RE.search(s) or QUESTION_RE.search(s):
            continue
        if AGENT_META_RE.search(s):
            continue
        if AGENT_LESSON_RE.search(s):
            add(s, "procedural", "procedure", 0.66, 0.62, 0.68)
        elif AGENT_IDENTITY_RE.search(s):
            add(s, "self", "core", 0.7, 0.68, 0.72, pinned=bool(EXPLICIT_RE.search(s)))
        elif AGENT_RELATION_RE.search(s):
            add(s, "relationship", "decision", 0.64, 0.62, 0.68)

    # Assistant-authored actions are episodic; only concrete outcomes are kept.
    for sent in textutil.split_sentences(assistant_text or ""):
        s = sent.strip()
        if len(s) < 8 or len(s) > 360 or textutil.looks_secret(s):
            continue
        if QUESTION_TAIL_RE.search(s) or AGENT_META_RE.search(s):
            continue
        if AGENT_ACTION_RE.search(s) and not re.match(r"^(我|本助手)", s):
            continue
        if AGENT_LESSON_RE.search(s):
            add(s, "procedural", "procedure", 0.62, 0.58, 0.62)
        elif AGENT_PROMISE_RE.search(s):
            add(s, "relationship", "decision", 0.62, 0.58, 0.62, state="promise")
        elif AGENT_ACTION_RE.search(s):
            add(s, "episodic", "episode", 0.5, 0.55, 0.58)
    return out


def apply_agent_candidates(
    store: MemoryStore,
    candidates: Iterable[dict[str, Any]],
    source: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    added: list[dict[str, Any]] = []
    for c in candidates:
        try:
            row = store.add_memory(
                content=c["content"],
                kind=c.get("kind", "fact"),
                owner_type="agent",
                owner_id=c.get("owner_id", "main"),
                layer=c.get("layer"),
                scope=c.get("scope", "global"),
                scope_label=c.get("scope_label"),
                summary=c.get("summary"),
                tags=c.get("tags"),
                source=source or {},
                importance=c.get("importance", 0.6),
                quality=c.get("quality"),
                confidence=c.get("confidence", 0.65),
                state=c.get("state", "normal"),
                pinned=bool(c.get("pinned", False)),
                dedupe=True,
                dedupe_sim=0.95,
            )
            if not row.get("duplicate"):
                added.append(row)
        except Exception:
            continue
    return added


def extract_agent_from_turn(
    store: MemoryStore,
    session_id: str,
    turn: int,
    user_text: str,
    assistant_text: str = "",
    cwd: str | None = None,
) -> list[dict[str, Any]]:
    if textutil.is_automated_text(user_text):
        user_text = ""
    cands = extract_agent_candidates(user_text, assistant_text, cwd=cwd)
    return apply_agent_candidates(
        store,
        cands,
        source={
            "session_id": session_id, "turn": turn, "role": "agent-auto",
            "source_kind": "agent", "review_state": "auto",
        },
    )
