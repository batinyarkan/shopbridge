from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from shopbridge.api.app import create_app
from shopbridge.config import Settings


def make_test_settings(tmpdir: str, *, environment: str = "development") -> Settings:
    return Settings(
        app_name="Shopbridge Test Instance",
        environment=environment,
        database_path=str(Path(tmpdir) / "test_ledger.db"),
        bigquery_export_path=str(Path(tmpdir) / "bq_drift.ndjson"),
        allowed_hosts=["localhost", "127.0.0.1", "*.ts.net"],
        allowed_clients=["integration-test", "shopbridge-cli", "mcp-agent-runtime"],
        jwt_secret="unit-test-jwt-secret-key-minimum-32-bytes!",
        shopify_webhook_secret="unit-test-shopify-hmac-secret",
        mcp_max_inventory_delta=50,
        mcp_rate_limit_per_minute=25,
    )


class SecurityBaselineAndContractsTest(unittest.TestCase):
    def test_exploit_path_shield_returns_429(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(make_test_settings(tmp))
            with TestClient(app) as client:
                for probe in ["/.env", "/wp-admin/setup.php", "/.git/config", "/backup.sql"]:
                    resp = client.get(probe)
                    self.assertEqual(resp.status_code, 429, f"Expected 429 for {probe}")
                    self.assertIn("X-Correlation-ID", resp.headers)

    def test_production_disables_docs_blocks_ip_host_and_disables_dev_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prod_settings = Settings(
                environment="production",
                database_path=str(Path(tmp) / "prod.db"),
                bigquery_export_path=str(Path(tmp) / "bq.ndjson"),
                allowed_hosts=["shopbridge.acme.com", "*.ts.net"],
                allowed_clients=["integration-test"],
                jwt_secret="prod-test-jwt-secret-key-minimum-32-bytes!",
            )
            app = create_app(prod_settings)
            with TestClient(app, base_url="http://shopbridge.tail99.ts.net") as client:
                # OpenAPI docs disabled in production
                self.assertEqual(client.get("/docs").status_code, 404)
                self.assertEqual(client.get("/openapi.json").status_code, 404)

                # Sandbox dev-token disabled in production
                dev_tok_resp = client.post(
                    "/v1/auth/dev-token",
                    headers={"X-App-Client": "integration-test"},
                    json={"subject": "bot", "scopes": ["orders:write"]},
                )
                self.assertEqual(dev_tok_resp.status_code, 404)

                # Direct public IP Host header blocked in production
                ip_resp = client.get("/v1/cutover/state", headers={"Host": "203.0.113.42"})
                self.assertEqual(ip_resp.status_code, 400)

                # Local container healthcheck on 127.0.0.1 remains permitted
                health_resp = client.get("/health", headers={"Host": "127.0.0.1"})
                self.assertEqual(health_resp.status_code, 200)

    def test_missing_client_signature_returns_rfc9457_problem_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(make_test_settings(tmp))
            with TestClient(app) as client:
                resp = client.get(
                    "/v1/cutover/state",
                    headers={"X-Correlation-ID": "corr-custom-99"},
                )
                self.assertEqual(resp.status_code, 400)
                self.assertIn("application/problem+json", resp.headers["content-type"])
                body = resp.json()
                self.assertEqual(body["error_code"], "CLIENT_SIGNATURE_INVALID")
                self.assertEqual(body["correlation_id"], "corr-custom-99")

                metrics_resp = client.get("/metrics")
                self.assertEqual(metrics_resp.status_code, 200)
                self.assertIn("shopbridge_http_requests_total", metrics_resp.text)
