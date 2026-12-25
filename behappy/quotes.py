"""Shared, native-currency quote storage with a legacy dict façade."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator, MutableMapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from behappy.instruments import resolve

QUOTE_RETENTION_SECONDS = 300
# The memo is the hot path; Mongo only shares quotes between the API and worker
# processes. An unreachable database must degrade the feed's freshness, never
# stall it -- an unbounded await here hangs the whole price refresh task.
SHARED_WRITE_TIMEOUT_SECONDS = 2.0
SHARED_READ_TIMEOUT_SECONDS = 5.0
logger = logging.getLogger("behappy")


def _utc(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass(frozen=True)
class Quote:
    """A native-currency quote. ``as_of`` is deliberately per-instrument."""

    instrument_id: str
    price: float
    currency: str
    as_of: datetime
    source: str

    def __post_init__(self) -> None:
        if not self.as_of:
            raise ValueError("Quote.as_of is mandatory")
        if not self.source:
            raise ValueError("Quote.source is mandatory")

    @property
    def price_inr(self) -> float:
        """INR value derived from the quote's native currency and live FX."""
        if self.currency.upper() == "INR":
            return float(self.price)
        from behappy.fx import rate  # local: no quotes <-> fx import cycle

        return float(self.price) * rate(self.currency, "INR")

    @property
    def price_usd(self) -> float:
        """Legacy projection retained for strategy callers during the migration."""
        if self.currency.upper() == "USD":
            return float(self.price)
        from behappy.fx import rate

        return float(self.price) / rate("USD", self.currency)

    def document(self) -> dict[str, Any]:
        return {
            "_id": self.instrument_id,
            "price": float(self.price),
            "currency": self.currency.upper(),
            "as_of": self.as_of.astimezone(timezone.utc),
            "source": self.source,
            "expires_at": self.as_of.astimezone(timezone.utc) + timedelta(seconds=QUOTE_RETENTION_SECONDS),
        }

    @classmethod
    def from_document(cls, row: dict[str, Any]) -> "Quote":
        return cls(
            instrument_id=row["_id"], price=float(row["price"]),
            currency=row["currency"], as_of=_utc(row["as_of"]), source=row["source"],
        )


class QuoteStore:
    """MongoDB-backed quote store, with a synchronous compatibility memo.

    The live feed uses :meth:`publish`; direct legacy mapping assignments only
    touch the memo so unit tests and the backtest remain deterministic.
    """

    def __init__(self, database: Any) -> None:
        self._db = database
        self._quotes: dict[str, Quote] = {}
        self._extra: dict[str, dict[str, Any]] = {}
        self._overrides: dict[str, dict[str, Any]] = {}

    @staticmethod
    def instrument_id(symbol_or_id: str) -> str:
        try:
            return resolve(symbol_or_id).id
        except ValueError:
            return symbol_or_id.upper()

    def _quote_for(self, symbol_or_id: str) -> Quote | None:
        return self._quotes.get(self.instrument_id(symbol_or_id))

    def quote(self, symbol_or_id: str) -> Quote | None:
        """Return the native quote from this process's memo."""
        return self._quote_for(symbol_or_id)

    def is_fresh(self, symbol_or_id: str, max_age_seconds: float, *, now: datetime | None = None) -> bool:
        """Check one quote's own timestamp; no whole-cache freshness shortcut."""
        quote = self._quote_for(symbol_or_id)
        if quote is None:
            return False
        now = now or datetime.now(timezone.utc)
        return (now - quote.as_of).total_seconds() <= max_age_seconds

    def publish_local(self, quote: Quote, *, extra: dict[str, Any] | None = None) -> None:
        self._quotes[quote.instrument_id] = quote
        self._extra[quote.instrument_id] = dict(extra or {})
        self._overrides.pop(quote.instrument_id, None)

    async def publish(self, quote: Quote, *, extra: dict[str, Any] | None = None) -> None:
        self.publish_local(quote, extra=extra)
        try:
            document = quote.document()
            document.pop("_id")  # MongoDB never permits _id inside $set.
            document["extra"] = {
                key: value
                for key, value in (extra or {}).items()
                if isinstance(key, str) and isinstance(value, (str, int, float, bool, type(None)))
            }
            await asyncio.wait_for(
                self._db.quotes.update_one({"_id": quote.instrument_id}, {"$set": document}, upsert=True),
                timeout=SHARED_WRITE_TIMEOUT_SECONDS,
            )
        except (Exception, asyncio.TimeoutError) as exc:
            logger.warning("shared quote write failed for %s: %s", quote.instrument_id, exc)

    async def hydrate(self) -> None:
        """Refresh this process's memo from rows published by another process."""
        try:
            rows = await asyncio.wait_for(
                self._db.quotes.find({}).to_list(500), timeout=SHARED_READ_TIMEOUT_SECONDS
            )
        except (Exception, asyncio.TimeoutError) as exc:
            logger.warning("shared quote read failed: %s", exc)
            return
        for row in rows:
            try:
                quote = Quote.from_document(row)
            except (KeyError, TypeError, ValueError):
                continue
            current = self._quotes.get(quote.instrument_id)
            if current is None or quote.as_of >= current.as_of:
                shared_extra = row.get("extra")
                if isinstance(shared_extra, dict):
                    extra = dict(shared_extra)
                else:
                    extra = dict(self._extra.get(quote.instrument_id, {}))
                extra["updated_at"] = quote.as_of.isoformat()
                self.publish_local(quote, extra=extra)

    def set_legacy(self, symbol_or_id: str, row: dict[str, Any]) -> None:
        """Accept the historic ``PRICE_CACHE[symbol] = {...}`` shape exactly."""
        instrument_id = self.instrument_id(symbol_or_id)
        try:
            currency = resolve(symbol_or_id).currency
        except ValueError:
            currency = "USD" if row.get("price_usd") is not None else "INR"
        native = row.get("price_inr") if currency == "INR" else row.get("price_usd")
        if native is None:
            native = row.get("price_usd") if currency == "INR" else row.get("price_inr")
        if native is None:
            raise ValueError("Legacy quote must include price_inr or price_usd")
        raw_as_of = row.get("updated_at") or row.get("as_of")
        try:
            as_of = _utc(raw_as_of) if raw_as_of else datetime.now(timezone.utc)
        except (TypeError, ValueError):
            as_of = datetime.now(timezone.utc)
        self._quotes[instrument_id] = Quote(instrument_id, float(native), currency, as_of, "legacy_cache")
        self._extra[instrument_id] = {k: v for k, v in row.items() if k not in {"price_inr", "price_usd"}}
        # Tests and callers that manually seed both values expect an exact round
        # trip; feeds use publish() and therefore always use derived values.
        self._overrides[instrument_id] = dict(row)

    def legacy(self, symbol_or_id: str) -> dict[str, Any] | None:
        instrument_id = self.instrument_id(symbol_or_id)
        quote = self._quotes.get(instrument_id)
        if quote is None:
            return None
        row = dict(self._extra.get(instrument_id, {}))
        row["price_inr"] = quote.price_inr
        row["price_usd"] = quote.price_usd
        overrides = self._overrides.get(instrument_id)
        if overrides is None:
            # A feed quote always has as_of, so its row must never lose its
            # timestamp. Manually seeded legacy rows round-trip exactly instead.
            row.setdefault("updated_at", quote.as_of.isoformat())
        else:
            row.update(overrides)
        return row

    def remove(self, symbol_or_id: str) -> None:
        instrument_id = self.instrument_id(symbol_or_id)
        self._quotes.pop(instrument_id, None)
        self._extra.pop(instrument_id, None)
        self._overrides.pop(instrument_id, None)

    def clear_local(self) -> None:
        self._quotes.clear()
        self._extra.clear()
        self._overrides.clear()

    def symbols(self) -> list[str]:
        out: list[str] = []
        for instrument_id in self._quotes:
            try:
                out.append(resolve(instrument_id).symbol)
            except ValueError:
                out.append(instrument_id)
        return out


class PriceCacheFacade(MutableMapping[str, dict[str, Any]]):
    """Dict-like API preserved for strategy code, tests, and backtest replay."""

    def __init__(self, store: QuoteStore) -> None:
        self._store = store

    def __getitem__(self, key: str) -> dict[str, Any]:
        row = self._store.legacy(key)
        if row is None:
            raise KeyError(key)
        return row

    def __setitem__(self, key: str, value: dict[str, Any]) -> None:
        self._store.set_legacy(key, value)

    def __delitem__(self, key: str) -> None:
        if self._store.legacy(key) is None:
            raise KeyError(key)
        self._store.remove(key)

    def __iter__(self) -> Iterator[str]:
        return iter(self._store.symbols())

    def __len__(self) -> int:
        return len(self._store._quotes)

    def get(self, key: str, default: Any = None) -> Any:
        row = self._store.legacy(key)
        return default if row is None else row

    def clear(self) -> None:
        self._store.clear_local()

    def replace(self, rows: MutableMapping[str, dict[str, Any]]) -> None:
        """Atomically replace the local compatibility view for backtest replay."""
        self.clear()
        self.update(rows)
