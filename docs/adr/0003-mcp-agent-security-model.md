# ADR-0003: Zero-Trust Security Model for MCP Servers Exposing Vendor APIs to AI Agents

- **Status**: Accepted
- **Deciders**: Security Architecture, Integration Engineering, AI Platform Team

## Context

Engineering and Operations teams increasingly use AI agents via the **Model Context Protocol (MCP)** to triage order drift, inspect DLQ failures, and adjust safety stock. Allowing AI agents to hold raw Shopify Plus Admin tokens or Legacy SFCC credentials creates unacceptable security risks:
- Broad vendor API tokens allow store-wide mutations beyond the agent's task.
- Prompt injection inside customer order notes or emails can exfiltrate customer PII through the LLM context window.
- Hallucinated tool arguments could zero out warehouse inventory or trigger unauthorized production cutover rollbacks.

## Decision

All AI agent access to commerce vendor APIs must route through the **Shopbridge Scoped MCP Gateway** (`/v1/mcp/rpc`) enforcing five controls:

1. **Credential Isolation & Delegated Identity (RFC 7519 + RFC 8693)**:
   - Vendor API secrets remain exclusively in AWS Secrets Manager inside the gateway container.
   - Agents authenticate with short-lived (`<= 15 min`) HS256/RS256 JWTs carrying narrow `mcp:*` scopes, `client_type: "ai_agent"`, and an `act.sub` claim recording the human operator delegating the session.

2. **Scope-Filtered Capability Discovery (`tools/list`)**:
   - `tools/list` dynamically filters tool definitions to only those permitted by the caller's scopes and `client_type`. High-risk control-plane tools (`trigger_cutover_rollback`) are hidden and hard-denied to `client_type == "ai_agent"`.

3. **Domain Blast-Radius Quotas**:
   - Per-principal sliding-window rate limits (`MCP_RATE_LIMIT_PER_MINUTE`) prevent runaway agent loops from exhausting Shopify's GraphQL leaky bucket.
   - Mutating tools enforce quantitative bounds (e.g., `adjust_shopify_safety_stock` rejects `abs(delta) > MCP_MAX_INVENTORY_DELTA`).

4. **Automatic PII Redaction Before Context Injection**:
   - Customer PII (`email`, `full_name`, `phone`, `shipping_postal_code`) is recursively masked before MCP `structuredContent` / `text` blocks return to the agent unless the token explicitly holds `mcp:pii:unmasked`.

5. **Tamper-Evident SHA-256 Hash-Chained Audit Ledger**:
   - Every `ALLOW` and `DENY` decision writes a cryptographically linked record (`prev_hash -> entry_hash`) capturing `agent_subject`, `delegated_by`, `tool_name`, secret-scrubbed arguments, and target vendor API. Integrity is verifiable on demand via `GET /v1/mcp/audit`.

## Consequences

- **Positive**: AI agents safely accelerate Tier-2 migration operations without holding vendor secrets, exposing customer PII, or risking unbounded mutations.
- **Negative**: New vendor capabilities require explicit `MCPToolSpec` registration and scope assignment before agents can invoke them.
