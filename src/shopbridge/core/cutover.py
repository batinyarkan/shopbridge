from __future__ import annotations

import hashlib

from shopbridge.adapters.legacy_sfcc_rest import LegacySFCCRestAdapter
from shopbridge.adapters.shopify_graphql import ShopifyGraphQLAdapter
from shopbridge.core.errors import ProblemDetailsError
from shopbridge.core.observability import MetricsRegistry, get_structured_logger
from shopbridge.core.storage import LedgerStorage
from shopbridge.domain.models import (
    CanonicalOrder,
    CutoverPhase,
    CutoverState,
    CutoverTransitionRequest,
    OrderMigrationResult,
    RollbackRequest,
    VendorSyncReceipt,
    utc_now_iso,
)

logger = get_structured_logger("shopbridge.cutover")


class CutoverOrchestrator:
    """Strangler Fig routing engine and production cutover / rollback controller."""

    def __init__(
        self,
        *,
        storage: LedgerStorage,
        shopify: ShopifyGraphQLAdapter,
        legacy_sfcc: LegacySFCCRestAdapter,
        metrics: MetricsRegistry,
    ) -> None:
        self._storage = storage
        self._shopify = shopify
        self._legacy = legacy_sfcc
        self._metrics = metrics

    def current_state(self) -> CutoverState:
        return self._storage.get_cutover_state()

    def transition(self, req: CutoverTransitionRequest, *, actor: str) -> CutoverState:
        current = self.current_state()
        if current.phase == CutoverPhase.LEGACY_DECOMMISSIONED:
            raise ProblemDetailsError(
                status=409,
                title="Legacy Platform Already Decommissioned",
                detail="Cannot transition cutover state after legacy platform decommission.",
                error_code="CUTOVER_FINALIZED",
            )
        if req.target_phase == CutoverPhase.SHOPIFY_CANARY and not (
            1 <= req.canary_percentage <= 99
        ):
            raise ProblemDetailsError(
                status=422,
                title="Invalid Canary Percentage",
                detail="SHOPIFY_CANARY requires canary_percentage between 1 and 99.",
                error_code="CUTOVER_INVALID_CANARY_PCT",
            )

        pct = (
            req.canary_percentage
            if req.target_phase == CutoverPhase.SHOPIFY_CANARY
            else (
                100
                if req.target_phase
                in (CutoverPhase.SHOPIFY_PRIMARY, CutoverPhase.LEGACY_DECOMMISSIONED)
                else 0
            )
        )
        new_state = CutoverState(
            phase=req.target_phase,
            canary_percentage=pct,
            updated_at=utc_now_iso(),
            updated_by=actor,
            reason=req.reason,
        )
        self._storage.save_cutover_state(new_state)
        self._metrics.inc(
            "shopbridge_cutover_transitions_total", target_phase=req.target_phase.value
        )
        logger.info(
            "Cutover phase transitioned",
            extra={
                "structured": {
                    "from_phase": current.phase.value,
                    "to_phase": new_state.phase.value,
                    "canary_percentage": pct,
                    "actor": actor,
                }
            },
        )
        return new_state

    def emergency_rollback(self, req: RollbackRequest, *, actor: str) -> CutoverState:
        current = self.current_state()
        if current.phase == CutoverPhase.LEGACY_DECOMMISSIONED:
            raise ProblemDetailsError(
                status=409,
                title="Rollback Unavailable Post-Decommission",
                detail="Legacy SFCC runtime is decommissioned; forward-fix on Shopify Plus is required.",
                error_code="ROLLBACK_UNAVAILABLE",
            )
        rollback_state = CutoverState(
            phase=CutoverPhase.LEGACY_PRIMARY,
            canary_percentage=0,
            updated_at=utc_now_iso(),
            updated_by=actor,
            reason=f"[ROLLBACK {req.incident_ticket}] {req.reason}",
        )
        self._storage.save_cutover_state(rollback_state)
        self._metrics.inc("shopbridge_cutover_rollbacks_total", from_phase=current.phase.value)
        logger.warning(
            "Emergency cutover rollback executed",
            extra={
                "structured": {
                    "incident_ticket": req.incident_ticket,
                    "previous_phase": current.phase.value,
                    "actor": actor,
                }
            },
        )
        return rollback_state

    @staticmethod
    def _is_in_canary_bucket(external_order_id: str, canary_percentage: int) -> bool:
        bucket = int(hashlib.sha256(external_order_id.encode("utf-8")).hexdigest()[:8], 16) % 100
        return bucket < canary_percentage

    def route_order(self, order: CanonicalOrder) -> OrderMigrationResult:
        if order.total_cents != order.expected_total_cents():
            raise ProblemDetailsError(
                status=422,
                title="Order Financial Integrity Mismatch",
                detail=(
                    f"Order total_cents ({order.total_cents}) does not equal "
                    f"line items + tax + shipping ({order.expected_total_cents()})."
                ),
                error_code="ORDER_TOTAL_INTEGRITY_ERROR",
                retryable=False,
            )

        state = self.current_state()
        receipts: list[VendorSyncReceipt] = []

        if state.phase == CutoverPhase.LEGACY_PRIMARY:
            receipts.append(self._legacy.upsert_order(order))
            primary = LegacySFCCRestAdapter.VENDOR_KEY

        elif state.phase == CutoverPhase.DUAL_WRITE_SHADOW:
            # Legacy commits first; Shopify Plus receives live shadow write for parity reconciliation
            receipts.append(self._legacy.upsert_order(order))
            receipts.append(self._shopify.upsert_order(order))
            primary = LegacySFCCRestAdapter.VENDOR_KEY

        elif state.phase == CutoverPhase.SHOPIFY_CANARY:
            if self._is_in_canary_bucket(order.external_order_id, state.canary_percentage):
                receipts.append(self._shopify.upsert_order(order))
                receipts.append(self._legacy.upsert_order(order))
                primary = ShopifyGraphQLAdapter.VENDOR_KEY
            else:
                receipts.append(self._legacy.upsert_order(order))
                receipts.append(self._shopify.upsert_order(order))
                primary = LegacySFCCRestAdapter.VENDOR_KEY

        elif state.phase == CutoverPhase.SHOPIFY_PRIMARY:
            # Shopify Plus owns checkout/order truth; Legacy receives financial settlement mirror until sunset
            receipts.append(self._shopify.upsert_order(order))
            receipts.append(self._legacy.upsert_order(order))
            primary = ShopifyGraphQLAdapter.VENDOR_KEY

        elif state.phase == CutoverPhase.LEGACY_DECOMMISSIONED:
            receipts.append(self._shopify.upsert_order(order))
            primary = ShopifyGraphQLAdapter.VENDOR_KEY

        else:  # pragma: no cover
            raise RuntimeError(f"Unhandled cutover phase: {state.phase}")

        self._metrics.inc(
            "shopbridge_orders_routed_total",
            phase=state.phase.value,
            primary_target=primary,
        )
        return OrderMigrationResult(
            external_order_id=order.external_order_id,
            active_phase=state.phase,
            primary_target=primary,
            receipts=receipts,
        )
