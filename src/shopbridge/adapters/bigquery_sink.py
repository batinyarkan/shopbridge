from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from shopbridge.domain.models import DriftRecord


class BigQueryReconciliationSink:
    """Analytics warehouse sink writing BigQuery Streaming API compatible NDJSON rows.

    Target BigQuery Table Schema: `commerce_migration.reconciliation_drift_events`
    """

    def __init__(self, export_path: str) -> None:
        self._export_path = Path(export_path)
        self._export_path.parent.mkdir(parents=True, exist_ok=True)

    def stream_drift_rows(self, run_id: str, drifts: list[DriftRecord]) -> int:
        if not drifts:
            return 0
        lines: list[str] = []
        for drift in drifts:
            row: dict[str, Any] = {
                "insertId": drift.reconciliation_id,
                "json": {
                    "run_id": run_id,
                    "reconciliation_id": drift.reconciliation_id,
                    "entity_type": drift.entity_type,
                    "entity_key": drift.entity_key,
                    "drift_category": drift.category.value,
                    "legacy_value": json.dumps(drift.legacy_value),
                    "shopify_value": json.dumps(drift.shopify_value),
                    "severity": drift.severity,
                    "detected_at": drift.detected_at,
                },
            }
            lines.append(json.dumps(row, sort_keys=True))

        with self._export_path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        return len(lines)
