# Shopbridge

Strangler-Fig migration service, idempotent reconciliation engine, and scoped MCP gateway for transitioning retail commerce workloads from Legacy Salesforce Commerce Cloud (OCAPI REST) to Shopify Plus (GraphQL Admin API).

Runs locally via Python 3.10+ or Docker Compose (`127.0.0.1:8090`) backed by a WAL-mode SQLite ledger and deterministic vendor/BigQuery adapters. Production AWS infrastructure definitions (ECS Fargate, EventBridge, SQS FIFO + DLQ, Secrets Manager) live in [`infra/aws/main.tf`](./infra/aws/main.tf).

---

## Architectural Overview

`shopbridge` solves three high-risk engineering problems in enterprise retail platform migrations:

1. **Sequenced Legacy-to-Shopify Plus Migration (`Strangler Fig + ACL`)**: Decouples ERP, 3PL/WMS, and finance pipelines from commerce engine replacement via a canonical domain contract and a 5-stage live cutover state machine with `<5s` emergency rollback.
2. **At-Most-Once Financial & Inventory Integrity**: Enforces SHA-256 payload-fingerprinted idempotency, HMAC-verified Shopify webhook deduplication, controlled Dead-Letter Queue (DLQ) dry-run/live replay, and automated cross-platform parity reconciliation streaming into BigQuery.
3. **Zero-Trust MCP Security Gateway**: Exposes commerce operations over Model Context Protocol (JSON-RPC 2.0) without granting callers raw vendor API keys. Enforces OAuth2 delegated scopes (`RFC 8693`), tool-level blast-radius caps, automatic customer PII redaction, and a SHA-256 hash-chained audit ledger.

```mermaid
flowchart LR
    ERP["ERP / OMS Connectors"] -->|"REST + Idempotency-Key"| API["Shopbridge API & Security Shield"]
    SHP_WH["Shopify Webhooks"] -->|"X-Shopify-Hmac-Sha256"| API
    AGENT["AI Ops Agent (MCP)"] -->|"Delegated JWT (mcp:*)"| MCP["Zero-Trust MCP Gateway"]

    API --> IDEM["SHA-256 Idempotency & DLQ"]
    IDEM --> ROUTER["Strangler-Fig Cutover Router"]
    MCP -->|"Policy PEP + PII Redactor"| ROUTER
    MCP -->|"Hash-Chained Ledger"| AUDIT[("Immutable MCP Audit Log")]

    ROUTER -->|"OCAPI REST v24.5"| SFCC["Legacy SFCC Adapter"]
    ROUTER -->|"GraphQL Admin 2025-01"| SHOPIFY["Shopify Plus Adapter"]

    SFCC --> RECON["Parity Reconciliation Engine"]
    SHOPIFY --> RECON
    RECON -->|"NDJSON Stream"| BQ[("BigQuery Drift Sink")]
```

### Migration Cutover Lifecycle

```mermaid
stateDiagram-v2
    [*] --> LEGACY_PRIMARY
    LEGACY_PRIMARY --> DUAL_WRITE_SHADOW: Enable live GraphQL shadow sync
    DUAL_WRITE_SHADOW --> SHOPIFY_CANARY: Parity gate passed (0 critical drift)
    SHOPIFY_CANARY --> SHOPIFY_PRIMARY: 5% -> 25% -> 50% -> 100% ramp
    SHOPIFY_PRIMARY --> LEGACY_DECOMMISSIONED: T+30d settlement window closed

    DUAL_WRITE_SHADOW --> LEGACY_PRIMARY: Emergency Rollback (<5s)
    SHOPIFY_CANARY --> LEGACY_PRIMARY: Emergency Rollback (<5s)
    SHOPIFY_PRIMARY --> LEGACY_PRIMARY: Emergency Rollback (<5s)
```

---

## Key Engineering Standards

- **API Contracts & Error Handling**: Strict Pydantic v2 schemas (`extra="forbid"`) and **RFC 9457 Problem Details** (`application/problem+json`) carrying `error_code`, `retryable`, and `correlation_id`.
- **Authentication & Delegation**: Stateless RFC 7519 HS256 JWT validation with OAuth2 scopes, RFC 8693 `act` human-delegator claims for AI agents, and constant-time `X-Shopify-Hmac-Sha256` webhook signature verification.
- **Hardened Ingress Baseline**:
  - Container binds strictly to `127.0.0.1:8090:8090` (terminates behind Tailscale Funnel / Cloudflare Tunnel / AWS ALB).
  - Exploit Path Shield immediately rejects automated recon probes (`.env`, `.git`, `.php`, `wp-`, `actuator`) with `HTTP 429`.
  - Production `Host` header verification blocks direct IP requests; OpenAPI docs disabled when `ENVIRONMENT=production`; protected routes require authorized `X-App-Client` signatures.
- **Observability**: End-to-end `X-Correlation-ID` propagation, single-line structured JSON logs, and a zero-dependency Prometheus `/metrics` endpoint.

---

## Quickstart

### 1. Run Automated Verification Suite

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

### 2. Start Local Service (or Docker Compose)

```bash
# Direct Uvicorn execution (Development mode enables /docs and /v1/auth/dev-token)
PYTHONPATH=src ENVIRONMENT=development uvicorn shopbridge.api.app:create_app --factory --host 127.0.0.1 --port 8090

# Or hardened production container on 127.0.0.1:8090
docker compose up --build -d
```

### 3. Sample Workflow: Mint Scoped Agent Token & Invoke MCP Gateway

```bash
# 1. Mint a narrow-scope AI Agent JWT (delegated by operator@acme.com)
TOKEN=$(curl -s -X POST http://127.0.0.1:8090/v1/auth/dev-token \
  -H "X-App-Client: shopbridge-cli" \
  -H "Content-Type: application/json" \
  -d '{
    "subject": "agent-triage-bot",
    "client_type": "ai_agent",
    "delegated_by": "staff.lead@acme.com",
    "scopes": ["mcp:orders:read", "mcp:reconciliation:run", "mcp:inventory:adjust"]
  }' | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

# 2. Discover permitted MCP tools (high-risk rollback tool is automatically hidden from AI agents)
curl -s -X POST http://127.0.0.1:8090/v1/mcp/rpc \
  -H "Authorization: Bearer $TOKEN" \
  -H "X-App-Client: mcp-agent-runtime" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}'
```

---

## Architecture Decision Records & Runbooks

- [ADR-0001: Strangler-Fig Migration & Anti-Corruption Layer (Rebuild vs. Rewire)](./docs/adr/0001-strangler-fig-shopify-migration.md)
- [ADR-0002: Payload-Fingerprinted Idempotency, DLQ Replay & BigQuery Reconciliation](./docs/adr/0002-idempotency-replay-and-reconciliation.md)
- [ADR-0003: Zero-Trust Security Model for MCP Servers Exposing Vendor APIs](./docs/adr/0003-mcp-agent-security-model.md)
- [Production Cutover & `<5s` Emergency Rollback Runbook](./docs/CUTOVER_RUNBOOK.md)
- [AWS ECS Fargate + EventBridge + SQS FIFO Terraform Configuration](./infra/aws/main.tf)

---

## Repository Layout

```text
shopbridge/
├── docs/
│   ├── CUTOVER_RUNBOOK.md
│   └── adr/                         # MADR architectural decision records
├── infra/aws/main.tf                # Production AWS ECS / EventBridge / SQS FIFO IaC
├── src/shopbridge/
│   ├── adapters/                    # Shopify GraphQL, Legacy SFCC REST, BigQuery NDJSON sink
│   ├── api/                         # FastAPI routes, DI container, security shield middleware
│   ├── core/                        # Auth/JWT, RFC 9457 errors, Idempotency, Cutover, Replay, Reconciliation
│   ├── domain/                      # Canonical ACL Pydantic v2 models
│   └── mcp/                         # Zero-Trust MCP JSON-RPC gateway, PEP policy, PII redactor, hash-chain audit
└── tests/                           # End-to-end contract, migration, replay, and MCP security tests
```
