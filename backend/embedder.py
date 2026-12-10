"""Turning an email into a vector, on this computer.

The model (bge-small, 384 numbers per email) runs locally through fastembed (ONNX, no PyTorch), so no email text
leaves the machine to be embedded. Vectors are stored as plain BLOBs of float32 and compared with cosine similarity
in numpy: at a few thousand emails that takes a few milliseconds and needs no database extension.
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
from pathlib import Path

import numpy as np

from . import config


def email_text(subject: str, body: str) -> str:
    """What is embedded for one email: its subject and the start of its body."""
    return f"{(subject or '').strip()}\n{(body or '').strip()}"[: config.EMBED_CHARS]


def pack(vector: np.ndarray) -> bytes:
    return np.asarray(vector, dtype="<f4").tobytes()


def unpack(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype="<f4")


def _normalise(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (m / norms).astype("float32")


class FastEmbedder:
    """bge-small through fastembed. Loaded on first use (about 70 MB on disk, kept in the app's data folder)."""

    def __init__(self) -> None:
        self.name = config.EMBED_MODEL
        self.dim = config.EMBED_DIM
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding
                from . import model_setup
                bundled = config.app_dir() / "models"          # the one-file build ships the model here
                cache = bundled if bundled.exists() else config.data_dir() / "models"
                present, _ = model_setup.embedding_present()
                if not present and not model_setup.allowed.is_set():
                    raise RuntimeError("the local embedding model is not on this computer yet; approve its download "
                                       "(about 67 MB, once) on the Setup tab")
                # never downloads unless a person approved it (model_setup.download)
                self._model = TextEmbedding(self.name, cache_dir=str(cache),
                                            local_files_only=bundled.exists() or not model_setup.allowed.is_set())
            return self._model

    def embed(self, texts: list[str]) -> np.ndarray:
        model = self._load()
        with self._lock:  # one embedding job at a time; the model already uses every core
            vectors = np.array(list(model.embed(texts, batch_size=32)), dtype="float32")
        return _normalise(vectors.reshape(len(texts), -1))


class HashEmbedder:
    """TEST ONLY. A bag-of-words vector made by hashing words, for machines where the real model cannot be
    downloaded (the build sandbox). Selected with EMAIL_ASSISTANT_EMBEDDER=hash; the model name it writes to the
    database says so, and vectors made by it are never mixed with real ones (search checks the model name)."""

    name = "test-hash-384 (not a real embedding model)"
    dim = config.EMBED_DIM

    def embed(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype="float32")
        for i, text in enumerate(texts):
            for word in re.findall(r"[a-z0-9]{3,}", text.lower()):
                h = int.from_bytes(hashlib.blake2b(word.encode(), digest_size=8).digest(), "little")
                out[i, h % self.dim] += 1.0 if (h >> 63) else -1.0
        return _normalise(out)


_embedder = None
_embedder_lock = threading.Lock()


def get():
    global _embedder
    with _embedder_lock:
        if _embedder is None:
            _embedder = HashEmbedder() if os.environ.get("EMAIL_ASSISTANT_EMBEDDER") == "hash" else FastEmbedder()
        return _embedder


def check() -> tuple[bool, str]:
    """For the Setup tab's Test button."""
    try:
        e = get()
        v = e.embed(["Can we move the meeting to Tuesday?", "Could we reschedule our call to next week?",
                     "Invoice 2291 is still unpaid."])
    except Exception as exc:
        return False, (f"The local embedding model could not load: {exc}. Press Download on the Setup tab to fetch it "
                       f"once (about 67 MB) to {Path(config.data_dir() / 'models')}; after that no internet is needed.")
    close, far = float(v[0] @ v[1]), float(v[0] @ v[2])
    if isinstance(e, HashEmbedder):
        return False, "A TEST embedder is active (EMAIL_ASSISTANT_EMBEDDER=hash), not the real model."
    if v.shape[1] != e.dim or not close > far:
        return False, f"The model loaded but gave unexpected vectors (size {v.shape[1]}, {close:.2f} vs {far:.2f})."
    return True, (f"{e.name} runs on this computer: {e.dim} numbers per email. Two emails about moving a meeting "
                  f"score {close:.2f}; a meeting email and an invoice email score {far:.2f}.")
