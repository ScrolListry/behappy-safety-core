"""Stage 6a reconciliation: broker truth, never unattended execution."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from decimal import Decimal

import pytest

os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:59999")
os.environ.setdefault("DB_NAME", "behappy_trading_test")
os.environ.setdefault("JWT_SECRET", "unit-test-jwt-secret-that-is-long-enough")

from behappy.brokers.base import OrderStatus
from behappy.reconcile import (
    broker_evidence,
    fill_quantity_problem,
    resolve_order_status,
)


class Cursor:
    def __init__(self, rows):
        self.rows = [dict(row) for row in rows]

    def sort(self, *_args):
        return self

    def skip(self, _offset):
        return self

    def limit(self, _limit):
        return self

    async def to_list(self, _limit):
        return [dict(row) for row in self.rows]




class FakeBroker:
    def __init__(self, statuses=(), *, holdings=(), positions=(), orders=(), fail_holdings=False,
                 fail_orders=False, on_orders=None):
        self.statuses = list(statuses)
        self.holdings_payload = list(holdings) if isinstance(holdings, tuple) else holdings
        self.positions_payload = list(positions) if isinstance(positions, tuple) else positions
        self.orders_payload = list(orders) if isinstance(orders, tuple) else orders
        self.fail_holdings = fail_holdings
        self.fail_orders = fail_orders
        self.on_orders = on_orders
        self.status_calls = 0
        self.cancelled = []

    async def request(self, _method, path, *_args):
        if path == "/holdings":
            if self.fail_holdings:
                raise RuntimeError("Dhan holdings unavailable")
            return self.holdings_payload
        if path == "/positions":
            return self.positions_payload
        if path == "/orders":
            if self.on_orders:
                await self.on_orders()
            if self.fail_orders:
                raise RuntimeError("Dhan order book unavailable")
            return self.orders_payload
        raise AssertionError(path)

    async def status(self, _broker_order_id):
        self.status_calls += 1
        return self.statuses.pop(0) if self.statuses else OrderStatus("dhan-1", "PENDING")

    async def status_by_client_order_tag(self, _tag):
        return self.statuses.pop(0) if self.statuses else OrderStatus("", "PENDING")

    async def cancel(self, broker_order_id):
        self.cancelled.append(broker_order_id)




def test_status_replay_does_not_regress_or_create_another_fill():
    pending = {"status": "PENDING"}
    traded = OrderStatus("dhan-1", "TRADED", Decimal("1"), Decimal("101"))
    assert resolve_order_status(pending, traded).status == "TRADED"
    assert resolve_order_status({"status": "TRADED"}, OrderStatus("dhan-1", "PENDING")).status == "TRADED"
    assert resolve_order_status({"status": "PART_TRADED"}, OrderStatus("dhan-1", "PENDING")).status == "PART_TRADED"
    assert resolve_order_status({"status": "TRADED"}, traded).write_fill is False


@pytest.mark.parametrize(
    ("wire_order", "filled_qty"),
    [
        ({"exchange_segment": "NSE_EQ", "quantity": 3}, 0),
        ({"exchange_segment": "NSE_EQ", "quantity": 3}, -1),
        ({"exchange_segment": "NSE_EQ", "quantity": 3}, 2.5),
        ({"exchange_segment": "NSE_EQ", "quantity": 3}, 0.4),
        ({"exchange_segment": "NSE_EQ", "quantity": 3}, Decimal("NaN")),
        ({"exchange_segment": "NSE_EQ", "quantity": 3}, Decimal("Infinity")),
        ({"exchange_segment": "NSE_EQ", "quantity": 3}, 4),
        ({"exchange_segment": "NSE_FNO", "quantity": 100, "lot_size": 50}, 75),
        ({"exchange_segment": "NSE_FNO", "quantity": 100}, 100),
    ],
)
def test_fill_quantity_problem_rejects_invalid_broker_fills(wire_order, filled_qty):
    assert fill_quantity_problem({"order": wire_order}, filled_qty)


@pytest.mark.parametrize(
    ("wire_order", "filled_qty"),
    [
        ({"exchange_segment": "NSE_EQ", "quantity": 3}, 3),
        ({"exchange_segment": "NSE_FNO", "quantity": 100, "lot_size": 50}, 100),
    ],
)
def test_fill_quantity_problem_accepts_valid_broker_fills(wire_order, filled_qty):
    assert fill_quantity_problem({"order": wire_order}, filled_qty) is None


def test_broker_evidence_scrubs_nested_secrets_and_truncates():
    at = datetime(2026, 9, 11, 7, 0, tzinfo=timezone.utc)
    evidence = broker_evidence(
        {
            "dhanClientId": "client",
            "nested": {"accessToken": "secret", "safe": "x" * 5000},
        },
        "refused",
        at,
    )

    assert evidence["reason"] == "refused"
    assert evidence["at"] == at.isoformat()
    assert evidence["truncated"] is True
    assert "client" not in evidence["payload"]
    assert "secret" not in evidence["payload"]
    assert len(evidence["payload"].encode("utf-8")) <= 4096




































async def _noop(*_args, **_kwargs):
    return None


# --- Broker open orders that nothing local owns (NautilusTrader #5000 class) ---
#
# Every working order at Dhan must be adopted by a pending local row or put the
# user's live bots on RECONCILE_HOLD. It must never vanish because positions
# happened to reconcile.

ORPHAN_REASON = "broker open order not known locally"
UNRESOLVED_REASON = "broker open orders unresolved"


def _production_tag(bar="2026-09-17T04:00:00+00:00"):
    from behappy.live_guard import client_order_tag

    return client_order_tag("b1", "NSE_EQ:RELIANCE", "SELL", bar, "v1")


def _wire_correlation_id(tag):
    """The correlationId Dhan echoes back is whatever our adapter sent."""
    from behappy.brokers.base import OrderRequest
    from behappy.brokers.dhan import DhanBroker
    from behappy.instruments import resolve

    broker = DhanBroker(access_token="t", client_id="c", base_url="https://example.invalid", dry_run=True)
    order = OrderRequest(
        instrument=resolve("RELIANCE"), side="sell", qty=Decimal("1"), limit_price=Decimal("95"),
        product="CNC", validity="DAY", idempotency_key="k", client_order_tag=tag,
    )
    return broker.order_payload(order)["correlationId"]


def _book_row(order_id, *, correlation_id="", status="PENDING", filled_qty=0):
    return {
        "orderId": order_id, "correlationId": correlation_id, "orderStatus": status,
        "securityId": "2885", "exchangeSegment": "NSE_EQ", "transactionType": "SELL",
        "orderType": "LIMIT", "quantity": 1, "filledQty": filled_qty, "price": 95,
    }


RELIANCE_POSITION = [{"securityId": "2885", "exchangeSegment": "NSE_EQ", "productType": "CNC",
                      "netQty": 1, "buyAvg": 100}]


def test_unmatched_orders_rejects_unreadable_order_books():
    from behappy.reconcile import unmatched_broker_open_orders

    for payload in (None, {}, {"data": "garbage"}, "[]", 7, [_book_row("x"), "not-a-row"]):
        assert unmatched_broker_open_orders(payload, []) is None


def test_unmatched_orders_matches_pending_rows_by_id_or_correlation():
    from behappy.reconcile import unmatched_broker_open_orders

    tag = _production_tag()
    local = [
        {"id": "o1", "status": "PENDING", "broker_order_id": "dhan-1", "client_order_tag": "unrelated"},
        {"id": "o2", "status": "SUBMITTING", "broker_order_id": None, "client_order_tag": tag},
    ]
    book = [
        _book_row("dhan-1"),
        _book_row("dhan-2", correlation_id=_wire_correlation_id(tag)),
        _book_row("dhan-3"),
    ]
    assert unmatched_broker_open_orders(book, local) == [book[2]]
    assert unmatched_broker_open_orders({"data": book}, local) == [book[2]]


def test_unmatched_orders_ignores_finished_orders_and_counts_unknown_as_working():
    from behappy.reconcile import unmatched_broker_open_orders

    book = [
        _book_row("t", status="TRADED", filled_qty=1),
        _book_row("r", status="REJECTED"),
        _book_row("c", status="CANCELLED"),
        _book_row("e", status="EXPIRED"),
        _book_row("pc", status="CANCELLED", filled_qty=1),
        _book_row("w", status="TRIGGER_PENDING"),
        _book_row("p", status="PART_TRADED", filled_qty=1),
        _book_row("u", status="SOMETHING_NEW"),
        _book_row("bad", status="PENDING", filled_qty="n/a"),
    ]
    assert [row["orderId"] for row in unmatched_broker_open_orders(book, [])] == ["w", "p", "u", "bad"]


def test_unmatched_orders_terminal_local_row_or_empty_ids_do_not_adopt():
    from behappy.reconcile import unmatched_broker_open_orders

    local = [
        {"id": "o1", "status": "CANCELLED", "broker_order_id": "dhan-1", "client_order_tag": "a"},
        {"id": "o2", "status": "PENDING", "broker_order_id": "", "client_order_tag": ""},
    ]
    book = [_book_row("dhan-1"), _book_row("", correlation_id="")]
    assert unmatched_broker_open_orders(book, local) == book





















# --- One empty broker snapshot is not proof of a flat position ---
#
# Dhan has no "snapshot is complete" flag, so an empty list from a hiccup looks
# identical to a real flat. The bot keeps its position until the flat has been
# seen on several polls spread over time, or a local SELL explains it.

FLAT_REASON = "broker reported no position"
T0 = datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc)




def _sell_row(status, *, filled_at=None, side="SELL", order_id="o-sell", created_at=T0):
    row = {
        "id": order_id, "user_id": "u1", "bot_id": "b1", "client_order_tag": f"tag-{order_id}",
        "broker_order_id": f"dhan-{order_id}", "status": status, "created_at": created_at,
        "order": {"symbol": "RELIANCE", "side": side, "quantity": 5, "limit_price": 99,
                  "order_type": "LIMIT", "exchange_segment": "NSE_EQ"},
    }
    if filled_at is not None:
        row["filled_at"] = filled_at
    return row






































