"""Document ingestion: structure-aware chunking for notes, docs and PDFs."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterable

from . import textutil
from .store import MemoryStore

TEXT_EXTS = {
    ".md", ".markdown", ".txt", ".rst", ".org", ".py", ".js", ".mjs", ".cjs",
    ".ts", ".tsx", ".jsx", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini",
    ".conf", ".cfg", ".sh", ".bash", ".zsh", ".sql", ".csv", ".log", ".html",
    ".htm", ".xml", ".css", ".vue", ".svelte", ".java", ".go", ".rs", ".c",
    ".h", ".cpp", ".hpp", ".rb", ".php",
}


def read_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("pypdf is required for PDF ingestion") from exc
        reader = PdfReader(str(path))
        return "\n\n".join((page.extract_text() or "") for page in reader.pages)
    raw = path.read_bytes()
    for enc in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _split_long(text: str, max_chars: int, overlap: int) -> list[str]:
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []
    out: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        if end < len(text):
            cut = max(text.rfind("\n", start, end), text.rfind("。", start, end),
                      text.rfind(". ", start, end))
            if cut > start + max_chars // 2:
                end = cut + 1
        chunk = text[start:end].strip()
        if chunk:
            out.append(chunk)
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return out


def chunk_text(text: str, max_chars: int = 900, overlap: int = 100) -> list[dict[str, Any]]:
    """Split by markdown headings and paragraphs; keep code fences intact when small."""
    text = textutil.clean_text(text)
    if not text:
        return []
    chunks: list[dict[str, Any]] = []
    heading = ""
    heading_path: list[str] = []
    buf: list[str] = []
    buf_len = 0

    def flush():
        nonlocal buf, buf_len
        body = "\n".join(buf).strip()
        buf, buf_len = [], 0
        if not body:
            return
        prefix = f"{heading}\n" if heading else ""
        for part in _split_long(body, max_chars, overlap):
            chunks.append(
                {
                    "content": textutil.truncate((prefix + part).strip(), max_chars + 200),
                    "heading": heading,
                }
            )

    lines = text.splitlines()
    in_code = False
    for line in lines:
        if line.strip().startswith("```"):
            in_code = not in_code
        m = None if in_code else re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if m:
            flush()
            level = len(m.group(1))
            heading_path = heading_path[: level - 1] + [m.group(2).strip()]
            heading = " / ".join(heading_path)
            continue
        if not in_code and not line.strip():
            if buf_len > max_chars:
                flush()
            else:
                buf.append("")
            continue
        buf.append(line)
        buf_len += len(line) + 1
        if buf_len >= max_chars and not in_code:
            flush()
    flush()
    return chunks


def ingest_file(
    store: MemoryStore,
    path: str | Path,
    scope: str = "global",
    scope_label: str | None = None,
    tags: Iterable[str] | None = None,
    importance: float = 0.55,
    max_chars: int = 900,
) -> dict[str, Any]:
    p = Path(path).expanduser().resolve()
    text = read_text(p)
    if not text.strip():
        return {"file": str(p), "chunks": 0, "added": 0}
    chunks = chunk_text(text, max_chars=max_chars)
    added = 0
    ids: list[int] = []
    base_tags = list(tags or []) + [p.name]
    for i, ch in enumerate(chunks):
        row = store.add_memory(
            content=ch["content"],
            kind="doc",
            scope=scope,
            scope_label=scope_label,
            summary=textutil.truncate((ch["heading"] + " · " if ch["heading"] else "") + p.name, 120),
            tags=base_tags,
            source={"path": str(p), "chunk": i, "total_chunks": len(chunks)},
            importance=importance,
            dedupe=True,
            dedupe_sim=0.98,
            extra={"title": p.stem, "heading": ch["heading"], "mtime": p.stat().st_mtime},
        )
        ids.append(row["id"])
        if not row.get("duplicate"):
            added += 1
    store.conn.execute(
        "INSERT INTO activity(kind, detail_json, created_at) VALUES('doc_ingested', ?, ?)",
        (
            __import__("json").dumps(
                {"path": str(p), "chunks": len(chunks), "added": added}, ensure_ascii=False
            ),
            __import__("time").time_ns() // 1_000_000,
        ),
    )
    store.conn.commit()
    return {"file": str(p), "chunks": len(chunks), "added": added, "ids": ids}


def ingest_path(
    store: MemoryStore,
    path: str | Path,
    scope: str = "global",
    scope_label: str | None = None,
    tags: Iterable[str] | None = None,
    max_files: int = 500,
    max_chars: int = 900,
) -> dict[str, Any]:
    p = Path(path).expanduser().resolve()
    files: list[Path] = []
    if p.is_dir():
        for root, dirs, names in os.walk(p):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__", "venv", ".git")]
            for name in names:
                fp = Path(root) / name
                if fp.suffix.lower() in TEXT_EXTS or fp.suffix.lower() == ".pdf":
                    files.append(fp)
                if len(files) >= max_files:
                    break
            if len(files) >= max_files:
                break
    elif p.is_file():
        files = [p]
    else:
        raise FileNotFoundError(str(p))
    results = []
    total_chunks = total_added = 0
    for fp in files:
        try:
            r = ingest_file(store, fp, scope=scope, scope_label=scope_label, tags=tags, max_chars=max_chars)
            results.append(r)
            total_chunks += r["chunks"]
            total_added += r["added"]
        except Exception as exc:
            results.append({"file": str(fp), "error": str(exc)})
    return {"files": len(files), "chunks": total_chunks, "added": total_added, "results": results}

