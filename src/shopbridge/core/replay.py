from __future__ import annotations

import json
from typing import Any

from shopbridge.core.cutover import CutoverOrchestrator
from shopbridge.core.errors import ProblemDetailsError
from shopbridge.core.idempotency import IdempotencyCoordinator
from shopbridge.core.observability import MetricsRegistry
from shopbridge.core.storage import LedgerStorage
from shopbridge.domain.models import CanonicalOrder


class ReplayEngine:
    """Dead-Letter Queue (DLQ) inspection and deterministic replay service."""

    def __init__(
        self,
        *,
        storage: LedgerStorage,
        idempotency: IdempotencyCoordinator,
        cutover: CutoverOrchestrator,
        metrics: MetricsRegistry,
    ) -> None:
        self._storage = storage
        self._idempotency = idempotency
        self._cutover = cutover
        self._metrics = metrics

    def list_events(self, status: str | None = None) -> list[dict[str, Any]]:
        events = self._storage.list_dlq_events(status=status)
        for ev in events:
            ev["payload"] = json.loads(ev.pop("payload_json"))
        return events

    def replay_event(
        self,
        event_id: str,
        *,
        dry_run: bool = False,
        clear_simulated_fault: bool = True,
    ) -> dict[str, Any]:
        record = self._storage.get_dlq_event(event_id)
        if record is None:
            raise ProblemDetailsError(
                status=404,
                title="DLQ Event Not Found",
                detail=f"No dead-lettered event exists with id '{event_id}'.",
                error_code="DLQ_EVENT_NOT_FOUND",
            )
        if record["status"] == "REPLAYED":
            return {
                "event_id": event_id,
                "status": "ALREADY_REPLAYED",
                "idempotency_key": record["idempotency_key"],
            }

        raw_payload: dict[str, Any] = json.loads(record["payload_json"])
        if clear_simulated_fault and raw_payload.get("simulate_target_failure"):
            raw_payload["simulate_target_failure"] = False

        order = CanonicalOrder.model_validate(raw_payload)

        if dry_run:
            return {
                "event_id": event_id,
                "status": "DRY_RUN_VALIDATED",
                "external_order_id": order.external_order_id,
                "target_phase": self._cutover.current_state().phase.value,
                "expected_total_cents": order.expected_total_cents(),
            }

        outcome = self._idempotency.execute(
            idempotency_key=record["idempotency_key"],
            operation=record["operation"],
            request_payload=order.model_dump(),
            handler=lambda: self._cutover.route_order(order).model_dump(),
            allow_retry_on_failed=True,
        )
        self._storage.update_dlq_status(event_id, status="REPLAYED", increment_retry=True)
        self._metrics.inc("shopbridge_dlq_replayed_total", operation=record["operation"])

        return {
            "event_id": event_id,
            "status": "REPLAYED",
            "idempotency_key": record["idempotency_key"],
            "migration_result": outcome.response_payload,
        }
