"""Dhan adapter boundaries: no live HTTP and no bypass of manual safeguards."""

import asyncio
import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:59999")
os.environ.setdefault("DB_NAME", "behappy_trading_test")
os.environ.setdefault("JWT_SECRET", "unit-test-jwt-secret-that-is-long-enough")

import behappy.brokers.dhan as dhan_adapter
from behappy.brokers.base import OrderRequest
from behappy.brokers.dhan import (
    DhanBroker,
    DhanDataApiUnsubscribed,
    holding_quantity,
    live_usage,
    resolve_broker_position,
)
from behappy.dhan_safety import (
    PENDING_DHAN_STATUSES,
    LiveLimits,
    LiveOrderRejected,
    evaluate_live_limits,
)
from behappy.instruments import resolve


def _broker(handler):
    return DhanBroker(
        access_token="decrypted-token",
        client_id="1100000000",
        base_url="https://dhan.example/v2",
        transport=httpx.MockTransport(handler),
    )


def test_resolve_day_two_cnc_uses_holdings_when_positions_are_empty():
    snapshot = resolve_broker_position(
        [{"securityId": "2885", "exchange": "ALL", "totalQty": 5, "avgCostPrice": 100}],
        [],
        "2885",
        "NSE_EQ",
    )

    assert snapshot.available
    assert snapshot.value == 5
    assert snapshot.average_price == 100
    assert snapshot.average_price_source == "holdings.avgCostPrice"


def test_resolve_today_cnc_buy_uses_positions():
    snapshot = resolve_broker_position(
        [],
        [{"securityId": "2885", "exchangeSegment": "NSE_EQ", "productType": "CNC", "netQty": 3, "buyAvg": 102}],
        "2885",
        "NSE_EQ",
    )

    assert snapshot.value == 3
    assert snapshot.average_price == 102


def test_resolve_prior_holding_plus_today_buy():
    snapshot = resolve_broker_position(
        [{"securityId": "2885", "exchange": "NSE", "totalQty": 5, "avgCostPrice": 100}],
        [{"securityId": "2885", "exchangeSegment": "NSE_EQ", "productType": "CNC", "netQty": 2, "buyAvg": 107}],
        "2885",
        "NSE_EQ",
    )

    assert snapshot.value == 7
    assert snapshot.average_price == 102
    assert snapshot.average_price_source == "weighted holdings.avgCostPrice+positions.buyAvg"


def test_resolve_prior_holding_plus_today_sell_is_unknown():
    snapshot = resolve_broker_position(
        [{"securityId": "2885", "exchange": "ALL", "totalQty": 5}],
        [{
            "securityId": "2885", "exchangeSegment": "NSE_EQ", "productType": "CNC",
            "netQty": -2, "daySellQty": 2,
        }],
        "2885",
        "NSE_EQ",
    )

    assert not snapshot.available
    assert snapshot.value is None


@pytest.mark.parametrize(
    "holdings",
    [
        [{"securityId": "2885", "exchange": "ALL", "avgCostPrice": 100}],
        {"errorType": "Input_Exception", "data": []},
    ],
)
def test_resolve_unknown_when_holdings_are_unusable(holdings):
    snapshot = resolve_broker_position(holdings, [], "2885", "NSE_EQ")

    assert not snapshot.available
    assert snapshot.value is None


@pytest.mark.parametrize("bad", [{"ok": True}, {"data": None}, {}, "oops", [1]])
def test_resolve_unknown_when_holdings_payload_is_not_a_rows_list(bad):
    snapshot = resolve_broker_position(bad, [], "1333", "NSE_EQ")

    assert snapshot.available is False


@pytest.mark.parametrize("bad", [{"ok": True}, {"data": None}, {}, "oops", [1]])
def test_resolve_unknown_when_positions_payload_is_not_a_rows_list(bad):
    snapshot = resolve_broker_position([], bad, "1333", "NSE_EQ")

    assert snapshot.available is False


def test_resolve_unknown_for_bad_fno_positions_payload():
    snapshot = resolve_broker_position([], {"ok": True}, "1333", "NSE_FNO")

    assert snapshot.available is False


def test_resolve_fno_uses_positions_quantity_not_holdings_quantity():
    snapshot = resolve_broker_position(
        [{"securityId": "123", "totalQty": 99}],
        [{"securityId": "123", "exchangeSegment": "NSE_FNO", "netQty": 4, "buyAvg": 12.5}],
        "123",
        "NSE_FNO",
    )

    assert snapshot.value == 4
    assert snapshot.average_price == 12.5


def test_resolve_known_quantity_with_unusable_average_leaves_average_unavailable():
    snapshot = resolve_broker_position(
        [{"securityId": "2885", "exchange": "ALL", "totalQty": 5, "avgCostPrice": "not-a-number"}],
        [],
        "2885",
        "NSE_EQ",
    )

    assert snapshot.available
    assert snapshot.value == 5
    assert snapshot.average_price is None


@pytest.mark.parametrize(
    "payload",
    [
        {"ok": True},
        {"data": None},
        {"errorType": "x", "status": "failure"},
        "oops",
    ],
)
def test_positions_rejects_unusable_success_payloads(payload):
    def handler(_request):
        return httpx.Response(200, json=payload)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(_broker(handler).positions())

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Dhan did not return a usable positions list"


@pytest.mark.parametrize("payload", [[], {"data": []}])
def test_positions_accepts_empty_list_as_flat(payload):
    def handler(_request):
        return httpx.Response(200, json=payload)

    assert asyncio.run(_broker(handler).positions()) == []


def test_positions_parses_a_mapped_row():
    instrument = resolve("RELIANCE")
    security_id = instrument.broker_ids["dhan"]["security_id"]

    def handler(_request):
        return httpx.Response(
            200,
            json=[{"securityId": security_id, "exchangeSegment": "NSE_EQ", "netQty": 5,
                   "buyAvg": 101.25, "productType": "CNC"}],
        )

    positions = asyncio.run(_broker(handler).positions())

    assert len(positions) == 1
    assert positions[0].instrument == instrument
    assert positions[0].qty == Decimal("5")
    assert positions[0].average_price == Decimal("101.25")


def test_positions_warns_when_an_unmapped_security_id_is_skipped(caplog):
    def handler(_request):
        return httpx.Response(200, json=[{"securityId": "unmapped-42", "netQty": 7}])

    with caplog.at_level("WARNING", logger="behappy"):
        assert asyncio.run(_broker(handler).positions()) == []

    assert "unmapped securityId=unmapped-42 netQty=7" in caplog.text


def test_resolve_ignores_same_security_id_in_another_segment():
    snapshot = resolve_broker_position(
        [],
        [{"securityId": "2885", "exchangeSegment": "NSE_FNO", "netQty": 7}],
        "2885",
        "NSE_EQ",
    )

    assert snapshot.available
    assert snapshot.value == 0


def test_resolve_matching_security_id_without_segment_is_unknown():
    snapshot = resolve_broker_position(
        [], [{"securityId": "2885", "netQty": 7}], "2885", "NSE_EQ"
    )

    assert snapshot.available is False
    assert snapshot.value is None


@pytest.mark.parametrize("exchange", ["ALL", "NSE", "all", "nse"])
def test_resolve_counts_only_recognised_nse_holdings(exchange):
    snapshot = resolve_broker_position(
        [{"securityId": "2885", "exchange": exchange, "totalQty": 4}],
        [],
        "2885",
        "NSE_EQ",
    )

    assert snapshot.value == 4


def test_resolve_ignores_bse_holding_and_rejects_missing_exchange():
    bse = resolve_broker_position(
        [{"securityId": "2885", "exchange": "BSE", "totalQty": 4}],
        [],
        "2885",
        "NSE_EQ",
    )
    missing = resolve_broker_position(
        [{"securityId": "2885", "totalQty": 4}], [], "2885", "NSE_EQ"
    )

    assert bse.available and bse.value == 0
    assert missing.available is False


def test_missing_holding_exchange_rejects_pre_trade_sell():
    holdings = [{"securityId": "1333", "totalQty": 2}]
    available = holding_quantity(holdings, "1333")
    order = {
        "security_id": "1333", "exchange_segment": "NSE_EQ", "transaction_type": "SELL",
        "product_type": "CNC", "order_type": "LIMIT", "quantity": 1, "price": 100,
    }

    assert available is None
    with pytest.raises(LiveOrderRejected, match="holdings are unavailable"):
        evaluate_live_limits(
            order, daily_submitted_inr=0, pending_orders=0, available_funds_inr=None,
            holding_quantity=available, limits=LiveLimits(),
        )


def test_positions_skips_same_security_id_from_another_segment(caplog):
    instrument = resolve("RELIANCE")
    security_id = instrument.broker_ids["dhan"]["security_id"]

    def handler(_request):
        return httpx.Response(
            200, json=[{"securityId": security_id, "exchangeSegment": "NSE_FNO", "netQty": 5}]
        )

    with caplog.at_level("WARNING", logger="behappy"):
        assert asyncio.run(_broker(handler).positions()) == []
    assert f"unmapped securityId={security_id}" in caplog.text


class _UsageCursor:
    def __init__(self, rows):
        self.rows = rows

    async def to_list(self, _limit):
        return list(self.rows)


class _UsageOrders:
    def __init__(self, rows=()):
        self.rows = rows
        self.query = None

    def find(self, query, *_args, **_kwargs):
        self.query = query
        return _UsageCursor(self.rows)


def test_unknown_manual_order_counts_toward_pending_cap():
    orders = _UsageOrders([{"value_inr": 100, "status": "unknown"}])
    usage = asyncio.run(
        live_usage(SimpleNamespace(dhan_orders=orders), "owner", PENDING_DHAN_STATUSES)
    )

    assert usage == (100, 1)


def test_live_usage_daily_window_starts_at_ist_midnight(monkeypatch):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 9, 10, 1, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(dhan_adapter, "datetime", FrozenDateTime)
    orders = _UsageOrders()
    asyncio.run(live_usage(SimpleNamespace(dhan_orders=orders), "owner", PENDING_DHAN_STATUSES))

    assert orders.query["created_at"]["$gte"] == datetime(
        2026, 9, 9, 18, 30, tzinfo=timezone.utc
    )


def test_recorded_manual_order_shape_is_mapped_by_adapter():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"orderId": "123", "orderStatus": "PENDING"})

    order = OrderRequest(
        instrument=resolve("HDFCBANK"),
        side="BUY",
        qty=Decimal("1"),
        limit_price=Decimal("900"),
        product="CNC",
        validity="DAY",
        idempotency_key="i" * 16,
        client_order_tag="12345678-1234-1234-1234-123456789012",
    )
    ack = asyncio.run(_broker(handler).place(order))

    assert ack.broker_order_id == "123"
    assert json.loads(seen[0].content) == {
        "dhanClientId": "1100000000",
        "correlationId": "123456781234123412341234567890",
        "transactionType": "BUY",
        "exchangeSegment": "NSE_EQ",
        "productType": "CNC",
        "orderType": "LIMIT",
        "validity": "DAY",
        "securityId": "1333",
        "quantity": 1,
        "disclosedQuantity": 0,
        "price": 900.0,
        "triggerPrice": 0,
        "afterMarketOrder": False,
    }


def test_disabled_non_nse_eq_segment_is_rejected():
    order = {
        "security_id": "1333", "exchange_segment": "NSE_FNO", "transaction_type": "BUY",
        "product_type": "CNC", "order_type": "LIMIT", "quantity": 1, "price": 900,
    }
    with pytest.raises(LiveOrderRejected, match="NSE equity"):
        evaluate_live_limits(
            order, daily_submitted_inr=0, pending_orders=0, available_funds_inr=10_000,
            holding_quantity=0, limits=LiveLimits(),
        )


def test_live_cap_still_rejects_more_than_one_thousand_inr():
    order = {
        "security_id": "1333", "exchange_segment": "NSE_EQ", "transaction_type": "BUY",
        "product_type": "CNC", "order_type": "LIMIT", "quantity": 2, "price": 900,
    }
    with pytest.raises(LiveOrderRejected, match="live cap"):
        evaluate_live_limits(
            order, daily_submitted_inr=0, pending_orders=0, available_funds_inr=10_000,
            holding_quantity=0, limits=LiveLimits(),
        )




def test_dhan_http_error_preserves_manual_route_response():
    broker = _broker(lambda _request: httpx.Response(429, text="rate limited"))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(broker.request("GET", "/fundlimit"))
    assert exc.value.status_code == 429
    assert exc.value.detail == "Dhan error: rate limited"


@pytest.mark.parametrize("lookup", ["id", "tag"])
def test_status_preserves_the_raw_broker_reply(lookup):
    payload = {
        "orderId": "123", "orderStatus": "TRADED", "filledQty": 1,
        "averageTradedPrice": 101.25, "message": "done",
    }
    broker = _broker(lambda _request: httpx.Response(200, json=payload))

    if lookup == "id":
        status = asyncio.run(broker.status("123"))
    else:
        status = asyncio.run(broker.status_by_client_order_tag("tag-123"))

    assert status.raw == payload


def test_dhan_ltp_marks_only_explicit_806_as_data_api_unsubscribed():
    broker = _broker(
        lambda _request: httpx.Response(
            200, json={"data": {"1333": "Data APIs not Subscribed"}, "status": "failed"}
        )
    )

    with pytest.raises(DhanDataApiUnsubscribed, match=r"806"):
        asyncio.run(broker.ltp("1333"))


def test_dhan_ltp_marks_http_806_as_data_api_unsubscribed():
    broker = _broker(
        lambda _request: httpx.Response(
            403, json={"data": {"1333": "Data APIs not Subscribed (806)"}, "status": "failed"}
        )
    )

    with pytest.raises(DhanDataApiUnsubscribed, match=r"806"):
        asyncio.run(broker.ltp("1333"))




def _preview_db():
    full_user = {
        "id": "owner",
        "dhan_access_token_enc": "encrypted",
        "dhan_client_id": "1100000000",
        "pin_hash": "configured",
        "live_mode": False,
    }

    class Users:
        async def find_one(self, *_args, **_kwargs):
            return full_user

    class Previews:
        async def insert_one(self, *_args, **_kwargs):
            return None

    return SimpleNamespace(users=Users(), dhan_previews=Previews())


class _PreviewBroker:
    def __init__(self, ltp):
        self._ltp = ltp

    async def ltp(self, *_args, **_kwargs):
        if isinstance(self._ltp, Exception):
            raise self._ltp
        return self._ltp

    async def request(self, _method, path):
        if path == "/fundlimit":
            return {"availableBalance": 10_000}
        return []


async def _no_audit(*_args, **_kwargs):
    return None


















def test_bot_lowercase_side_becomes_dhans_uppercase_enum() -> None:
    """Bot decisions carry side as lowercase; Dhan's enums are uppercase.

    The manual path has always enforced ^(BUY|SELL)$ via its Pydantic model and
    dhan_safety, so an adapter that passed "buy" through unchanged would have had
    Dhan reject every bot-originated order. A fake transport accepts anything, so
    only a real payload inspection surfaces this.
    """
    from decimal import Decimal

    from behappy.brokers.base import OrderRequest
    from behappy.brokers.dhan import DhanBroker
    from behappy.instruments import resolve

    broker = DhanBroker(
        access_token="t", client_id="c", base_url="https://example.invalid", dry_run=True
    )
    order = OrderRequest(
        instrument=resolve("RELIANCE"),
        side="buy",
        qty=Decimal("1"),
        limit_price=Decimal("1400.05"),
        product="CNC",
        validity="DAY",
        idempotency_key="k",
        client_order_tag="tag",
    )
    assert broker.order_payload(order)["transactionType"] == "BUY"

    sell = replace_side(order, "sell")
    assert broker.order_payload(sell)["transactionType"] == "SELL"


def replace_side(order, side):
    import dataclasses

    return dataclasses.replace(order, side=side)


def test_blank_security_id_is_unavailable_not_flat():
    for security_id in ("", "   "):
        snapshot = resolve_broker_position([], [], security_id, "NSE_EQ")
        assert snapshot.available is False
        assert snapshot.value is None
