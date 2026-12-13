from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

from shopbridge.config import Settings
from shopbridge.core.auth import PrincipalClaims


@dataclass(frozen=True)
class MCPToolSpec:
    name: str
    description: str
    required_scope: str
    vendor_target: str
    allow_autonomous_agent: bool
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str | None = None


TOOL_CATALOG: dict[str, MCPToolSpec] = {
    "get_order_migration_status": MCPToolSpec(
        name="get_order_migration_status",
        description="Inspect cross-platform sync state for an order across Legacy SFCC and Shopify Plus.",
        required_scope="mcp:orders:read",
        vendor_target="shopify_plus+legacy_sfcc",
        allow_autonomous_agent=True,
        input_schema={
            "type": "object",
            "properties": {"external_order_id": {"type": "string"}},
            "required": ["external_order_id"],
        },
    ),
    "run_drift_reconciliation": MCPToolSpec(
        name="run_drift_reconciliation",
        description="Execute parity reconciliation across orders and SKUs and export drift to BigQuery.",
        required_scope="mcp:reconciliation:run",
        vendor_target="bigquery+dual_ledger",
        allow_autonomous_agent=True,
        input_schema={"type": "object", "properties": {}},
    ),
    "adjust_shopify_safety_stock": MCPToolSpec(
        name="adjust_shopify_safety_stock",
        description="Apply bounded inventory delta on Shopify Plus subject to blast-radius caps.",
        required_scope="mcp:inventory:adjust",
        vendor_target="shopify_plus",
        allow_autonomous_agent=True,
        input_schema={
            "type": "object",
            "properties": {
                "sku": {"type": "string"},
                "delta": {"type": "integer"},
                "location_code": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["sku", "delta", "reason"],
        },
    ),
    "replay_dlq_order": MCPToolSpec(
        name="replay_dlq_order",
        description="Validate (dry_run) or replay a dead-lettered order event through the cutover router.",
        required_scope="mcp:dlq:replay",
        vendor_target="cutover_router",
        allow_autonomous_agent=True,
        input_schema={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "dry_run": {"type": "boolean"},
            },
            "required": ["event_id"],
        },
    ),
    "trigger_cutover_rollback": MCPToolSpec(
        name="trigger_cutover_rollback",
        description="High-risk production cutover rollback to Legacy SFCC (requires human operator).",
        required_scope="mcp:cutover:rollback",
        vendor_target="cutover_control_plane",
        allow_autonomous_agent=False,
        input_schema={
            "type": "object",
            "properties": {
                "incident_ticket": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["incident_ticket", "reason"],
        },
    ),
}


class MCPPolicyEngine:
    """Zero-Trust Policy Enforcement Point (PEP) for AI agent tool discovery and execution."""

    def __init__(self, settings: Settings) -> None:
        self._max_inventory_delta = settings.mcp_max_inventory_delta
        self._rate_limit_per_min = settings.mcp_rate_limit_per_minute
        self._lock = threading.Lock()
        self._call_timestamps: dict[str, list[float]] = {}

    def visible_tools_for(self, principal: PrincipalClaims) -> list[MCPToolSpec]:
        visible: list[MCPToolSpec] = []
        for spec in TOOL_CATALOG.values():
            if not principal.has_scope(spec.required_scope):
                continue
            if principal.client_type == "ai_agent" and not spec.allow_autonomous_agent:
                continue
            visible.append(spec)
        return visible

    def _check_rate_limit(self, subject: str) -> bool:
        now = time.monotonic()
        cutoff = now - 60.0
        with self._lock:
            history = [ts for ts in self._call_timestamps.get(subject, []) if ts >= cutoff]
            if len(history) >= self._rate_limit_per_min:
                self._call_timestamps[subject] = history
                return False
            history.append(now)
            self._call_timestamps[subject] = history
            return True

    def evaluate(
        self,
        *,
        principal: PrincipalClaims,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> tuple[MCPToolSpec | None, PolicyDecision]:
        spec = TOOL_CATALOG.get(tool_name)
        if spec is None:
            return None, PolicyDecision(False, f"Unknown MCP tool '{tool_name}'.")

        if not self._check_rate_limit(principal.subject):
            return spec, PolicyDecision(
                False,
                f"Agent rate quota exceeded ({self._rate_limit_per_min} calls/min).",
            )

        if not principal.has_scope(spec.required_scope):
            return spec, PolicyDecision(
                False,
                f"Missing required OAuth2 scope '{spec.required_scope}'.",
            )

        if principal.client_type == "ai_agent" and not spec.allow_autonomous_agent:
            return spec, PolicyDecision(
                False,
                f"Tool '{tool_name}' is restricted from autonomous AI agents (human operator required).",
            )

        if tool_name == "adjust_shopify_safety_stock":
            delta = arguments.get("delta")
            if not isinstance(delta, int) or abs(delta) > self._max_inventory_delta:
                return spec, PolicyDecision(
                    False,
                    f"Inventory delta '{delta}' exceeds MCP blast-radius cap (+/-{self._max_inventory_delta}).",
                )

        return spec, PolicyDecision(True, None)
