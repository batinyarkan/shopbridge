from __future__ import annotations

from collections.abc import Callable

from fastapi import Depends, Header, Request

from shopbridge.adapters.bigquery_sink import BigQueryReconciliationSink
from shopbridge.adapters.legacy_sfcc_rest import LegacySFCCRestAdapter
from shopbridge.adapters.shopify_graphql import ShopifyGraphQLAdapter
from shopbridge.config import Settings
from shopbridge.core.auth import PrincipalClaims, TokenAuthenticator
from shopbridge.core.cutover import CutoverOrchestrator
from shopbridge.core.errors import ProblemDetailsError
from shopbridge.core.idempotency import IdempotencyCoordinator
from shopbridge.core.observability import MetricsRegistry
from shopbridge.core.reconciliation import ReconciliationEngine
from shopbridge.core.replay import ReplayEngine
from shopbridge.core.storage import LedgerStorage
from shopbridge.mcp.audit import MCPAuditLedger
from shopbridge.mcp.gateway import ScopedMCPGateway
from shopbridge.mcp.policy import MCPPolicyEngine


class ServiceContainer:
    """Composition root wiring domain services, storage ledger, and vendor adapters."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.metrics = MetricsRegistry()
        self.storage = LedgerStorage(settings.database_path)
        self.auth = TokenAuthenticator(settings)

        self.shopify = ShopifyGraphQLAdapter(settings, self.storage)
        self.legacy_sfcc = LegacySFCCRestAdapter(self.storage)
        self.bigquery_sink = BigQueryReconciliationSink(settings.bigquery_export_path)

        self.idempotency = IdempotencyCoordinator(self.storage, self.metrics)
        self.cutover = CutoverOrchestrator(
            storage=self.storage,
            shopify=self.shopify,
            legacy_sfcc=self.legacy_sfcc,
            metrics=self.metrics,
        )
        self.replay = ReplayEngine(
            storage=self.storage,
            idempotency=self.idempotency,
            cutover=self.cutover,
            metrics=self.metrics,
        )
        self.reconciliation = ReconciliationEngine(
            storage=self.storage,
            bigquery_sink=self.bigquery_sink,
            metrics=self.metrics,
        )

        self.mcp_policy = MCPPolicyEngine(settings)
        self.mcp_audit = MCPAuditLedger(self.storage)
        self.mcp_gateway = ScopedMCPGateway(
            policy=self.mcp_policy,
            audit=self.mcp_audit,
            storage=self.storage,
            shopify=self.shopify,
            cutover=self.cutover,
            reconciliation=self.reconciliation,
            replay=self.replay,
            metrics=self.metrics,
        )


def get_container(request: Request) -> ServiceContainer:
    container: ServiceContainer = request.app.state.container
    return container


def get_current_principal(
    authorization: str | None = Header(default=None),
    container: ServiceContainer = Depends(get_container),
) -> PrincipalClaims:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise ProblemDetailsError(
            status=401,
            title="Authentication Required",
            detail="Missing OAuth2 Bearer access token in Authorization header.",
            error_code="AUTH_BEARER_MISSING",
        )
    raw_token = authorization.split(" ", 1)[1].strip()
    return container.auth.verify_bearer_token(raw_token)


def require_scope(scope: str) -> Callable[[PrincipalClaims], PrincipalClaims]:
    def _checker(principal: PrincipalClaims = Depends(get_current_principal)) -> PrincipalClaims:
        if not principal.has_scope(scope):
            raise ProblemDetailsError(
                status=403,
                title="Insufficient OAuth2 Scope",
                detail=f"Principal '{principal.subject}' lacks required scope '{scope}'.",
                error_code="AUTH_INSUFFICIENT_SCOPE",
            )
        return principal

    return _checker
