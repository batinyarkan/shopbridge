from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from shopbridge.core.storage import LedgerStorage
from shopbridge.domain.models import utc_now_iso
from shopbridge.mcp.redaction import sanitize_audit_args


def _compute_entry_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class MCPAuditLedger:
    """Tamper-evident SHA-256 hash-chained audit trail for all AI agent MCP tool invocations."""

    def __init__(self, storage: LedgerStorage) -> None:
        self._storage = storage

    def record(
        self,
        *,
        agent_subject: str,
        delegated_by: str | None,
        tool_name: str,
        arguments: dict[str, Any],
        decision: str,
        denial_reason: str | None,
        vendor_target: str,
    ) -> dict[str, Any]:
        audit_id = f"mcp-aud-{uuid.uuid4().hex[:12]}"
        recorded_at = utc_now_iso()
        sanitized = sanitize_audit_args(arguments)
        prev_hash = self._storage.get_latest_mcp_audit_hash()

        hash_material = {
            "audit_id": audit_id,
            "agent_subject": agent_subject,
            "delegated_by": delegated_by,
            "tool_name": tool_name,
            "sanitized_args": sanitized,
            "decision": decision,
            "denial_reason": denial_reason,
            "vendor_target": vendor_target,
            "prev_hash": prev_hash,
            "recorded_at": recorded_at,
        }
        entry_hash = _compute_entry_hash(hash_material)
        entry = {**hash_material, "entry_hash": entry_hash}
        self._storage.append_mcp_audit_entry(entry)
        return entry

    def verify_chain_integrity(self) -> dict[str, Any]:
        entries = self._storage.list_mcp_audit_entries(limit=10000)
        expected_prev = "GENESIS"
        for idx, item in enumerate(entries):
            if item["prev_hash"] != expected_prev:
                return {
                    "valid": False,
                    "checked_entries": idx + 1,
                    "broken_at_audit_id": item["audit_id"],
                    "reason": "prev_hash link mismatch",
                }
            recomputed = _compute_entry_hash(
                {
                    "audit_id": item["audit_id"],
                    "agent_subject": item["agent_subject"],
                    "delegated_by": item["delegated_by"],
                    "tool_name": item["tool_name"],
                    "sanitized_args": item["sanitized_args"],
                    "decision": item["decision"],
                    "denial_reason": item["denial_reason"],
                    "vendor_target": item["vendor_target"],
                    "prev_hash": item["prev_hash"],
                    "recorded_at": item["recorded_at"],
                }
            )
            if recomputed != item["entry_hash"]:
                return {
                    "valid": False,
                    "checked_entries": idx + 1,
                    "broken_at_audit_id": item["audit_id"],
                    "reason": "entry_hash digest mismatch",
                }
            expected_prev = item["entry_hash"]

        return {
            "valid": True,
            "checked_entries": len(entries),
            "head_hash": expected_prev,
        }
