from __future__ import annotations

from typing import Any

from shopbridge.core.storage import LedgerStorage
from shopbridge.domain.models import CanonicalOrder, VendorSyncReceipt


class LegacySFCCRestAdapter:
    """Legacy Salesforce Commerce Cloud (OCAPI/SCAPI REST) Anti-Corruption Layer adapter."""

    VENDOR_KEY = "legacy_sfcc"

    def __init__(self, storage: LedgerStorage) -> None:
        self._storage = storage

    def build_ocapi_payload(self, order: CanonicalOrder) -> dict[str, Any]:
        return {
            "_v": "24.5",
            "order_no": f"SFCC-{order.external_order_id}",
            "currency": order.currency,
            "payment_status": order.financial_status.lower(),
            "customer_info": {
                "customer_no": order.customer.customer_id,
                "email": order.customer.email,
                "customer_name": order.customer.full_name,
            },
            "product_items": [
                {
                    "product_id": item.sku,
                    "quantity": item.quantity,
                    "base_price": round(item.unit_price_cents / 100.0, 2),
                }
                for item in order.items
            ],
            "tax_total": round(order.tax_cents / 100.0, 2),
            "shipping_total": round(order.shipping_cents / 100.0, 2),
            "order_total": round(order.total_cents / 100.0, 2),
            "c_migrationSource": order.source_channel,
        }

    def upsert_order(self, order: CanonicalOrder) -> VendorSyncReceipt:
        ocapi_doc = self.build_ocapi_payload(order)
        resource_id = str(ocapi_doc["order_no"])
        self._storage.record_vendor_order(
            vendor=self.VENDOR_KEY,
            external_order_id=order.external_order_id,
            vendor_resource_id=resource_id,
            total_cents=order.total_cents,
            financial_status=order.financial_status,
            payload={"ocapi_document": ocapi_doc, "customer": order.customer.model_dump()},
        )
        return VendorSyncReceipt(
            vendor=self.VENDOR_KEY,
            vendor_resource_id=resource_id,
            protocol="REST OCAPI v24.5",
            status="SYNCED",
            total_cents=order.total_cents,
            metadata={"endpoint": f"/s/AcmeUS/dw/shop/v24_5/orders/{resource_id}"},
        )
