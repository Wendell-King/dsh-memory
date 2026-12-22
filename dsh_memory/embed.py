"""Local embedding models. bge-m3 int8 via ONNX Runtime; a tiny hashing model
exists only so tests and bootstrap flows can run without model weights."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

import numpy as np

from . import config


class OnnxEmbedder:
    name = "bge-m3-int8"
    dim = 1024

    def __init__(
        self,
        model_dir: str | Path | None = None,
        max_length: int = 1024,
        threads: int = 4,
    ):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        base = Path(model_dir or config.bge_dir())
        self.model_dir = base
        self.max_length = max_length
        model_file = next(
            (p for p in (base / "onnx" / "model_int8.onnx", base / "model.onnx") if p.exists()),
            None,
        )
        tokenizer_file = base / "tokenizer.json"
        if model_file is None or not tokenizer_file.exists():
            raise FileNotFoundError(
                f"bge-m3 ONNX model not found under {base}; run scripts/download_models.py"
            )
        self.tok = Tokenizer.from_file(str(tokenizer_file))
        self.tok.enable_truncation(max_length=max_length)
        self.tok.enable_padding(pad_id=0)
        so = ort.SessionOptions()
        so.intra_op_num_threads = max(1, int(threads))
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        so.log_severity_level = 3
        self.session = ort.InferenceSession(
            str(model_file), sess_options=so, providers=["CPUExecutionProvider"]
        )
        self.input_names = {i.name for i in self.session.get_inputs()}
        self.output_name = next(
            (
                o.name
                for o in self.session.get_outputs()
                if o.name in ("sentence_embedding", "last_hidden_state", "token_embeddings")
            ),
            self.session.get_outputs()[0].name,
        )
        self._batch = 8

    def encode(self, texts: list[str], is_query: bool = False) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        out_parts: list[np.ndarray] = []
        for i in range(0, len(texts), self._batch):
            batch = [t if t.strip() else " " for t in texts[i : i + self._batch]]
            encs = self.tok.encode_batch(batch)
            ids = np.array([e.ids for e in encs], dtype=np.int64)
            mask = np.array([e.attention_mask for e in encs], dtype=np.int64)
            feed = {}
            if "input_ids" in self.input_names:
                feed["input_ids"] = ids
            if "attention_mask" in self.input_names:
                feed["attention_mask"] = mask
            if "token_type_ids" in self.input_names:
                feed["token_type_ids"] = np.zeros_like(ids)
            arr = np.asarray(self.session.run([self.output_name], feed)[0])
            if arr.ndim == 3:
                # BGE family dense embeddings are the [CLS] representation.
                vecs = arr[:, 0, :]
            elif arr.ndim == 2:
                vecs = arr
            else:
                raise ValueError(f"unexpected embedding shape {arr.shape}")
            out_parts.append(vecs.astype(np.float32))
        out = np.vstack(out_parts)
        norms = np.linalg.norm(out, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (out / norms).astype(np.float32)

    def encode_one(self, text: str, is_query: bool = False) -> np.ndarray:
        return self.encode([text], is_query=is_query)[0]


class HashingEmbedder:
    """Deterministic char n-gram hashing embedder for tests only."""

    name = "hash-256"
    dim = 256

    def encode(self, texts: list[str], is_query: bool = False) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            s = re.sub(r"\s+", " ", (text or "").lower()).strip()
            grams: list[str] = []
            if s:
                grams.extend(s[i : i + 2] for i in range(max(0, len(s) - 1)))
                grams.extend(re.findall(r"[a-z0-9_]{2,}", s))
                grams.extend(re.findall(r"[\u4e00-\u9fff]", s))
            for g in grams or ["∅"]:
                h = hashlib.md5(g.encode("utf-8")).digest()
                idx = int.from_bytes(h[:4], "little") % self.dim
                sign = 1.0 if h[4] & 1 else -1.0
                out[row, idx] += sign
            n = np.linalg.norm(out[row])
            if n:
                out[row] /= n
        return out

    def encode_one(self, text: str, is_query: bool = False) -> np.ndarray:
        return self.encode([text], is_query=is_query)[0]


_cached: dict[str, object] = {}


def get_embedder(force_hash: bool | None = None):
    """Return a process-cached embedder. DSH_MEMORY_EMBED=hash uses hashing."""
    mode = "hash" if force_hash else config.embed_mode()
    if mode in _cached:
        return _cached[mode]
    if mode == "hash":
        emb = HashingEmbedder()
    else:
        emb = OnnxEmbedder()
    _cached[mode] = emb
    return emb


def vec_to_blob(vec: np.ndarray) -> bytes:
    return np.asarray(vec, dtype=np.float32).tobytes()


def blob_to_vec(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)

