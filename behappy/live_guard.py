"""Pure, pre-trade guardrails for future live bot execution.

Nothing here talks to a broker, database, cache, or clock.  The worker that
eventually wires this in must collect its snapshots first and pass them to
``evaluate_live_order``.  This module deliberately cannot place, cancel,
pause, or flatten an order.

Checks are ordered from cheap, definite failures to snapshots which will
eventually require a broker read.  The first failure is returned so an operator
has a useful answer instead of a generic rejection during an incident.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any, Mapping

from behappy.dhan_safety import LiveLimits

DEFAULT_MAX_ORDERS_PER_BOT_PER_DAY = 4
DEFAULT_MAX_OPEN_POSITIONS_PER_USER = 5


@dataclass(frozen=True)
class LiveOrderIntent:
    """The immutable decision a strategy proposes for one bar."""

    bot_id: str
    user_id: str
    instrument_id: str
    side: str
    quantity: float
    limit_price: float
    bar_timestamp: str | datetime
    strategy_version_id: str
    exchange_segment: str = "NSE_EQ"
    is_exit: bool = False
    # Units x live underlying spot for F&O; premium remains quantity x limit.
    underlying_exposure_inr: float | None = None

    def __post_init__(self) -> None:
        if self.side.upper() not in {"BUY", "SELL"}:
            raise ValueError("side must be BUY or SELL")
        if self.quantity <= 0:
            raise ValueError("quantity must be positive")
        if self.limit_price <= 0:
            raise ValueError("limit_price must be positive")

    @property
    def client_order_tag(self) -> str:
        return client_order_tag(
            self.bot_id,
            self.instrument_id,
            self.side,
            self.bar_timestamp,
            self.strategy_version_id,
        )


@dataclass(frozen=True)
class LiveGuardConfig:
    """Policy which is independent from broker/account snapshots."""

    max_orders_per_bot_per_day: int = DEFAULT_MAX_ORDERS_PER_BOT_PER_DAY
    max_open_positions_per_user: int = DEFAULT_MAX_OPEN_POSITIONS_PER_USER
    quote_max_age_seconds: Mapping[str, float] = field(
        default_factory=lambda: {"cash": 10.0, "equity": 10.0}
    )
    # Retains the existing 5% cash/equity and 2% FX/commodity policy shape.
    max_limit_deviation_pct: Mapping[str, float] = field(
        default_factory=lambda: {
            "cash": 5.0,
            "equity": 5.0,
            "index": 5.0,
            "crypto": 5.0,
            "fx": 2.0,
            "commodity": 2.0,
        }
    )

    def __post_init__(self) -> None:
        if self.max_orders_per_bot_per_day < 1:
            raise ValueError("max_orders_per_bot_per_day must be at least one")
        if self.max_open_positions_per_user < 1:
            raise ValueError("max_open_positions_per_user must be at least one")
        if any(age < 0 for age in self.quote_max_age_seconds.values()):
            raise ValueError("quote ages must not be negative")
        if any(pct < 0 for pct in self.max_limit_deviation_pct.values()):
            raise ValueError("limit deviation percentages must not be negative")


@dataclass(frozen=True)
class LiveGuardVerdict:
    """A business verdict. Rejections are data, never exceptions."""

    allowed: bool
    code: str | None = None
    reason: str = ""
    client_order_tag: str = ""

    @property
    def rejected(self) -> bool:
        return not self.allowed

    @classmethod
    def reject(cls, code: str, reason: str, tag: str) -> "LiveGuardVerdict":
        return cls(allowed=False, code=code, reason=reason, client_order_tag=tag)


def client_order_tag(
    bot_id: str,
    instrument_id: str,
    side: str,
    bar_timestamp: str | datetime,
    strategy_version_id: str,
) -> str:
    """Stable SHA-256 signal identity, safe across a crash after ``place()``.

    A unit-separator makes the five fields unambiguous without depending on
    JSON's formatting. Datetimes are normalized to UTC so equivalent instants
    do not accidentally become different signals.
    """
    if isinstance(bar_timestamp, datetime):
        if bar_timestamp.tzinfo is None:
            raise ValueError("bar_timestamp must be timezone-aware")
        bar_value = bar_timestamp.astimezone(timezone.utc).isoformat()
    else:
        bar_value = str(bar_timestamp)
    fields = (str(bot_id), str(instrument_id), str(side).upper(), bar_value, str(strategy_version_id))
    return sha256("\x1f".join(fields).encode("utf-8")).hexdigest()


def _value(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _asset_policy(policy: Mapping[str, float], asset_class: str, check: str) -> float:
    try:
        return float(policy[asset_class])
    except KeyError:
        try:
            return float(policy["cash"])
        except KeyError as exc:
            raise ValueError(f"no {check} policy configured for {asset_class}") from exc


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _local_position_quantity(state: Mapping[str, Any]) -> float:
    """Server state stores long and short quantities separately."""
    return float(state.get("position_qty") or 0) - float(state.get("short_qty") or 0)


def evaluate_live_order(
    intent: LiveOrderIntent,
    *,
    instrument: Any,
    quote: Any | None,
    broker_reference_price: float | None,
    submitted_tags: set[str] | frozenset[str],
    orders_submitted_today: int,
    daily_submitted_notional: float,
    pending_orders: int,
    broker_position_quantity: float | int | None,
    local_state: Mapping[str, Any],
    available_funds_inr: float | None,
    holding_quantity: float | int | None,
    market_open: bool,
    in_no_entry_window: bool,
    open_live_positions_for_user: int,
    limits: LiveLimits,
    now: datetime,
    config: LiveGuardConfig = LiveGuardConfig(),
) -> LiveGuardVerdict:
    """Return the first pre-trade rejection, or an allow verdict.

    The caller supplies the broker snapshots and ``now``. Entry-specific
    controls never trap an exit: they are skipped for ``intent.is_exit``.
    Closed venues remain unavailable to every order, and duplicate/legal/
    reconciliation/holding checks always remain in force.
    """
    tag = intent.client_order_tag
    asset_class = str(_value(instrument, "asset_class", "cash"))
    tradable_live = bool(_value(instrument, "tradable_live", False))

    # Cheap and absolutely fatal: do these before a future broker round trip.
    if not tradable_live:
        return LiveGuardVerdict.reject(
            "instrument_not_tradable_live",
            f"Live eligibility check failed: {intent.instrument_id} is not tradable_live.",
            tag,
        )
    if tag in submitted_tags:
        return LiveGuardVerdict.reject(
            "duplicate_signal",
            "Idempotency check failed: this strategy signal was already submitted.",
            tag,
        )
    if not intent.is_exit and orders_submitted_today >= config.max_orders_per_bot_per_day:
        return LiveGuardVerdict.reject(
            "bot_daily_order_rate_limit",
            "Per-bot daily order-rate check failed: "
            f"{orders_submitted_today} orders already submitted (limit "
            f"{config.max_orders_per_bot_per_day}).",
            tag,
        )

    # Venue status is an execution fact, not an automatic pause.
    if not market_open:
        return LiveGuardVerdict.reject(
            "venue_closed", "Venue calendar check failed: the market is closed.", tag
        )
    if not intent.is_exit and in_no_entry_window:
        return LiveGuardVerdict.reject(
            "end_of_session_entry_window",
            "Venue calendar check failed: new entries are disabled near session close.",
            tag,
        )

    # Reconciliation precedes side-specific balance checks: stale bot state can
    # otherwise turn an apparent sell-to-close into a naked short.
    reconcile_hold = local_state.get("reconcile_hold")
    if reconcile_hold:
        hold_reason = (
            reconcile_hold.get("reason")
            if isinstance(reconcile_hold, Mapping)
            else str(reconcile_hold)
        )
        return LiveGuardVerdict.reject(
            "RECONCILE_HOLD",
            f"Reconciliation hold: {hold_reason or 'broker position is unresolved'}.",
            tag,
        )
    if broker_position_quantity is None:
        return LiveGuardVerdict.reject(
            "broker_position_unavailable",
            "Reconciliation check failed: broker position is unavailable.",
            tag,
        )
    local_position = _local_position_quantity(local_state)
    if float(broker_position_quantity) != local_position:
        return LiveGuardVerdict.reject(
            "position_reconciliation_mismatch",
            "Reconciliation check failed: broker position "
            f"{broker_position_quantity:g} disagrees with local state {local_position:g}.",
            tag,
        )

    if intent.side.upper() == "SELL":
        if holding_quantity is None:
            return LiveGuardVerdict.reject(
                "holdings_unavailable", "Holdings check failed: broker holding is unavailable.", tag
            )
        if intent.quantity > float(holding_quantity):
            return LiveGuardVerdict.reject(
                "insufficient_holdings",
                "Holdings check failed: sell quantity exceeds the available holding.",
                tag,
            )
    elif not intent.is_exit:
        if available_funds_inr is None:
            return LiveGuardVerdict.reject(
                "funds_unavailable", "Funds check failed: broker available funds are unavailable.", tag
            )

    # Exit orders have already passed the checks which ensure they actually
    # close a real position. Never trap them behind entry blast-radius limits.
    if intent.is_exit:
        return LiveGuardVerdict(allowed=True, client_order_tag=tag)

    if quote is None:
        return LiveGuardVerdict.reject(
            "quote_unavailable", "Quote freshness check failed: no quote for this instrument.", tag
        )
    quote_as_of = _value(quote, "as_of")
    if not isinstance(quote_as_of, datetime):
        raise ValueError("quote.as_of must be a datetime")
    age_seconds = (_as_utc(now) - _as_utc(quote_as_of)).total_seconds()
    max_age = _asset_policy(config.quote_max_age_seconds, asset_class, "quote freshness")
    if age_seconds > max_age:
        return LiveGuardVerdict.reject(
            "stale_quote",
            "Quote freshness check failed: "
            f"{intent.instrument_id} is {age_seconds:.1f}s old (maximum {max_age:.1f}s).",
            tag,
        )

    if broker_reference_price is None or broker_reference_price <= 0:
        return LiveGuardVerdict.reject(
            "broker_reference_unavailable",
            "Limit-price deviation check failed: fresh broker reference price is unavailable.",
            tag,
        )
    max_deviation = _asset_policy(config.max_limit_deviation_pct, asset_class, "limit deviation")
    deviation_pct = abs(intent.limit_price - broker_reference_price) / broker_reference_price * 100.0
    if deviation_pct > max_deviation:
        return LiveGuardVerdict.reject(
            "limit_price_deviation",
            "Limit-price deviation check failed: "
            f"{deviation_pct:.2f}% exceeds the {max_deviation:.2f}% {asset_class} band.",
            tag,
        )

    segment_limits = limits.for_segment(intent.exchange_segment)
    multiplier = float(_value(instrument, "multiplier", 1) or 1)
    premium_at_risk = intent.quantity * intent.limit_price * multiplier
    # Notional limits measure the economic size of an option's underlying;
    # cash and allocation checks below continue to use the option premium.
    notional = intent.underlying_exposure_inr or premium_at_risk
    if notional > segment_limits.max_order_inr:
        return LiveGuardVerdict.reject(
            "per_order_notional_cap",
            "Per-order notional cap check failed: "
            f"₹{notional:,.2f} exceeds ₹{segment_limits.max_order_inr:,.2f}.",
            tag,
        )
    if daily_submitted_notional + notional > segment_limits.max_daily_submitted_inr:
        return LiveGuardVerdict.reject(
            "daily_gross_submitted_cap",
            "Per-day gross submitted cap check failed: "
            f"₹{daily_submitted_notional + notional:,.2f} exceeds "
            f"₹{segment_limits.max_daily_submitted_inr:,.2f}.",
            tag,
        )
    if pending_orders >= segment_limits.max_pending_orders:
        return LiveGuardVerdict.reject(
            "max_pending_orders",
            "Concurrent pending-order check failed: "
            f"{pending_orders} pending (limit {segment_limits.max_pending_orders}).",
            tag,
        )
    if open_live_positions_for_user >= config.max_open_positions_per_user:
        return LiveGuardVerdict.reject(
            "max_open_positions",
            "Open-live-position check failed: "
            f"{open_live_positions_for_user} open (limit {config.max_open_positions_per_user}).",
            tag,
        )
    if intent.side.upper() == "BUY" and premium_at_risk > float(available_funds_inr):
        return LiveGuardVerdict.reject(
            "insufficient_funds",
            "Funds check failed: buy notional exceeds available broker funds.",
            tag,
        )
    return LiveGuardVerdict(allowed=True, client_order_tag=tag)


# Clear aliases for staged callers/tests; both retain the exact same pure contract.
evaluate = evaluate_live_order
evaluate_live_guard = evaluate_live_order
