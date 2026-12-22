"""Download the local models used by dsh-memory.

Default: bge-m3 ONNX int8 (embedding) + Qwen2.5-3B-Instruct Q4_K_M (background
distillation). Pass --deep to also fetch Qwen3-4B-Instruct-2507 for optional
slow-but-stronger distillation.

The embedding model and 3B model use hf-mirror first; if that is rate-limited
the 3B model falls back to ModelScope.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

ROOT = Path(os.environ.get("DSH_MEMORY_HOME", "~/.dsh/memory")).expanduser() / "models"
Q3 = ROOT / "qwen2.5-3b-instruct" / "Qwen2.5-3B-Instruct-Q4_K_M.gguf"
Q4 = ROOT / "qwen3-4b-instruct-2507" / "Qwen3-4B-Instruct-2507-Q4_K_M.gguf"


def retry(fn, *args, **kwargs):
    last = None
    for i in range(5):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            last = exc
            print(f"retry {i + 1}: {type(exc).__name__}: {str(exc)[:180]}", flush=True)
            time.sleep(10 * (i + 1))
    raise RuntimeError(f"download failed: {last}")


def fetch_bge():
    from huggingface_hub import snapshot_download

    target = ROOT / "bge-m3-onnx"
    if (target / "onnx" / "model_int8.onnx").exists():
        print("bge-m3 already present", flush=True)
        return
    print("downloading bge-m3 ONNX int8 ...", flush=True)
    retry(
        snapshot_download,
        "onnx-community/bge-m3-ONNX",
        local_dir=str(target),
        allow_patterns=[
            "config.json", "tokenizer.json", "tokenizer_config.json",
            "special_tokens_map.json", "onnx/model_int8.onnx",
        ],
    )
    print("bge-m3 ok", flush=True)


def fetch_qwen3b():
    from huggingface_hub import hf_hub_download

    if Q3.exists() and Q3.stat().st_size > 1_500_000_000:
        print("Qwen2.5-3B already present", flush=True)
        return
    Q3.parent.mkdir(parents=True, exist_ok=True)
    print("downloading Qwen2.5-3B-Instruct Q4_K_M ...", flush=True)
    try:
        retry(
            hf_hub_download,
            "bartowski/Qwen2.5-3B-Instruct-GGUF",
            filename="Qwen2.5-3B-Instruct-Q4_K_M.gguf",
            local_dir=str(Q3.parent),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"hf-mirror failed ({exc}); trying ModelScope", flush=True)
        url = (
            "https://www.modelscope.cn/models/Qwen/Qwen2.5-3B-Instruct-GGUF/resolve/master/"
            "qwen2.5-3b-instruct-q4_k_m.gguf"
        )
        subprocess.run(["curl", "-L", "-C", "-", "-o", str(Q3), url], check=True)
    print("Qwen2.5-3B ok", flush=True)


def fetch_deep():
    from huggingface_hub import hf_hub_download

    if Q4.exists() and Q4.stat().st_size > 1_500_000_000:
        print("Qwen3-4B already present", flush=True)
        return
    Q4.parent.mkdir(parents=True, exist_ok=True)
    print("downloading Qwen3-4B-Instruct-2507 Q4_K_M (optional) ...", flush=True)
    retry(
        hf_hub_download,
        "unsloth/Qwen3-4B-Instruct-2507-GGUF",
        filename="Qwen3-4B-Instruct-2507-Q4_K_M.gguf",
        local_dir=str(Q4.parent),
    )
    print("Qwen3-4B ok", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--deep", action="store_true", help="also download the optional Qwen3-4B model")
    args = ap.parse_args()
    ROOT.mkdir(parents=True, exist_ok=True)
    fetch_bge()
    fetch_qwen3b()
    if args.deep:
        fetch_deep()
    print("ALL DONE", flush=True)


if __name__ == "__main__":
    main()
