"""The risk limits must be settable through the app, not by hand in the database.

Every field the loss floor reads — capital, the four loss tiers, the profit
ceiling, and whether open trades count — was readable by the engine and
writable by nothing. The only way to change a limit was editing Mongo directly.

That is wrong twice over: it is a bad idea on a live account, and it breaks the
authorship trail the trading-bot legal lane depends on, where the user must be
the demonstrable author of their own risk settings.

These tests cover the validation contract rather than the HTTP plumbing, since
the endpoint delegates every rule to RiskFloorConfig on the MERGED document —
so a one-field change is checked against the settings it will run beside.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27017")
os.environ.setdefault("DB_NAME", "behappy_trading_test")
os.environ.setdefault("JWT_SECRET", "unit-test-jwt-secret-that-is-long-enough")

from behappy.risk_floor import config_from_user

USER = {"id": "u1", "risk_capital_inr": 3000.0}


def _merge(user: dict, **fields):
    """What the endpoint does before validating: overlay onto the user doc."""
    return {**user, **{f"risk_{k}": v for k, v in fields.items()}}


# --- the body model ----------------------------------------------------------










# --- validation against the merged document ----------------------------------
def test_a_single_field_is_validated_against_what_it_will_run_beside():
    """Weekly 3% alone looks fine; beside the standing daily 3% it is not.

    A weekly cap tighter than the daily cap makes the daily cap unreachable and
    silently changes which limit ever fires. Validating the field in isolation
    would have let this through.
    """
    with pytest.raises(ValueError):
        config_from_user(_merge({"id": "u1", "risk_capital_inr": 3000.0, "risk_daily_pct": 6.0},
                                weekly_pct=3.0))


def test_a_legal_change_passes_and_moves_the_rupee_limits():
    cfg = config_from_user(_merge(USER, capital_inr=10_000.0))
    assert cfg.daily_inr == pytest.approx(300.0)
    assert cfg.lifetime_inr == pytest.approx(2000.0)


def test_turning_on_the_profit_ceiling_produces_a_real_rupee_figure():
    cfg = config_from_user(_merge(USER, daily_profit_pct=5.0))
    assert cfg.daily_profit_inr == pytest.approx(150.0)


def test_turning_on_unrealised_reaches_the_engine():
    assert config_from_user(_merge(USER, include_unrealised=True)).include_unrealised
    assert not config_from_user(USER).include_unrealised


