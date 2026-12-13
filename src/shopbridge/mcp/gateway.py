from __future__ import annotations

import json
from typing import Any

from shopbridge.adapters.shopify_graphql import ShopifyGraphQLAdapter
from shopbridge.core.auth import PrincipalClaims
from shopbridge.core.cutover import CutoverOrchestrator
from shopbridge.core.observability import MetricsRegistry
from shopbridge.core.reconciliation import ReconciliationEngine
from shopbridge.core.replay import ReplayEngine
from shopbridge.core.storage import LedgerStorage
from shopbridge.domain.models import InventoryAdjustRequest, RollbackRequest
from shopbridge.mcp.audit import MCPAuditLedger
from shopbridge.mcp.policy import MCPPolicyEngine
from shopbridge.mcp.redaction import redact_pii


class ScopedMCPGateway:
    """JSON-RPC 2.0 Model Context Protocol (MCP) Gateway wrapping vendor commerce APIs."""

    PROTOCOL_VERSION = "2025-03-26"

    def __init__(
        self,
        *,
        policy: MCPPolicyEngine,
        audit: MCPAuditLedger,
        storage: LedgerStorage,
        shopify: ShopifyGraphQLAdapter,
        cutover: CutoverOrchestrator,
        reconciliation: ReconciliationEngine,
        replay: ReplayEngine,
        metrics: MetricsRegistry,
    ) -> None:
        self._policy = policy
        self._audit = audit
        self._storage = storage
        self._shopify = shopify
        self._cutover = cutover
        self._reconciliation = reconciliation
        self._replay = replay
        self._metrics = metrics

    def handle_rpc(
        self, principal: PrincipalClaims, rpc_request: dict[str, Any]
    ) -> dict[str, Any]:
        rpc_id = rpc_request.get("id")
        method = rpc_request.get("method")
        params = rpc_request.get("params") or {}

        if rpc_request.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return self._error(rpc_id, -32600, "Invalid JSON-RPC 2.0 envelope.")

        if method == "initialize":
            return self._ok(
                rpc_id,
                {
                    "protocolVersion": self.PROTOCOL_VERSION,
                    "serverInfo": {
                        "name": "shopbridge-mcp-gateway",
                        "version": "0.1.0",
                    },
                    "capabilities": {"tools": {"listChanged": False}},
                    "securityContext": {
                        "subject": principal.subject,
                        "delegatedBy": principal.delegated_by,
                        "clientType": principal.client_type,
                        "piiRedactionActive": not principal.has_scope("mcp:pii:unmasked"),
                    },
                },
            )

        if method == "tools/list":
            tools = [
                {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": t.input_schema,
                }
                for t in self._policy.visible_tools_for(principal)
            ]
            return self._ok(rpc_id, {"tools": tools})

        if method == "tools/call":
            tool_name = str(params.get("name", ""))
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                return self._error(rpc_id, -32602, "Tool 'arguments' must be an object.")
            return self._execute_tool_call(rpc_id, principal, tool_name, arguments)

        return self._error(rpc_id, -32601, f"Unsupported MCP method '{method}'.")

    def _execute_tool_call(
        self,
        rpc_id: Any,
        principal: PrincipalClaims,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        spec, decision = self._policy.evaluate(
            principal=principal, tool_name=tool_name, arguments=arguments
        )
        vendor_target = spec.vendor_target if spec else "unmapped"

        audit_entry = self._audit.record(
            agent_subject=principal.subject,
            delegated_by=principal.delegated_by,
            tool_name=tool_name,
            arguments=arguments,
            decision="ALLOW" if decision.allowed else "DENY",
            denial_reason=decision.reason,
            vendor_target=vendor_target,
        )

        if not decision.allowed:
            self._metrics.inc("shopbridge_mcp_policy_denials_total", tool=tool_name)
            return self._error(
                rpc_id,
                -32003,
                f"MCP Policy Denied: {decision.reason}",
                data={"audit_id": audit_entry["audit_id"]},
            )

        self._metrics.inc("shopbridge_mcp_tool_calls_total", tool=tool_name)
        raw_result = self._dispatch_tool(principal, tool_name, arguments)
        final_result = (
            raw_result
            if principal.has_scope("mcp:pii:unmasked")
            else redact_pii(raw_result)
        )

        return self._ok(
            rpc_id,
            {
                "auditId": audit_entry["audit_id"],
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(final_result, sort_keys=True),
                    }
                ],
                "structuredContent": final_result,
                "isError": False,
            },
        )

    def _dispatch_tool(
        self,
        principal: PrincipalClaims,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        if tool_name == "get_order_migration_status":
            ext_id = str(arguments["external_order_id"])
            snapshots = self._storage.get_order_across_vendors(ext_id)
            return {
                "external_order_id": ext_id,
                "active_cutover_phase": self._cutover.current_state().phase.value,
                "vendors": snapshots,
            }

        if tool_name == "run_drift_reconciliation":
            return self._reconciliation.run_parity_check().model_dump()

        if tool_name == "adjust_shopify_safety_stock":
            req = InventoryAdjustRequest(
                sku=str(arguments["sku"]),
                delta=int(arguments["delta"]),
                location_code=str(arguments.get("location_code", "US-EAST-WH1")),
                reason=str(arguments["reason"]),
            )
            return self._shopify.adjust_inventory(
                sku=req.sku,
                delta=req.delta,
                location_code=req.location_code,
            )

        if tool_name == "replay_dlq_order":
            return self._replay.replay_event(
                str(arguments["event_id"]),
                dry_run=bool(arguments.get("dry_run", True)),
            )

        if tool_name == "trigger_cutover_rollback":
            rb = RollbackRequest(
                incident_ticket=str(arguments["incident_ticket"]),
                reason=str(arguments["reason"]),
            )
            return self._cutover.emergency_rollback(rb, actor=principal.subject).model_dump()

        raise RuntimeError(f"Unreachable MCP tool dispatch: {tool_name}")

    @staticmethod
    def _ok(rpc_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": rpc_id, "result": result}

    @staticmethod
    def _error(
        rpc_id: Any, code: int, message: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        err: dict[str, Any] = {"code": code, "message": message}
        if data:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": rpc_id, "error": err}
