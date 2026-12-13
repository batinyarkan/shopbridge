from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from shopbridge.api.dependencies import ServiceContainer, get_container, require_scope
from shopbridge.core.auth import PrincipalClaims, verify_shopify_webhook_hmac
from shopbridge.core.errors import ProblemDetailsError
from shopbridge.domain.models import (
    CanonicalOrder,
    CustomerPII,
    CutoverState,
    CutoverTransitionRequest,
    OrderLineItem,
    ReconciliationReport,
    RollbackRequest,
)

router = APIRouter(prefix="/v1", tags=["migration-backbone"])


@router.post("/orders/migrate")
def migrate_order(
    order: CanonicalOrder,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    _principal: PrincipalClaims = Depends(require_scope("orders:write")),
    container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    if not idempotency_key or len(idempotency_key.strip()) < 6:
        raise ProblemDetailsError(
            status=400,
            title="Missing Idempotency-Key Header",
            detail="Write mutations require an Idempotency-Key header (>= 6 characters).",
            error_code="IDEMPOTENCY_KEY_REQUIRED",
        )

    outcome = container.idempotency.execute(
        idempotency_key=idempotency_key.strip(),
        operation="orders.migrate",
        request_payload=order.model_dump(),
        handler=lambda: container.cutover.route_order(order).model_dump(),
    )
    payload = dict(outcome.response_payload)
    payload["replayed_from_idempotency"] = outcome.replayed
    response.headers["X-Idempotency-Replayed"] = "true" if outcome.replayed else "false"
    return payload


@router.post("/webhooks/shopify/orders-create")
async def ingest_shopify_order_webhook(
    request: Request,
    response: Response,
    x_shopify_hmac_sha256: str | None = Header(default=None),
    x_shopify_webhook_id: str | None = Header(default=None),
    container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    raw_body = await request.body()
    verify_shopify_webhook_hmac(
        container.settings.shopify_webhook_secret,
        raw_body,
        x_shopify_hmac_sha256,
    )
    if not x_shopify_webhook_id:
        raise ProblemDetailsError(
            status=400,
            title="Missing Shopify Webhook ID",
            detail="X-Shopify-Webhook-Id header is required for idempotent deduplication.",
            error_code="WEBHOOK_ID_MISSING",
        )

    body = json.loads(raw_body.decode("utf-8"))
    canonical = CanonicalOrder(
        external_order_id=f"SHP-{body['id']}",
        currency=body.get("currency", "USD"),
        customer=CustomerPII(
            customer_id=str(body["customer"]["id"]),
            email=body["customer"]["email"],
            full_name=body["customer"].get("name", "Shopify Customer"),
            phone=body["customer"].get("phone"),
            shipping_postal_code=body["shipping_address"]["zip"],
            country_code=body["shipping_address"]["country_code"],
        ),
        items=[
            OrderLineItem(
                sku=item["sku"],
                quantity=int(item["quantity"]),
                unit_price_cents=int(round(float(item["price"]) * 100)),
            )
            for item in body["line_items"]
        ],
        tax_cents=int(round(float(body.get("total_tax", "0")) * 100)),
        shipping_cents=int(round(float(body.get("total_shipping", "0")) * 100)),
        total_cents=int(round(float(body["total_price"]) * 100)),
        financial_status=str(body.get("financial_status", "PAID")).upper(),
        source_channel="shopify_webhook",
    )

    outcome = container.idempotency.execute(
        idempotency_key=f"shopify-wh-{x_shopify_webhook_id}",
        operation="webhooks.shopify.orders_create",
        request_payload=canonical.model_dump(),
        handler=lambda: container.legacy_sfcc.upsert_order(canonical).model_dump(),
    )
    response.headers["X-Idempotency-Replayed"] = "true" if outcome.replayed else "false"
    return {
        "webhook_id": x_shopify_webhook_id,
        "replayed": outcome.replayed,
        "legacy_settlement_receipt": outcome.response_payload,
    }


@router.get("/cutover/state", response_model=CutoverState)
def get_cutover_state(
    _principal: PrincipalClaims = Depends(require_scope("cutover:read")),
    container: ServiceContainer = Depends(get_container),
) -> CutoverState:
    return container.cutover.current_state()


@router.post("/cutover/transition", response_model=CutoverState)
def transition_cutover_phase(
    req: CutoverTransitionRequest,
    principal: PrincipalClaims = Depends(require_scope("cutover:manage")),
    container: ServiceContainer = Depends(get_container),
) -> CutoverState:
    return container.cutover.transition(req, actor=principal.subject)


@router.post("/cutover/rollback", response_model=CutoverState)
def rollback_cutover(
    req: RollbackRequest,
    principal: PrincipalClaims = Depends(require_scope("cutover:rollback")),
    container: ServiceContainer = Depends(get_container),
) -> CutoverState:
    if principal.client_type == "ai_agent":
        raise ProblemDetailsError(
            status=403,
            title="Autonomous Agent Rollback Forbidden",
            detail="Production cutover rollback requires an authenticated human operator token.",
            error_code="CUTOVER_AGENT_FORBIDDEN",
        )
    return container.cutover.emergency_rollback(req, actor=principal.subject)


@router.get("/dlq/events")
def list_dlq_events(
    status: str | None = Query(default=None),
    _principal: PrincipalClaims = Depends(require_scope("dlq:manage")),
    container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    events = container.replay.list_events(status=status)
    return {"count": len(events), "events": events}


@router.post("/dlq/events/{event_id}/replay")
def replay_dlq_event(
    event_id: str,
    dry_run: bool = Query(default=False),
    _principal: PrincipalClaims = Depends(require_scope("dlq:manage")),
    container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return container.replay.replay_event(event_id, dry_run=dry_run)


@router.post("/reconciliation/run", response_model=ReconciliationReport)
def run_reconciliation(
    _principal: PrincipalClaims = Depends(require_scope("reconciliation:run")),
    container: ServiceContainer = Depends(get_container),
) -> ReconciliationReport:
    return container.reconciliation.run_parity_check()
