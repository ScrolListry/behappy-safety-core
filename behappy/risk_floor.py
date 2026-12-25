"""Cascading loss limits — the floor that stops a slow bleed.

The gap was found on 2026-07-31: the app's only loss guard was a *daily*
limit recomputed from today's trades, which resets every midnight UTC. Nothing
tracked cumulative loss. On ₹100,000 of capital a ₹1,000 daily limit could be
hit a hundred days running and take the whole account without a single limit
firing.

A limit at one horizon is defeated by repeating it. The limits therefore nest,
and the outermost one **never resets**:

    per trade  1%   reject the trade
    daily      3%   pause bots until tomorrow
    weekly     6%   pause bots until next week
    monthly   10%   pause bots until next month
    lifetime  20%   HARD STOP — a human must clear it

Only the lifetime tier requires manual intervention. The rest expire on their
own so a bad Tuesday does not need a support ticket.

This module is deliberately pure: it takes numbers and returns a verdict, so the
behaviour can be tested without a database, a clock, or a running worker.

REALISED vs UNREALISED — read this before changing anything
-----------------------------------------------------------
Every tier above was, until 2026-08-14, computed from **realised** P&L only:
the sum of `realized_pnl_inr` over closed trades. That has one consequence
which must be stated out loud, because it is not obvious and it bites twice:

    A P&L guard that only reads closed trades cannot stop the trade that is
    currently losing.

Two things follow, both observed in this system:

  * A buy-only bot (DCA with no stop) realises nothing, so it can ride a
    position to zero without any tier ever firing.
  * A bot with a stop-loss realises the whole drawdown in one go, so it can
    jump several tiers in a single trade — the floor reports the breach after
    the money is already gone rather than while it is going.

`WindowPnL.unrealised` and `RiskFloorConfig.include_unrealised` close that gap.
When enabled, open-position P&L is added to *every* window, because an open
loss exists right now and therefore belongs to today, this week, this month and
this lifetime simultaneously.

It defaults to **off**. The floor currently guards a live account, and silently
changing *when* production halts trading is its own kind of incident — flip
`risk_include_unrealised` on the user document when you want it, having read
the above. The behaviour is fully tested either way.

The same reasoning was arrived at independently by a third-party Kalshi bot,
whose daily kill-switch also only evaluates after a position closes and
therefore also always fires late. Two systems, same bug class.

A daily PROFIT ceiling is also available (`daily_profit_pct`, 0 = off). It is
not a loss guard and does not protect capital — it caps how many coin-flips a
day can contain, which is the one thing a good day quietly removes.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

# Percentages of *risk capital* — not of the paper cash balance. Paper cash is
# ₹4.44 lakh by default, which would make every limit meaningless.
DEFAULT_PER_TRADE_PCT = 1.0
DEFAULT_DAILY_PCT = 3.0
DEFAULT_WEEKLY_PCT = 6.0
DEFAULT_MONTHLY_PCT = 10.0
DEFAULT_LIFETIME_PCT = 20.0

# 0 disables the profit ceiling. It is opt-in because stopping a winning day is
# a preference, not a safety property.
DEFAULT_DAILY_PROFIT_PCT = 0.0


@dataclass(frozen=True)
class RiskFloorConfig:
    """Limits as percentages of risk capital."""

    capital_inr: float
    per_trade_pct: float = DEFAULT_PER_TRADE_PCT
    daily_pct: float = DEFAULT_DAILY_PCT
    weekly_pct: float = DEFAULT_WEEKLY_PCT
    monthly_pct: float = DEFAULT_MONTHLY_PCT
    lifetime_pct: float = DEFAULT_LIFETIME_PCT
    daily_profit_pct: float = DEFAULT_DAILY_PROFIT_PCT
    # See the module docstring. Off by default: turning it on changes when a
    # live account stops trading, which is a decision, not a default.
    include_unrealised: bool = False

    def __post_init__(self) -> None:
        if self.capital_inr <= 0:
            raise ValueError("capital_inr must be positive")
        if self.daily_profit_pct < 0:
            raise ValueError("daily_profit_pct must not be negative")
        tiers = [self.daily_pct, self.weekly_pct, self.monthly_pct, self.lifetime_pct]
        if any(b < a for a, b in zip(tiers, tiers[1:])):
            # A weekly cap tighter than the daily cap would make the daily cap
            # unreachable and silently change which tier ever fires.
            raise ValueError("limits must widen: daily <= weekly <= monthly <= lifetime")

    def limit_inr(self, pct: float) -> float:
        return self.capital_inr * pct / 100.0

    @property
    def per_trade_inr(self) -> float:
        return self.limit_inr(self.per_trade_pct)

    @property
    def daily_inr(self) -> float:
        return self.limit_inr(self.daily_pct)

    @property
    def weekly_inr(self) -> float:
        return self.limit_inr(self.weekly_pct)

    @property
    def monthly_inr(self) -> float:
        return self.limit_inr(self.monthly_pct)

    @property
    def lifetime_inr(self) -> float:
        return self.limit_inr(self.lifetime_pct)

    @property
    def daily_profit_inr(self) -> float:
        """0.0 means no ceiling — callers must treat it as disabled, not as 'stop at zero profit'."""
        return self.limit_inr(self.daily_profit_pct)


@dataclass(frozen=True)
class RiskVerdict:
    blocked: bool
    # "daily" | "weekly" | "monthly" | "lifetime" | "daily_profit"
    tier: str | None = None
    loss_inr: float = 0.0
    limit_inr: float = 0.0
    requires_manual_resume: bool = False    # only the lifetime tier
    message: str = ""
    resumes_on: str | None = None           # ISO date the pause lifts by itself
    # Only set by the daily_profit tier. Kept separate from loss_inr so a
    # dashboard can never render "you have lost ₹400" on a winning day.
    profit_inr: float = 0.0
    # True when open-position P&L was folded into the windows below.
    included_unrealised: bool = False
    # False means the floor was deliberately not evaluated because a required
    # market input was unavailable. Callers must skip, never treat that as safe.
    available: bool = True

    @property
    def allowed(self) -> bool:
        return not self.blocked

    @property
    def is_loss_breach(self) -> bool:
        """A profit ceiling is a stop, but it is not a loss. Callers alert differently."""
        return self.blocked and self.tier != "daily_profit"


@dataclass(frozen=True)
class WindowPnL:
    """P&L over each window. Losses are NEGATIVE.

    `day`/`week`/`month`/`lifetime` are REALISED — closed trades only.
    `day_bot_only` is realised P&L for the day from BOT trades only. `None`
    means it was not supplied, so the daily profit ceiling falls back to `day`
    for backwards compatibility.
    `unrealised` is the mark-to-market P&L of everything still open, as of now.
    It has no window of its own: an open position's P&L is a fact about the
    present, so `evaluate` adds it to every window at once when the config asks
    for it. See the module docstring.
    """

    day: float
    week: float
    month: float
    lifetime: float
    unrealised: float = 0.0
    # Keep this after the existing positional fields so every legacy caller
    # using WindowPnL(day, week, month, lifetime[, unrealised]) stays valid.
    day_bot_only: float | None = None


# Minutes east of UTC for the operator's day. India is +5:30 and has no DST,
# so a fixed offset is exact rather than an approximation.
BUSINESS_TZ_OFFSET_MIN = int(os.environ.get("BUSINESS_TZ_OFFSET_MIN", "330"))


def window_starts(
    now: datetime | None = None,
    tz_offset_minutes: int = BUSINESS_TZ_OFFSET_MIN,
) -> dict[str, str]:
    """Boundaries of today/this week/this month, in the operator's timezone.

    Returned as full UTC ISO timestamps because `created_at` is stored that way
    and the queries compare lexicographically — a bare date would silently mean
    UTC midnight.

    THIS WAS A BUG UNTIL 2026-08-14. The windows were UTC dates, so for an
    operator in India the "daily" loss limit reset at **05:30 IST**: a bad
    evening carried into the next morning and then cleared over breakfast,
    while a loss at 06:00 IST counted against a day that was already five and a
    half hours old. Same for the weekly and monthly rollovers.

    Week starts Monday, month on the 1st, both in local terms.
    """
    now = now or datetime.now(timezone.utc)
    off = timedelta(minutes=tz_offset_minutes)
    local: date = (now + off).date()

    def boundary(local_day: date) -> str:
        """Local midnight, expressed as the UTC instant the query needs."""
        midnight_local = datetime.combine(local_day, time(0, 0), tzinfo=timezone.utc)
        return (midnight_local - off).isoformat()

    return {
        "day": boundary(local),
        "week": boundary(local - timedelta(days=local.weekday())),
        "month": boundary(local.replace(day=1)),
    }


def next_reset(
    tier: str,
    now: datetime | None = None,
    tz_offset_minutes: int = BUSINESS_TZ_OFFSET_MIN,
) -> str:
    """When a self-expiring pause lifts, as a local calendar date.

    Local, because this string is shown to the operator: "resumes 2026-08-15"
    has to mean their tomorrow, not a UTC boundary five and a half hours into
    their morning.
    """
    now = now or datetime.now(timezone.utc)
    d = (now + timedelta(minutes=tz_offset_minutes)).date()
    if tier == "daily":
        return (d + timedelta(days=1)).isoformat()
    if tier == "weekly":
        return (d + timedelta(days=7 - d.weekday())).isoformat()
    if tier == "monthly":
        nxt = d.replace(day=28) + timedelta(days=4)
        return nxt.replace(day=1).isoformat()
    return ""


def evaluate(pnl: WindowPnL, cfg: RiskFloorConfig, now: datetime | None = None) -> RiskVerdict:
    """Check widest-first, so the most serious breach is the one reported.

    Checking daily-first would report "daily limit hit" to a user whose account
    is actually down 20% for life — the wrong message, and one that expires by
    itself tomorrow.

    Loss tiers are checked before the profit ceiling: on a day that is both up
    on the ceiling and down on the lifetime floor, the floor is the news.
    """
    pct_of = {
        "lifetime": cfg.lifetime_pct,
        "monthly": cfg.monthly_pct,
        "weekly": cfg.weekly_pct,
        "daily": cfg.daily_pct,
    }
    # An open position's P&L is happening NOW, so it belongs to today, this
    # week, this month and this lifetime at the same time. It is not
    # double-counting: the trade is in exactly one place — open — and closing
    # it moves the same rupees from `unrealised` into every realised window.
    open_pnl = pnl.unrealised if cfg.include_unrealised else 0.0
    day = pnl.day + open_pnl
    week = pnl.week + open_pnl
    month = pnl.month + open_pnl
    lifetime = pnl.lifetime + open_pnl

    checks = (
        ("lifetime", lifetime, cfg.lifetime_inr, True),
        ("monthly", month, cfg.monthly_inr, False),
        ("weekly", week, cfg.weekly_inr, False),
        ("daily", day, cfg.daily_inr, False),
    )
    for tier, realised, limit, manual in checks:
        loss = -realised          # positive number when losing
        if loss >= limit:
            if manual:
                msg = (
                    f"HARD STOP — lifetime loss ₹{loss:,.2f} reached your "
                    f"₹{limit:,.2f} floor ({cfg.lifetime_pct:.0f}% of ₹{cfg.capital_inr:,.0f}). "
                    "All bots are stopped. This does not clear by itself — review, then "
                    "resume with your PIN."
                )
            else:
                msg = (
                    f"{tier.capitalize()} loss ₹{loss:,.2f} reached your ₹{limit:,.2f} "
                    f"limit ({pct_of[tier]:.0f}% of ₹{cfg.capital_inr:,.0f}). Bots paused."
                )
            return RiskVerdict(
                blocked=True,
                tier=tier,
                loss_inr=loss,
                limit_inr=limit,
                requires_manual_resume=manual,
                message=msg,
                resumes_on=next_reset(tier, now) or None,
                included_unrealised=cfg.include_unrealised,
            )

    # Daily profit ceiling. Not capital protection — it bounds the number of
    # bets a good day can hold, which is the discipline a winning streak is
    # most likely to erode. Unlike every loss floor above, it deliberately
    # excludes realised manual trades: a manual loss is still real money and
    # must stop bots, but a manual profit must not spend the bots' discipline
    # budget.
    ceiling = cfg.daily_profit_inr
    day_for_profit = (pnl.day if pnl.day_bot_only is None else pnl.day_bot_only) + open_pnl
    if ceiling > 0 and day_for_profit >= ceiling:
        return RiskVerdict(
            blocked=True,
            tier="daily_profit",
            profit_inr=day_for_profit,
            limit_inr=ceiling,
            requires_manual_resume=False,
            message=(
                f"Daily profit target reached — your bots made ₹{day_for_profit:,.2f} "
                f"of ₹{ceiling:,.2f} ({cfg.daily_profit_pct:.0f}% of ₹{cfg.capital_inr:,.0f}). "
                "Bots paused for today. This is a good outcome, not a fault. "
                "Trades you placed by hand are not counted here, so this figure "
                "can be lower than your portfolio's profit for the day."
            ),
            resumes_on=next_reset("daily", now) or None,
            included_unrealised=cfg.include_unrealised,
        )

    return RiskVerdict(blocked=False, included_unrealised=cfg.include_unrealised)


def trade_exceeds_per_trade_cap(risk_inr: float, cfg: RiskFloorConfig) -> bool:
    """A single trade may never risk more than the per-trade slice of capital."""
    return risk_inr > cfg.per_trade_inr


def config_from_user(user: dict) -> RiskFloorConfig:
    """Build limits from the user document.

    `risk_capital_inr` is the real money at stake, NOT `paper_cash_inr`. If it is
    unset, fall back to the legacy daily rupee limit implied capital so existing
    accounts keep a sane floor instead of an unbounded one.
    """
    capital = float(user.get("risk_capital_inr") or 0)
    if capital <= 0:
        legacy_daily = float(user.get("risk_daily_loss_inr") or 0)
        capital = (legacy_daily * 100.0 / DEFAULT_DAILY_PCT) if legacy_daily > 0 else 3000.0
    return RiskFloorConfig(
        capital_inr=capital,
        per_trade_pct=float(user.get("risk_per_trade_pct") or DEFAULT_PER_TRADE_PCT),
        daily_pct=float(user.get("risk_daily_pct") or DEFAULT_DAILY_PCT),
        weekly_pct=float(user.get("risk_weekly_pct") or DEFAULT_WEEKLY_PCT),
        monthly_pct=float(user.get("risk_monthly_pct") or DEFAULT_MONTHLY_PCT),
        lifetime_pct=float(user.get("risk_lifetime_pct") or DEFAULT_LIFETIME_PCT),
        daily_profit_pct=float(user.get("risk_daily_profit_pct") or DEFAULT_DAILY_PROFIT_PCT),
        include_unrealised=bool(user.get("risk_include_unrealised") or False),
    )
