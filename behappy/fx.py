"""Foreign-exchange conversion from the shared quote memo.

``83.5`` is intentionally retained only as a loud, observable stale fallback.
It lets paper-only read paths remain available when Yahoo is down, but it is
not a source of truth and must never be used silently.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

STALE_USD_TO_INR = 83.5
FX_MAX_AGE_SECONDS = 60

# This module-global reader has three deliberately different USD/INR contexts:
# bare import/no reader falls back to STALE_USD_TO_INR (83.5); pytest's autouse
# fixture installs 94.94; production wires server._quote_for_fx, whose replay
# store takes precedence over QUOTE_STORE.  FX replay assertions must opt into
# that production wiring rather than silently exercising the pytest fixture.
_quote_reader: Callable[[str], Any | None] | None = None
_ops_event_logger: Callable[..., Any] | None = None
logger = logging.getLogger("behappy")


def set_quote_reader(reader: Callable[[str], Any | None]) -> None:
    """Set the synchronous memo reader used by quote-derived properties."""
    global _quote_reader
    _quote_reader = reader


def set_ops_event_logger(event_logger: Callable[..., Any]) -> None:
    """Set the best-effort operational event sink without importing server."""
    global _ops_event_logger
    _ops_event_logger = event_logger


def _as_of(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _price_and_as_of(quote: Any) -> tuple[float | None, datetime | None]:
    if quote is None:
        return None, None
    if isinstance(quote, dict):
        return quote.get("price"), _as_of(quote.get("as_of"))
    return getattr(quote, "price", None), _as_of(getattr(quote, "as_of", None))


OPS_EVENT_MIN_INTERVAL_SECONDS = 300.0
_last_ops_event_at: float | None = None
_pending_ops_task: "asyncio.Task[Any] | None" = None
_last_local_warning_at: float | None = None
_suppressed_local_warnings = 0


def _record_stale_fallback(detail: str) -> None:
    """Rate-limit stale-FX records without letting the fallback become silent.

    A NIFTY replay wrote 7.6 MB of identical ``fx_stale_fallback`` lines: one
    warning per converted bar hides the real error instead of reporting it. Log
    the first occurrence and periodically report the count that was suppressed;
    persist the matching ops event at the same interval.
    """
    global _last_ops_event_at, _pending_ops_task
    global _last_local_warning_at, _suppressed_local_warnings
    local_now = time.monotonic()
    if (
        _last_local_warning_at is None
        or local_now - _last_local_warning_at >= OPS_EVENT_MIN_INTERVAL_SECONDS
    ):
        if _suppressed_local_warnings:
            logger.warning(
                "fx_stale_fallback: %s; %d identical warnings suppressed",
                detail,
                _suppressed_local_warnings,
            )
        else:
            logger.warning(
                "fx_stale_fallback: %s; occurrence 1 (further identical warnings aggregate)",
                detail,
            )
        _last_local_warning_at = local_now
        _suppressed_local_warnings = 0
    else:
        _suppressed_local_warnings += 1
    if _ops_event_logger is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # No loop: the warning above is the whole record.

    if _pending_ops_task is not None and not _pending_ops_task.done():
        return  # A previous write is still in flight; never queue behind it.
    now = loop.time()
    if _last_ops_event_at is not None and now - _last_ops_event_at < OPS_EVENT_MIN_INTERVAL_SECONDS:
        return
    _last_ops_event_at = now
    try:
        result = _ops_event_logger("fx_stale_fallback", detail)
    except Exception:  # noqa: BLE001 - a broken sink must not break pricing
        return
    if inspect.isawaitable(result):
        _pending_ops_task = loop.create_task(result)


def reset_ops_event_throttle() -> None:
    """Test hook: forget the throttle state between cases."""
    global _last_ops_event_at, _pending_ops_task
    global _last_local_warning_at, _suppressed_local_warnings
    _last_ops_event_at = None
    _pending_ops_task = None
    _last_local_warning_at = None
    _suppressed_local_warnings = 0


def _available_rate(base: str, quote: str) -> tuple[float | None, str | None]:
    """Return a fresh supported rate and, when absent, its diagnostic reason."""
    base = base.upper()
    quote = quote.upper()
    if base == quote:
        return 1.0, None
    if (base, quote) != ("USD", "INR"):
        raise ValueError(f"Unsupported FX pair: {base}/{quote}")

    row = _quote_reader("USDINR") if _quote_reader else None
    value, as_of = _price_and_as_of(row)
    now = datetime.now(timezone.utc)
    if (
        value is not None
        and 50.0 <= float(value) <= 120.0
        and as_of is not None
        and (now - as_of).total_seconds() <= FX_MAX_AGE_SECONDS
    ):
        return float(value), None

    reason = "USDINR quote missing" if value is None else "USDINR quote stale or untimestamped"
    return None, reason


def rate_or_none(base: str, quote: str) -> float | None:
    """Return a fresh memo-backed FX rate, or ``None`` when unavailable.

    Trading callers use this interface so the display fallback can never be
    mistaken for an executable price.
    """
    value, reason = _available_rate(base, quote)
    if value is not None:
        return value
    _record_stale_fallback(
        f"{reason}; explicit fallback {STALE_USD_TO_INR} withheld from strict caller"
    )
    return None


def rate(base: str, quote: str) -> float:
    """Return a memo-backed FX rate, using an observable display fallback.

    The only currently required cross-currency conversion is USD -> INR. The
    quote is the native INR ``USDINR`` instrument, fed by Yahoo's ``USDINR=X``.
    """
    value, reason = _available_rate(base, quote)
    if value is not None:
        return value
    _record_stale_fallback(f"{reason}; using explicit fallback {STALE_USD_TO_INR}")
    return STALE_USD_TO_INR
