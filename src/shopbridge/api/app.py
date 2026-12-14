from __future__ import annotations

import ipaddress
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.responses import PlainTextResponse

from shopbridge.api.dependencies import ServiceContainer
from shopbridge.api.routes_mcp import router as mcp_router
from shopbridge.api.routes_migration import router as migration_router
from shopbridge.config import Settings
from shopbridge.core.errors import ProblemDetailsError, register_exception_handlers
from shopbridge.core.observability import set_correlation_id

# Server Security Baseline: Zero-tolerance automated recon/exploit scanner pattern
EXPLOIT_PATH_PATTERN = re.compile(
    r"(\.php|\.env|\.git|\.sql|\.bak|\.config|wp-|id_rsa|eval-stdin|setup\.cgi|actuator)",
    re.IGNORECASE,
)


def _is_ip_literal(host: str) -> bool:
    cleaned = host.strip("[]")
    try:
        ipaddress.ip_address(cleaned)
        return True
    except ValueError:
        return False


def _host_matches_allowlist(raw_host: str, allowed_hosts: list[str]) -> bool:
    for pattern in allowed_hosts:
        clean = pattern.lower().strip()
        if clean.startswith("*."):
            if raw_host.endswith(clean[1:]) and len(raw_host) > len(clean[1:]):
                return True
        elif raw_host == clean:
            return True
    return False


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings()
    container = ServiceContainer(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        container.storage.close()

    app = FastAPI(
        title=cfg.app_name,
        description=(
            "Strangler-Fig Shopify Plus Migration Backbone, Idempotent Reconciliation Engine, "
            "and Zero-Trust Scoped MCP Server Gateway."
        ),
        version="0.1.0",
        # Server Security Baseline: Disable interactive OpenAPI endpoints in production
        docs_url=None if cfg.is_production else "/docs",
        redoc_url=None if cfg.is_production else "/redoc",
        openapi_url=None if cfg.is_production else "/openapi.json",
        lifespan=lifespan,
    )
    app.state.container = container
    register_exception_handlers(app)

    @app.middleware("http")
    async def security_and_observability_middleware(request: Request, call_next) -> Response:
        cid = set_correlation_id(request.headers.get("x-correlation-id"))
        path = request.url.path

        def _finalize(resp: Response) -> Response:
            resp.headers["X-Correlation-ID"] = cid
            resp.headers["X-Content-Type-Options"] = "nosniff"
            resp.headers["X-Frame-Options"] = "DENY"
            container.metrics.inc(
                "shopbridge_http_requests_total",
                method=request.method,
                status=str(resp.status_code),
            )
            return resp

        # 1. Exploit Path Shield: Instant HTTP 429 for automated scanner paths
        if EXPLOIT_PATH_PATTERN.search(path):
            container.metrics.inc("shopbridge_security_exploit_blocks_total")
            return _finalize(Response(status_code=429, content="Blocked by Exploit Path Shield"))

        # 2. Production Host Header Verification (disallow direct IP Host headers)
        if cfg.is_production:
            raw_host = request.headers.get("host", "").split(":")[0].strip().lower()
            is_local_health = path == "/health" and raw_host == "127.0.0.1"
            if not is_local_health:
                if (
                    not raw_host
                    or _is_ip_literal(raw_host)
                    or not _host_matches_allowlist(raw_host, cfg.allowed_hosts)
                ):
                    container.metrics.inc("shopbridge_security_invalid_host_total")
                    return _finalize(
                        Response(status_code=400, content="Invalid or Disallowed Host Header")
                    )

        # 3. Client Identification Header on API routes (excluding signed vendor webhooks)
        if path.startswith("/v1/") and not path.startswith("/v1/webhooks/"):
            client_sig = request.headers.get("x-app-client", "").strip()
            if client_sig not in cfg.allowed_clients:
                container.metrics.inc("shopbridge_security_invalid_client_total")
                problem = ProblemDetailsError(
                    status=400,
                    title="Missing or Unauthorized Client Signature",
                    detail="Clients must attach an authorized X-App-Client identification header.",
                    error_code="CLIENT_SIGNATURE_INVALID",
                )
                return _finalize(
                    Response(
                        status_code=400,
                        content=str_json(problem.to_payload(path)),
                        media_type="application/problem+json",
                    )
                )

        response: Response = await call_next(request)
        return _finalize(response)

    @app.get("/health", tags=["system"])
    def healthcheck() -> dict[str, str]:
        return {
            "status": "healthy",
            "service": cfg.app_name,
            "environment": cfg.environment,
            "cutover_phase": container.cutover.current_state().phase.value,
        }

    @app.get("/metrics", tags=["system"], response_class=PlainTextResponse)
    def prometheus_metrics() -> str:
        return container.metrics.render_prometheus()

    app.include_router(migration_router)
    app.include_router(mcp_router)
    return app


def str_json(payload: dict) -> str:
    import json

    return json.dumps(payload)
