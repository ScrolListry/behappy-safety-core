"""Live-order reconciliation primitives.

The broker is the position authority.  This module keeps its decision logic
pure so the ticker can be tested against recorded broker responses without a
database or a running worker.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping

from behappy.brokers.base import BrokerPosition, OrderStatus

PENDING_ORDER_STATUSES = frozenset(
    {"SUBMITTING", "UNKNOWN", "TRANSIT", "PENDING", "PART_TRADED", "CANCEL_REQUESTED"}
)
TERMINAL_ORDER_STATUSES = frozenset({"TRADED", "REJECTED", "CANCELLED", "DRY_RUN"})
_STATUS_RANK = {"SUBMITTING": 0, "UNKNOWN": 0, "TRANSIT": 1, "PENDING": 2, "PART_TRADED": 3,
                "CANCEL_REQUESTED": 4}
_SENSITIVE_EVIDENCE_KEY = re.compile(
    r"(?:token|secret|password|authorization|api.?key)", re.IGNORECASE
)
_EVIDENCE_LIMIT_BYTES = 4096


@dataclass(frozen=True)
class OrderResolution:
    """The durable state chosen from one broker status observation."""

    status: str
    write_fill: bool = False


def fill_quantity_problem(order: Mapping[str, Any], filled_qty: Any) -> str | None:
    """Return why a broker fill quantity cannot represent this order."""
    try:
        quantity = Decimal(str(filled_qty))
    except (InvalidOperation, TypeError, ValueError):
        return "filled quantity is not finite"
    if not quantity.is_finite():
        return "filled quantity is not finite"
    if quantity <= 0:
        return "filled quantity must be greater than zero"
    if quantity != quantity.to_integral_value():
        return "filled quantity must be integral"

    wire_order = order.get("order") or {}
    try:
        ordered_quantity = Decimal(str(wire_order.get("quantity")))
    except (InvalidOperation, TypeError, ValueError):
        return "ordered quantity is unavailable"
    if not ordered_quantity.is_finite() or ordered_quantity <= 0:
        return "ordered quantity is unavailable"
    if quantity > ordered_quantity:
        return "filled quantity exceeds ordered quantity"

    if str(wire_order.get("exchange_segment") or "").strip().upper() == "NSE_FNO":
        try:
            lot_size = Decimal(str(wire_order.get("lot_size")))
        except (InvalidOperation, TypeError, ValueError):
            return "F&O lot size is missing or invalid"
        if not lot_size.is_finite() or lot_size <= 0:
            return "F&O lot size is missing or invalid"
        if quantity % lot_size:
            return "filled quantity is not a whole F&O lot"
    return None


def broker_evidence(payload: Any, reason: str, at: datetime) -> dict[str, Any]:
    """Copy and scrub a refused broker reply into bounded audit evidence."""

    def scrub(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {
                key: scrub(item)
                for key, item in value.items()
                if str(key).casefold() != "dhanclientid"
                and not _SENSITIVE_EVIDENCE_KEY.search(str(key))
            }
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, tuple):
            return [scrub(item) for item in value]
        return copy.deepcopy(value)

    scrubbed = scrub(payload)
    serialized = json.dumps(scrubbed, default=str, ensure_ascii=False, separators=(",", ":"))
    evidence: dict[str, Any] = {"reason": reason, "at": at.isoformat(), "payload": scrubbed}
    if len(serialized.encode("utf-8")) > _EVIDENCE_LIMIT_BYTES:
        truncated = serialized.encode("utf-8")[:_EVIDENCE_LIMIT_BYTES].decode("utf-8", "ignore")
        evidence["payload"] = truncated
        evidence["truncated"] = True
    return evidence


def broker_status_state(status: str, filled_qty: float = 0) -> str:
    """Normalize Dhan's wire statuses to the local durable order states."""
    status = str(status or "UNKNOWN").strip().upper()
    if status == "TRADED":
        return "TRADED"
    # A cancelled/expired remainder can still contain a genuine partial fill.
    # A partial status remains pending so reconciliation observes the terminal
    # quantity rather than recording an incomplete trade.
    if filled_qty > 0 and status in {"CANCELLED", "EXPIRED"}:
        return "TRADED"
    if status == "REJECTED":
        return "REJECTED"
    if status in {"CANCELLED", "EXPIRED"}:
        return "CANCELLED"
    if status == "DRY_RUN":
        return "DRY_RUN"
    if status in {"PART_TRADED", "PARTIALLY_FILLED"}:
        return "PART_TRADED"
    if status in {"PENDING", "OPEN", "TRIGGER_PENDING"}:
        return "PENDING"
    if status == "TRANSIT":
        return "TRANSIT"
    return "UNKNOWN"


def unmatched_broker_open_orders(
    orders_payload: Any, local_orders: Iterable[Mapping[str, Any]]
) -> list[dict[str, Any]] | None:
    """Return the broker's working orders that no pending local order accounts for.

    ``None`` means the order book could not be read. Callers must treat that as
    unknown, never as "no open orders". A working order that nothing local owns
    must block trading. It must not disappear from view.
    """
    rows = orders_payload if isinstance(orders_payload, list) else (
        orders_payload.get("data") if isinstance(orders_payload, Mapping) else None
    )
    if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
        return None

    pending_ids: set[str] = set()
    pending_tags: set[str] = set()
    for local in local_orders:
        if str(local.get("status") or "").upper() not in PENDING_ORDER_STATUSES:
            continue
        if local.get("broker_order_id"):
            pending_ids.add(str(local["broker_order_id"]))
        if local.get("client_order_tag"):
            # Same transform DhanBroker.order_payload applies on the wire.
            pending_tags.add(str(local["client_order_tag"]).replace("-", "")[:30])

    unmatched: list[dict[str, Any]] = []
    for row in rows:
        try:
            filled_qty = float(row.get("filledQty") or 0)
        except (TypeError, ValueError):
            filled_qty = 0.0  # unreadable fill cannot prove the order is finished
        if broker_status_state(row.get("orderStatus"), filled_qty) in TERMINAL_ORDER_STATUSES:
            continue
        order_id = str(row.get("orderId") or "")
        correlation_id = str(row.get("correlationId") or "")
        if (order_id and order_id in pending_ids) or (
            correlation_id and correlation_id in pending_tags
        ):
            continue
        unmatched.append(dict(row))
    return unmatched


def resolve_order_status(order: Mapping[str, Any], update: OrderStatus) -> OrderResolution:
    """Resolve a poll idempotently, never regressing a durable terminal state."""
    current = str(order.get("status") or "UNKNOWN").upper()
    if current in TERMINAL_ORDER_STATUSES:
        return OrderResolution(current)
    incoming = broker_status_state(str(update.status), float(update.filled_qty))
    # Polling may observe a cached, older status after a newer one.  Pending
    # progress is monotonic too, so PART_TRADED cannot become PENDING again.
    if incoming in PENDING_ORDER_STATUSES and _STATUS_RANK.get(incoming, 0) < _STATUS_RANK.get(current, 0):
        incoming = current
    if incoming == "TRADED" and (float(update.filled_qty) <= 0 or update.average_price is None):
        # Do not turn a malformed terminal response into an un-audited trade.
        # A later poll can still supply the documented filledQty/average price.
        return OrderResolution(current)
    return OrderResolution(
        incoming,
        write_fill=incoming == "TRADED" and float(update.filled_qty) > 0 and update.average_price is not None,
    )


def stale_limit_order(order: Mapping[str, Any], now: datetime, max_age_seconds: float = 300) -> bool:
    """Whether an unfilled LIMIT order should have its cancellation requested."""
    if str(order.get("status") or "").upper() not in PENDING_ORDER_STATUSES:
        return False
    if order.get("cancel_requested_at") or not order.get("broker_order_id"):
        return False
    if str((order.get("order") or {}).get("order_type") or "LIMIT").upper() != "LIMIT":
        return False
    created = order.get("created_at")
    if not isinstance(created, datetime):
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (now - created).total_seconds() >= max_age_seconds


def positions_by_instrument(positions: list[BrokerPosition]) -> dict[str, BrokerPosition]:
    """Return one broker snapshot entry per canonical instrument id."""
    return {position.instrument.id: position for position in positions}


FLAT_CONFIRMATION_POLLS = 3
FLAT_CONFIRMATION_MIN_SECONDS = 120
FLAT_EXPLAINED_BY_SELL_SECONDS = 900
FLAT_HOLD_REASON = "broker reported no position"


def _as_utc(value: Any) -> datetime | None:
    """Parse a datetime or ISO string to an aware UTC datetime; ``None`` if unreadable."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def sell_explains_flat(orders: Iterable[Mapping[str, Any]], now: datetime) -> bool:
    """Whether a local SELL accounts for the broker showing no position.

    A SELL that is still pending and was created, or one that filled, within
    the last ``FLAT_EXPLAINED_BY_SELL_SECONDS`` is the bot's own exit. A SELL
    stuck pending for longer explains nothing, so it cannot bypass the
    multi-reading guard forever. A missing, unreadable or future ``created_at``
    / ``filled_at`` does not explain anything (fail closed).
    """
    for order in orders:
        wire = order.get("order")
        if not isinstance(wire, Mapping):
            continue
        if str(wire.get("side") or "").strip().upper() != "SELL":
            continue
        status = str(order.get("status") or "").strip().upper()
        if status in PENDING_ORDER_STATUSES:
            stamp = _as_utc(order.get("created_at"))
        elif status == "TRADED":
            stamp = _as_utc(order.get("filled_at"))
        else:
            continue
        if stamp is not None and (
            0 <= (now - stamp).total_seconds() <= FLAT_EXPLAINED_BY_SELL_SECONDS
        ):
            return True
    return False


def unconfirmed_flat_hold(
    state: Mapping[str, Any],
    local_qty: float,
    broker_qty: float,
    sell_explains: bool,
    now: datetime,
    evidence_payload: Any = None,
    *,
    defer_adoption: bool = False,
) -> dict[str, Any] | None:
    """Decide whether "the broker shows no position" may be believed yet.

    Dhan has no snapshot-complete flag, so one empty list from a hiccup is
    indistinguishable from a real flat. Returns ``None`` to adopt the flat, or
    the ``reconcile_hold`` dict to store while local state stays untouched.
    ``defer_adoption`` keeps the hold even once the flat is confirmed.
    """
    if local_qty <= 0 or broker_qty != 0 or sell_explains:
        return None

    detected_at = now
    confirmations = 1
    previous = state.get("reconcile_hold")
    if isinstance(previous, Mapping) and previous.get("reason") == FLAT_HOLD_REASON:
        first_seen = _as_utc(previous.get("detected_at"))
        count = previous.get("confirmations")
        # Unreadable history restarts the count: fail closed.
        if first_seen is not None and isinstance(count, int) and not isinstance(count, bool) \
                and count >= 1:
            detected_at = first_seen
            confirmations = count + 1

    if (
        not defer_adoption
        and confirmations >= FLAT_CONFIRMATION_POLLS
        and (now - detected_at).total_seconds() >= FLAT_CONFIRMATION_MIN_SECONDS
    ):
        return None
    return {
        "reason": FLAT_HOLD_REASON,
        "local_qty": local_qty,
        "detected_at": detected_at.isoformat(),
        "confirmations": confirmations,
        "evidence": broker_evidence(evidence_payload, FLAT_HOLD_REASON, now),
    }


def project_broker_position(state: Mapping[str, Any], position: BrokerPosition | None) -> dict[str, Any]:
    """Make the local live projection match the broker snapshot exactly."""
    out = dict(state)
    qty = float(position.qty) if position else 0.0
    out["position_qty"] = qty
    out["avg_price_inr"] = float(position.average_price) if position and qty else 0.0
    # Stage 5b admits only CNC NSE cash equity, never live shorts.
    out["short_qty"] = 0.0
    out["short_avg_price_inr"] = 0.0
    return out


def live_trade_from_fill(
    *, order: Mapping[str, Any], bot: Mapping[str, Any], status: OrderStatus,
    trade_id: str, created_at: datetime, usd_to_inr: float,
) -> dict[str, Any]:
    """Create the shared trade shape using only the actual broker fill price."""
    filled_qty = float(status.filled_qty)
    price_inr = float(status.average_price or 0)
    side = str((order.get("order") or {}).get("side") or "").lower()
    local_state = bot.get("state") or {}
    entry_avg = float(order.get("entry_avg_price_inr") or 0)
    avg = entry_avg if entry_avg > 0 else float(local_state.get("avg_price_inr") or 0)
    realized = (price_inr - avg) * filled_qty if side == "sell" and avg > 0 else 0.0
    return {
        "id": trade_id,
        "user_id": order["user_id"],
        "bot_id": order["bot_id"],
        "bot_name": bot.get("name"),
        "symbol": (order.get("order") or {}).get("symbol") or bot.get("symbol"),
        "market": "nse",
        "side": side,
        "qty": filled_qty,
        "price_inr": price_inr,
        "price_usd": price_inr / usd_to_inr if usd_to_inr else 0.0,
        "value_inr": filled_qty * price_inr,
        "realized_pnl_inr": realized,
        "quoted_price_usd": None,
        "cost_inr": 0.0,
        "cost_model": {"source": "broker_actual_fill"},
        "reason": "Broker reconciliation fill",
        "paper": False,
        "execution_mode": "live",
        "manual": False,
        "initiated_by": "bot",
        "strategy_version_id": order.get("strategy_version_id"),
        "strategy_version": bot.get("strategy_version"),
        "broker_order_id": status.broker_order_id,
        "created_at": created_at.isoformat(),
    }
