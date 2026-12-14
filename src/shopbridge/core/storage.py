from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from shopbridge.domain.models import CutoverPhase, CutoverState, utc_now_iso


class LedgerStorage:
    """Thread-safe SQLite transactional ledger backing idempotency, DLQ, cutover, and MCP audits.

    Mirrors the production AWS RDS PostgreSQL schema so local runs and tests execute with
    identical ACID transactional guarantees and zero external container prerequisites.
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._bootstrap_schema()

    def _bootstrap_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;

                CREATE TABLE IF NOT EXISTS cutover_config (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    phase TEXT NOT NULL,
                    canary_percentage INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    reason TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS idempotency_records (
                    idempotency_key TEXT PRIMARY KEY,
                    operation TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    response_json TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dlq_events (
                    event_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    failure_reason TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'PENDING_REPLAY',
                    created_at TEXT NOT NULL,
                    last_replayed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS vendor_order_snapshots (
                    vendor TEXT NOT NULL,
                    external_order_id TEXT NOT NULL,
                    vendor_resource_id TEXT NOT NULL,
                    total_cents INTEGER NOT NULL,
                    financial_status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    synced_at TEXT NOT NULL,
                    PRIMARY KEY (vendor, external_order_id)
                );

                CREATE TABLE IF NOT EXISTS vendor_inventory_ledger (
                    vendor TEXT NOT NULL,
                    sku TEXT NOT NULL,
                    available_qty INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (vendor, sku)
                );

                CREATE TABLE IF NOT EXISTS mcp_audit_log (
                    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    audit_id TEXT NOT NULL UNIQUE,
                    agent_subject TEXT NOT NULL,
                    delegated_by TEXT,
                    tool_name TEXT NOT NULL,
                    sanitized_args_json TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    denial_reason TEXT,
                    vendor_target TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                """
            )
            cur = self._conn.execute("SELECT phase FROM cutover_config WHERE singleton_id = 1")
            if cur.fetchone() is None:
                self._conn.execute(
                    """
                    INSERT INTO cutover_config
                        (singleton_id, phase, canary_percentage, updated_at, updated_by, reason)
                    VALUES (1, ?, 0, ?, 'system-bootstrap', 'Default Strangler Fig initial phase')
                    """,
                    (CutoverPhase.DUAL_WRITE_SHADOW.value, utc_now_iso()),
                )
            self._seed_default_inventory()
            self._conn.commit()

    def _seed_default_inventory(self) -> None:
        cur = self._conn.execute("SELECT COUNT(*) AS cnt FROM vendor_inventory_ledger")
        if int(cur.fetchone()["cnt"]) > 0:
            return
        now = utc_now_iso()
        seed_rows = [
            ("legacy_sfcc", "SKU-DENIM-001", 120, now),
            ("shopify_plus", "SKU-DENIM-001", 120, now),
            ("legacy_sfcc", "SKU-BOOTS-042", 45, now),
            ("shopify_plus", "SKU-BOOTS-042", 41, now),  # Intentional 4-unit drift for demo/tests
        ]
        self._conn.executemany(
            """
            INSERT INTO vendor_inventory_ledger (vendor, sku, available_qty, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            seed_rows,
        )

    # --- Cutover State ---
    def get_cutover_state(self) -> CutoverState:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM cutover_config WHERE singleton_id = 1"
            ).fetchone()
            return CutoverState(
                phase=CutoverPhase(row["phase"]),
                canary_percentage=int(row["canary_percentage"]),
                updated_at=row["updated_at"],
                updated_by=row["updated_by"],
                reason=row["reason"],
            )

    def save_cutover_state(self, state: CutoverState) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE cutover_config
                SET phase = ?, canary_percentage = ?, updated_at = ?, updated_by = ?, reason = ?
                WHERE singleton_id = 1
                """,
                (
                    state.phase.value,
                    state.canary_percentage,
                    state.updated_at,
                    state.updated_by,
                    state.reason,
                ),
            )
            self._conn.commit()

    # --- Idempotency ---
    def get_idempotency_record(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM idempotency_records WHERE idempotency_key = ?", (key,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_idempotency_record(
        self,
        *,
        key: str,
        operation: str,
        payload_hash: str,
        status: str,
        response_payload: dict[str, Any] | None = None,
        error_message: str | None = None,
    ) -> None:
        now = utc_now_iso()
        response_json = json.dumps(response_payload) if response_payload is not None else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO idempotency_records (
                    idempotency_key, operation, payload_hash, status,
                    response_json, error_message, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    status = excluded.status,
                    response_json = excluded.response_json,
                    error_message = excluded.error_message,
                    updated_at = excluded.updated_at
                """,
                (key, operation, payload_hash, status, response_json, error_message, now, now),
            )
            self._conn.commit()

    # --- Dead-Letter Queue (DLQ) ---
    def insert_dlq_event(
        self,
        *,
        event_id: str,
        idempotency_key: str,
        operation: str,
        payload: dict[str, Any],
        failure_reason: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO dlq_events (
                    event_id, idempotency_key, operation, payload_json,
                    failure_reason, retry_count, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, 0, 'PENDING_REPLAY', ?)
                """,
                (
                    event_id,
                    idempotency_key,
                    operation,
                    json.dumps(payload),
                    failure_reason,
                    utc_now_iso(),
                ),
            )
            self._conn.commit()

    def get_dlq_event(self, event_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM dlq_events WHERE event_id = ?", (event_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_dlq_events(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM dlq_events WHERE status = ? ORDER BY created_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM dlq_events ORDER BY created_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def update_dlq_status(
        self, event_id: str, *, status: str, increment_retry: bool = True
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            if increment_retry:
                self._conn.execute(
                    """
                    UPDATE dlq_events
                    SET status = ?, retry_count = retry_count + 1, last_replayed_at = ?
                    WHERE event_id = ?
                    """,
                    (status, now, event_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE dlq_events
                    SET status = ?, last_replayed_at = ?
                    WHERE event_id = ?
                    """,
                    (status, now, event_id),
                )
            self._conn.commit()

    # --- Vendor Order & Inventory State ---
    def record_vendor_order(
        self,
        *,
        vendor: str,
        external_order_id: str,
        vendor_resource_id: str,
        total_cents: int,
        financial_status: str,
        payload: dict[str, Any],
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO vendor_order_snapshots (
                    vendor, external_order_id, vendor_resource_id,
                    total_cents, financial_status, payload_json, synced_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(vendor, external_order_id) DO UPDATE SET
                    vendor_resource_id = excluded.vendor_resource_id,
                    total_cents = excluded.total_cents,
                    financial_status = excluded.financial_status,
                    payload_json = excluded.payload_json,
                    synced_at = excluded.synced_at
                """,
                (
                    vendor,
                    external_order_id,
                    vendor_resource_id,
                    total_cents,
                    financial_status,
                    json.dumps(payload),
                    utc_now_iso(),
                ),
            )
            self._conn.commit()

    def get_order_across_vendors(self, external_order_id: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM vendor_order_snapshots WHERE external_order_id = ?",
                (external_order_id,),
            ).fetchall()
            out: dict[str, dict[str, Any]] = {}
            for r in rows:
                d = dict(r)
                d["payload"] = json.loads(d.pop("payload_json"))
                out[d["vendor"]] = d
            return out

    def list_all_vendor_orders(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Returns {external_order_id: {vendor: row_dict}}."""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM vendor_order_snapshots").fetchall()
            grouped: dict[str, dict[str, dict[str, Any]]] = {}
            for r in rows:
                d = dict(r)
                grouped.setdefault(d["external_order_id"], {})[d["vendor"]] = d
            return grouped

    def adjust_vendor_inventory(self, vendor: str, sku: str, delta: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT available_qty FROM vendor_inventory_ledger WHERE vendor = ? AND sku = ?",
                (vendor, sku),
            ).fetchone()
            current = int(row["available_qty"]) if row else 0
            new_qty = max(0, current + delta)
            self._conn.execute(
                """
                INSERT INTO vendor_inventory_ledger (vendor, sku, available_qty, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(vendor, sku) DO UPDATE SET
                    available_qty = excluded.available_qty,
                    updated_at = excluded.updated_at
                """,
                (vendor, sku, new_qty, utc_now_iso()),
            )
            self._conn.commit()
            return new_qty

    def list_all_inventory(self) -> dict[str, dict[str, int]]:
        """Returns {sku: {vendor: available_qty}}."""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM vendor_inventory_ledger").fetchall()
            grouped: dict[str, dict[str, int]] = {}
            for r in rows:
                grouped.setdefault(r["sku"], {})[r["vendor"]] = int(r["available_qty"])
            return grouped

    # --- Hash-Chained MCP Audit Ledger ---
    def get_latest_mcp_audit_hash(self) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT entry_hash FROM mcp_audit_log ORDER BY seq_id DESC LIMIT 1"
            ).fetchone()
            return str(row["entry_hash"]) if row else "GENESIS"

    def append_mcp_audit_entry(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO mcp_audit_log
                    (audit_id, agent_subject, delegated_by, tool_name, sanitized_args_json,
                     decision, denial_reason, vendor_target, prev_hash, entry_hash, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["audit_id"],
                    entry["agent_subject"],
                    entry["delegated_by"],
                    entry["tool_name"],
                    json.dumps(entry["sanitized_args"], sort_keys=True),
                    entry["decision"],
                    entry["denial_reason"],
                    entry["vendor_target"],
                    entry["prev_hash"],
                    entry["entry_hash"],
                    entry["recorded_at"],
                ),
            )
            self._conn.commit()

    def list_mcp_audit_entries(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM mcp_audit_log ORDER BY seq_id ASC LIMIT ?", (limit,)
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["sanitized_args"] = json.loads(d.pop("sanitized_args_json"))
                out.append(d)
            return out

    def close(self) -> None:
        with self._lock:
            self._conn.close()
