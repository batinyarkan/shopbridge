from __future__ import annotations

import tempfile
import unittest

from fastapi.testclient import TestClient
from shopbridge.api.app import create_app

from tests.test_idempotency_and_cutover import sample_order_payload
from tests.test_security_and_contracts import make_test_settings


class MCPSecurityGatewayTest(unittest.TestCase):
    def test_mcp_scope_filtering_pii_redaction_blast_radius_and_audit_hash_chain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = make_test_settings(tmp)
            app = create_app(settings)
            with TestClient(app) as client:
                # Seed an order containing customer PII
                writer_token = app.state.container.auth.mint_token(
                    subject="erp-writer",
                    scopes=["orders:write"],
                    client_type="service",
                )
                client.post(
                    "/v1/orders/migrate",
                    headers={
                        "Authorization": f"Bearer {writer_token}",
                        "X-App-Client": "integration-test",
                        "Idempotency-Key": "idem-mcp-ord-900",
                    },
                    json=sample_order_payload("ORD-900"),
                )

                # Mint delegated AI Agent JWT (intentionally even granting rollback scope to test client_type block)
                agent_token = app.state.container.auth.mint_token(
                    subject="agent-ops-copilot",
                    scopes=[
                        "mcp:orders:read",
                        "mcp:inventory:adjust",
                        "mcp:cutover:rollback",
                    ],
                    delegated_by="lead.architect@acme.com",
                    client_type="ai_agent",
                )
                mcp_headers = {
                    "Authorization": f"Bearer {agent_token}",
                    "X-App-Client": "mcp-agent-runtime",
                }

                # 1. tools/list hides high-risk rollback tool from autonomous AI agents
                list_resp = client.post(
                    "/v1/mcp/rpc",
                    headers=mcp_headers,
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                self.assertEqual(list_resp.status_code, 200)
                tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
                self.assertIn("get_order_migration_status", tool_names)
                self.assertIn("adjust_shopify_safety_stock", tool_names)
                self.assertNotIn("trigger_cutover_rollback", tool_names)

                # 2. Reading order status redacts customer PII before entering LLM context
                read_resp = client.post(
                    "/v1/mcp/rpc",
                    headers=mcp_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "get_order_migration_status",
                            "arguments": {"external_order_id": "ORD-900"},
                        },
                    },
                )
                structured = read_resp.json()["result"]["structuredContent"]
                shp_customer = structured["vendors"]["shopify_plus"]["payload"]["customer"]
                self.assertEqual(shp_customer["email"], "a***@example.com")
                self.assertEqual(shp_customer["full_name"], "A***")
                self.assertNotIn("alice.retail@example.com", read_resp.text)

                # 3. Inventory adjustment exceeding blast-radius cap (+/-50) is denied by PEP
                over_cap = client.post(
                    "/v1/mcp/rpc",
                    headers=mcp_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "adjust_shopify_safety_stock",
                            "arguments": {
                                "sku": "SKU-DENIM-001",
                                "delta": 250,
                                "reason": "Hallucinated restock",
                            },
                        },
                    },
                )
                self.assertIn("error", over_cap.json())
                self.assertEqual(over_cap.json()["error"]["code"], -32003)

                # 4. Bounded inventory adjustment within cap succeeds
                within_cap = client.post(
                    "/v1/mcp/rpc",
                    headers=mcp_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "adjust_shopify_safety_stock",
                            "arguments": {
                                "sku": "SKU-BOOTS-042",
                                "delta": 4,
                                "reason": "Reconcile 4-unit warehouse count",
                            },
                        },
                    },
                )
                self.assertIn("result", within_cap.json())
                self.assertEqual(
                    within_cap.json()["result"]["structuredContent"]["available_qty"], 45
                )

                # 5. Direct rollback invocation by AI agent is hard-denied
                rb_attempt = client.post(
                    "/v1/mcp/rpc",
                    headers=mcp_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "trigger_cutover_rollback",
                            "arguments": {
                                "incident_ticket": "INC-FAKE",
                                "reason": "Prompt injected rollback",
                            },
                        },
                    },
                )
                self.assertEqual(rb_attempt.json()["error"]["code"], -32003)

                # 6. Verify cryptographic SHA-256 hash chain across all ALLOW and DENY audit records
                auditor_token = app.state.container.auth.mint_token(
                    subject="secops-auditor",
                    scopes=["mcp:audit:read"],
                    client_type="operator",
                )
                audit_resp = client.get(
                    "/v1/mcp/audit",
                    headers={
                        "Authorization": f"Bearer {auditor_token}",
                        "X-App-Client": "shopbridge-cli",
                    },
                )
                self.assertEqual(audit_resp.status_code, 200)
                audit_body = audit_resp.json()
                self.assertTrue(audit_body["chain_integrity"]["valid"])
                self.assertEqual(audit_body["count"], 4)
                decisions = [e["decision"] for e in audit_body["entries"]]
                self.assertEqual(decisions, ["ALLOW", "DENY", "ALLOW", "DENY"])
