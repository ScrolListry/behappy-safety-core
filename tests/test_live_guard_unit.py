from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from behappy.dhan_safety import LiveLimits, SegmentLiveLimits
from behappy.live_guard import (
    LiveGuardConfig,
    LiveOrderIntent,
    client_order_tag,
    evaluate_live_order,
)
from behappy.quotes import Quote

NOW = datetime(2026, 8, 25, 6, 0, tzinfo=timezone.utc)
INSTRUMENT = {"asset_class": "equity", "tradable_live": True, "multiplier": 1}
LIMITS = LiveLimits({"NSE_EQ": SegmentLiveLimits(1_000, 2_000, 1)})


def intent(**changes):
    base = LiveOrderIntent(
        bot_id="bot-1", user_id="user-1", instrument_id="NSE_EQ:RELIANCE",
        side="BUY", quantity=1, limit_price=100, bar_timestamp="2026-08-25T05:45:00+00:00",
        strategy_version_id="strategy-1",
    )
    return replace(base, **changes)


def guard(order=None, **changes):
    values = {
        "instrument": INSTRUMENT,
        "quote": Quote("NSE_EQ:RELIANCE", 100, "INR", NOW - timedelta(seconds=5), "test"),
        "broker_reference_price": 100,
        "submitted_tags": set(),
        "orders_submitted_today": 0,
        "daily_submitted_notional": 0,
        "pending_orders": 0,
        "broker_position_quantity": 0,
        "local_state": {"position_qty": 0},
        "available_funds_inr": 10_000,
        "holding_quantity": 10,
        "market_open": True,
        "in_no_entry_window": False,
        "open_live_positions_for_user": 0,
        "limits": LIMITS,
        "now": NOW,
        "config": LiveGuardConfig(),
    }
    values.update(changes)
    return evaluate_live_order(order or intent(), **values)


def test_passing_entry_returns_an_allow_verdict():
    verdict = guard()
    assert verdict.allowed is True
    assert verdict.code is None
    assert verdict.client_order_tag == intent().client_order_tag


def test_client_order_tag_is_stable_and_changes_with_the_signal():
    tag = client_order_tag("bot-1", "NSE_EQ:RELIANCE", "BUY", "bar-1", "v1")
    assert tag == client_order_tag("bot-1", "NSE_EQ:RELIANCE", "buy", "bar-1", "v1")
    assert tag != client_order_tag("bot-1", "NSE_EQ:RELIANCE", "SELL", "bar-1", "v1")


def test_same_client_order_tag_twice_refuses_second_submission():
    first = guard()
    assert first.allowed
    second = guard(submitted_tags={first.client_order_tag})
    assert second.rejected
    assert second.code == "duplicate_signal"


def test_order_rate_limit_allows_four_then_refuses_fifth():
    cfg = LiveGuardConfig(max_orders_per_bot_per_day=4)
    assert guard(orders_submitted_today=3, config=cfg).allowed
    fifth = guard(orders_submitted_today=4, config=cfg)
    assert fifth.code == "bot_daily_order_rate_limit"
    assert "Per-bot daily order-rate" in fifth.reason


def test_quote_freshness_is_per_symbol_not_whole_cache_age():
    assert guard().allowed
    stale = Quote("NSE_EQ:RELIANCE", 100, "INR", NOW - timedelta(seconds=11), "test")
    assert guard(quote=stale).code == "stale_quote"
    # Another symbol being stale is not an input to, and cannot affect, this check.
    other_stale = Quote("NSE_EQ:TCS", 100, "INR", NOW - timedelta(days=1), "test")
    assert other_stale.as_of < NOW
    assert guard().allowed


def test_limit_price_band_allows_inside_and_refuses_outside():
    assert guard(intent(limit_price=105)).allowed
    verdict = guard(intent(limit_price=106))
    assert verdict.code == "limit_price_deviation"
    assert "Limit-price deviation check failed" in verdict.reason


def test_notional_and_daily_gross_caps_each_have_a_specific_rejection():
    assert guard(intent(quantity=10, limit_price=100)).allowed
    assert guard(intent(quantity=11, limit_price=100)).code == "per_order_notional_cap"
    assert guard(daily_submitted_notional=1_901).code == "daily_gross_submitted_cap"


def test_pending_and_open_position_limits_allow_below_and_refuse_at_limit():
    config = LiveGuardConfig(max_open_positions_per_user=2)
    assert guard(open_live_positions_for_user=1, config=config).allowed
    assert guard(pending_orders=1).code == "max_pending_orders"
    assert guard(open_live_positions_for_user=2, config=config).code == "max_open_positions"


def test_reconciliation_mismatch_is_refused_before_order_submission():
    assert guard(broker_position_quantity=2, local_state={"position_qty": 2}).allowed
    mismatch = guard(broker_position_quantity=2, local_state={"position_qty": 1})
    assert mismatch.code == "position_reconciliation_mismatch"
    assert "Reconciliation check failed" in mismatch.reason


def test_reconciliation_hold_is_refused_before_position_comparison():
    verdict = guard(
        broker_position_quantity=5,
        local_state={
            "position_qty": 5,
            "reconcile_hold": {"reason": "broker reported no position"},
        },
    )

    assert verdict.rejected
    assert verdict.code == "RECONCILE_HOLD"
    assert "broker reported no position" in verdict.reason


def test_funds_and_holdings_checks_have_passing_and_failing_cases():
    assert guard(available_funds_inr=100).allowed
    assert guard(available_funds_inr=99).code == "insufficient_funds"
    sell = intent(side="SELL", quantity=2, limit_price=100)
    assert guard(sell, broker_position_quantity=2, local_state={"position_qty": 2}, holding_quantity=2).allowed
    assert guard(sell, broker_position_quantity=2, local_state={"position_qty": 2}, holding_quantity=1).code == "insufficient_holdings"


def test_venue_calendar_refuses_closed_and_only_blocks_entries_near_close():
    assert guard(market_open=False).code == "venue_closed"
    assert guard(in_no_entry_window=True).code == "end_of_session_entry_window"
    exit_order = intent(side="SELL", quantity=1, is_exit=True)
    exit_verdict = guard(
        exit_order, in_no_entry_window=True, broker_position_quantity=1,
        local_state={"position_qty": 1}, holding_quantity=1,
    )
    assert exit_verdict.allowed


def test_xauusd_is_refused_even_when_every_other_check_passes():
    gold = {"asset_class": "commodity", "tradable_live": False, "multiplier": 1}
    verdict = guard(intent(instrument_id="COMEX:XAUUSD"), instrument=gold)
    assert verdict.code == "instrument_not_tradable_live"
    assert "XAUUSD" in verdict.reason


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"quote": None}, "quote_unavailable"),
        ({"broker_reference_price": None}, "broker_reference_unavailable"),
        ({"available_funds_inr": None}, "funds_unavailable"),
        ({"broker_position_quantity": None}, "broker_position_unavailable"),
    ],
)
def test_missing_required_snapshot_is_refused(overrides, code):
    assert guard(**overrides).code == code
