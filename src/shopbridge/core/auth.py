from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any

from shopbridge.config import Settings
from shopbridge.core.errors import ProblemDetailsError


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))


@dataclass(frozen=True)
class PrincipalClaims:
    """Validated OAuth2 / JWT principal supporting RFC 8693 `act` delegation for AI agents."""

    subject: str
    scopes: frozenset[str]
    delegated_by: str | None
    client_type: str  # "service" | "ai_agent" | "operator"

    def has_scope(self, required: str) -> bool:
        return required in self.scopes or "admin:*" in self.scopes


class TokenAuthenticator:
    """RFC 7519 HS256 JWT issuer and verifier with strict audience, issuer, and scope checks."""

    def __init__(self, settings: Settings) -> None:
        self._secret = settings.jwt_secret.encode("utf-8")
        self._issuer = settings.jwt_issuer
        self._audience = settings.jwt_audience

    def mint_token(
        self,
        *,
        subject: str,
        scopes: list[str],
        ttl_seconds: int = 900,
        delegated_by: str | None = None,
        client_type: str = "service",
    ) -> str:
        now = int(time.time())
        header = {"alg": "HS256", "typ": "JWT"}
        payload: dict[str, Any] = {
            "iss": self._issuer,
            "aud": self._audience,
            "sub": subject,
            "iat": now,
            "exp": now + ttl_seconds,
            "scope": " ".join(sorted(set(scopes))),
            "client_type": client_type,
        }
        if delegated_by:
            payload["act"] = {"sub": delegated_by}

        signing_input = (
            f"{_b64url_encode(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
            f"{_b64url_encode(json.dumps(payload, separators=(',', ':')).encode('utf-8'))}"
        )
        sig = hmac.new(self._secret, signing_input.encode("ascii"), hashlib.sha256).digest()
        return f"{signing_input}.{_b64url_encode(sig)}"

    def verify_bearer_token(self, token: str) -> PrincipalClaims:
        parts = token.split(".")
        if len(parts) != 3:
            raise ProblemDetailsError(
                status=401,
                title="Malformed Access Token",
                detail="Bearer token is not a valid three-segment JWT.",
                error_code="AUTH_TOKEN_MALFORMED",
            )
        header_b64, payload_b64, sig_b64 = parts
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(self._secret, signing_input, hashlib.sha256).digest()

        try:
            provided_sig = _b64url_decode(sig_b64)
            header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except Exception as exc:
            raise ProblemDetailsError(
                status=401,
                title="Invalid Token Encoding",
                detail="JWT segments could not be decoded.",
                error_code="AUTH_TOKEN_DECODE_FAILED",
            ) from exc

        if header.get("alg") != "HS256" or not hmac.compare_digest(expected_sig, provided_sig):
            raise ProblemDetailsError(
                status=401,
                title="Token Signature Verification Failed",
                detail="JWT signature or algorithm mismatch.",
                error_code="AUTH_SIGNATURE_INVALID",
            )

        now = int(time.time())
        if int(payload.get("exp", 0)) < now:
            raise ProblemDetailsError(
                status=401,
                title="Token Expired",
                detail="Access token lifetime has elapsed.",
                error_code="AUTH_TOKEN_EXPIRED",
            )

        if payload.get("iss") != self._issuer or payload.get("aud") != self._audience:
            raise ProblemDetailsError(
                status=403,
                title="Invalid Token Claims",
                detail="JWT issuer or audience does not match this gateway.",
                error_code="AUTH_CLAIMS_MISMATCH",
            )

        raw_scope = str(payload.get("scope", ""))
        scopes = frozenset(s for s in raw_scope.split(" ") if s)
        act = payload.get("act")
        delegated_by = act.get("sub") if isinstance(act, dict) else None

        return PrincipalClaims(
            subject=str(payload["sub"]),
            scopes=scopes,
            delegated_by=delegated_by,
            client_type=str(payload.get("client_type", "service")),
        )


def compute_shopify_hmac_base64(secret: str, raw_body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def verify_shopify_webhook_hmac(secret: str, raw_body: bytes, signature_header: str | None) -> None:
    if not signature_header:
        raise ProblemDetailsError(
            status=401,
            title="Missing Webhook Signature",
            detail="X-Shopify-Hmac-Sha256 header is required for webhook ingestion.",
            error_code="WEBHOOK_HMAC_MISSING",
        )
    expected = compute_shopify_hmac_base64(secret, raw_body)
    if not hmac.compare_digest(expected, signature_header.strip()):
        raise ProblemDetailsError(
            status=401,
            title="Invalid Webhook Signature",
            detail="Shopify HMAC-SHA256 verification failed.",
            error_code="WEBHOOK_HMAC_INVALID",
        )
