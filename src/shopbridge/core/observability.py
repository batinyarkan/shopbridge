from __future__ import annotations

import contextvars
import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

_correlation_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar(
    "correlation_id", default=""
)


def set_correlation_id(cid: str | None = None) -> str:
    value = cid.strip() if cid and cid.strip() else f"corr-{uuid.uuid4().hex[:16]}"
    _correlation_id_ctx.set(value)
    return value


def get_correlation_id() -> str:
    cid = _correlation_id_ctx.get()
    if not cid:
        return set_correlation_id()
    return cid


class StructuredJsonFormatter(logging.Formatter):
    """CloudWatch / Datadog compatible single-line JSON log formatter."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "correlation_id": _correlation_id_ctx.get() or "unassigned",
        }
        extra_fields = getattr(record, "structured", None)
        if isinstance(extra_fields, dict):
            payload.update(extra_fields)
        return json.dumps(payload, default=str)


def get_structured_logger(name: str = "shopbridge") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(StructuredJsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


class MetricsRegistry:
    """Thread-safe Prometheus text-exposition metrics registry (zero external deps)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}

    def inc(self, name: str, value: float = 1.0, **labels: str) -> None:
        label_key = tuple(sorted((k, str(v)) for k, v in labels.items()))
        with self._lock:
            key = (name, label_key)
            self._counters[key] = self._counters.get(key, 0.0) + value

    def set_gauge(self, name: str, value: float, **labels: str) -> None:
        label_key = tuple(sorted((k, str(v)) for k, v in labels.items()))
        with self._lock:
            self._gauges[(name, label_key)] = value

    def snapshot(self) -> dict[str, float]:
        with self._lock:
            out: dict[str, float] = {}
            for (name, labels), val in {**self._counters, **self._gauges}.items():
                suffix = ",".join(f"{k}={v}" for k, v in labels)
                key = f"{name}{{{suffix}}}" if suffix else name
                out[key] = val
            return out

    def render_prometheus(self) -> str:
        lines: list[str] = []
        with self._lock:
            for (name, labels), val in sorted(self._counters.items()):
                lines.append(self._format_line(name, labels, val))
            for (name, labels), val in sorted(self._gauges.items()):
                lines.append(self._format_line(name, labels, val))
        return "\n".join(lines) + ("\n" if lines else "")

    @staticmethod
    def _format_line(name: str, labels: tuple[tuple[str, str], ...], val: float) -> str:
        if not labels:
            return f"{name} {val}"
        formatted = ",".join(f'{k}="{v}"' for k, v in labels)
        return f"{name}{{{formatted}}} {val}"
