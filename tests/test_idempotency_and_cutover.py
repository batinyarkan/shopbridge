from __future__ import annotations

import json
import tempfile
import unittest

from fastapi.testclient import TestClient

from shopbridge.api.app import create_app
from shopbridge.core.auth import compute_shopify_hmac_base64
from tests.test_security_and_contracts import make_test_settings


def sample_order_payload(
    order_id: str = "ORD-1001",
    *,
    total_cents: int = 13500,
    simulate_failure: bool = False,
) -> dict:
    return {
        "external_order_id": order_id,
        "currency": "USD",
        "customer": {
            "customer_id": "CUST-88",
            "email": "alice.retail@example.com",
            "full_name": "Alice Mercer",
            "phone": "+1-555-0100",
            "shipping_postal_code": "10001",
            "country_code": "US",
        },
        "items": [
            {"sku": "SKU-DENIM-001", "quantity": 2, "unit_price_cents": 6000},
        ],
        "tax_cents": 1000,
        "shipping_cents": 500,
        "total_cents": total_cents,
        "financial_status": "PAID",
        "source_channel": "erp_backfill",
        "simulate_target_failure": simulate_failure,
    }


class IdempotencyAndCutoverTest(unittest.TestCase):
    def test_idempotent_replay_and_payload_conflict_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = make_test_settings(tmp)
            app = create_app(settings)
            with TestClient(app) as client:
                token = app.state.container.auth.mint_token(
                    subject="erp-sync-worker",
                    scopes=["orders:write", "cutover:read", "cutover:manage", "cutover:rollback"],
                    client_type="operator",
                )
                headers = {
                    "Authorization": f"Bearer {token}",
                    "X-App-Client": "integration-test",
                    "Idempotency-Key": "idem-ord-1001-v1",
                }

                # 1. Initial write in DUAL_WRITE_SHADOW syncs both Legacy SFCC and Shopify Plus
                first = client.post(
                    "/v1/orders/migrate", headers=headers, json=sample_order_payload("ORD-1001")
                )
                self.assertEqual(first.status_code, 200)
                self.assertEqual(first.headers["X-Idempotency-Replayed"], "false")
                data = first.json()
                self.assertEqual(data["active_phase"], "DUAL_WRITE_SHADOW")
                self.assertEqual(len(data["receipts"]), 2)

                # 2. Exact retry returns cached receipt with X-Idempotency-Replayed: true
                replay = client.post(
                    "/v1/orders/migrate", headers=headers, json=sample_order_payload("ORD-1001")
                )
                self.assertEqual(replay.status_code, 200)
                self.assertEqual(replay.headers["X-Idempotency-Replayed"], "true")
                self.assertTrue(replay.json()["replayed_from_idempotency"])

                # 3. Mutated payload with same Idempotency-Key fails with 409 Conflict
                mutated = sample_order_payload("ORD-1001-MUTATED")
                conflict = client.post("/v1/orders/migrate", headers=headers, json=mutated)
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(conflict.json()["error_code"], "IDEMPOTENCY_PAYLOAD_CONFLICT")

    def test_cutover_transition_and_emergency_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = make_test_settings(tmp)
            app = create_app(settings)
            with TestClient(app) as client:
                op_token = app.state.container.auth.mint_token(
                    subject="release.commander@acme.com",
                    scopes=["orders:write", "cutover:read", "cutover:manage", "cutover:rollback"],
                    client_type="operator",
                )
                base_headers = {
                    "Authorization": f"Bearer {op_token}",
                    "X-App-Client": "shopbridge-cli",
                }

                # Transition to SHOPIFY_PRIMARY
                trans = client.post(
                    "/v1/cutover/transition",
                    headers=base_headers,
                    json={
                        "target_phase": "SHOPIFY_PRIMARY",
                        "canary_percentage": 100,
                        "reason": "CHG-8001 Full Shopify Plus cutover",
                    },
                )
                self.assertEqual(trans.status_code, 200)
                self.assertEqual(trans.json()["phase"], "SHOPIFY_PRIMARY")

                # Order routed under SHOPIFY_PRIMARY designates shopify_plus as primary_target
                ord_resp = client.post(
                    "/v1/orders/migrate",
                    headers={**base_headers, "Idempotency-Key": "idem-ord-2002"},
                    json=sample_order_payload("ORD-2002"),
                )
                self.assertEqual(ord_resp.status_code, 200)
                self.assertEqual(ord_resp.json()["primary_target"], "shopify_plus")

                # Emergency Rollback reverts instantly to LEGACY_PRIMARY
                rb = client.post(
                    "/v1/cutover/rollback",
                    headers=base_headers,
                    json={"incident_ticket": "INC-501", "reason": "Payment gateway latency spike"},
                )
                self.assertEqual(rb.status_code, 200)
                self.assertEqual(rb.json()["phase"], "LEGACY_PRIMARY")

    def test_shopify_webhook_hmac_verification_and_deduplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = make_test_settings(tmp)
            app = create_app(settings)
            with TestClient(app) as client:
                webhook_doc = {
                    "id": 99441122,
                    "currency": "USD",
                    "total_price": "65.00",
                    "total_tax": "5.00",
                    "total_shipping": "0.00",
                    "financial_status": "paid",
                    "customer": {
                        "id": 701,
                        "email": "buyer@example.com",
                        "name": "Jordan Buyer",
                    },
                    "shipping_address": {"zip": "94107", "country_code": "US"},
                    "line_items": [{"sku": "SKU-DENIM-001", "quantity": 1, "price": "60.00"}],
                }
                raw_bytes = json.dumps(webhook_doc).encode("utf-8")

                # Invalid HMAC rejected with 401
                bad = client.post(
                    "/v1/webhooks/shopify/orders-create",
                    content=raw_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "X-Shopify-Hmac-Sha256": "invalid-signature",
                        "X-Shopify-Webhook-Id": "wh-001",
                    },
                )
                self.assertEqual(bad.status_code, 401)

                # Valid HMAC accepted & deduplicated on repeat delivery
                valid_sig = compute_shopify_hmac_base64(settings.shopify_webhook_secret, raw_bytes)
                wh_headers = {
                    "Content-Type": "application/json",
                    "X-Shopify-Hmac-Sha256": valid_sig,
                    "X-Shopify-Webhook-Id": "wh-001",
                }
                ok1 = client.post(
                    "/v1/webhooks/shopify/orders-create", content=raw_bytes, headers=wh_headers
                )
                self.assertEqual(ok1.status_code, 200)
                self.assertFalse(ok1.json()["replayed"])

                ok2 = client.post(
                    "/v1/webhooks/shopify/orders-create", content=raw_bytes, headers=wh_headers
                )
                self.assertEqual(ok2.status_code, 200)
                self.assertTrue(ok2.json()["replayed"])
