"""Dhan HQ v2 adapter for the guarded manual-order routes.

This module deliberately has no registration in :mod:`behappy.broker_router`.
Bots therefore cannot discover or use it; only the server's owner-only manual
routes construct an instance after decrypting the operator's credentials.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx
from fastapi import HTTPException

from behappy.brokers.base import (
    BrokerPosition,
    Funds,
    OrderAck,
    OrderRequest,
    OrderStatus,
)
from behappy.instruments import INSTRUMENTS, Instrument, notional
from behappy.quotes import Quote
from behappy.risk_floor import window_starts


class DhanDataApiUnsubscribed(HTTPException):
    """Dhan's explicit 806 response when separately billed data APIs are disabled."""

    def __init__(self) -> None:
        super().__init__(502, "Dhan Data APIs not subscribed (806)")


@dataclass(frozen=True)
class BrokerPositionQuantity:
    """Parsed position quantity, preserving snapshot availability separately."""

    value: float | None
    available: bool = True
    average_price: float | None = None
    average_price_source: str | None = None


def funds_available(payload: Any) -> float | None:
    if not isinstance(payload, dict):
        return None
    for key in ("availabelBalance", "availableBalance", "withdrawableBalance"):
        value = payload.get(key)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None
    return None


def holding_quantity(payload: Any, security_id: str) -> int | None:
    rows = payload if isinstance(payload, list) else payload.get("data", []) if isinstance(payload, dict) else []
    for row in rows:
        if not isinstance(row, dict):
            return None
        if str(row.get("securityId")) != str(security_id):
            continue
        exchange = str(row.get("exchange") or "").strip().upper()
        if exchange == "BSE":
            continue
        if exchange not in {"ALL", "NSE"}:
            return None
        for key in ("availableQty", "totalQty", "quantity"):
            if row.get(key) is not None:
                try:
                    return int(float(row[key]))
                except (TypeError, ValueError):
                    return None
    return 0


def _strict_portfolio_rows(payload: Any) -> list[dict[str, Any]] | None:
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        if (
            "errorType" in payload
            or "errorCode" in payload
            or str(payload.get("status") or "").casefold() == "failure"
        ):
            return None
        rows = payload.get("data")
        if not isinstance(rows, list):
            return None
    else:
        return None
    if any(not isinstance(row, dict) for row in rows):
        return None
    return rows


def _finite_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _row_quantity(row: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        if row.get(key) is not None:
            return _finite_float(row[key])
    return None


def resolve_broker_position(
    holdings_payload: Any,
    positions_payload: Any,
    security_id: str,
    exchange_segment: str,
) -> BrokerPositionQuantity:
    """Resolve one Dhan instrument from strict holdings and positions snapshots."""
    if not str(security_id or "").strip():
        # Nothing to match on: a blank id would otherwise resolve to a false flat.
        return BrokerPositionQuantity(None, available=False)
    positions = _strict_portfolio_rows(positions_payload)
    if positions is None:
        return BrokerPositionQuantity(None, available=False)

    segment = str(exchange_segment).strip().upper()
    security_rows = [
        row for row in positions if str(row.get("securityId")) == str(security_id)
    ]
    if any(not str(row.get("exchangeSegment") or "").strip() for row in security_rows):
        return BrokerPositionQuantity(None, available=False)
    matching_positions = [
        row
        for row in security_rows
        if str(row.get("exchangeSegment") or "").strip().upper() == segment
    ]
    if segment == "NSE_FNO":
        quantity = 0.0
        weighted_cost = 0.0
        cost_quantity = 0.0
        for row in matching_positions:
            row_qty = _row_quantity(row, ("netQty", "netQuantity", "quantity"))
            if row_qty is None:
                return BrokerPositionQuantity(None, available=False)
            quantity += row_qty
            buy_avg = _finite_float(row.get("buyAvg")) if row.get("buyAvg") is not None else None
            if row_qty > 0 and buy_avg is not None:
                weighted_cost += row_qty * buy_avg
                cost_quantity += row_qty
        average = weighted_cost / cost_quantity if cost_quantity else None
        return BrokerPositionQuantity(
            quantity,
            average_price=average,
            average_price_source="positions.buyAvg" if average is not None else None,
        )

    if segment != "NSE_EQ":
        return BrokerPositionQuantity(None, available=False)

    holdings = _strict_portfolio_rows(holdings_payload)
    if holdings is None:
        return BrokerPositionQuantity(None, available=False)
    security_holdings = [
        row for row in holdings if str(row.get("securityId")) == str(security_id)
    ]
    matching_holdings = []
    for row in security_holdings:
        exchange = str(row.get("exchange") or "").strip().upper()
        if exchange == "BSE":
            continue
        if exchange not in {"ALL", "NSE"}:
            return BrokerPositionQuantity(None, available=False)
        matching_holdings.append(row)
    if len(matching_holdings) > 1:
        return BrokerPositionQuantity(None, available=False)
    held = 0.0
    held_average = None
    if matching_holdings:
        holding = matching_holdings[0]
        held = _row_quantity(holding, ("totalQty",))
        if held is None:
            return BrokerPositionQuantity(None, available=False)
        if holding.get("avgCostPrice") is not None:
            held_average = _finite_float(holding["avgCostPrice"])
    today = 0.0
    today_cost = 0.0
    today_cost_quantity = 0.0
    for row in matching_positions:
        if str(row.get("productType") or "").upper() != "CNC":
            return BrokerPositionQuantity(None, available=False)
        net_qty = _row_quantity(row, ("netQty", "netQuantity", "quantity"))
        if net_qty is None:
            return BrokerPositionQuantity(None, available=False)
        day_sell_qty = 0.0
        if row.get("daySellQty") is not None:
            parsed_sell_qty = _finite_float(row["daySellQty"])
            if parsed_sell_qty is None:
                return BrokerPositionQuantity(None, available=False)
            day_sell_qty = parsed_sell_qty
        if held > 0 and (day_sell_qty > 0 or net_qty < 0):
            # UNVERIFIED: confirm with a real Dhan response before relaxing.
            return BrokerPositionQuantity(None, available=False)
        today += net_qty
        if net_qty > 0 and row.get("buyAvg") is not None:
            buy_avg = _finite_float(row["buyAvg"])
            if buy_avg is not None:
                today_cost += net_qty * buy_avg
                today_cost_quantity += net_qty

    average = None
    source = None
    priced_quantity = 0.0
    weighted_cost = 0.0
    if held > 0 and held_average is not None:
        priced_quantity += held
        weighted_cost += held * held_average
        source = "holdings.avgCostPrice"
    if today_cost_quantity > 0:
        priced_quantity += today_cost_quantity
        weighted_cost += today_cost
        source = "positions.buyAvg" if source is None else "weighted holdings.avgCostPrice+positions.buyAvg"
    if priced_quantity:
        average = weighted_cost / priced_quantity
    return BrokerPositionQuantity(
        held + today,
        average_price=average,
        average_price_source=source,
    )


async def live_usage(database: Any, user_id: str, pending_statuses: set[str]) -> tuple[float, int]:
    """Return today's submitted value and unfinished manual Dhan orders."""
    now = datetime.now(timezone.utc)
    day_start = datetime.fromisoformat(window_starts(now)["day"])
    submitted = await database.dhan_orders.find(
        {
            "user_id": user_id,
            "created_at": {"$gte": day_start},
            "status": {"$ne": "failed"},
        },
        {"_id": 0, "value_inr": 1, "status": 1},
    ).to_list(500)
    daily_value = sum(float(row.get("value_inr", 0)) for row in submitted)
    pending = sum(
        1
        for row in submitted
        if str(row.get("status", "")).upper() in pending_statuses or row.get("status") == "submitting"
    )
    return daily_value, pending


class DhanBroker:
    """A credentialed Dhan adapter with an injectable HTTPX transport for tests."""

    name = "dhan"

    def __init__(
        self,
        *,
        access_token: str,
        client_id: str,
        base_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
        dry_run: bool = False,
    ) -> None:
        self._access_token = access_token
        self._client_id = client_id
        self._base_url = base_url.rstrip("/")
        self._transport = transport
        self._dry_run = dry_run

    @property
    def headers(self) -> dict[str, str]:
        return {
            "access-token": self._access_token,
            "client-id": self._client_id,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def request(self, method: str, path: str, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=15.0, transport=self._transport) as http:
                response = await http.request(
                    method, f"{self._base_url}{path}", headers=self.headers, json=json_body
                )
            if response.status_code >= 400:
                raise HTTPException(response.status_code, f"Dhan error: {response.text[:400]}")
            return response.json() if response.content else {"ok": True}
        except httpx.RequestError as exc:
            raise HTTPException(502, f"Could not reach Dhan API: {exc}") from exc

    def supports(self, inst: Instrument) -> bool:
        dhan_id = inst.broker_ids.get("dhan", {})
        return bool(
            dhan_id.get("security_id")
            and dhan_id.get("exchange_segment") in {"NSE_EQ", "NSE_FNO"}
        )

    async def ltp(self, security_id: str, exchange_segment: str = "NSE_EQ") -> float:
        try:
            quote = await self.request(
                "POST", "/marketfeed/ltp", {exchange_segment: [int(security_id)]}
            )
        except HTTPException as exc:
            detail = str(exc.detail).casefold()
            if "806" in detail and "data apis not subscribed" in detail:
                raise DhanDataApiUnsubscribed() from exc
            raise
        data = quote.get("data") if isinstance(quote, dict) else None
        if (
            isinstance(data, dict)
            and str(data.get(str(security_id), "")).strip().casefold()
            == "data apis not subscribed"
        ):
            raise DhanDataApiUnsubscribed()
        try:
            return float(quote["data"][exchange_segment][str(security_id)]["last_price"])
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(502, "Dhan did not return a usable live quote") from exc

    async def quote(self, insts: Iterable[Instrument]) -> dict[str, Quote]:
        quotes: dict[str, Quote] = {}
        for inst in insts:
            if not self.supports(inst):
                continue
            dhan_id = inst.broker_ids["dhan"]
            quotes[inst.id] = Quote(
                inst.id,
                await self.ltp(str(dhan_id["security_id"]), str(dhan_id["exchange_segment"])),
                inst.currency,
                datetime.now(timezone.utc),
                self.name,
            )
        return quotes

    async def margin_required(self, order: OrderRequest) -> Decimal:
        return notional(order.instrument, order.qty, order.limit_price or Decimal("0"))

    def order_payload(self, order: OrderRequest) -> dict[str, Any]:
        dhan_id = order.instrument.broker_ids.get("dhan", {})
        security_id = dhan_id.get("security_id")
        exchange_segment = dhan_id.get("exchange_segment")
        if not security_id or not exchange_segment:
            raise ValueError(f"Instrument {order.instrument.id} has no Dhan order mapping")
        if order.limit_price is None:
            raise ValueError("Dhan LIMIT orders require a limit price")
        # Dhan's enums are uppercase and the manual path has always enforced
        # ^(BUY|SELL)$ in both its Pydantic model and dhan_safety. Bot decisions
        # carry side as lowercase "buy"/"sell", so passing it through unchanged
        # would have had Dhan reject every bot-originated order. Caught by the
        # first LIVE_DRY_RUN, which a fake transport could never have surfaced.
        side = str(order.side).strip().upper()
        if side not in {"BUY", "SELL"}:
            raise ValueError(f"Dhan order side must be BUY or SELL, got {order.side!r}")
        return {
            "dhanClientId": self._client_id,
            "correlationId": order.client_order_tag.replace("-", "")[:30],
            "transactionType": side,
            "exchangeSegment": exchange_segment,
            "productType": order.product,
            "orderType": "LIMIT",
            "validity": order.validity,
            "securityId": str(security_id),
            "quantity": int(order.qty),
            "disclosedQuantity": 0,
            "price": float(order.limit_price),
            "triggerPrice": 0,
            "afterMarketOrder": False,
        }

    def manual_order_payload(self, order: dict[str, Any], client_order_tag: str) -> dict[str, Any]:
        """The recorded manual-route wire shape, kept here rather than in the API."""
        return {
            "dhanClientId": self._client_id,
            "correlationId": client_order_tag.replace("-", "")[:30],
            "transactionType": order["transaction_type"],
            "exchangeSegment": order["exchange_segment"],
            "productType": order["product_type"],
            "orderType": order["order_type"],
            "validity": "DAY",
            "securityId": order["security_id"],
            "quantity": order["quantity"],
            "disclosedQuantity": 0,
            "price": order["price"],
            "triggerPrice": 0,
            "afterMarketOrder": False,
        }

    async def submit_manual(self, order: dict[str, Any], client_order_tag: str) -> dict[str, Any]:
        return await self.request("POST", "/orders", self.manual_order_payload(order, client_order_tag))

    async def place(self, order: OrderRequest) -> OrderAck:
        payload = self.order_payload(order)
        if self._dry_run:
            logging.getLogger("behappy").warning("LIVE_DRY_RUN Dhan payload: %s", payload)
            return OrderAck(
                broker_order_id=f"dry-run-{order.client_order_tag[:20]}",
                status="DRY_RUN",
                message="LIVE_DRY_RUN: payload logged; Dhan was not contacted",
            )
        result = await self.request("POST", "/orders", payload)
        return OrderAck(
            broker_order_id=str(result.get("orderId") or ""),
            status=str(result.get("orderStatus", "PENDING")).upper(),
            message=result.get("message"),
        )

    async def status(self, broker_order_id: str) -> OrderStatus:
        result = await self.request("GET", f"/orders/{broker_order_id}")
        return OrderStatus(
            broker_order_id=str(result.get("orderId") or broker_order_id),
            status=str(result.get("orderStatus", "UNKNOWN")).upper(),
            filled_qty=Decimal(str(result.get("filledQty") or 0)),
            average_price=Decimal(str(result["averageTradedPrice"]))
            if result.get("averageTradedPrice") is not None
            else Decimal(str(result["averagePrice"])) if result.get("averagePrice") is not None else None,
            message=result.get("message"),
            raw=result,
        )

    async def status_by_client_order_tag(self, client_order_tag: str) -> OrderStatus:
        correlation_id = client_order_tag.replace("-", "")[:30]
        result = await self.request("GET", f"/orders/external/{correlation_id}")
        return OrderStatus(
            broker_order_id=str(result.get("orderId") or ""),
            status=str(result.get("orderStatus", "UNKNOWN")).upper(),
            filled_qty=Decimal(str(result.get("filledQty") or 0)),
            average_price=Decimal(str(result["averageTradedPrice"]))
            if result.get("averageTradedPrice") is not None else None,
            message=result.get("message"),
            raw=result,
        )

    async def cancel(self, broker_order_id: str) -> None:
        await self.request("DELETE", f"/orders/{broker_order_id}")

    async def positions(self) -> list[BrokerPosition]:
        rows = _strict_portfolio_rows(await self.request("GET", "/positions"))
        if rows is None:
            raise HTTPException(502, "Dhan did not return a usable positions list")
        by_broker_identity = {
            (
                str(inst.broker_ids.get("dhan", {}).get("security_id")),
                str(inst.broker_ids.get("dhan", {}).get("exchange_segment") or "").upper(),
            ): inst
            for inst in INSTRUMENTS.values()
            if inst.broker_ids.get("dhan", {}).get("security_id")
            and inst.broker_ids.get("dhan", {}).get("exchange_segment")
        }
        positions: list[BrokerPosition] = []
        for row in rows:
            inst = by_broker_identity.get((
                str(row.get("securityId")),
                str(row.get("exchangeSegment") or "").strip().upper(),
            ))
            if not inst:
                logging.getLogger("behappy").warning(
                    "Dhan positions row skipped: unmapped securityId=%s netQty=%s",
                    row.get("securityId"),
                    row.get("netQty"),
                )
                continue
            qty = Decimal(str(row.get("netQty") or 0))
            # Dhan exposes buyAvg/sellAvg instead of one net average.  CNC live
            # bots can only be long, so buyAvg is the authoritative cost basis.
            average = Decimal(str(row.get("buyAvg") or row.get("costPrice") or 0))
            positions.append(BrokerPosition(inst, qty, average, str(row.get("productType") or "CNC")))
        return positions

    async def funds(self) -> Funds:
        payload = await self.request("GET", "/fundlimit")
        available = funds_available(payload)
        return Funds(Decimal(str(available or 0)), Decimal("0"), "INR")
