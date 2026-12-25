import pytest

from behappy.dhan_safety import LiveLimits, LiveOrderRejected, evaluate_live_limits

BASE_ORDER = {
    "security_id": "1333",
    "exchange_segment": "NSE_EQ",
    "transaction_type": "BUY",
    "product_type": "CNC",
    "order_type": "LIMIT",
    "quantity": 1,
    "price": 900,
}


def evaluate(order=None, **overrides):
    values = {
        "daily_submitted_inr": 0,
        "pending_orders": 0,
        "available_funds_inr": 10_000,
        "holding_quantity": 10,
        "limits": LiveLimits(),
    }
    values.update(overrides)
    return evaluate_live_limits(order or BASE_ORDER, **values)


def test_accepts_guarded_nse_cnc_limit_order():
    result = evaluate()
    assert result["value_inr"] == 900
    assert result["daily_after_inr"] == 900


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("exchange_segment", "BSE_EQ"),
        ("product_type", "INTRADAY"),
        ("order_type", "MARKET"),
    ],
)
def test_rejects_unsupported_live_order_shapes(field, value):
    with pytest.raises(LiveOrderRejected):
        evaluate({**BASE_ORDER, field: value})


def test_rejects_order_value_cap():
    with pytest.raises(LiveOrderRejected, match="live cap"):
        evaluate({**BASE_ORDER, "quantity": 2})


def test_rejects_daily_submitted_value_cap():
    with pytest.raises(LiveOrderRejected, match="Daily submitted"):
        evaluate(daily_submitted_inr=1_200)


def test_rejects_second_pending_order():
    with pytest.raises(LiveOrderRejected, match="pending order"):
        evaluate(pending_orders=1)


def test_rejects_insufficient_funds():
    with pytest.raises(LiveOrderRejected, match="Insufficient"):
        evaluate(available_funds_inr=100)


def test_rejects_sell_above_holdings():
    sell = {**BASE_ORDER, "transaction_type": "SELL", "quantity": 3, "price": 300}
    with pytest.raises(LiveOrderRejected, match="holdings"):
        evaluate(sell, holding_quantity=2)


def test_rejects_when_required_broker_balance_snapshot_is_unavailable():
    with pytest.raises(LiveOrderRejected, match="funds.*unavailable"):
        evaluate(available_funds_inr=None)

    sell = {**BASE_ORDER, "transaction_type": "SELL", "quantity": 1}
    with pytest.raises(LiveOrderRejected, match="holdings.*unavailable"):
        evaluate(sell, holding_quantity=None)

    assert evaluate()["available"] is True
