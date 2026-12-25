"""Execution-boundary quantity sizing.

Strategies deliberately speak in fractional, economic quantities.  A broker
does not: cash equities are whole shares, F&O is whole lots, and crypto has a
venue quantity increment.  Keeping that conversion here prevents live-only
rounding from leaking back into :func:`server.evaluate_bot` and its backtests.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from behappy.instruments import Instrument, round_qty


@dataclass(frozen=True)
class SizedOrder:
    """A broker-submittable quantity and its two separate option measures."""

    qty: Decimal
    premium_at_risk: Decimal
    underlying_exposure: Decimal


@dataclass(frozen=True)
class Rejection:
    """A sizing refusal intended to be shown verbatim to the bot owner."""

    reason: str


def _decimal(value: Decimal | int | float | str) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def size_order(
    inst: Instrument, raw_qty: Decimal | int | float | str, price: Decimal | int | float | str, *, funds: Decimal | int | float | str | None
) -> SizedOrder | Rejection:
    """Convert a strategy quantity into an executable quantity.

    ``price`` is the traded price (the option premium for F&O).  An option's
    underlying exposure is calculated using its strike when no separately-fed
    spot is available; callers with live spot should replace it before storing
    UI position size.  Funds deliberately check premium, never notional.
    """
    raw = _decimal(raw_qty)
    traded_price = _decimal(price)
    if raw <= 0 or traded_price <= 0:
        return Rejection("Order quantity and price must both be positive")

    if inst.market == "fno" or inst.venue == "NSE_FNO":
        lot_size = Decimal(inst.lot_size)
        lots = (raw / lot_size).to_integral_value(rounding=ROUND_DOWN)
        if lots <= 0:
            shortfall = lot_size - raw
            return Rejection(
                f"F&O sizing needs one {int(lot_size)}-unit lot; requested {raw} units, "
                f"short by {shortfall} units. No order will be placed."
            )
        qty = lots * lot_size
        premium_at_risk = qty * traded_price * Decimal(inst.multiplier)
        # The strike is a conservative, deterministic stand-in until the live
        # chain cache supplies spot. It is never used for the cash check.
        underlying_price = inst.strike if inst.strike is not None else traded_price
        underlying_exposure = qty * underlying_price * Decimal(inst.multiplier)
    elif inst.asset_class == "crypto":
        qty = round_qty(inst, raw)
        if qty <= 0:
            return Rejection(f"Crypto sizing rounds below {inst.qty_step} {inst.symbol}")
        premium_at_risk = qty * traded_price * Decimal(inst.multiplier)
        underlying_exposure = premium_at_risk
    else:
        qty = Decimal(int(raw))
        if qty <= 0:
            return Rejection("Equity sizing rounds to zero; NSE cash orders require whole shares")
        premium_at_risk = qty * traded_price * Decimal(inst.multiplier)
        underlying_exposure = premium_at_risk

    if funds is not None and premium_at_risk > _decimal(funds):
        return Rejection(
            f"Insufficient funds: premium at risk ₹{premium_at_risk:,.2f} exceeds available funds"
        )
    return SizedOrder(qty, premium_at_risk, underlying_exposure)


def creation_lot_affordability(
    inst: Instrument,
    raw_qty: Decimal | int | float | str,
) -> Rejection | None:
    """Surface the F&O lot cliff before a bot can wait for its first signal."""
    if not (inst.market == "fno" or inst.venue == "NSE_FNO"):
        return None
    requested = _decimal(raw_qty)
    if requested >= Decimal(inst.lot_size):
        return None
    return Rejection(
        f"F&O bot cannot open: its configured size {requested} is below one "
        f"{inst.lot_size}-unit lot (short by {Decimal(inst.lot_size) - requested} units)."
    )
