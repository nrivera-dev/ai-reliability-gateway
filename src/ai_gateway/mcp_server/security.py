"""Private MCP security enforcement: token auth, sliding-window rate limits, read-only SQL, HITL staging."""

from __future__ import annotations

import hmac
import re
import sqlite3
import time
import uuid
from collections import defaultdict, deque
from contextlib import closing
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from ai_gateway.models import ApprovalDecisionResponse, PendingApprovalAction

SKU_SAFE_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{2,39}$")
ORDER_ID_SAFE_RE = re.compile(r"^OC-\d{4}-\d{1,8}$")
SQL_INJECTION_CUE_RE = re.compile(
    r"(;|--|\b(drop|delete|update|insert|alter|union|attach|pragma|exec)\b)",
    re.IGNORECASE,
)


class MCPSecurityError(Exception):
    """Base exception for MCP policy rejections."""


class MCPUnauthorizedError(MCPSecurityError):
    """Raised when the caller token does not match the configured secret."""


class MCPRateLimitError(MCPSecurityError):
    """Raised when a session exceeds the per-minute tool call quota."""


class MCPInvalidInputError(MCPSecurityError):
    """Raised when tool arguments fail Pydantic validation or contain SQL injection cues."""


class LookupProductArgs(BaseModel):
    """Strict input contract for `lookup_product_by_sku`."""

    sku: str = Field(min_length=3, max_length=40)


class GetOrderArgs(BaseModel):
    """Strict input contract for `get_purchase_order`."""

    order_id: str = Field(min_length=6, max_length=20)


class LowStockArgs(BaseModel):
    """Strict input contract for `list_low_stock_products`."""

    max_stock: int = Field(default=30, ge=0, le=1000)


class ProposeDispatchArgs(BaseModel):
    """Strict input contract for staging a dispatch note requiring HITL approval."""

    order_id: str = Field(min_length=6, max_length=20)
    note: str = Field(min_length=3, max_length=240)


class B2BMCPToolbox:
    """Enforces authentication, rate limiting, read-only SQLite access, and HITL staging."""

    def __init__(
        self,
        *,
        db_path: Path | str,
        auth_token: str,
        rate_limit_per_minute: int = 10,
    ) -> None:
        self.db_path = Path(db_path)
        self._auth_token = auth_token
        self.rate_limit_per_minute = rate_limit_per_minute
        self._calls_by_session: dict[str, deque[float]] = defaultdict(deque)
        self._ensure_approval_schema()

    def _connect_rw(self) -> closing[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        return closing(sqlite3.connect(self.db_path))

    def _connect_ro(self) -> closing[sqlite3.Connection]:
        if not self.db_path.exists():
            raise FileNotFoundError(f"Business database not found: {self.db_path}")
        uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
        return closing(sqlite3.connect(uri, uri=True))

    def _ensure_approval_schema(self) -> None:
        with self._connect_rw() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS approval_requests (
                    approval_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    proposed_action TEXT NOT NULL,
                    note TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reviewer TEXT,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    def _authorize_and_throttle(self, auth_token: str, session_id: str) -> None:
        if not auth_token or not hmac.compare_digest(auth_token, self._auth_token):
            raise MCPUnauthorizedError("Invalid or missing MCP bearer token.")

        now = time.monotonic()
        bucket = self._calls_by_session[session_id]
        while bucket and (now - bucket[0]) > 60.0:
            bucket.popleft()
        if len(bucket) >= self.rate_limit_per_minute:
            raise MCPRateLimitError(
                f"Rate limit exceeded for session '{session_id}' ({self.rate_limit_per_minute}/min)."
            )
        bucket.append(now)

    @staticmethod
    def _reject_injection_cues(value: str, field_name: str) -> None:
        if SQL_INJECTION_CUE_RE.search(value):
            raise MCPInvalidInputError(
                f"Blocked potentially unsafe SQL/injection characters in '{field_name}'."
            )

    def lookup_product_by_sku(
        self,
        *,
        sku: str,
        auth_token: str,
        session_id: str = "default",
    ) -> dict[str, Any]:
        """Read-only parameterized product lookup by validated SKU."""
        self._authorize_and_throttle(auth_token, session_id)
        try:
            args = LookupProductArgs(sku=sku.strip().upper())
        except ValidationError as exc:
            raise MCPInvalidInputError(str(exc)) from exc
        self._reject_injection_cues(args.sku, "sku")
        if not SKU_SAFE_RE.match(args.sku):
            raise MCPInvalidInputError(f"Invalid SKU format: {args.sku!r}")

        with self._connect_ro() as conn:
            row = conn.execute(
                """
                SELECT sku, name, unit, unit_price_cop, stock_qty, requires_cert
                FROM products
                WHERE sku = ?
                """,
                (args.sku,),
            ).fetchone()

        if not row:
            return {"found": False, "sku": args.sku}
        return {
            "found": True,
            "sku": row[0],
            "name": row[1],
            "unit": row[2],
            "unit_price_cop": int(row[3]),
            "stock_qty": int(row[4]),
            "requires_cert": row[5],
        }

    def get_purchase_order(
        self,
        *,
        order_id: str,
        auth_token: str,
        session_id: str = "default",
    ) -> dict[str, Any]:
        """Read-only parameterized lookup of purchase order status and terms."""
        self._authorize_and_throttle(auth_token, session_id)
        try:
            args = GetOrderArgs(order_id=order_id.strip().upper())
        except ValidationError as exc:
            raise MCPInvalidInputError(str(exc)) from exc
        self._reject_injection_cues(args.order_id, "order_id")
        if not ORDER_ID_SAFE_RE.match(args.order_id):
            raise MCPInvalidInputError(f"Invalid order_id format: {args.order_id!r}")

        with self._connect_ro() as conn:
            row = conn.execute(
                """
                SELECT order_id, customer_name, status, payment_terms_days, delivery_address
                FROM purchase_orders
                WHERE order_id = ?
                """,
                (args.order_id,),
            ).fetchone()

        if not row:
            return {"found": False, "order_id": args.order_id}
        return {
            "found": True,
            "order_id": row[0],
            "customer_name": row[1],
            "status": row[2],
            "payment_terms_days": int(row[3]),
            "delivery_address": row[4],
        }

    def list_low_stock_products(
        self,
        *,
        max_stock: int = 30,
        auth_token: str,
        session_id: str = "default",
    ) -> dict[str, Any]:
        """Read-only bounded inventory query returning SKUs below `max_stock`."""
        self._authorize_and_throttle(auth_token, session_id)
        try:
            args = LowStockArgs(max_stock=max_stock)
        except ValidationError as exc:
            raise MCPInvalidInputError(str(exc)) from exc

        with self._connect_ro() as conn:
            rows = conn.execute(
                """
                SELECT sku, name, unit, stock_qty, requires_cert
                FROM products
                WHERE stock_qty <= ?
                ORDER BY stock_qty ASC
                LIMIT 25
                """,
                (args.max_stock,),
            ).fetchall()

        return {
            "max_stock": args.max_stock,
            "items": [
                {
                    "sku": r[0],
                    "name": r[1],
                    "unit": r[2],
                    "stock_qty": int(r[3]),
                    "requires_cert": r[4],
                }
                for r in rows
            ],
        }

    def propose_order_dispatch_note(
        self,
        *,
        order_id: str,
        note: str,
        auth_token: str,
        session_id: str = "default",
    ) -> PendingApprovalAction:
        """Stage a sensitive order dispatch/update proposal WITHOUT mutating business orders."""
        self._authorize_and_throttle(auth_token, session_id)
        try:
            args = ProposeDispatchArgs(order_id=order_id.strip().upper(), note=note.strip())
        except ValidationError as exc:
            raise MCPInvalidInputError(str(exc)) from exc
        self._reject_injection_cues(args.order_id, "order_id")
        self._reject_injection_cues(args.note, "note")
        if not ORDER_ID_SAFE_RE.match(args.order_id):
            raise MCPInvalidInputError(f"Invalid order_id format: {args.order_id!r}")

        approval_id = f"APR-{uuid.uuid4().hex[:10].upper()}"
        action = PendingApprovalAction(
            approval_id=approval_id,
            order_id=args.order_id,
            proposed_action="UPDATE_ORDER_DISPATCH",
            note=args.note,
            status="PENDING",
        )
        with self._connect_rw() as conn:
            conn.execute(
                """
                INSERT INTO approval_requests (
                    approval_id, order_id, proposed_action, note, status, reviewer, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    action.approval_id,
                    action.order_id,
                    action.proposed_action,
                    action.note,
                    action.status,
                    None,
                    time.time(),
                ),
            )
            conn.commit()
        return action

    def record_human_decision(
        self,
        *,
        approval_id: str,
        approved: bool,
        reviewer: str,
    ) -> ApprovalDecisionResponse:
        """Persist human sign-off on a staged HITL proposal."""
        new_status = "APPROVED" if approved else "REJECTED"
        with self._connect_rw() as conn:
            row = conn.execute(
                "SELECT order_id FROM approval_requests WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            if not row:
                raise KeyError(f"Approval request not found: {approval_id}")
            conn.execute(
                "UPDATE approval_requests SET status = ?, reviewer = ? WHERE approval_id = ?",
                (new_status, reviewer, approval_id),
            )
            conn.commit()
        return ApprovalDecisionResponse(
            approval_id=approval_id,
            order_id=row[0],
            status=new_status,
            reviewer=reviewer,
        )
