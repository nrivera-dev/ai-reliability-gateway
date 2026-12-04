"""SQLite-persisted hybrid store combining dense vector similarity and BM25 via RRF."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np

from ai_gateway.models import BlockType, DocumentChunk, RetrievalHit
from ai_gateway.retrieval.bm25 import BM25Index
from ai_gateway.retrieval.embeddings import Embedder, LocalHashEmbedder


class HybridStore:
    """Stores parsed DocumentChunks and embeddings in SQLite and serves hybrid RRF queries."""

    def __init__(
        self,
        db_path: Path | str,
        embedder: Embedder | None = None,
        *,
        rrf_k: int = 60,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.embedder: Embedder = embedder or LocalHashEmbedder()
        self.rrf_k = rrf_k
        self._ensure_schema()

        self._chunks: list[DocumentChunk] = []
        self._vectors: np.ndarray = np.zeros((0, 0), dtype=np.float32)
        self._bm25: BM25Index = BM25Index([])
        self._reload_cache()

    def _connect(self) -> closing[sqlite3.Connection]:
        return closing(sqlite3.connect(self.db_path))

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rag_chunks (
                    chunk_id TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    page_start INTEGER NOT NULL,
                    page_end INTEGER NOT NULL,
                    block_type TEXT NOT NULL,
                    section_title TEXT NOT NULL,
                    text TEXT NOT NULL,
                    sku_codes_json TEXT NOT NULL,
                    embedding_blob BLOB NOT NULL,
                    embedding_dim INTEGER NOT NULL
                )
                """
            )
            conn.commit()

    def _reload_cache(self) -> None:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT chunk_id, doc_id, source_name, page_start, page_end,
                       block_type, section_title, text, sku_codes_json,
                       embedding_blob, embedding_dim
                FROM rag_chunks
                ORDER BY chunk_id ASC
                """
            ).fetchall()

        chunks: list[DocumentChunk] = []
        vecs: list[np.ndarray] = []
        for row in rows:
            chunks.append(
                DocumentChunk(
                    chunk_id=row[0],
                    doc_id=row[1],
                    source_name=row[2],
                    page_start=int(row[3]),
                    page_end=int(row[4]),
                    block_type=BlockType(row[5]),
                    section_title=row[6],
                    text=row[7],
                    sku_codes=json.loads(row[8]),
                )
            )
            vec = np.frombuffer(row[9], dtype=np.float32, count=int(row[10])).copy()
            vecs.append(vec)

        self._chunks = chunks
        self._vectors = np.vstack(vecs) if vecs else np.zeros((0, 0), dtype=np.float32)
        self._bm25 = BM25Index([c.text for c in chunks])

    def upsert_chunks(self, chunks: list[DocumentChunk]) -> int:
        """Replace existing chunks for matching `doc_id`s and index embeddings."""
        if not chunks:
            return 0
        doc_ids = sorted({c.doc_id for c in chunks})
        vectors = self.embedder.embed_documents([c.text for c in chunks])

        with self._connect() as conn:
            placeholders = ",".join(["?"] * len(doc_ids))
            conn.execute(f"DELETE FROM rag_chunks WHERE doc_id IN ({placeholders})", doc_ids)
            for chunk, vec in zip(chunks, vectors, strict=True):
                conn.execute(
                    """
                    INSERT INTO rag_chunks (
                        chunk_id, doc_id, source_name, page_start, page_end,
                        block_type, section_title, text, sku_codes_json,
                        embedding_blob, embedding_dim
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chunk.chunk_id,
                        chunk.doc_id,
                        chunk.source_name,
                        chunk.page_start,
                        chunk.page_end,
                        chunk.block_type.value,
                        chunk.section_title,
                        chunk.text,
                        json.dumps(chunk.sku_codes),
                        vec.astype(np.float32).tobytes(),
                        int(vec.shape[0]),
                    ),
                )
            conn.commit()

        self._reload_cache()
        return len(chunks)

    def _vector_rank(self, query: str, top_k: int) -> list[tuple[int, float]]:
        if self._vectors.size == 0:
            return []
        q_vec = self.embedder.embed_query(query)
        if q_vec.shape[0] != self._vectors.shape[1]:
            return []
        sims = self._vectors @ q_vec
        order = np.argsort(-sims)[:top_k]
        return [(int(idx), float(sims[idx])) for idx in order]

    def search(self, query: str, *, top_k: int = 5, mode: str = "hybrid") -> list[RetrievalHit]:
        """Search indexed chunks using `hybrid` (RRF), `vector`, or `bm25` mode."""
        if not self._chunks:
            return []

        pool_k = min(len(self._chunks), max(top_k * 4, 20))
        vec_hits = self._vector_rank(query, pool_k) if mode in ("hybrid", "vector") else []
        bm25_hits = self._bm25.rank(query, pool_k) if mode in ("hybrid", "bm25") else []

        vec_rank_map = {idx: rank + 1 for rank, (idx, _s) in enumerate(vec_hits)}
        bm25_rank_map = {idx: rank + 1 for rank, (idx, _s) in enumerate(bm25_hits)}

        if mode == "vector":
            return [
                RetrievalHit(
                    chunk=self._chunks[idx],
                    score=score,
                    vector_rank=vec_rank_map[idx],
                    retrieval_mode="vector",
                )
                for idx, score in vec_hits[:top_k]
            ]

        if mode == "bm25":
            return [
                RetrievalHit(
                    chunk=self._chunks[idx],
                    score=score,
                    bm25_rank=bm25_rank_map[idx],
                    retrieval_mode="bm25",
                )
                for idx, score in bm25_hits[:top_k]
            ]

        # Reciprocal Rank Fusion (RRF): combines exact SKU/lexical recall + semantic recall
        rrf_scores: dict[int, float] = {}
        for idx, r in vec_rank_map.items():
            rrf_scores[idx] = rrf_scores.get(idx, 0.0) + 1.0 / (self.rrf_k + r)
        for idx, r in bm25_rank_map.items():
            rrf_scores[idx] = rrf_scores.get(idx, 0.0) + 1.0 / (self.rrf_k + r)

        ordered = sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True)[:top_k]
        return [
            RetrievalHit(
                chunk=self._chunks[idx],
                score=round(score, 6),
                bm25_rank=bm25_rank_map.get(idx),
                vector_rank=vec_rank_map.get(idx),
                retrieval_mode="hybrid",
            )
            for idx, score in ordered
        ]

    @property
    def chunk_count(self) -> int:
        return len(self._chunks)
