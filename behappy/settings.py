from __future__ import annotations

import os
from dataclasses import dataclass


def _bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


REGISTRATION_MODES = {"open", "closed", "disabled"}


def _registration_mode() -> str:
    """Anything unrecognised means CLOSED.

    The check in /auth/register is `== "disabled"` then `== "closed"`, so every
    other string fell through to open. A typo in an env file ("opne", a stray
    quote, a trailing comment) would therefore throw registration open on a
    finance app, silently and in the unsafe direction.
    """
    raw = os.environ.get("REGISTRATION_MODE", "closed").strip().lower()
    if raw in REGISTRATION_MODES:
        return raw
    # Cannot use the app logger here: settings load before logging is set up.
    print(
        f"WARNING: REGISTRATION_MODE={raw!r} is not one of "
        f"{sorted(REGISTRATION_MODES)}; falling back to 'closed'."
    )
    return "closed"


def _origins() -> list[str]:
    raw = os.environ.get(
        "ALLOWED_ORIGINS",
        "http://127.0.0.1:8081,http://localhost:8081",
    )
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


@dataclass(frozen=True)
class Settings:
    live_trading_enabled: bool
    live_dry_run: bool
    risk_floor_enabled: bool
    registration_mode: str
    owner_email: str
    allowed_origins: list[str]
    openai_api_key: str
    openai_model: str
    ai_max_output_tokens: int
    ai_monthly_request_limit: int
    live_max_order_inr: int
    live_max_daily_submitted_inr: int
    live_max_pending_orders: int
    # An unattended order needs a recently successful broker-position sync.
    # This setting is intentionally independent of quote freshness: a current
    # price cannot make a stale local position safe to trade against.
    live_auto_approve_reconciliation_max_age_seconds: int
    live_enabled_segments: frozenset[str]
    preview_ttl_seconds: int
    preview_fallback_max_age_seconds: int
    pin_max_attempts: int
    pin_lock_minutes: int
    razorpay_mode: str
    # Shared secret Telegram echoes back in X-Telegram-Bot-Api-Secret-Token.
    # Empty means the webhook route is disabled and the worker falls back to
    # polling — the two are mutually exclusive at Telegram's end, so this one
    # value decides the mode.
    telegram_webhook_secret: str


def load_settings() -> Settings:
    return Settings(
        live_trading_enabled=_bool("LIVE_TRADING_ENABLED", False),
        # Exercises the full live bot path while making the final broker submit
        # synthetic.  It is deliberately independent from the server live lock:
        # setting this alone must never arm anything.
        live_dry_run=_bool("LIVE_DRY_RUN", False),
        risk_floor_enabled=_bool("RISK_FLOOR_ENABLED", True),
        registration_mode=_registration_mode(),
        owner_email=os.environ.get("OWNER_EMAIL", "").strip().lower(),
        allowed_origins=_origins(),
        openai_api_key=os.environ.get("OPENAI_API_KEY", "").strip(),
        openai_model=os.environ.get("OPENAI_MODEL", "gpt-5.6-luna").strip(),
        ai_max_output_tokens=_int("AI_MAX_OUTPUT_TOKENS", 500),
        ai_monthly_request_limit=_int("AI_MONTHLY_REQUEST_LIMIT", 300),
        live_max_order_inr=_int("LIVE_MAX_ORDER_INR", 1000),
        live_max_daily_submitted_inr=_int("LIVE_MAX_DAILY_SUBMITTED_INR", 2000),
        live_max_pending_orders=_int("LIVE_MAX_PENDING_ORDERS", 1),
        live_auto_approve_reconciliation_max_age_seconds=_int(
            "LIVE_AUTO_APPROVE_RECONCILIATION_MAX_AGE_SECONDS", 60
        ),
        live_enabled_segments=frozenset(
            segment.strip().upper()
            for segment in os.environ.get("LIVE_ENABLED_SEGMENTS", "NSE_EQ").split(",")
            if segment.strip()
        ),
        preview_ttl_seconds=_int("DHAN_PREVIEW_TTL_SECONDS", 60),
        preview_fallback_max_age_seconds=_int("PREVIEW_FALLBACK_MAX_AGE_SECONDS", 120),
        pin_max_attempts=_int("PIN_MAX_ATTEMPTS", 5),
        pin_lock_minutes=_int("PIN_LOCK_MINUTES", 15),
        razorpay_mode=os.environ.get("RAZORPAY_MODE", "test").strip().lower(),
        telegram_webhook_secret=os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip(),
    )
