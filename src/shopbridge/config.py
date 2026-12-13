from __future__ import annotations

import os
from dataclasses import dataclass, field


def _split_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    """12-Factor runtime configuration loaded from environment variables."""

    app_name: str = field(default_factory=lambda: os.getenv("APP_NAME", "Shopbridge"))
    environment: str = field(default_factory=lambda: os.getenv("ENVIRONMENT", "development"))
    host: str = field(default_factory=lambda: os.getenv("HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.getenv("PORT", "8090")))
    database_path: str = field(
        default_factory=lambda: os.getenv("DATABASE_PATH", "./data/shopbridge_ledger.db")
    )
    bigquery_export_path: str = field(
        default_factory=lambda: os.getenv("BIGQUERY_EXPORT_PATH", "./data/bq_reconciliation.ndjson")
    )
    allowed_hosts: list[str] = field(
        default_factory=lambda: _split_csv(
            os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1,*.ts.net,*.vercel.app")
        )
    )
    allowed_clients: list[str] = field(
        default_factory=lambda: _split_csv(
            os.getenv(
                "ALLOWED_CLIENTS",
                "shopbridge-cli,erp-connector,shopify-webhook,mcp-agent-runtime,integration-test",
            )
        )
    )
    jwt_secret: str = field(
        default_factory=lambda: os.getenv(
            "JWT_SECRET", "dev-only-change-in-aws-secrets-manager-32b!"
        )
    )
    jwt_issuer: str = field(default_factory=lambda: os.getenv("JWT_ISSUER", "shopbridge-auth"))
    jwt_audience: str = field(
        default_factory=lambda: os.getenv("JWT_AUDIENCE", "shopbridge")
    )
    shopify_webhook_secret: str = field(
        default_factory=lambda: os.getenv(
            "SHOPIFY_WEBHOOK_SECRET", "dev-shopify-hmac-secret-rotate-in-prod"
        )
    )
    shopify_store_domain: str = field(
        default_factory=lambda: os.getenv("SHOPIFY_STORE_DOMAIN", "acme-retail-plus.myshopify.com")
    )
    shopify_api_version: str = field(
        default_factory=lambda: os.getenv("SHOPIFY_API_VERSION", "2025-01")
    )
    mcp_max_inventory_delta: int = field(
        default_factory=lambda: int(os.getenv("MCP_MAX_INVENTORY_DELTA", "50"))
    )
    mcp_rate_limit_per_minute: int = field(
        default_factory=lambda: int(os.getenv("MCP_RATE_LIMIT_PER_MINUTE", "30"))
    )

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"
