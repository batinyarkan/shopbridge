# ADR-0002: Payload-Fingerprinted Idempotency, DLQ Replay, and BigQuery Drift Reconciliation

- **Status**: Accepted
- **Deciders**: Integration Architecture, Data Engineering

## Context

Shopify webhooks, AWS EventBridge, and ERP batch connectors provide **at-least-once** delivery. Network retries, webhook bursts, or GraphQL leaky-bucket throttling (`HTTP 429` / `THROTTLED` user errors) routinely cause duplicate deliveries or transient partial failures across vendor boundaries.

## Decision

1. **SHA-256 Payload-Fingerprinted Idempotency Ledger**:
   - Every mutating API request requires an `Idempotency-Key` (or derives one deterministically from `X-Shopify-Webhook-Id`).
   - Shopbridge computes a canonical JSON SHA-256 `payload_hash` and stores `(idempotency_key, operation, payload_hash, status, response_json)`.
   - Exact retries return the cached response with `X-Idempotency-Replayed: true`.
   - Reusing an `Idempotency-Key` with a mutated payload returns `HTTP 409 Conflict` (`application/problem+json`, `error_code: IDEMPOTENCY_PAYLOAD_CONFLICT`).

2. **Controlled Dead-Letter Queue (DLQ) & Dry-Run Replay**:
   - Retryable upstream vendor faults (`503` / GraphQL cost throttle) transition the idempotency record to `DEAD_LETTERED` and persist the canonical payload in `dlq_events`.
   - Operators or scoped AI remediation agents validate replays first with `dry_run=true` before committing live side effects.

3. **Continuous Parity Reconciliation -> BigQuery**:
   - `ReconciliationEngine` compares order totals, financial statuses, and SKU inventory levels across Legacy SFCC and Shopify Plus snapshots.
   - Discrepancies (`MISSING_IN_TARGET`, `TOTAL_AMOUNT_MISMATCH`, `INVENTORY_DRIFT`) stream as newline-delimited BigQuery `insertAll` rows (`insertId` deduplicated) so Finance and Engineering track migration parity quantitatively.

## Consequences

- **Positive**: Guarantees at-most-once financial and inventory side effects; turns cutover readiness into an auditable SQL/BigQuery metric (`drift_count == 0`).
- **Negative**: Requires transactional RDBMS storage (RDS PostgreSQL in AWS; WAL-mode SQLite in standalone sample) on the write critical path.
