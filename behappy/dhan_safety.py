from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from behappy.settings import load_settings

PENDING_DHAN_STATUSES = {"UNKNOWN", "TRANSIT", "PENDING"}
FINAL_DHAN_STATUSES = {"REJECTED", "CANCELLED", "TRADED", "EXPIRED"}

SEGMENT_RULES = {
    "NSE_EQ": {"products": {"CNC"}, "order_types": {"LIMIT"}, "qty_step": 1},
    # This is deliberately not an enablement switch.  Settings still defaults
    # LIVE_ENABLED_SEGMENTS to NSE_EQ, so a clean checkout cannot trade F&O.
    "NSE_FNO": {
        "products": {"MARGIN", "INTRADAY"},
        "order_types": {"LIMIT"},
        "qty_step": 1,
        "tick_size": Decimal("0.05"),
    },
}
# Only NSE_EQ is configured by default. Adding a rule without enabling it, or
# enabling a segment without a rule, remains a fail-closed configuration.
ENABLED_SEGMENTS = load_settings().live_enabled_segments


class LiveOrderRejected(ValueError):
    pass


@dataclass(frozen=True)
class SegmentLiveLimits:
    max_order_inr: int = 1000
    max_daily_submitted_inr: int = 2000
    max_pending_orders: int = 1


@dataclass(frozen=True)
class LiveLimits:
    """Live caps indexed by segment, currently only the NSE equity row."""

    by_segment: Mapping[str, SegmentLiveLimits] = field(
        default_factory=lambda: {"NSE_EQ": SegmentLiveLimits()}
    )

    def for_segment(self, segment: str) -> SegmentLiveLimits:
        try:
            return self.by_segment[segment]
        except KeyError as exc:
            raise LiveOrderRejected(f"No live limits configured for {segment}") from exc


def validate_order_shape(order: dict[str, Any]) -> None:
    segment = order.get("exchange_segment")
    if segment not in ENABLED_SEGMENTS or segment not in SEGMENT_RULES:
        raise LiveOrderRejected(
            "NSE equity is the only enabled live segment; this segment is not enabled and configured"
        )
    rules = SEGMENT_RULES[segment]
    if order.get("product_type") not in rules["products"]:
        raise LiveOrderRejected(f"{segment} does not allow this product type")
    if order.get("order_type") not in rules["order_types"]:
        raise LiveOrderRejected("Version 1 allows LIMIT orders only")
    if order.get("transaction_type") not in {"BUY", "SELL"}:
        raise LiveOrderRejected("Order side must be BUY or SELL")
    quantity = int(order.get("quantity") or 0)
    price = float(order.get("price") or 0)
    if quantity <= 0 or quantity % rules["qty_step"]:
        raise LiveOrderRejected("Quantity must be positive")
    if price <= 0:
        raise LiveOrderRejected("Limit price must be positive")
    if segment != "NSE_FNO":
        return
    lot_size = int(order.get("lot_size") or 0)
    if lot_size <= 0 or quantity % lot_size:
        raise LiveOrderRejected("F&O quantity must be a positive whole lot in units")
    try:
        price_decimal = Decimal(str(order["price"]))
        if price_decimal % Decimal("0.05"):
            raise LiveOrderRejected("F&O limit price must be on the ₹0.05 tick")
    except (InvalidOperation, KeyError, TypeError) as exc:
        raise LiveOrderRejected("F&O limit price must be a valid decimal") from exc
    expiry = order.get("expiry")
    if not expiry:
        raise LiveOrderRejected("F&O contract expiry must be today or later")
    try:
        parsed_expiry = date.fromisoformat(str(expiry)[:10])
    except ValueError as exc:
        raise LiveOrderRejected("F&O contract expiry must be ISO formatted") from exc
    if parsed_expiry < datetime.now(timezone.utc).date():
        raise LiveOrderRejected("F&O contract expiry must be today or later")
    if order.get("option_type") not in {"CE", "PE"}:
        raise LiveOrderRejected("F&O option type must be CE or PE")


def evaluate_live_limits(
    order: dict[str, Any],
    *,
    daily_submitted_inr: float,
    pending_orders: int,
    available_funds_inr: float | None,
    holding_quantity: int | None,
    limits: LiveLimits,
) -> dict[str, Any]:
    validate_order_shape(order)
    limits_for_segment = limits.for_segment(str(order["exchange_segment"]))
    value_inr = round(int(order["quantity"]) * float(order["price"]), 2)
    if value_inr > limits_for_segment.max_order_inr:
        raise LiveOrderRejected(
            f"Order value ₹{value_inr:,.2f} exceeds the ₹{limits_for_segment.max_order_inr:,} live cap"
        )
    if daily_submitted_inr + value_inr > limits_for_segment.max_daily_submitted_inr:
        raise LiveOrderRejected(
            f"Daily submitted value would exceed ₹{limits_for_segment.max_daily_submitted_inr:,}"
        )
    if pending_orders >= limits_for_segment.max_pending_orders:
        raise LiveOrderRejected("Resolve the existing pending order before placing another")
    if order["transaction_type"] == "BUY":
        if available_funds_inr is None:
            raise LiveOrderRejected("Dhan funds are unavailable; refusing this live order")
        if value_inr > available_funds_inr:
            raise LiveOrderRejected("Insufficient Dhan funds for this order")
    else:
        if holding_quantity is None:
            raise LiveOrderRejected("Dhan holdings are unavailable; refusing this live order")
        if int(order["quantity"]) > holding_quantity:
            raise LiveOrderRejected("Sell quantity exceeds available holdings")
    return {
        "available": True,
        "value_inr": value_inr,
        "daily_after_inr": round(daily_submitted_inr + value_inr, 2),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "warnings": [
            "Manual live order",
            "NSE equity · CNC · LIMIT",
            "Open orders may fill after confirmation",
        ],
    }
