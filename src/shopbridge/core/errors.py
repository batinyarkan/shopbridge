from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from shopbridge.core.observability import get_correlation_id


class ProblemDetailsError(Exception):
    """RFC 9457 Problem Details structured API error."""

    def __init__(
        self,
        *,
        status: int,
        title: str,
        detail: str,
        error_code: str,
        retryable: bool = False,
        problem_type: str | None = None,
        extensions: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.title = title
        self.detail = detail
        self.error_code = error_code
        self.retryable = retryable
        self.problem_type = (
            problem_type or f"https://shopbridge.internal/errors/{error_code.lower()}"
        )
        self.extensions = extensions or {}

    def to_payload(self, instance: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": self.problem_type,
            "title": self.title,
            "status": self.status,
            "detail": self.detail,
            "instance": instance,
            "error_code": self.error_code,
            "retryable": self.retryable,
            "correlation_id": get_correlation_id(),
        }
        payload.update(self.extensions)
        return payload


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ProblemDetailsError)
    async def handle_problem_details(request: Request, exc: ProblemDetailsError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content=exc.to_payload(str(request.url.path)),
            media_type="application/problem+json",
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        problem = ProblemDetailsError(
            status=422,
            title="Contract Validation Failed",
            detail="Request payload violated the API schema contract.",
            error_code="SCHEMA_VALIDATION_FAILED",
            retryable=False,
            extensions={"violations": exc.errors()},
        )
        return JSONResponse(
            status_code=422,
            content=problem.to_payload(str(request.url.path)),
            media_type="application/problem+json",
        )
