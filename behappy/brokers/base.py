"""Broker-neutral contracts.

Adapters translate these value objects to their broker's own API.  The
``Broker`` protocol deliberately has no base-class behaviour: an adapter can
be a small fake in a test or a normal class in production.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable, Mapping, Protocol, runtime_checkable

from behappy.instruments import Instrument
from behappy.quotes import Quote


@dataclass(frozen=True)
class OrderRequest:
    """An order before an adapter maps it to a broker-specific wire format."""

    instrument: Instrument
    side: str
    qty: Decimal
    limit_price: Decimal | None
    product: str
    validity: str
    idempotency_key: str
    client_order_tag: str


@dataclass(frozen=True)
class OrderAck:
    broker_order_id: str
    status: str
    message: str | None = None


@dataclass(frozen=True)
class OrderStatus:
    broker_order_id: str
    status: str
    filled_qty: Decimal = Decimal("0")
    average_price: Decimal | None = None
    message: str | None = None
    raw: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class BrokerPosition:
    instrument: Instrument
    qty: Decimal
    average_price: Decimal
    product: str


@dataclass(frozen=True)
class Funds:
    available: Decimal
    used: Decimal
    currency: str


@runtime_checkable
class Broker(Protocol):
    name: str

    def supports(self, inst: Instrument) -> bool: ...

    async def quote(self, insts: Iterable[Instrument]) -> dict[str, Quote]: ...

    async def margin_required(self, order: OrderRequest) -> Decimal: ...

    async def place(self, order: OrderRequest) -> OrderAck: ...

    async def status(self, broker_order_id: str) -> OrderStatus: ...

    async def status_by_client_order_tag(self, client_order_tag: str) -> OrderStatus: ...

    async def cancel(self, broker_order_id: str) -> None: ...

    async def positions(self) -> list[BrokerPosition]: ...

    async def funds(self) -> Funds: ...
