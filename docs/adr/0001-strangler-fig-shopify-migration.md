# ADR-0001: Strangler-Fig Migration & Anti-Corruption Layer for Legacy SFCC to Shopify Plus

- **Status**: Accepted
- **Deciders**: Integration Architecture, Commerce Platform Engineering, ERP/Finance Operations

## Context

Migrating high-volume retail commerce from Salesforce Commerce Cloud (OCAPI/SCAPI REST) to Shopify Plus (GraphQL Admin API 2025-01) cannot execute as a "big-bang" weekend cutover without exposing revenue, 3PL warehouse fulfillment, and ERP financial posting to catastrophic downtime or schema mismatch.

Downstream systems (ERP, WMS/3PL, BigQuery finance reporting) expect deterministic canonical contracts regardless of which storefront or checkout engine processes an order.

## Decision: What Gets Rebuilt vs. What Gets Rewired

### 1. Rewired Behind Canonical Anti-Corruption Layer (`CanonicalOrder`)
- **ERP Financial Posting & Settlement**: Consumes canonical order/refund events from Shopbridge rather than coupling directly to Shopify webhooks or SFCC XML/OCAPI jobs.
- **3PL / Warehouse Inventory Sync**: Inventory deltas flow through Shopbridge adapters, translating canonical SKU quantities into Shopify GraphQL `inventoryAdjustQuantities` and Legacy SFCC inventory lists during dual-run.
- **BigQuery Commerce Analytics**: Consumes unified canonical telemetry and reconciliation drift streams.

### 2. Rebuilt Natively on Shopify Plus
- **Checkout & Cart Promotions**: Rebuilt using Shopify Functions and Checkout UI Extensions (eliminating brittle SFCC cartridge scripts).
- **Storefront Edge & Webhooks**: Native Shopify HMAC-signed webhooks (`orders/create`, `refunds/create`) feed back into Shopbridge for idempotent downstream settlement.

### 3. Five-Phase Sequence Relative to Legacy Decommission

1. `LEGACY_PRIMARY`: SFCC processes 100% of orders; Shopbridge validates canonical contracts.
2. `DUAL_WRITE_SHADOW`: Legacy commits synchronously; Shopbridge shadow-writes translated GraphQL payloads to Shopify Plus staging/production store for automated parity reconciliation.
3. `SHOPIFY_CANARY`: Deterministic hash routing (`1% -> 10% -> 50%`) shifts live cohorts to Shopify Plus while mirroring settlement records back to Legacy ERP connectors.
4. `SHOPIFY_PRIMARY`: 100% of checkout traffic runs on Shopify Plus; Legacy SFCC remains online in read/settlement-mirror mode throughout the 30-day return/chargeback window.
5. `LEGACY_DECOMMISSIONED`: Legacy SFCC adapter disabled and runtime retired once open historical authorizations settle.

## Consequences

- **Positive**: Zero downstream ERP/3PL rewrite during storefront cutover; instant `<5s` rollback capability prior to `LEGACY_DECOMMISSIONED`.
- **Negative**: Maintaining dual-adapter translation and shadow-write reconciliation adds temporary compute and ledger storage overhead during phases 2–4.
