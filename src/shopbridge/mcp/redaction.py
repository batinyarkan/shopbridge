from __future__ import annotations

from typing import Any

SENSITIVE_KEYS = frozenset(
    {"email", "phone", "full_name", "customer_name", "shipping_postal_code", "zip", "name"}
)
SECRET_ARG_KEYS = frozenset({"token", "secret", "password", "authorization", "approval_token"})


def _mask_email(value: str) -> str:
    if "@" not in value:
        return "***"
    local, domain = value.split("@", 1)
    prefix = local[0] if local else "*"
    return f"{prefix}***@{domain}"


def redact_pii(data: Any) -> Any:
    """Recursively masks customer PII fields before returning vendor payloads to LLM context."""
    if isinstance(data, dict):
        redacted: dict[str, Any] = {}
        for key, val in data.items():
            lower_k = key.lower()
            if lower_k == "email" and isinstance(val, str):
                redacted[key] = _mask_email(val)
            elif lower_k in SENSITIVE_KEYS and val is not None:
                str_val = str(val)
                redacted[key] = f"{str_val[:1]}***" if str_val else "***"
            else:
                redacted[key] = redact_pii(val)
        return redacted
    if isinstance(data, list):
        return [redact_pii(item) for item in data]
    return data


def sanitize_audit_args(args: dict[str, Any]) -> dict[str, Any]:
    """Strips secret/credential fields from MCP tool arguments prior to immutable audit logging."""
    clean: dict[str, Any] = {}
    for k, v in args.items():
        if k.lower() in SECRET_ARG_KEYS:
            clean[k] = "[REDACTED]"
        else:
            clean[k] = v
    return clean
