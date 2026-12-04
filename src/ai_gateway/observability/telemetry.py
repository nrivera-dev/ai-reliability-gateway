"""Observability layer: OpenTelemetry spans, SQLite trace ledger, and optional Langfuse export."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from opentelemetry import trace

logger = logging.getLogger(__name__)


class TelemetryManager:
    """Records production traces (latency, tokens, cost, cache, model, state) asynchronously."""

    def __init__(
        self,
        *,
        db_path: Path | str,
        release_version: str = "0.4.0",
        langfuse_public_key: str = "",
        langfuse_secret_key: str = "",
        langfuse_host: str = "https://cloud.langfuse.com",
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.release_version = release_version
        self._tracer = trace.get_tracer("ai-reliability-gateway", release_version)
        self._langfuse_client = self._init_langfuse(
            langfuse_public_key, langfuse_secret_key, langfuse_host
        )
        self._ensure_schema()

    @staticmethod
    def _init_langfuse(public_key: str, secret_key: str, host: str) -> Any | None:
        if not (public_key and secret_key):
            return None
        try:
            from langfuse import Langfuse  # type: ignore[import-not-found]

            return Langfuse(public_key=public_key, secret_key=secret_key, host=host)
        except Exception:  # noqa: BLE001 - Langfuse SDK is optional for offline/CI runs
            return None

    def _connect(self) -> closing[sqlite3.Connection]:
        return closing(sqlite3.connect(self.db_path))

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS telemetry_traces (
                    trace_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    model_used TEXT NOT NULL,
                    cache_hit INTEGER NOT NULL,
                    fallback_used INTEGER NOT NULL,
                    final_state TEXT NOT NULL,
                    latency_ms REAL NOT NULL,
                    total_tokens INTEGER NOT NULL,
                    estimated_cost_usd REAL NOT NULL,
                    release_version TEXT NOT NULL,
                    attributes_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    def record_trace(
        self,
        *,
        session_id: str,
        operation: str,
        model_used: str,
        cache_hit: bool,
        fallback_used: bool,
        final_state: str,
        latency_ms: float,
        total_tokens: int,
        estimated_cost_usd: float,
        attributes: dict[str, Any] | None = None,
        timestamp: float | None = None,
    ) -> str:
        """Emit an OpenTelemetry span and persist telemetry asynchronously to SQLite (+ Langfuse if configured)."""
        import time

        trace_id = uuid.uuid4().hex
        ts = timestamp if timestamp is not None else time.time()
        attrs = attributes or {}

        with self._tracer.start_as_current_span(f"gateway.{operation}") as span:
            span.set_attribute("gateway.trace_id", trace_id)
            span.set_attribute("gateway.session_id", session_id)
            span.set_attribute("gen_ai.response.model", model_used)
            span.set_attribute("gateway.cache_hit", cache_hit)
            span.set_attribute("gateway.fallback_used", fallback_used)
            span.set_attribute("gateway.final_state", final_state)
            span.set_attribute("gateway.latency_ms", latency_ms)
            span.set_attribute("gen_ai.usage.total_tokens", total_tokens)
            span.set_attribute("gateway.estimated_cost_usd", estimated_cost_usd)
            span.set_attribute("service.version", self.release_version)

        def _persist() -> None:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO telemetry_traces (
                        trace_id, session_id, operation, model_used, cache_hit,
                        fallback_used, final_state, latency_ms, total_tokens,
                        estimated_cost_usd, release_version, attributes_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trace_id,
                        session_id,
                        operation,
                        model_used,
                        1 if cache_hit else 0,
                        1 if fallback_used else 0,
                        final_state,
                        float(latency_ms),
                        int(total_tokens),
                        float(estimated_cost_usd),
                        self.release_version,
                        json.dumps(attrs, ensure_ascii=True),
                        ts,
                    ),
                )
                conn.commit()
            if self._langfuse_client is not None:
                try:
                    self._langfuse_client.trace(
                        id=trace_id,
                        name=f"gateway.{operation}",
                        session_id=session_id,
                        release=self.release_version,
                        metadata={
                            "model_used": model_used,
                            "cache_hit": cache_hit,
                            "fallback_used": fallback_used,
                            "final_state": final_state,
                            "latency_ms": latency_ms,
                            "total_tokens": total_tokens,
                            "estimated_cost_usd": estimated_cost_usd,
                            **attrs,
                        },
                    )
                except Exception as exc:  # noqa: BLE001 - never break user response on external telemetry error
                    logger.debug("Optional Langfuse export failed: %s", exc)

        # Offload persistence so tracing stays outside critical response path (still fast & deterministic on flush)
        thread = threading.Thread(target=_persist, daemon=True)
        thread.start()
        thread.join(timeout=1.5)
        return trace_id

    def summary(self) -> dict[str, Any]:
        """Compute real p50/p95 latency, cache hit rate, fallback rate, and cost totals."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT latency_ms, total_tokens, estimated_cost_usd, cache_hit, fallback_used
                FROM telemetry_traces
                ORDER BY latency_ms ASC
                """
            ).fetchall()

        if not rows:
            return {
                "total_traces": 0,
                "p50_latency_ms": 0.0,
                "p95_latency_ms": 0.0,
                "total_tokens": 0,
                "total_cost_usd": 0.0,
                "cache_hit_rate": 0.0,
                "fallback_rate": 0.0,
                "langfuse_enabled": self._langfuse_client is not None,
            }

        latencies = [float(r[0]) for r in rows]
        n = len(latencies)
        p50 = latencies[int(0.50 * (n - 1))]
        p95 = latencies[int(0.95 * (n - 1))]
        total_tokens = sum(int(r[1]) for r in rows)
        total_cost = sum(float(r[2]) for r in rows)
        cache_hits = sum(int(r[3]) for r in rows)
        fallbacks = sum(int(r[4]) for r in rows)

        return {
            "total_traces": n,
            "p50_latency_ms": round(p50, 3),
            "p95_latency_ms": round(p95, 3),
            "total_tokens": total_tokens,
            "total_cost_usd": round(total_cost, 8),
            "cache_hit_rate": round(cache_hits / n, 4),
            "fallback_rate": round(fallbacks / n, 4),
            "langfuse_enabled": self._langfuse_client is not None,
        }
