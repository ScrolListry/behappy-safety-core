"""Track B Stage 7a: F&O remains long-option-only and off by default."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from behappy.brokers.base import OrderRequest
from behappy.brokers.dhan import DhanBroker
from behappy.dhan_safety import (
    LiveLimits,
    LiveOrderRejected,
    evaluate_live_limits,
    validate_order_shape,
)
from behappy.instruments import Instrument, fno_entry_blocked, fno_square_off_due
from behappy.settings import load_settings
from behappy.sizing import Rejection, creation_lot_affordability, size_order


@pytest.fixture()
def option() -> Instrument:
    future_expiry = (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()
    return Instrument(
        id=f"NSE_FNO:NIFTY:{future_expiry}:25000:CE",
        symbol="NIFTY26AUG25000CE",
        underlying="NIFTY50",
        kind="option",
        asset_class="index",
        venue="NSE_FNO",
        market="fno",
        currency="INR",
        lot_size=75,
        tick_size=Decimal("0.05"),
        multiplier=1,
        qty_step=Decimal("1"),
        expiry=future_expiry,
        strike=Decimal("25000"),
        option_type="CE",
        broker_ids={"dhan": {"security_id": "123456", "exchange_segment": "NSE_FNO"}},
        feed_ids={},
        access_route="domestic",
        tradable_live=True,
        legal_note="test contract",
    )


@pytest.fixture()
def valid_fno_order(monkeypatch) -> dict:
    import behappy.dhan_safety as safety

    monkeypatch.setattr(safety, "ENABLED_SEGMENTS", frozenset({"NSE_EQ", "NSE_FNO"}))
    return {
        "exchange_segment": "NSE_FNO",
        "transaction_type": "BUY",
        "product_type": "MARGIN",
        "order_type": "LIMIT",
        "quantity": 75,
        "price": "100.05",
        "lot_size": 75,
        "expiry": (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat(),
        "option_type": "CE",
    }


def test_nse_fno_is_not_enabled_by_default(monkeypatch):
    monkeypatch.delenv("LIVE_ENABLED_SEGMENTS", raising=False)
    assert load_settings().live_enabled_segments == frozenset({"NSE_EQ"})


@pytest.mark.parametrize("raw", [75, 75.01, 149.99, 150, 224.99, 225])
def test_fno_size_is_always_a_whole_lot(option, raw):
    sized = size_order(option, raw, 100, funds=1_000_000)
    assert not isinstance(sized, Rejection)
    assert sized.qty % option.lot_size == 0


def test_fno_lot_cliff_has_a_specific_creation_time_reason(option):
    rejected = creation_lot_affordability(option, 74)
    assert rejected and "75-unit lot" in rejected.reason and "short by 1" in rejected.reason


def test_fno_lot_cliff_refuses_the_first_signal_too(option):
    rejected = size_order(option, 74, 100, funds=1_000_000)
    assert isinstance(rejected, Rejection)
    assert "No order" in rejected.reason


def test_fno_expiry_entry_window_and_mandatory_squareoff(option):
    # This is a real NSE weekly-expiry Thursday, evaluated against a frozen UTC clock.
    expiry_option = replace(
        option,
        id="NSE_FNO:NIFTY:2026-08-27:25000:CE",
        expiry="2026-08-27",
    )
    assert fno_entry_blocked(expiry_option, datetime(2026, 8, 26, 4, 0, tzinfo=timezone.utc))
    assert not fno_square_off_due(expiry_option, datetime(2026, 8, 27, 9, 29, tzinfo=timezone.utc))
    assert fno_square_off_due(expiry_option, datetime(2026, 8, 27, 9, 30, tzinfo=timezone.utc))


def test_fno_validation_rejects_cnc_and_off_tick(valid_fno_order):
    import behappy.dhan_safety as safety

    order = valid_fno_order
    assert evaluate_live_limits(
        order, daily_submitted_inr=0, pending_orders=0, available_funds_inr=100_000,
        holding_quantity=0, limits=LiveLimits({"NSE_FNO": safety.SegmentLiveLimits(100_000, 200_000, 1)}),
    )["value_inr"] == 7503.75
    with pytest.raises(LiveOrderRejected, match="product"):
        evaluate_live_limits({**order, "product_type": "CNC"}, daily_submitted_inr=0, pending_orders=0,
                             available_funds_inr=100_000, holding_quantity=0,
                             limits=LiveLimits({"NSE_FNO": safety.SegmentLiveLimits(100_000, 200_000, 1)}))
    with pytest.raises(LiveOrderRejected, match="tick"):
        evaluate_live_limits({**order, "price": "100.07"}, daily_submitted_inr=0, pending_orders=0,
                             available_funds_inr=100_000, holding_quantity=0,
                             limits=LiveLimits({"NSE_FNO": safety.SegmentLiveLimits(100_000, 200_000, 1)}))


def test_fno_validation_rejects_past_expiry_with_date_message(valid_fno_order):
    order = {
        **valid_fno_order,
        "expiry": (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat(),
    }

    with pytest.raises(LiveOrderRejected, match="today or later"):
        validate_order_shape(order)


def test_fno_validation_rejects_malformed_expiry_with_format_message(valid_fno_order):
    with pytest.raises(LiveOrderRejected, match="ISO formatted"):
        validate_order_shape({**valid_fno_order, "expiry": "nope"})


@pytest.mark.parametrize("expiry_fields", [{}, {"expiry": ""}], ids=["missing", "empty"])
def test_fno_validation_rejects_missing_or_empty_expiry_with_date_message(
    valid_fno_order, expiry_fields
):
    order = {key: value for key, value in valid_fno_order.items() if key != "expiry"}
    order.update(expiry_fields)

    with pytest.raises(LiveOrderRejected, match="today or later"):
        validate_order_shape(order)


def test_fno_validation_accepts_future_expiry(valid_fno_order):
    validate_order_shape(valid_fno_order)


def test_fno_payload_uses_contract_units_and_margin(option):
    broker = DhanBroker(access_token="token", client_id="client", base_url="https://dhan.invalid", dry_run=True)
    payload = broker.order_payload(OrderRequest(
        instrument=option, side="buy", qty=Decimal("75"), limit_price=Decimal("100.05"),
        product="MARGIN", validity="DAY", idempotency_key="key", client_order_tag="tag",
    ))
    assert payload["exchangeSegment"] == "NSE_FNO"
    assert payload["securityId"] == "123456"
    assert payload["productType"] == "MARGIN"
    assert payload["quantity"] == 75
