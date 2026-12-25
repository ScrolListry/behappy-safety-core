"""Pure instrument model and precision helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from datetime import time as datetime_time
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any

from behappy.instrument_seed import INSTRUMENT_ROWS


@dataclass(frozen=True)
class Instrument:
    id: str
    symbol: str
    underlying: str
    kind: str
    asset_class: str
    venue: str
    market: str
    currency: str
    lot_size: int
    tick_size: Decimal
    multiplier: int
    qty_step: Decimal
    expiry: str | None
    strike: Decimal | None
    option_type: str | None
    broker_ids: dict[str, Any]
    feed_ids: dict[str, Any]
    access_route: str
    tradable_live: bool
    legal_note: str


def _instrument(row: dict[str, Any]) -> Instrument:
    return Instrument(
        **{
            **row,
            "tick_size": Decimal(row["tick_size"]),
            "qty_step": Decimal(row["qty_step"]),
            "strike": Decimal(row["strike"]) if row["strike"] is not None else None,
        }
    )


# IDs are the keys so later options may share a display/underlying symbol with spot.
INSTRUMENTS: dict[str, Instrument] = {row["id"]: _instrument(row) for row in INSTRUMENT_ROWS}
_SYMBOLS = {instrument.symbol.upper(): instrument for instrument in INSTRUMENTS.values()}


def resolve(symbol_or_id: str) -> Instrument:
    """Resolve a canonical ID or display symbol, raising for an unknown value."""
    key = (symbol_or_id or "").upper()
    try:
        return INSTRUMENTS.get(key) or _SYMBOLS[key]
    except KeyError as exc:
        raise ValueError(f"Unknown instrument: {symbol_or_id!r}") from exc


def _decimal(value: Decimal | int | float | str) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def round_qty(inst: Instrument, raw: Decimal | int | float | str) -> Decimal:
    """Round a quantity down to the instrument's permitted quantity step."""
    return (_decimal(raw) / inst.qty_step).to_integral_value(rounding=ROUND_DOWN) * inst.qty_step


def round_price(inst: Instrument, raw: Decimal | int | float | str) -> Decimal:
    """Round a price to the nearest permitted price tick."""
    return (_decimal(raw) / inst.tick_size).to_integral_value(rounding=ROUND_HALF_UP) * inst.tick_size


def notional(
    inst: Instrument, qty: Decimal | int | float | str, price: Decimal | int | float | str
) -> Decimal:
    """Return native-currency notional without applying an FX conversion."""
    return _decimal(qty) * _decimal(price) * inst.multiplier


# The self-contained Windows interpreter intentionally does not bundle the
# IANA tzdata package. India has no DST, so this fixed offset is exact here.
IST = timezone(timedelta(hours=5, minutes=30), name="IST")


def is_fno_option(inst: Instrument) -> bool:
    return inst.venue == "NSE_FNO" or inst.market == "fno"


def expiry_date(inst: Instrument) -> date | None:
    """Parse a canonical ISO expiry date without guessing a contract month."""
    if not inst.expiry:
        return None
    try:
        return date.fromisoformat(inst.expiry[:10])
    except ValueError:
        return None


def fno_entry_blocked(inst: Instrument, now: datetime, *, roll_days_before: int = 1) -> bool:
    """Block new F&O entries in the configured pre-expiry window."""
    expiry = expiry_date(inst)
    if not is_fno_option(inst) or expiry is None:
        return False
    return now.astimezone(IST).date() >= date.fromordinal(expiry.toordinal() - roll_days_before)


def fno_square_off_due(inst: Instrument, now: datetime) -> bool:
    """Whether the mandatory 15:00 IST expiry square-off pass must flatten."""
    expiry = expiry_date(inst)
    if not is_fno_option(inst) or expiry is None:
        return False
    local = now.astimezone(IST)
    return local.date() == expiry and local.timetz().replace(tzinfo=None) >= datetime_time(15, 0)
