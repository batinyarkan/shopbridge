from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from shopbridge.api.app import create_app

from tests.test_idempotency_and_cutover import sample_order_payload
from tests.test_security_and_contracts import make_test_settings


class ReconciliationAndDLQReplayTest(unittest.TestCase):
    def test_upstream_fault_enqueues_dlq_creates_drift_and_recovers_on_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = make_test_settings(tmp)
            app = create_app(settings)
            with TestClient(app) as client:
                token = app.state.container.auth.mint_token(
                    subject="integration-ops",
                    scopes=["orders:write", "dlq:manage", "reconciliation:run"],
                    client_type="operator",
                )
                headers = {
                    "Authorization": f"Bearer {token}",
                    "X-App-Client": "integration-test",
                }

                # 1. Simulate Shopify GraphQL throttle after Legacy SFCC write commits
                fail_resp = client.post(
                    "/v1/orders/migrate",
                    headers={**headers, "Idempotency-Key": "idem-fault-3003"},
                    json=sample_order_payload("ORD-3003", simulate_failure=True),
                )
                self.assertEqual(fail_resp.status_code, 503)
                problem = fail_resp.json()
                self.assertTrue(problem["retryable"])
                dlq_id = problem["dlq_event_id"]

                # 2. Reconciliation detects MISSING_IN_TARGET for ORD-3003 + seeded SKU-BOOTS-042 drift
                recon1 = client.post("/v1/reconciliation/run", headers=headers)
                self.assertEqual(recon1.status_code, 200)
                report1 = recon1.json()
                categories = {d["entity_key"]: d["category"] for d in report1["drifts"]}
                self.assertEqual(categories.get("ORD-3003"), "MISSING_IN_TARGET")
                self.assertEqual(categories.get("SKU-BOOTS-042"), "INVENTORY_DRIFT")
                self.assertGreaterEqual(report1["bigquery_rows_exported"], 2)
                self.assertTrue(Path(settings.bigquery_export_path).exists())

                # 3. Dry-run replay validates without mutating DLQ status
                dry = client.post(f"/v1/dlq/events/{dlq_id}/replay?dry_run=true", headers=headers)
                self.assertEqual(dry.status_code, 200)
                self.assertEqual(dry.json()["status"], "DRY_RUN_VALIDATED")

                # 4. Live replay heals Shopify Plus target and resolves order parity drift
                live = client.post(f"/v1/dlq/events/{dlq_id}/replay", headers=headers)
                self.assertEqual(live.status_code, 200)
                self.assertEqual(live.json()["status"], "REPLAYED")

                recon2 = client.post("/v1/reconciliation/run", headers=headers)
                remaining_keys = {d["entity_key"] for d in recon2.json()["drifts"]}
                self.assertNotIn("ORD-3003", remaining_keys)
