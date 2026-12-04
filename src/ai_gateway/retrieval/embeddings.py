"""Pluggable embedding backends: zero-cost local deterministic + Gemini API."""

from __future__ import annotations

import hashlib
import re
from typing import Protocol

import numpy as np

WORD_RE = re.compile(r"[a-zA-Z0-9]+")


class Embedder(Protocol):
    """Interface for text embedding providers."""

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        """Return an L2-normalized `(N, D)` float32 array."""

    def embed_query(self, text: str) -> np.ndarray:
        """Return an L2-normalized `(D,)` float32 vector."""


class LocalHashEmbedder:
    """Zero-cost deterministic word-ngram projection embedder for local dev and CI tests."""

    def __init__(self, dim: int = 384) -> None:
        self.dim = dim

    def _encode_one(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim, dtype=np.float32)
        words = WORD_RE.findall(text.lower())
        if not words:
            return vec

        # Focus on broad word semantics + character trigrams (captures conceptual similarity, weaker on rare exact codes)
        features = list(words)
        joined = " ".join(words)
        for i in range(max(0, len(joined) - 3)):
            features.append(joined[i : i + 4])

        for feat in features:
            digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(digest[:4], "little") % self.dim
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            vec[idx] += sign

        norm = float(np.linalg.norm(vec))
        if norm > 0.0:
            vec /= norm
        return vec

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        return np.vstack([self._encode_one(t) for t in texts]).astype(np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        return self._encode_one(text)


class GeminiEmbedder:
    """Embedding backend powered by the official `google-genai` SDK."""

    def __init__(self, api_key: str, model: str = "gemini-embedding-001") -> None:
        from google import genai

        self._client = genai.Client(api_key=api_key)
        self._model = model

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        response = self._client.models.embed_content(model=self._model, contents=texts)
        vectors = [np.asarray(emb.values, dtype=np.float32) for emb in response.embeddings]
        mat = np.vstack(vectors)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms = np.where(norms > 0, norms, 1.0)
        return (mat / norms).astype(np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        return self.embed_documents([text])[0]


def build_embedder(backend: str, api_key: str = "", model: str = "gemini-embedding-001") -> Embedder:
    """Create the configured embedder, falling back cleanly to local if no API key exists."""
    if backend == "gemini" and api_key and api_key != "your_gemini_api_key_here":
        return GeminiEmbedder(api_key=api_key, model=model)
    return LocalHashEmbedder()
