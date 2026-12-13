from __future__ import annotations

import hashlib
from typing import Any

from shopbridge.config import Settings
from shopbridge.core.errors import ProblemDetailsError
from shopbridge.core.storage import LedgerStorage
from shopbridge.domain.models import CanonicalOrder, VendorSyncReceipt

SHOPIFY_ORDER_CREATE_MUTATION = """
mutation ShopbridgeOrderImport($order: OrderCreateOrderInput!) {
  orderCreate(order: $order) {
    order {
      id
      name
      displayFinancialStatus
      currentTotalPriceSet {
        shopMoney { amount currencyCode }
      }
    }
    userErrors { field message }
  }
}
""".strip()


class ShopifyGraphQLAdapter:
    """Shopify Plus Admin GraphQL API (2025-01) Anti-Corruption Layer adapter."""

    VENDOR_KEY = "shopify_plus"

    def __init__(self, settings: Settings, storage: LedgerStorage) -> None:
        self._store_domain = settings.shopify_store_domain
        self._api_version = settings.shopify_api_version
        self._storage = storage
        self._bucket_available = 2000.0

    @property
    def endpoint_url(self) -> str:
        return f"https://{self._store_domain}/admin/api/{self._api_version}/graphql.json"

    def build_graphql_variables(self, order: CanonicalOrder) -> dict[str, Any]:
        return {
            "order": {
                "currency": order.currency,
                "financialStatus": order.financial_status,
                "email": order.customer.email,
                "shippingAddress": {
                    "name": order.customer.full_name,
                    "zip": order.customer.shipping_postal_code,
                    "countryCode": order.customer.country_code,
                    "phone": order.customer.phone,
                },
                "lineItems": [
                    {
                        "sku": item.sku,
                        "quantity": item.quantity,
                        "priceSet": {
                            "shopMoney": {
                                "amount": f"{item.unit_price_cents / 100:.2f}",
                                "currencyCode": order.currency,
                            }
                        },
                    }
                    for item in order.items
                ],
                "tags": ["shopbridge-migrated", f"ext:{order.external_order_id}"],
            }
        }

    def upsert_order(self, order: CanonicalOrder) -> VendorSyncReceipt:
        if order.simulate_target_failure:
            raise ProblemDetailsError(
                status=503,
                title="Shopify Admin GraphQL Upstream Throttled",
                detail=f"Shopify GraphQL mutation failed for order {order.external_order_id} (THROTTLED).",
                error_code="SHOPIFY_UPSTREAM_UNAVAILABLE",
                retryable=True,
            )

        query_cost = 10 + (2 * len(order.items))
        self._bucket_available = max(100.0, self._bucket_available - query_cost)
        numeric_gid = int(
            hashlib.sha256(order.external_order_id.encode("utf-8")).hexdigest()[:12], 16
        )
        gid = f"gid://shopify/Order/{numeric_gid}"

        variables = self.build_graphql_variables(order)
        snapshot_payload = {
            "graphql_endpoint": self.endpoint_url,
            "query": SHOPIFY_ORDER_CREATE_MUTATION,
            "variables": variables,
            "customer": order.customer.model_dump(),
            "extensions": {
                "cost": {
                    "requestedQueryCost": query_cost,
                    "actualQueryCost": query_cost,
                    "throttleStatus": {
                        "maximumAvailable": 2000.0,
                        "currentlyAvailable": self._bucket_available,
                        "restoreRate": 100.0,
                    },
                }
            },
        }

        self._storage.record_vendor_order(
            vendor=self.VENDOR_KEY,
            external_order_id=order.external_order_id,
            vendor_resource_id=gid,
            total_cents=order.total_cents,
            financial_status=order.financial_status,
            payload=snapshot_payload,
        )

        return VendorSyncReceipt(
            vendor=self.VENDOR_KEY,
            vendor_resource_id=gid,
            protocol="GraphQL Admin API 2025-01",
            status="SYNCED",
            total_cents=order.total_cents,
            metadata={
                "graphql_query_cost": query_cost,
                "bucket_available": self._bucket_available,
            },
        )

    def adjust_inventory(self, *, sku: str, delta: int, location_code: str) -> dict[str, Any]:
        new_qty = self._storage.adjust_vendor_inventory(self.VENDOR_KEY, sku, delta)
        return {
            "vendor": self.VENDOR_KEY,
            "protocol": "GraphQL inventoryAdjustQuantities",
            "sku": sku,
            "location_gid": f"gid://shopify/Location/{location_code}",
            "applied_delta": delta,
            "available_qty": new_qty,
        }
