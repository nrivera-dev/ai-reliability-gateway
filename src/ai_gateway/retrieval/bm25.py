"""SKU-aware BM25 lexical index for exact part numbers, units, and order IDs."""

from __future__ import annotations

import re

from rank_bm25 import BM25Okapi

TOKEN_RE = re.compile(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*")


def tokenize_sku_aware(text: str) -> list[str]:
    """Tokenize preserving both exact hyphenated codes (e.g. valv-4402-inox) and sub-tokens."""
    tokens: list[str] = []
    for raw in TOKEN_RE.findall(text.lower()):
        tokens.append(raw)
        if "-" in raw:
            tokens.extend(part for part in raw.split("-") if part)
    return tokens


class BM25Index:
    """In-memory BM25Okapi wrapper over indexed DocumentChunk texts."""

    def __init__(self, corpus_texts: list[str]) -> None:
        self._tokenized = [tokenize_sku_aware(t) for t in corpus_texts]
        self._bm25 = BM25Okapi(self._tokenized) if self._tokenized else None

    def rank(self, query: str, top_k: int) -> list[tuple[int, float]]:
        """Return `(doc_index, score)` sorted descending, filtering zero-score items when any hit."""
        if not self._bm25 or not self._tokenized:
            return []
        q_tokens = tokenize_sku_aware(query)
        if not q_tokens:
            return []
        scores = self._bm25.get_scores(q_tokens)
        ranked = sorted(enumerate(scores), key=lambda x: float(x[1]), reverse=True)
        positive = [(idx, float(sc)) for idx, sc in ranked if float(sc) > 0.0]
        return positive[:top_k] if positive else [(idx, float(sc)) for idx, sc in ranked[:top_k]]
