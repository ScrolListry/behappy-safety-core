"""Stage 2 quote-store and live-FX regressions."""

from __future__ import annotations

import asyncio
import logging
import os
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27017")
os.environ.setdefault("DB_NAME", "behappy_trading_test")
os.environ.setdefault("JWT_SECRET", "unit-test-jwt-secret-that-is-long-enough")

from behappy import fx
from behappy.instruments import INSTRUMENTS
from behappy.quotes import PriceCacheFacade, Quote, QuoteStore


class _QuoteCursor:
    def __init__(self, rows):
        self._rows = rows

    async def to_list(self, limit):
        return deepcopy(self._rows[:limit])


class _QuoteCollection:
    def __init__(self, rows=()):
        self.documents = {row["_id"]: deepcopy(row) for row in rows}
        self.upserts = 0

    async def update_one(self, query, update, *, upsert=False):
        instrument_id = query["_id"]
        row = self.documents.setdefault(instrument_id, {"_id": instrument_id})
        row.update(deepcopy(update["$set"]))
        self.upserts += int(upsert)

    def find(self, _query):
        return _QuoteCursor(list(self.documents.values()))


class _QuoteDatabase:
    def __init__(self, rows=()):
        self.quotes = _QuoteCollection(rows)






def test_native_quote_price_inr_has_exact_83_5_golden_parity(monkeypatch):
    """Pinned FX must reproduce every pre-Stage-2 INR conversion exactly."""
    now = datetime.now(timezone.utc)
    quotes = {
        "USDINR": Quote("NSE_FX:USDINR", 83.5, "INR", now, "test"),
    }
    monkeypatch.setattr(fx, "_quote_reader", lambda symbol: quotes.get(symbol))
    for instrument in INSTRUMENTS.values():
        if instrument.symbol == "USDINR":
            continue
        quote = Quote(instrument.id, 12.34, instrument.currency, now, "test")
        expected = 12.34 if instrument.currency == "INR" else 12.34 * 83.5
        assert quote.price_inr == expected


def test_quote_staleness_is_per_symbol():
    store = QuoteStore(database=None)
    now = datetime.now(timezone.utc)
    store.publish_local(Quote("KRAKEN_SPOT:BTCUSDT", 60_000, "USD", now - timedelta(seconds=61), "test"))
    store.publish_local(Quote("KRAKEN_SPOT:ETHUSDT", 3_000, "USD", now - timedelta(seconds=1), "test"))

    assert store.is_fresh("BTCUSDT", 60, now=now) is False
    assert store.is_fresh("ETHUSDT", 60, now=now) is True


def test_price_cache_facade_keeps_legacy_mutation_and_wholesale_replace():
    facade = PriceCacheFacade(QuoteStore(database=None))
    facade["BTCUSDT"] = {"price_usd": 100.0, "price_inr": 8_350.0}
    assert facade.get("BTCUSDT")["price_usd"] == 100.0
    assert list(facade) == ["BTCUSDT"]

    facade.replace({"ETHUSDT": {"price_usd": 20.0, "price_inr": 1_670.0}})
    assert facade.get("BTCUSDT") is None
    assert facade["ETHUSDT"]["price_inr"] == 1_670.0
    facade.clear()
    assert not facade


@pytest.mark.asyncio
async def test_quote_store_publishes_under_canonical_id_with_ttl():
    calls = []

    class Collection:
        async def update_one(self, *args, **kwargs):
            calls.append((args, kwargs))

    class Database:
        quotes = Collection()

    as_of = datetime.now(timezone.utc)
    quote = Quote("KRAKEN_SPOT:BTCUSDT", 60_000, "USD", as_of, "test")
    await QuoteStore(Database()).publish(quote)

    (query, update), kwargs = calls[0]
    assert query == {"_id": "KRAKEN_SPOT:BTCUSDT"}
    assert "_id" not in update["$set"]
    assert update["$set"]["as_of"] == as_of
    assert update["$set"]["expires_at"] > as_of
    assert kwargs == {"upsert": True}




@pytest.mark.asyncio
async def test_hydrate_legacy_data_row_without_extra_keeps_local_market_fields():
    old_as_of = datetime(2026, 9, 17, 8, tzinfo=timezone.utc)
    new_as_of = old_as_of + timedelta(minutes=1)
    shared_quote = Quote("KRAKEN_SPOT:BTCUSDT", 61_000, "USD", new_as_of, "kraken")
    database = _QuoteDatabase([shared_quote.document()])
    api = QuoteStore(database)
    api.publish_local(
        Quote("KRAKEN_SPOT:BTCUSDT", 60_000, "USD", old_as_of, "kraken"),
        extra={"change_pct_24h": 2.5, "high_24h": 62_000, "updated_at": old_as_of.isoformat()},
    )

    await api.hydrate()

    row = api.legacy("BTCUSDT")
    assert row is not None
    assert row["updated_at"] == new_as_of.isoformat()
    assert row["change_pct_24h"] == 2.5
    assert row["high_24h"] == 62_000


@pytest.mark.asyncio
async def test_hydrate_first_sight_without_extra_still_has_updated_at():
    as_of = datetime(2026, 9, 17, 9, tzinfo=timezone.utc)
    database = _QuoteDatabase([Quote("KRAKEN_SPOT:BTCUSDT", 61_000, "USD", as_of, "kraken").document()])
    api = QuoteStore(database)

    await api.hydrate()

    assert api.legacy("BTCUSDT")["updated_at"] == as_of.isoformat()


def test_feed_quote_published_without_updated_at_still_serves_its_own_timestamp():
    # Backstop for a future publisher that forgets updated_at in its extras:
    # a priced feed row must never reach /markets/crypto/tickers without one.
    as_of = datetime(2026, 9, 17, 9, 30, tzinfo=timezone.utc)
    store = QuoteStore(None)

    store.publish_local(Quote("KRAKEN_SPOT:BTCUSDT", 61_000, "USD", as_of, "kraken"), extra={"symbol": "BTCUSDT"})

    assert store.legacy("BTCUSDT")["updated_at"] == as_of.isoformat()


@pytest.mark.asyncio
async def test_hydrate_ignores_older_shared_quote_and_keeps_extras():
    newer_as_of = datetime(2026, 9, 17, 10, tzinfo=timezone.utc)
    older_quote = Quote(
        "KRAKEN_SPOT:BTCUSDT", 59_000, "USD", newer_as_of - timedelta(minutes=1), "kraken"
    )
    database = _QuoteDatabase([older_quote.document()])
    api = QuoteStore(database)
    expected_extra = {
        "change_pct_24h": 3.5,
        "high_24h": 63_000,
        "updated_at": newer_as_of.isoformat(),
    }
    api.publish_local(
        Quote("KRAKEN_SPOT:BTCUSDT", 62_000, "USD", newer_as_of, "kraken"),
        extra=expected_extra,
    )

    await api.hydrate()

    current = api.quote("BTCUSDT")
    assert current.price == 62_000
    assert api.legacy("BTCUSDT") == {
        **expected_extra,
        "price_inr": current.price_inr,
        "price_usd": current.price_usd,
    }


@pytest.mark.asyncio
async def test_hydrate_never_uses_prices_from_shared_extra():
    database = _QuoteDatabase()
    worker = QuoteStore(database)
    as_of = datetime(2026, 9, 17, 11, tzinfo=timezone.utc)
    await worker.publish(
        Quote("KRAKEN_SPOT:BTCUSDT", 61_000, "USD", as_of, "kraken"),
        extra={"price_inr": -1, "price_usd": -2},
    )
    api = QuoteStore(database)

    await api.hydrate()

    row = api.legacy("BTCUSDT")
    adopted = api.quote("BTCUSDT")
    assert row["price_inr"] == adopted.price_inr
    assert row["price_usd"] == adopted.price_usd




@pytest.mark.asyncio
async def test_publish_drops_non_json_safe_extras_but_still_upserts():
    database = _QuoteDatabase()
    store = QuoteStore(database)
    as_of = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)

    await store.publish(
        Quote("KRAKEN_SPOT:BTCUSDT", 61_000, "USD", as_of, "kraken"),
        extra={
            "symbol": "BTCUSDT",
            "updated_at": as_of,
            "unsafe": object(),
            123: "non-string key",
        },
    )

    shared = database.quotes.documents["KRAKEN_SPOT:BTCUSDT"]
    assert shared["extra"] == {"symbol": "BTCUSDT"}
    assert database.quotes.upserts == 1


@pytest.mark.asyncio
async def test_fx_fallback_records_an_ops_event(monkeypatch, caplog):
    events = []

    async def event_logger(kind, detail):
        events.append((kind, detail))

    monkeypatch.setattr(fx, "_quote_reader", lambda symbol: None)
    monkeypatch.setattr(fx, "_ops_event_logger", event_logger)
    fx.reset_ops_event_throttle()

    with caplog.at_level(logging.WARNING, logger="behappy"):
        assert fx.rate_or_none("USD", "INR") is None
        assert fx.rate("USD", "INR") == 83.5
        await asyncio.sleep(0)
        assert events and events[0][0] == "fx_stale_fallback"

        # The durable sink is a database write. When the database is what is
        # unavailable, an unthrottled fallback creates one hanging task per price
        # conversion and they accumulate without bound. A NIFTY replay also
        # produced 7.6 MB of local warnings, so repeats must aggregate too.
        for _ in range(50):
            assert fx.rate("USD", "INR") == 83.5
    await asyncio.sleep(0)
    assert len(events) == 1, f"throttle failed: {len(events)} ops events"
    warnings = [r for r in caplog.records if "fx_stale_fallback" in r.message]
    assert len(warnings) == 1
    fx.reset_ops_event_throttle()












