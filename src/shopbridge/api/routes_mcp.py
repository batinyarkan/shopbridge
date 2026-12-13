from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from shopbridge.api.dependencies import (
    ServiceContainer,
    get_container,
    get_current_principal,
    require_scope,
)
from shopbridge.core.auth import PrincipalClaims
from shopbridge.core.errors import ProblemDetailsError

router = APIRouter(prefix="/v1", tags=["mcp-agent-gateway"])


class DevTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(..., min_length=2, max_length=64)
    scopes: list[str] = Field(..., min_length=1)
    client_type: str = Field(default="ai_agent", pattern=r"^(service|ai_agent|operator)$")
    delegated_by: str | None = Field(default=None, max_length=64)
    ttl_seconds: int = Field(default=900, ge=60, le=3600)


@router.post("/auth/dev-token")
def issue_sandbox_token(
    req: DevTokenRequest,
    container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    if container.settings.is_production:
        raise ProblemDetailsError(
            status=404,
            title="Endpoint Disabled in Production",
            detail="Sandbox token minting is disabled in production; use enterprise OIDC/OAuth2 IdP.",
            error_code="SANDBOX_ENDPOINT_DISABLED",
        )
    token = container.auth.mint_token(
        subject=req.subject,
        scopes=req.scopes,
        ttl_seconds=req.ttl_seconds,
        delegated_by=req.delegated_by,
        client_type=req.client_type,
    )
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": req.ttl_seconds,
        "scope": " ".join(req.scopes),
    }


@router.post("/mcp/rpc")
def handle_mcp_jsonrpc(
    rpc_request: dict[str, Any],
    principal: PrincipalClaims = Depends(get_current_principal),
    container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return container.mcp_gateway.handle_rpc(principal, rpc_request)


@router.get("/mcp/audit")
def inspect_mcp_audit_ledger(
    limit: int = Query(default=50, ge=1, le=500),
    _principal: PrincipalClaims = Depends(require_scope("mcp:audit:read")),
    container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    integrity = container.mcp_audit.verify_chain_integrity()
    entries = container.storage.list_mcp_audit_entries(limit=limit)
    return {
        "chain_integrity": integrity,
        "count": len(entries),
        "entries": entries,
    }
