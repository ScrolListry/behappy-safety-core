"""Tests for the cascading loss floor.

The headline test is `test_the_slow_bleed_that_started_all_this` — it replays the
exact scenario described on 2026-07-31 ("if daily loss is 100 that doesn't
mean I can lose daily and lose my investment") and asserts the account survives.
Under the old daily-only guard that scenario ended at zero.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from behappy.risk_floor import (
    RiskFloorConfig,
    WindowPnL,
    config_from_user,
    evaluate,
    next_reset,
    trade_exceeds_per_trade_cap,
    window_starts,
)

CAPITAL = 3000.0
CFG = RiskFloorConfig(capital_inr=CAPITAL)


def test_limits_match_the_agreed_rupee_values():
    assert CFG.per_trade_inr == pytest.approx(30.0)
    assert CFG.daily_inr == pytest.approx(90.0)
    assert CFG.weekly_inr == pytest.approx(180.0)
    assert CFG.monthly_inr == pytest.approx(300.0)
    assert CFG.lifetime_inr == pytest.approx(600.0)


def test_no_loss_is_allowed():
    v = evaluate(WindowPnL(day=0, week=0, month=0, lifetime=0), CFG)
    assert v.allowed and v.tier is None


def test_profit_is_never_blocked():
    v = evaluate(WindowPnL(day=500, week=900, month=2000, lifetime=5000), CFG)
    assert v.allowed


# --------------------------------------------------------------- the real one
def test_the_slow_bleed_that_started_all_this():
    """Lose exactly the daily limit, every day, for a month.

    Old behaviour: the daily guard passes every single day (the loss never
    EXCEEDS today's limit), the counter resets at midnight, and 30 days later the
    account is gone. The floor must stop this well before that.
    """
    daily_loss = CFG.daily_inr          # ₹90 — right at the limit, every day
    lifetime = 0.0
    week = 0.0
    month = 0.0
    blocked_on_day = None

    for day in range(1, 31):
        lifetime -= daily_loss
        week -= daily_loss
        month -= daily_loss
        v = evaluate(WindowPnL(day=-daily_loss, week=week, month=month, lifetime=lifetime), CFG)
        if v.blocked:
            blocked_on_day = day
            break
        if day % 7 == 0:
            week = 0.0                  # a new week would reset the weekly window

    assert blocked_on_day is not None, "the slow bleed was never stopped — the bug is back"
    assert blocked_on_day <= 7, f"stopped only on day {blocked_on_day}; too slow"
    assert abs(lifetime) < CAPITAL, "lost the whole account before any limit fired"
    # It must be stopped with the large majority of capital intact.
    assert abs(lifetime) <= CFG.lifetime_inr + daily_loss


def test_lifetime_floor_caps_total_loss_at_20_percent():
    v = evaluate(WindowPnL(day=-10, week=-20, month=-100, lifetime=-600.0), CFG)
    assert v.blocked
    assert v.tier == "lifetime"
    assert v.requires_manual_resume, "the lifetime floor must NOT clear by itself"
    assert v.resumes_on is None


def test_widest_breach_is_reported_not_the_narrowest():
    """Down 20% for life AND down today. The user must be told about the 20%."""
    v = evaluate(WindowPnL(day=-95, week=-200, month=-350, lifetime=-700), CFG)
    assert v.tier == "lifetime", f"reported {v.tier} while the account is down 20%+"


@pytest.mark.parametrize(
    "pnl,tier",
    [
        (WindowPnL(day=-90, week=-90, month=-90, lifetime=-90), "daily"),
        (WindowPnL(day=-10, week=-180, month=-180, lifetime=-180), "weekly"),
        (WindowPnL(day=-10, week=-20, month=-300, lifetime=-300), "monthly"),
    ],
)
def test_each_tier_fires_at_its_own_threshold(pnl, tier):
    v = evaluate(pnl, CFG)
    assert v.blocked and v.tier == tier


def test_short_of_a_limit_is_allowed():
    v = evaluate(WindowPnL(day=-89.99, week=-179.99, month=-299.99, lifetime=-599.99), CFG)
    assert v.allowed, "blocked before any limit was actually reached"


def test_non_lifetime_pauses_expire_by_themselves():
    v = evaluate(WindowPnL(day=-90, week=-90, month=-90, lifetime=-90), CFG)
    assert not v.requires_manual_resume
    assert v.resumes_on, "a daily pause with no expiry would need a support ticket"


def test_per_trade_cap():
    assert trade_exceeds_per_trade_cap(31.0, CFG)
    assert not trade_exceeds_per_trade_cap(30.0, CFG)


# ------------------------------------------------------------------ config
def test_limits_must_widen():
    with pytest.raises(ValueError):
        RiskFloorConfig(capital_inr=3000, daily_pct=5, weekly_pct=3)


def test_capital_must_be_positive():
    with pytest.raises(ValueError):
        RiskFloorConfig(capital_inr=0)


def test_legacy_user_gets_a_floor_instead_of_none():
    """Existing accounts have only risk_daily_loss_inr. They must still be bounded."""
    cfg = config_from_user({"risk_daily_loss_inr": 90.0})
    assert cfg.capital_inr == pytest.approx(3000.0)
    assert cfg.lifetime_inr == pytest.approx(600.0)


def test_default_no_config_at_all_is_still_bounded():
    cfg = config_from_user({})
    assert cfg.lifetime_inr > 0, "a user with no risk config must not be unbounded"


def test_paper_cash_is_not_used_as_capital():
    """₹4.44 lakh of paper cash must never become the basis for the limits."""
    cfg = config_from_user({"paper_cash_inr": 444444.0, "risk_capital_inr": 3000.0})
    assert cfg.capital_inr == pytest.approx(3000.0)
    assert cfg.lifetime_inr == pytest.approx(600.0)


# ------------------------------------------------------------------ windows
def test_window_starts_are_sane():
    # Boundaries are LOCAL midnight expressed as the UTC instant the query
    # needs, not bare UTC dates. With the default +5:30 offset, local midnight
    # on 31 Jul is 18:30 UTC on 30 Jul.
    #
    # This was a real bug until 2026-08-14: UTC dates meant the daily loss
    # limit reset at 05:30 IST, so a bad evening carried into the next morning
    # and then cleared over breakfast. Pin the fix, not the old arithmetic.
    w = window_starts(datetime(2026, 7, 31, 12, 0, tzinfo=timezone.utc))  # a Friday
    assert w["day"] == "2026-07-30T18:30:00+00:00"
    assert w["week"] == "2026-07-26T18:30:00+00:00"   # local Monday 27 Jul
    assert w["month"] == "2026-06-30T18:30:00+00:00"  # local 1 Jul


def test_window_starts_respect_the_offset():
    """At UTC+0 the boundaries collapse back to plain UTC midnight."""
    w = window_starts(
        datetime(2026, 7, 31, 12, 0, tzinfo=timezone.utc), tz_offset_minutes=0
    )
    assert w["day"] == "2026-07-31T00:00:00+00:00"
    assert w["week"] == "2026-07-27T00:00:00+00:00"
    assert w["month"] == "2026-07-01T00:00:00+00:00"


def test_next_reset_dates():
    fri = datetime(2026, 7, 31, 12, 0, tzinfo=timezone.utc)
    assert next_reset("daily", fri) == "2026-08-01"
    assert next_reset("weekly", fri) == "2026-08-03"   # next Monday
    assert next_reset("monthly", fri) == "2026-08-01"
    assert next_reset("lifetime", fri) == ""


# ------------------------------------------------- unrealised P&L (2026-08-14)
#
# The gap: every tier above reads CLOSED trades. A position that is currently
# losing is invisible to all of them. These tests pin both halves — that the
# default still ignores it (so no live bot changes behaviour by surprise), and
# that opting in actually catches the trade that realised P&L cannot see.

UNREAL_CFG = RiskFloorConfig(capital_inr=CAPITAL, include_unrealised=True)


def test_open_loss_is_invisible_by_default():
    """The documented default. Down ₹700 on an open trade, nothing realised."""
    pnl = WindowPnL(day=0, week=0, month=0, lifetime=0, unrealised=-700.0)
    assert evaluate(pnl, CFG).allowed


def test_the_buy_only_bot_that_could_never_trip_the_floor():
    """A DCA bot with no stop realises nothing, so it rides a position to zero.

    This is the second half of the 2026-07-31 defect: the daily-reset bug was
    fixed, but a bot that never closes a trade still reports ₹0 of loss all the
    way down. With unrealised counted, the lifetime floor finally fires.
    """
    pnl = WindowPnL(day=0, week=0, month=0, lifetime=0, unrealised=-700.0)
    v = evaluate(pnl, UNREAL_CFG)
    assert v.blocked, "an open 23% drawdown passed every limit"
    assert v.tier == "lifetime"
    assert v.requires_manual_resume
    assert v.included_unrealised


def test_open_loss_counts_against_every_window_at_once():
    """An open loss is happening NOW, so it belongs to today and to lifetime.

    ₹-95 open with nothing realised must trip the ₹90 daily limit, not wait
    for a window that a still-open position will never close inside.
    """
    pnl = WindowPnL(day=0, week=0, month=0, lifetime=0, unrealised=-95.0)
    assert evaluate(pnl, UNREAL_CFG).tier == "daily"


def test_open_profit_offsets_realised_loss():
    """Symmetry check: if open P&L can block, it must also un-block.

    Down ₹95 realised today but up ₹90 on an open trade is a ₹5 day. Counting
    only the losing half would pause bots on an account that is barely moved.
    """
    pnl = WindowPnL(day=-95, week=-95, month=-95, lifetime=-95, unrealised=90.0)
    assert evaluate(pnl, UNREAL_CFG).allowed


def test_unrealised_flag_is_reported_even_when_nothing_is_blocked():
    assert evaluate(WindowPnL(0, 0, 0, 0), UNREAL_CFG).included_unrealised
    assert not evaluate(WindowPnL(0, 0, 0, 0), CFG).included_unrealised


def test_include_unrealised_comes_from_the_user_document():
    assert not config_from_user({}).include_unrealised
    assert config_from_user({"risk_include_unrealised": True}).include_unrealised


# --------------------------------------------- daily profit ceiling (2026-08-14)

PROFIT_CFG = RiskFloorConfig(capital_inr=CAPITAL, daily_profit_pct=5.0)   # ₹150


def test_no_profit_ceiling_by_default():
    """A zero ceiling must mean 'disabled', never 'stop at break-even'."""
    assert CFG.daily_profit_inr == 0.0
    assert evaluate(WindowPnL(day=10_000, week=0, month=0, lifetime=0), CFG).allowed


def test_profit_ceiling_pauses_the_day():
    v = evaluate(WindowPnL(day=150.0, week=150, month=150, lifetime=150), PROFIT_CFG)
    assert v.blocked
    assert v.tier == "daily_profit"
    assert v.profit_inr == pytest.approx(150.0)
    assert v.loss_inr == 0.0, "a winning day must never report a loss figure"
    assert not v.requires_manual_resume
    assert v.resumes_on, "a profit pause must lift tomorrow by itself"


def test_profit_ceiling_excludes_entirely_manual_profit():
    """Manual wins cannot spend the bots' daily discipline budget."""
    cfg = RiskFloorConfig(capital_inr=18_800.0, daily_profit_pct=5.0)  # ₹940
    v = evaluate(WindowPnL(5000, 5000, 5000, 5000, day_bot_only=0), cfg)
    assert not v.blocked


def test_profit_ceiling_counts_bot_profit_and_names_it_in_the_message():
    cfg = RiskFloorConfig(capital_inr=18_800.0, daily_profit_pct=5.0)  # ₹940
    v = evaluate(WindowPnL(5000, 5000, 5000, 5000, day_bot_only=5000), cfg)
    assert v.blocked and v.tier == "daily_profit"
    assert v.profit_inr == pytest.approx(5000.0)
    assert "your bots made" in v.message
    assert "by hand are not counted" in v.message


def test_absent_bot_only_day_preserves_the_existing_profit_ceiling():
    v = evaluate(WindowPnL(150, 150, 150, 150, day_bot_only=None), PROFIT_CFG)
    assert v.blocked and v.profit_inr == pytest.approx(150.0)


def test_daily_loss_floor_still_counts_a_manual_loss():
    v = evaluate(WindowPnL(-5000, 0, 0, 0, day_bot_only=0), CFG)
    assert v.blocked and v.tier == "daily"


def test_lifetime_loss_floor_still_counts_a_manual_loss():
    v = evaluate(WindowPnL(0, 0, 0, -600, day_bot_only=0), CFG)
    assert v.blocked and v.tier == "lifetime"


def test_profit_ceiling_is_not_a_loss_breach():
    """The worker alerts differently on these; the flag is what it branches on."""
    win = evaluate(WindowPnL(day=150.0, week=150, month=150, lifetime=150), PROFIT_CFG)
    lose = evaluate(WindowPnL(day=-90, week=-90, month=-90, lifetime=-90), PROFIT_CFG)
    assert not win.is_loss_breach
    assert lose.is_loss_breach


def test_short_of_the_ceiling_keeps_trading():
    assert evaluate(WindowPnL(day=149.99, week=0, month=0, lifetime=0), PROFIT_CFG).allowed


def test_loss_floor_outranks_the_profit_ceiling():
    """Up ₹150 today, down 20% for life. The 20% is the news."""
    pnl = WindowPnL(day=150.0, week=150, month=150, lifetime=-600.0)
    v = evaluate(pnl, PROFIT_CFG)
    assert v.tier == "lifetime", f"reported {v.tier} while the account is down 20%"


def test_negative_profit_ceiling_is_rejected():
    with pytest.raises(ValueError):
        RiskFloorConfig(capital_inr=CAPITAL, daily_profit_pct=-1.0)


def test_profit_ceiling_comes_from_the_user_document():
    assert config_from_user({}).daily_profit_pct == 0.0
    cfg = config_from_user({"risk_capital_inr": 3000.0, "risk_daily_profit_pct": 5.0})
    assert cfg.daily_profit_inr == pytest.approx(150.0)
