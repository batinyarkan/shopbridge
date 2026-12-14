from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from shopbridge.core.errors import ProblemDetailsError
from shopbridge.core.observability import MetricsRegistry, get_structured_logger
from shopbridge.core.storage import LedgerStorage
from shopbridge.domain.models import IdempotencyStatus

logger = get_structured_logger("shopbridge.idempotency")


def fingerprint_payload(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class IdempotentExecutionOutcome:
    response_payload: dict[str, Any]
    replayed: bool


class IdempotencyCoordinator:
    """Enforces at-most-once side effects over at-least-once event & webhook delivery."""

    def __init__(self, storage: LedgerStorage, metrics: MetricsRegistry) -> None:
        self._storage = storage
        self._metrics = metrics

    def execute(
        self,
        *,
        idempotency_key: str,
        operation: str,
        request_payload: dict[str, Any],
        handler: Callable[[], dict[str, Any]],
        allow_retry_on_failed: bool = False,
    ) -> IdempotentExecutionOutcome:
        payload_hash = fingerprint_payload(request_payload)
        existing = self._storage.get_idempotency_record(idempotency_key)

        if existing is not None:
            if existing["payload_hash"] != payload_hash and not allow_retry_on_failed:
                self._metrics.inc("shopbridge_idempotency_conflicts_total", operation=operation)
                raise ProblemDetailsError(
                    status=409,
                    title="Idempotency Key Payload Conflict",
                    detail=(
                        f"Idempotency-Key '{idempotency_key}' was already used with a different "
                        "request payload fingerprint."
                    ),
                    error_code="IDEMPOTENCY_PAYLOAD_CONFLICT",
                    retryable=False,
                )

            status = existing["status"]
            if status == IdempotencyStatus.COMPLETED.value and existing["response_json"]:
                self._metrics.inc("shopbridge_idempotency_replays_total", operation=operation)
                cached = json.loads(existing["response_json"])
                return IdempotentExecutionOutcome(response_payload=cached, replayed=True)

            if status == IdempotencyStatus.IN_PROGRESS.value:
                raise ProblemDetailsError(
                    status=409,
                    title="Concurrent Idempotent Execution In Progress",
                    detail=f"Operation '{idempotency_key}' is currently executing.",
                    error_code="IDEMPOTENCY_IN_FLIGHT",
                    retryable=True,
                )

        self._storage.upsert_idempotency_record(
            key=idempotency_key,
            operation=operation,
            payload_hash=payload_hash,
            status=IdempotencyStatus.IN_PROGRESS.value,
        )

        try:
            result = handler()
        except ProblemDetailsError as exc:
            target_status = (
                IdempotencyStatus.DEAD_LETTERED.value
                if exc.retryable
                else IdempotencyStatus.FAILED_RETRYABLE.value
            )
            self._storage.upsert_idempotency_record(
                key=idempotency_key,
                operation=operation,
                payload_hash=payload_hash,
                status=target_status,
                error_message=exc.detail,
            )
            if exc.retryable:
                dlq_id = f"dlq-{uuid.uuid4().hex[:12]}"
                self._storage.insert_dlq_event(
                    event_id=dlq_id,
                    idempotency_key=idempotency_key,
                    operation=operation,
                    payload=request_payload,
                    failure_reason=f"{exc.error_code}: {exc.detail}",
                )
                self._metrics.inc("shopbridge_dlq_enqueued_total", operation=operation)
                exc.extensions["dlq_event_id"] = dlq_id
            raise

        self._storage.upsert_idempotency_record(
            key=idempotency_key,
            operation=operation,
            payload_hash=payload_hash,
            status=IdempotencyStatus.COMPLETED.value,
            response_payload=result,
        )
        self._metrics.inc("shopbridge_idempotency_commits_total", operation=operation)
        return IdempotentExecutionOutcome(response_payload=result, replayed=False)
