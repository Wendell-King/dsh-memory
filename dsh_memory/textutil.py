"""Text helpers: FTS tokenization, sentence splitting, token estimates, redaction."""

from __future__ import annotations

import hashlib
import math
import re

CJK_CHAR = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
TOKEN_RE = re.compile(rf"[A-Za-z0-9_]+|[{CJK_CHAR}]+")
SECRET_RE = re.compile(
    r"(?i)(api[_-]?key|secret|token|passw(?:or)?d|pwd|私钥|密码|口令|验证码)"
    r"\s*[:=：]\s*\S+"
    r"|\bsk-[A-Za-z0-9_-]{12,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)

STOP_CJK = set(
    "的了是我你他在有和就不人都一上也很到说要去会着没看好这那它们个为与及或而之其于以等被把让给对向从"
)
STOP_WORDS = {
    "the", "a", "an", "is", "are", "was", "were", "to", "of", "and", "or", "in",
    "on", "for", "with", "that", "this", "it", "as", "be", "by", "at", "from", "we",
    "you", "i", "my", "me", "our", "your", "do", "does", "did", "can", "will", "not",
}


def fts_tokens(text: str) -> list[str]:
    """CJK bigrams + unigrams and ASCII words, lower-cased, deduplicated in order."""
    out: list[str] = []
    for m in TOKEN_RE.finditer((text or "").lower()):
        tok = m.group(0)
        if re.match(rf"[{CJK_CHAR}]", tok):
            if len(tok) == 1:
                if tok not in STOP_CJK:
                    out.append(tok)
                continue
            for ch in tok:
                if ch not in STOP_CJK:
                    out.append(ch)
            for i in range(len(tok) - 1):
                out.append(tok[i : i + 2])
        else:
            if tok not in STOP_WORDS and len(tok) > 1:
                out.append(tok)
    return out


def fts_query(text: str) -> str:
    toks = list(dict.fromkeys(fts_tokens(text)))[:48]
    if not toks:
        return ""
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in toks)


def estimate_tokens(text: str) -> int:
    """Conservative local estimate; no tokenizer or network needed."""
    text = text or ""
    cjk = len(re.findall(rf"[{CJK_CHAR}]", text))
    rest = re.sub(rf"[{CJK_CHAR}]", " ", text)
    words = len(re.findall(r"[A-Za-z0-9_]+", rest))
    punct = len(re.findall(r"[^\w\s]", rest))
    return int(math.ceil(cjk + words * 1.3 + punct * 0.5))


def content_hash(scope: str, content: str) -> str:
    norm = re.sub(r"\s+", " ", content.strip().lower())
    return hashlib.sha256(f"{scope}\x00{norm}".encode("utf-8")).hexdigest()


def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?；;\n])", text or "")
    return [p.strip() for p in parts if p and p.strip()]


def truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def looks_secret(text: str) -> bool:
    return bool(SECRET_RE.search(text or ""))


def clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def first_line(text: str, limit: int = 100) -> str:
    line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    return truncate(line, limit)


def hashtags(text: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"(?<![\w#])#([\w\u4e00-\u9fff-]{1,24})", text or "")))

