from __future__ import annotations

import uuid

from shopbridge.adapters.bigquery_sink import BigQueryReconciliationSink
from shopbridge.adapters.legacy_sfcc_rest import LegacySFCCRestAdapter
from shopbridge.adapters.shopify_graphql import ShopifyGraphQLAdapter
from shopbridge.core.observability import MetricsRegistry
from shopbridge.core.storage import LedgerStorage
from shopbridge.domain.models import DriftCategory, DriftRecord, ReconciliationReport


class ReconciliationEngine:
    """Detects order and inventory parity drift between Legacy SFCC and Shopify Plus."""

    def __init__(
        self,
        *,
        storage: LedgerStorage,
        bigquery_sink: BigQueryReconciliationSink,
        metrics: MetricsRegistry,
    ) -> None:
        self._storage = storage
        self._bq = bigquery_sink
        self._metrics = metrics

    def run_parity_check(self) -> ReconciliationReport:
        run_id = f"recon-{uuid.uuid4().hex[:12]}"
        drifts: list[DriftRecord] = []

        orders_by_id = self._storage.list_all_vendor_orders()
        for ext_id, vendor_map in sorted(orders_by_id.items()):
            legacy = vendor_map.get(LegacySFCCRestAdapter.VENDOR_KEY)
            shopify = vendor_map.get(ShopifyGraphQLAdapter.VENDOR_KEY)

            if legacy and not shopify:
                drifts.append(
                    DriftRecord(
                        reconciliation_id=f"{run_id}-ord-{ext_id}",
                        entity_type="order",
                        entity_key=ext_id,
                        category=DriftCategory.MISSING_IN_TARGET,
                        legacy_value=legacy["vendor_resource_id"],
                        shopify_value=None,
                        severity="HIGH",
                    )
                )
            elif shopify and not legacy:
                drifts.append(
                    DriftRecord(
                        reconciliation_id=f"{run_id}-ord-{ext_id}",
                        entity_type="order",
                        entity_key=ext_id,
                        category=DriftCategory.MISSING_IN_LEGACY,
                        legacy_value=None,
                        shopify_value=shopify["vendor_resource_id"],
                        severity="LOW",
                    )
                )
            elif legacy and shopify:
                if int(legacy["total_cents"]) != int(shopify["total_cents"]):
                    drifts.append(
                        DriftRecord(
                            reconciliation_id=f"{run_id}-amt-{ext_id}",
                            entity_type="order",
                            entity_key=ext_id,
                            category=DriftCategory.TOTAL_AMOUNT_MISMATCH,
                            legacy_value=int(legacy["total_cents"]),
                            shopify_value=int(shopify["total_cents"]),
                            severity="CRITICAL",
                        )
                    )
                if legacy["financial_status"] != shopify["financial_status"]:
                    drifts.append(
                        DriftRecord(
                            reconciliation_id=f"{run_id}-st-{ext_id}",
                            entity_type="order",
                            entity_key=ext_id,
                            category=DriftCategory.STATUS_MISMATCH,
                            legacy_value=legacy["financial_status"],
                            shopify_value=shopify["financial_status"],
                            severity="MEDIUM",
                        )
                    )

        inventory_by_sku = self._storage.list_all_inventory()
        for sku, vendor_qty in sorted(inventory_by_sku.items()):
            legacy_qty = vendor_qty.get(LegacySFCCRestAdapter.VENDOR_KEY)
            shopify_qty = vendor_qty.get(ShopifyGraphQLAdapter.VENDOR_KEY)
            if legacy_qty is not None and shopify_qty is not None and legacy_qty != shopify_qty:
                drifts.append(
                    DriftRecord(
                        reconciliation_id=f"{run_id}-inv-{sku}",
                        entity_type="inventory",
                        entity_key=sku,
                        category=DriftCategory.INVENTORY_DRIFT,
                        legacy_value=legacy_qty,
                        shopify_value=shopify_qty,
                        severity="MEDIUM",
                    )
                )

        exported = self._bq.stream_drift_rows(run_id, drifts)
        self._metrics.set_gauge("shopbridge_reconciliation_active_drifts", float(len(drifts)))
        self._metrics.inc("shopbridge_reconciliation_runs_total")

        return ReconciliationReport(
            run_id=run_id,
            checked_orders=len(orders_by_id),
            checked_skus=len(inventory_by_sku),
            drift_count=len(drifts),
            drifts=drifts,
            bigquery_rows_exported=exported,
        )
