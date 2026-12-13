# Production Cutover & Emergency Rollback Runbook

## 1. Pre-Cutover Go / No-Go Gates

Before advancing from `DUAL_WRITE_SHADOW` to `SHOPIFY_CANARY`:

| Gate | Criterion | Verification Endpoint / Metric |
|------|-----------|--------------------------------|
| **Shadow Parity** | 0 `CRITICAL` or `HIGH` drifts across trailing 72h | `POST /v1/reconciliation/run` (`drift_count == 0` for orders) |
| **DLQ Backlog** | 0 un-triaged `PENDING_REPLAY` order events | `GET /v1/dlq/events?status=PENDING_REPLAY` |
| **Shopify Bucket Headroom** | GraphQL leaky bucket > 70% available at peak load | `shopbridge_orders_routed_total` + receipt `bucket_available` |
| **Webhook Integrity** | 100% HMAC verification pass rate | `shopbridge_idempotency_commits_total{operation="webhooks.shopify.orders_create"}` |
| **MCP Audit Chain** | Hash chain valid (`valid: true`) | `GET /v1/mcp/audit` |

## 2. Cutover Execution Sequence

1. **Canary 5%**: `POST /v1/cutover/transition` with `{"target_phase": "SHOPIFY_CANARY", "canary_percentage": 5, "reason": "CHG-4010 Canary wave 1"}`. Hold 2 hours; run reconciliation every 15 minutes.
2. **Canary 25% -> 50%**: Increment `canary_percentage` after verifying zero tax/shipping rounding drift in BigQuery (`commerce_migration.reconciliation_drift_events`).
3. **Shopify Primary (100%)**: Transition to `SHOPIFY_PRIMARY`. Legacy SFCC continues receiving settlement mirrors for open accounting periods.
4. **Legacy Decommission (T+30 days)**: Once legacy return/refund window closes and Finance signs off, transition to `LEGACY_DECOMMISSIONED`.

## 3. Emergency Rollback Procedure (< 5 Seconds)

### Rollback Triggers
- `CRITICAL` financial total mismatch (`TOTAL_AMOUNT_MISMATCH`) > 0.1% of orders.
- Sustained Shopify upstream 5xx / GraphQL throttle saturation > 5 minutes.
- Critical payment capture failure on Shopify Plus checkout.

### Execution (Human Operator Token Required)

```bash
curl -X POST http://127.0.0.1:8090/v1/cutover/rollback \
  -H "Authorization: Bearer $OPERATOR_JWT" \
  -H "X-App-Client: shopbridge-cli" \
  -H "Content-Type: application/json" \
  -d '{"incident_ticket": "INC-9921", "reason": "Tax rounding mismatch on multi-item bundles"}'
```

### Post-Rollback Drain & Reconciliation
1. Routing immediately reverts to `LEGACY_PRIMARY`.
2. Any orders captured on Shopify Plus during the canary window remain recorded in `vendor_order_snapshots` and sync to Legacy SFCC via `/v1/webhooks/shopify/orders-create`.
3. Run `POST /v1/reconciliation/run` and replay any `PENDING_REPLAY` DLQ events once root cause is patched.
