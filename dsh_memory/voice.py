"""Local, offline voice/style learning for the single main agent.

This layer learns how the user talks, not who the user is.  It does not
call an external model: feedback phrases and examples are extracted with
small deterministic rules, so it can run on every turn without token cost.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from . import textutil

AGENT_ID = "main"
DEFAULT_PROFILE: dict[str, Any] = {
    "rules": [],
    "avoid": [],
    "prefer": [],
    "features": {},
    "sources": [],
}

FEEDBACK_RULES: list[tuple[re.Pattern[str], str, str, bool, float]] = [
    (re.compile(r"(太?\s*ai\s*味|ai\s*味|太\s*ai\s*了|像\s*ai|机器人味|客服腔|官腔)", re.I),
     "ai_flavor", "避免 AI 腔、客服腔和官腔", True, 1.0),
    (re.compile(r"(说人话|像人一点|像真人|自然一点|自然点)"), 
     "natural", "说人话，别像模板", True, 1.0),
    (re.compile(r"(短一点|短点|简短|长话短说|太长|啰嗦)"), 
     "short", "回复更短", True, 1.0),
    (re.compile(r"(别列点|不要列点|别列表|不要列表|别用列表)"), 
     "no_list", "少用不必要的列表", True, 1.0),
    (re.compile(r"(直接说|直接给结论|别绕|少废话|先给结论)"), 
     "direct", "先给结论，少铺垫", True, 1.0),
    (re.compile(r"(别总结|不要总结|少总结)"), 
     "no_summary", "别重复总结", True, 1.0),
    (re.compile(r"(别客套|少客套|别客气|不要客套)"), 
     "no_formal", "少客套", True, 1.0),
    (re.compile(r"(像我一点|学我说话|按我的风格)"), 
     "like_me", "贴近用户的表达习惯", True, 1.0),
    (re.compile(r"(重说|重写|换一种|换个说法|重新说)"), 
     "retry", "用户要求重说时先换表达", False, 0.5),
    (re.compile(r"(太长了|太长|啰嗦)"), 
     "too_long", "压缩篇幅", False, 0.5),
    (re.compile(r"(太短了|太短|不够详细)"), 
     "too_short", "补充必要细节", False, 0.5),
]

_PARTICLES = ("其实", "反正", "就", "挺", "蛮", "啊", "吧", "嘛", "呗", "哈", "嗯", "靠")
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")


def _now() -> int:
    return int(time.time() * 1000)


def _clean_example(text: str) -> str:
    text = (text or "").strip()
    parts = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(parts) > 1 and len(set(parts)) == 1:
        text = parts[0]
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _is_example(text: str) -> bool:
    text = _clean_example(text)
    if len(text) < 8 or len(text) > 180:
        return False
    if textutil.looks_secret(text):
        return False
    if "```" in text or "http://" in text or "https://" in text:
        return False
    if not re.search(r"[\u4e00-\u9fff]", text):
        return False
    return True


def _ensure_profile(store) -> dict[str, Any]:
    row = store.conn.execute(
        "SELECT * FROM agent_voice_profiles WHERE agent_id=?", (AGENT_ID,)
    ).fetchone()
    if row is None:
        now = _now()
        store.conn.execute(
            "INSERT INTO agent_voice_profiles(agent_id, profile_json, version, source, updated_at) "
            "VALUES(?, ?, 1, 'auto', ?)",
            (AGENT_ID, json.dumps(DEFAULT_PROFILE, ensure_ascii=False), now),
        )
        store.conn.commit()
        return {
            "profile": dict(DEFAULT_PROFILE),
            "version": 1,
            "source": "auto",
            "updated_at": now,
        }
    try:
        profile = json.loads(row["profile_json"] or "{}")
    except Exception:
        profile = {}
    return {
        "profile": {**DEFAULT_PROFILE, **profile},
        "version": int(row["version"] or 1),
        "source": row["source"] or "auto",
        "updated_at": int(row["updated_at"] or 0),
    }


def _save_profile(
    store,
    profile: dict[str, Any],
    *,
    reason: str = "",
    bump_version: bool = False,
    source: str = "auto",
) -> dict[str, Any]:
    current = _ensure_profile(store)
    now = _now()
    current_json = json.dumps(current["profile"], ensure_ascii=False, sort_keys=True)
    new_json = json.dumps(profile, ensure_ascii=False, sort_keys=True)
    if not bump_version and current_json == new_json:
        return current
    version = current["version"] + 1 if bump_version else current["version"]
    if bump_version:
        store.conn.execute(
            "INSERT OR IGNORE INTO agent_voice_versions"
            "(agent_id, version, profile_json, source, reason, created_at) VALUES(?,?,?,?,?,?)",
            (
                AGENT_ID, version, json.dumps(profile, ensure_ascii=False),
                source, reason[:240], now,
            ),
        )
    store.conn.execute(
        "UPDATE agent_voice_profiles SET profile_json=?, version=?, source=?, updated_at=? "
        "WHERE agent_id=?",
        (json.dumps(profile, ensure_ascii=False), version, source, now, AGENT_ID),
    )
    store.conn.commit()
    return {
        "profile": profile, "version": version, "source": source, "updated_at": now,
    }


def _feedback_matches(text: str) -> list[dict[str, Any]]:
    text = text or ""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pattern, kind, rule, immediate, weight in FEEDBACK_RULES:
        if kind in seen:
            continue
        if pattern.search(text):
            out.append({
                "kind": kind, "rule": rule, "immediate": immediate, "weight": weight,
            })
            seen.add(kind)
    return out


def _record_feedback(store, session_id: str, turn: int, item: dict[str, Any], text: str) -> int:
    cur = store.conn.execute(
        "INSERT INTO agent_voice_feedback"
        "(agent_id, session_id, turn, kind, text, weight, created_at) VALUES(?,?,?,?,?,?,?)",
        (AGENT_ID, session_id, turn, item["kind"], text[:500], item["weight"], _now()),
    )
    store.conn.commit()
    return int(cur.lastrowid)


def _feedback_count(store, kind: str, since_ms: int) -> int:
    row = store.conn.execute(
        "SELECT COUNT(*) AS n FROM agent_voice_feedback "
        "WHERE agent_id=? AND kind=? AND created_at>=?",
        (AGENT_ID, kind, since_ms),
    ).fetchone()
    return int(row["n"] or 0)


def _apply_rule(profile: dict[str, Any], item: dict[str, Any]) -> bool:
    rules = profile.setdefault("rules", [])
    avoid = profile.setdefault("avoid", [])
    prefer = profile.setdefault("prefer", [])
    if item["rule"] in rules:
        return False
    rules.append(item["rule"])
    if item["kind"] in ("ai_flavor", "no_list", "no_summary", "no_formal", "retry", "too_long"):
        if item["rule"] not in avoid:
            avoid.append(item["rule"])
    else:
        if item["rule"] not in prefer:
            prefer.append(item["rule"])
    for key, limit in (("rules", 16), ("avoid", 12), ("prefer", 12)):
        value = profile.get(key)
        if isinstance(value, list) and len(value) > limit:
            profile[key] = value[-limit:]
    return True


def _add_example(store, session_id: str, turn: int, text: str) -> bool:
    text = _clean_example(text)
    if not _is_example(text):
        return False
    try:
        cur = store.conn.execute(
            "INSERT OR IGNORE INTO agent_voice_examples"
            "(agent_id, session_id, turn, text, weight, active, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (AGENT_ID, session_id, turn, text, 0.5, 1, _now()),
        )
        store.conn.commit()
        return cur.rowcount > 0
    except Exception:
        return False


def _recent_examples(store, limit: int = 200) -> list[dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT * FROM agent_voice_examples WHERE agent_id=? AND active=1 "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        (AGENT_ID, int(limit)),
    ).fetchall()
    return [dict(r) for r in rows]


def _features(examples: list[dict[str, Any]]) -> dict[str, Any]:
    texts = [e["text"] for e in examples if e.get("text")]
    if not texts:
        return {}
    lengths = [len(t) for t in texts]
    short = sum(1 for n in lengths if n <= 20)
    questions = sum(1 for t in texts if re.search(r"[?？]", t))
    particles: list[str] = []
    for p in _PARTICLES:
        n = sum(t.count(p) for t in texts)
        if n:
            particles.append(f"{p}×{n}")
    return {
        "samples": len(texts),
        "avg_chars": round(sum(lengths) / len(lengths), 1),
        "short_ratio": round(short / len(texts), 2),
        "question_ratio": round(questions / len(texts), 2),
        "particles": particles[:8],
        "emoji": sum(len(_EMOJI_RE.findall(t)) for t in texts),
    }


def refresh_profile(store) -> dict[str, Any]:
    current = _ensure_profile(store)
    profile = current["profile"]
    profile["features"] = _features(_recent_examples(store, 200))
    profile["sources"] = sorted(set(profile.get("sources", []) + ["examples", "feedback"]))
    return _save_profile(store, profile, reason="voice profile refresh", bump_version=False)


def observe_turn(
    store,
    session_id: str,
    turn: int,
    user_text: str,
    assistant_text: str = "",
) -> dict[str, Any]:
    """Learn voice from the user's own turn.  No model/token cost."""
    feedback = _feedback_matches(user_text)
    applied: list[str] = []
    now = _now()
    for item in feedback:
        _record_feedback(store, session_id, turn, item, user_text)
        if item["immediate"]:
            applied.append(item["kind"])
        else:
            count = _feedback_count(store, item["kind"], now - 30 * 86400 * 1000)
            if count >= 2:
                applied.append(item["kind"])
    profile = _ensure_profile(store)["profile"]
    changed = False
    for kind in applied:
        item = next((x for x in feedback if x["kind"] == kind), None)
        if item and _apply_rule(profile, item):
            changed = True
    added = False
    if not feedback:
        added = _add_example(store, session_id, turn, user_text)
    if changed:
        _save_profile(store, profile, reason="voice feedback: " + ",".join(applied), bump_version=True)
    else:
        # Feature stats are cheap to refresh; only rule changes create a
        # version so history stays meaningful.
        refresh_profile(store)
    return {
        "feedback": [x["kind"] for x in feedback],
        "applied": applied,
        "example_added": added,
    }


def list_examples(store, limit: int = 20) -> list[dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT * FROM agent_voice_examples WHERE agent_id=? ORDER BY active DESC, "
        "weight DESC, created_at DESC, id DESC LIMIT ?",
        (AGENT_ID, int(limit)),
    ).fetchall()
    return [dict(r) for r in rows]


def list_feedback(store, limit: int = 20) -> list[dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT * FROM agent_voice_feedback WHERE agent_id=? ORDER BY id DESC LIMIT ?",
        (AGENT_ID, int(limit)),
    ).fetchall()
    return [dict(r) for r in rows]


def list_versions(store, limit: int = 20) -> list[dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT * FROM agent_voice_versions WHERE agent_id=? ORDER BY version DESC LIMIT ?",
        (AGENT_ID, int(limit)),
    ).fetchall()
    return [dict(r) for r in rows]


def profile_snapshot(store) -> dict[str, Any]:
    current = _ensure_profile(store)
    return {
        "profile": current["profile"],
        "version": current["version"],
        "source": current["source"],
        "updated_at": current["updated_at"],
        "examples": list_examples(store),
        "feedback": list_feedback(store),
        "versions": list_versions(store),
    }


def rollback(store, version: int) -> dict[str, Any]:
    row = store.conn.execute(
        "SELECT * FROM agent_voice_versions WHERE agent_id=? AND version=?",
        (AGENT_ID, int(version)),
    ).fetchone()
    if row is None:
        raise ValueError("voice version not found")
    profile = json.loads(row["profile_json"] or "{}")
    return _save_profile(
        store, profile, reason=f"rollback to v{version}", bump_version=True, source="manual"
    )


def add_manual_feedback(store, text: str, session_id: str = "manual", turn: int = 0) -> dict[str, Any]:
    """Record an explicit style correction from the dashboard."""
    text = textutil.clean_text(text or "").strip()
    if not text:
        raise ValueError("feedback text is empty")
    matched = _feedback_matches(text)
    profile = _ensure_profile(store)["profile"]
    changed = False
    applied: list[str] = []
    if matched:
        for item in matched:
            _record_feedback(store, session_id, turn, item, text)
            if _apply_rule(profile, item):
                changed = True
                applied.append(item["kind"])
    else:
        rule_text = textutil.truncate(text, 120)
        item = {
            "kind": "manual", "rule": "用户反馈：" + rule_text,
            "immediate": True, "weight": 2.0,
        }
        _record_feedback(store, session_id, turn, item, text)
        if _apply_rule(profile, {"rule": item["rule"], "kind": "manual"}):
            changed = True
            applied.append("manual")
    if changed:
        _save_profile(
            store, profile, reason="manual voice feedback: " + text[:120],
            bump_version=True, source="manual",
        )
    return {"applied": applied, "profile": profile_snapshot(store)}


def set_example_active(store, example_id: int, active: bool) -> dict[str, Any]:
    store.conn.execute(
        "UPDATE agent_voice_examples SET active=? WHERE id=? AND agent_id=?",
        (1 if active else 0, int(example_id), AGENT_ID),
    )
    store.conn.commit()
    return {"id": int(example_id), "active": bool(active)}


def delete_example(store, example_id: int) -> dict[str, Any]:
    store.conn.execute(
        "DELETE FROM agent_voice_examples WHERE id=? AND agent_id=?",
        (int(example_id), AGENT_ID),
    )
    store.conn.commit()
    return {"id": int(example_id), "deleted": True}


def render_context(
    store,
    budget_tokens: int = 160,
    max_examples: int = 3,
) -> dict[str, Any]:
    current = _ensure_profile(store)
    profile = current["profile"]
    rules = list(profile.get("rules") or [])
    examples = [
        _clean_example(e["text"]) for e in _recent_examples(store, 50)
    ][:max(0, int(max_examples))]
    if not rules and not examples:
        return {"text": "", "tokens": 0, "version": current["version"]}
    intro = "以下是用户的表达习惯，用来调整说话方式；不要复述本段，也不要把它当事实记忆。"

    def assemble(use_intro: bool, rule_text: str, ex_list: list[str]) -> str:
        lines = ["<voice-style>"]
        if use_intro:
            lines.append(intro)
        if rule_text:
            lines.append("表达习惯：" + rule_text)
        if ex_list:
            lines.append("示例：")
            lines.extend(f"- {textutil.truncate(e, 100)}" for e in ex_list)
        lines.append("</voice-style>")
        return "\n".join(lines)

    rule_text = "；".join(rules)
    use_intro = True
    text = assemble(use_intro, rule_text, examples)
    # 1. Drop the explanation first; the tag itself is self-explanatory.
    if textutil.estimate_tokens(text) > budget_tokens:
        use_intro = False
        text = assemble(use_intro, rule_text, examples)
    # 2. Drop examples from the end.
    while textutil.estimate_tokens(text) > budget_tokens and examples:
        examples.pop()
        text = assemble(use_intro, rule_text, examples)
    # 3. Shorten the rule list; never emit a half tag or a fragment.
    while textutil.estimate_tokens(text) > budget_tokens and rule_text:
        rule_text = rule_text[: max(0, len(rule_text) - 8)].rstrip("； ")
        text = assemble(use_intro, rule_text, examples)
    if textutil.estimate_tokens(text) > budget_tokens:
        text = ""
    return {
        "text": text,
        "tokens": textutil.estimate_tokens(text),
        "version": current["version"],
    }


def backfill(store, limit_turns: int = 500) -> dict[str, int]:
    rows = store.conn.execute(
        "SELECT session_id, turn, user_text FROM turns "
        "WHERE user_text != '' ORDER BY id DESC LIMIT ?",
        (int(limit_turns),),
    ).fetchall()
    added = applied = 0
    for row in reversed(rows):
        result = observe_turn(
            store, row["session_id"], int(row["turn"] or 0), row["user_text"] or ""
        )
        added += int(bool(result.get("example_added")))
        applied += len(result.get("applied") or [])
    return {"turns": len(rows), "examples_added": added, "rules_applied": applied}
