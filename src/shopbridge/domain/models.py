from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class CutoverPhase(str, Enum):
    """Strangler Fig migration phases between Legacy SFCC and Shopify Plus."""

    LEGACY_PRIMARY = "LEGACY_PRIMARY"
    DUAL_WRITE_SHADOW = "DUAL_WRITE_SHADOW"
    SHOPIFY_CANARY = "SHOPIFY_CANARY"
    SHOPIFY_PRIMARY = "SHOPIFY_PRIMARY"
    LEGACY_DECOMMISSIONED = "LEGACY_DECOMMISSIONED"


class IdempotencyStatus(str, Enum):
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    DEAD_LETTERED = "DEAD_LETTERED"


class DriftCategory(str, Enum):
    MISSING_IN_TARGET = "MISSING_IN_TARGET"
    MISSING_IN_LEGACY = "MISSING_IN_LEGACY"
    TOTAL_AMOUNT_MISMATCH = "TOTAL_AMOUNT_MISMATCH"
    STATUS_MISMATCH = "STATUS_MISMATCH"
    INVENTORY_DRIFT = "INVENTORY_DRIFT"


class CustomerPII(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: str = Field(..., min_length=2, max_length=64)
    email: str = Field(..., pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    full_name: str = Field(..., min_length=1, max_length=120)
    phone: str | None = Field(default=None, max_length=32)
    shipping_postal_code: str = Field(..., min_length=2, max_length=20)
    country_code: str = Field(..., min_length=2, max_length=2)


class OrderLineItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku: str = Field(..., min_length=2, max_length=64)
    quantity: int = Field(..., gt=0, le=10000)
    unit_price_cents: int = Field(..., ge=0)

    @property
    def subtotal_cents(self) -> int:
        return self.quantity * self.unit_price_cents


class CanonicalOrder(BaseModel):
    """Anti-Corruption Layer (ACL) canonical order contract shielding ERP/OMS from vendor APIs."""

    model_config = ConfigDict(extra="forbid")

    external_order_id: str = Field(..., min_length=3, max_length=64)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    customer: CustomerPII
    items: list[OrderLineItem] = Field(..., min_length=1)
    tax_cents: int = Field(default=0, ge=0)
    shipping_cents: int = Field(default=0, ge=0)
    total_cents: int = Field(..., ge=0)
    financial_status: str = Field(default="PAID")
    source_channel: str = Field(default="web_storefront")
    simulate_target_failure: bool = Field(
        default=False,
        description="Deterministic fault injection flag for testing DLQ and rollback flows.",
    )

    @field_validator("currency")
    @classmethod
    def uppercase_currency(cls, value: str) -> str:
        return value.upper()

    def expected_total_cents(self) -> int:
        items_sum = sum(item.subtotal_cents for item in self.items)
        return items_sum + self.tax_cents + self.shipping_cents


class CutoverState(BaseModel):
    phase: CutoverPhase
    canary_percentage: int = Field(default=0, ge=0, le=100)
    updated_at: str = Field(default_factory=utc_now_iso)
    updated_by: str = Field(default="system-bootstrap")
    reason: str = Field(default="Initial migration state")


class CutoverTransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_phase: CutoverPhase
    canary_percentage: int = Field(default=0, ge=0, le=100)
    reason: str = Field(..., min_length=5, max_length=280)


class RollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    incident_ticket: str = Field(..., min_length=3, max_length=64)
    reason: str = Field(..., min_length=5, max_length=280)


class VendorSyncReceipt(BaseModel):
    vendor: str
    vendor_resource_id: str
    protocol: str
    status: str
    total_cents: int
    metadata: dict[str, Any] = Field(default_factory=dict)


class OrderMigrationResult(BaseModel):
    external_order_id: str
    active_phase: CutoverPhase
    primary_target: str
    receipts: list[VendorSyncReceipt]
    replayed_from_idempotency: bool = False
    processed_at: str = Field(default_factory=utc_now_iso)


class DriftRecord(BaseModel):
    reconciliation_id: str
    entity_type: str
    entity_key: str
    category: DriftCategory
    legacy_value: Any
    shopify_value: Any
    severity: str
    detected_at: str = Field(default_factory=utc_now_iso)


class ReconciliationReport(BaseModel):
    run_id: str
    checked_orders: int
    checked_skus: int
    drift_count: int
    drifts: list[DriftRecord]
    bigquery_rows_exported: int
    executed_at: str = Field(default_factory=utc_now_iso)


class InventoryAdjustRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku: str = Field(..., min_length=2, max_length=64)
    delta: int = Field(..., description="Signed quantity delta")
    location_code: str = Field(default="US-EAST-WH1", min_length=2, max_length=32)
    reason: str = Field(..., min_length=4, max_length=200)
