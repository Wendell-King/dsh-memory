"""Paths and runtime settings for the local memory store."""

from __future__ import annotations

import os
from pathlib import Path


def home() -> Path:
    """Data root. Defaults to ~/.dsh/memory; override with DSH_MEMORY_HOME."""
    p = Path(os.environ.get("DSH_MEMORY_HOME", "~/.dsh/memory")).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


def db_path() -> Path:
    return home() / "memory.db"


def models_dir() -> Path:
    return home() / "models"


def socket_path() -> Path:
    return home() / "worker.sock"


def bge_dir() -> Path:
    return Path(
        os.environ.get("DSH_MEMORY_BGE_DIR", str(models_dir() / "bge-m3-onnx"))
    ).expanduser()


def llm_model_path() -> Path:
    override = os.environ.get("DSH_MEMORY_LLM_MODEL")
    if override:
        return Path(override).expanduser()
    fast = models_dir() / "qwen2.5-3b-instruct" / "Qwen2.5-3B-Instruct-Q4_K_M.gguf"
    if fast.exists():
        return fast
    return models_dir() / "qwen3-4b-instruct-2507" / "Qwen3-4B-Instruct-2507-Q4_K_M.gguf"


def embed_mode() -> str:
    """'onnx' (default, bge-m3) or 'hash' (deterministic, tests only)."""
    return os.environ.get("DSH_MEMORY_EMBED", "onnx").strip().lower()


def llm_enabled() -> bool:
    return os.environ.get("DSH_MEMORY_LLM", "1") not in ("0", "false", "off")


# Defaults persisted in the meta table on first use.
DEFAULT_SETTINGS: dict[str, str] = {
    "inject_budget_tokens": "450",
    "inject_max_tokens": "600",
    "inject_ratio": "0.08",
    "inject_top_k": "5",
    "inject_min_score": "0.45",
    "inject_min_sim": "0.62",
    "inject_voice_enabled": "1",
    "inject_voice_budget_tokens": "160",
    "inject_voice_examples": "3",
    "search_min_relevance": "0.28",
    "search_min_semantic": "0.45",
    "retention_half_life_days": "30",
    "archive_after_days": "14",
    "archive_below_heat": "0.6",
    "dashboard_host": "0.0.0.0",
    "dashboard_port": "3847",
    "dashboard_token": "",
    "llm_enabled": "1",
    "llm_trigger_turns": "8",
    "llm_cpu_max_percent": "60",
    "llm_mem_min_available_mb": "1200",
    "llm_hard_mem_min_mb": "900",
    "llm_check_interval_seconds": "5",
    "llm_max_defer_seconds": "600",
}
