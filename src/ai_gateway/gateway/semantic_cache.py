"""SQLite-persisted semantic cache using cosine similarity over normalized query embeddings."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from ai_gateway.retrieval.embeddings import Embedder, LocalHashEmbedder


@dataclass(frozen=True)
class CacheLookupResult:
    """Outcome of checking the semantic cache for an incoming query."""

    hit: bool
    similarity: float
    matched_query: str | None = None
    payload: dict[str, Any] | None = None
    original_model: str | None = None
    saved_usd: float = 0.0
    lookup_ms: float = 0.0


class SemanticCache:
    """Persistent vector-similarity cache avoiding redundant LLM calls."""

    def __init__(
        self,
        db_path: Path | str,
        embedder: Embedder | None = None,
        *,
        threshold: float = 0.90,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.embedder: Embedder = embedder or LocalHashEmbedder()
        self.threshold = threshold
        self._ensure_schema()
        self._entries: list[tuple[str, np.ndarray, dict[str, Any], str, float]] = []
        self._vectors: np.ndarray = np.zeros((0, 0), dtype=np.float32)
        self._reload()

    def _connect(self) -> closing[sqlite3.Connection]:
        return closing(sqlite3.connect(self.db_path))

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS semantic_cache (
                    query_text TEXT PRIMARY KEY,
                    embedding_blob BLOB NOT NULL,
                    embedding_dim INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    model_used TEXT NOT NULL,
                    baseline_cost_usd REAL NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    def _reload(self) -> None:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT query_text, embedding_blob, embedding_dim,
                       response_json, model_used, baseline_cost_usd
                FROM semantic_cache
                ORDER BY created_at ASC
                """
            ).fetchall()

        entries: list[tuple[str, np.ndarray, dict[str, Any], str, float]] = []
        vecs: list[np.ndarray] = []
        for row in rows:
            vec = np.frombuffer(row[1], dtype=np.float32, count=int(row[2])).copy()
            entries.append((row[0], vec, json.loads(row[3]), row[4], float(row[5])))
            vecs.append(vec)

        self._entries = entries
        self._vectors = np.vstack(vecs) if vecs else np.zeros((0, 0), dtype=np.float32)

    def lookup(self, query: str) -> CacheLookupResult:
        """Return cached response if cosine similarity meets `self.threshold`."""
        t0 = time.perf_counter()
        normalized = " ".join(query.strip().split())
        if not normalized or self._vectors.size == 0:
            return CacheLookupResult(hit=False, similarity=0.0, lookup_ms=0.0)

        q_vec = self.embedder.embed_query(normalized)
        if q_vec.shape[0] != self._vectors.shape[1]:
            return CacheLookupResult(hit=False, similarity=0.0, lookup_ms=0.0)

        sims = self._vectors @ q_vec
        best_idx = int(np.argmax(sims))
        best_sim = float(sims[best_idx])
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        if best_sim >= self.threshold:
            matched_q, _vec, payload, model_used, saved_usd = self._entries[best_idx]
            with self._connect() as conn:
                conn.execute(
                    "UPDATE semantic_cache SET hit_count = hit_count + 1 WHERE query_text = ?",
                    (matched_q,),
                )
                conn.commit()
            return CacheLookupResult(
                hit=True,
                similarity=round(best_sim, 4),
                matched_query=matched_q,
                payload=payload,
                original_model=model_used,
                saved_usd=saved_usd,
                lookup_ms=elapsed_ms,
            )

        return CacheLookupResult(
            hit=False,
            similarity=round(best_sim, 4),
            lookup_ms=elapsed_ms,
        )

    def store(
        self,
        query: str,
        payload: dict[str, Any],
        *,
        model_used: str,
        baseline_cost_usd: float,
    ) -> None:
        """Persist a verified response payload and its query embedding."""
        normalized = " ".join(query.strip().split())
        if not normalized:
            return
        vec = self.embedder.embed_query(normalized).astype(np.float32)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO semantic_cache (
                    query_text, embedding_blob, embedding_dim,
                    response_json, model_used, baseline_cost_usd, hit_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    normalized,
                    vec.tobytes(),
                    int(vec.shape[0]),
                    json.dumps(payload),
                    model_used,
                    float(baseline_cost_usd),
                    time.time(),
                ),
            )
            conn.commit()
        self._reload()

    def stats(self) -> dict[str, Any]:
        """Return persistent hit counts and entry totals."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(hit_count), 0), COALESCE(SUM(hit_count * baseline_cost_usd), 0.0) FROM semantic_cache"
            ).fetchone()
        return {
            "entries": int(row[0]),
            "total_hits": int(row[1]),
            "estimated_usd_saved": round(float(row[2]), 6),
        }
