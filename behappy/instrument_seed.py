"""Static metadata for the current paper-trading instrument universe."""

from __future__ import annotations

from typing import Any


def _row(
    instrument_id: str,
    symbol: str,
    asset_class: str,
    venue: str,
    market: str,
    currency: str,
    *,
    tick_size: str,
    qty_step: str = "1",
    broker_ids: dict[str, Any] | None = None,
    feed_ids: dict[str, Any] | None = None,
    access_route: str,
    tradable_live: bool,
    legal_note: str,
) -> dict[str, Any]:
    """Keep the data rows compact while making every Instrument field explicit."""
    return {
        "id": instrument_id,
        "symbol": symbol,
        "underlying": symbol,
        "kind": "spot",
        "asset_class": asset_class,
        "venue": venue,
        "market": market,
        "currency": currency,
        "lot_size": 1,
        "tick_size": tick_size,
        "multiplier": 1,
        "qty_step": qty_step,
        "expiry": None,
        "strike": None,
        "option_type": None,
        "broker_ids": broker_ids or {},
        "feed_ids": feed_ids or {},
        "access_route": access_route,
        "tradable_live": tradable_live,
        "legal_note": legal_note,
    }


_CRYPTO_PAIRS = (
    ("BTCUSDT", ("XBTUSD", "XXBTZUSD")), ("ETHUSDT", ("ETHUSD", "XETHZUSD")),
    ("BNBUSDT", ("BNBUSD", "BNBUSD")), ("SOLUSDT", ("SOLUSD", "SOLUSD")),
    ("XRPUSDT", ("XRPUSD", "XXRPZUSD")), ("DOGEUSDT", ("XDGUSD", "XDGUSD")),
    ("ADAUSDT", ("ADAUSD", "ADAUSD")), ("AVAXUSDT", ("AVAXUSD", "AVAXUSD")),
    ("TRXUSDT", ("TRXUSD", "TRXUSD")), ("DOTUSDT", ("DOTUSD", "DOTUSD")),
    ("LINKUSDT", ("LINKUSD", "LINKUSD")), ("LTCUSDT", ("LTCUSD", "XLTCZUSD")),
    ("SHIBUSDT", ("SHIBUSD", "SHIBUSD")), ("UNIUSDT", ("UNIUSD", "UNIUSD")),
    ("ATOMUSDT", ("ATOMUSD", "ATOMUSD")), ("NEARUSDT", ("NEARUSD", "NEARUSD")),
    ("APTUSDT", ("APTUSD", "APTUSD")),
)

_NSE_EQUITIES = (
    ("RELIANCE", "2885", "RELIANCE.NS", "Reliance Industries", "Reliance"),
    ("TCS", "11536", "TCS.NS", "Tata Consultancy Services", "TCS"),
    ("HDFCBANK", "1333", "HDFCBANK.NS", "HDFC Bank", "HDFC Bank"),
    ("INFY", "1594", "INFY.NS", "Infosys", "Infosys"),
    ("ICICIBANK", "4963", "ICICIBANK.NS", "ICICI Bank", "ICICI Bank"),
    ("SBIN", "3045", "SBIN.NS", "State Bank of India", "State Bank of India"),
)

# Presentation metadata preserves the former server module-level views exactly.
INSTRUMENT_LABELS = {
    "NSE_INDEX:NIFTY50": "NIFTY 50", "NSE_INDEX:BANKNIFTY": "BANK NIFTY",
    "NSE_FX:USDINR": "USD/INR", "NSE_FX:EURINR": "EUR/INR",
    "COMEX:XAUUSD": "Gold (XAU/USD, paper only)", "NASDAQ:AAPL": "Apple",
    "CME:ES": "S&P 500 E-mini futures (CME, paper only)", "CME:NQ": "Nasdaq-100 E-mini futures (CME, paper only)",
    "NYMEX:CL": "WTI crude oil futures (NYMEX, paper only)", "NYMEX:PL": "Platinum futures (NYMEX, paper only)",
    "NASDAQ:MSFT": "Microsoft", "NYSEARCA:SPY": "S&P 500 ETF",
    **{f"NSE_EQ:{symbol}": label for symbol, _sid, _yahoo, _name, label in _NSE_EQUITIES},
}
NSE_EQUITY_NAMES = {symbol: name for symbol, _sid, _yahoo, name, _label in _NSE_EQUITIES}


# Ordered to match the former KRAKEN_PAIRS then PAPER_MARKETS order.
INSTRUMENT_ROWS: tuple[dict[str, Any], ...] = (
    _row("BINANCE_REF:BTCFLOW", "BTCFLOW", "crypto", "BINANCE_REFERENCE", "crypto", "USD",
         tick_size="0.1", qty_step="0.00000001", feed_ids={"binance_usdm": "BTCUSDT"},
         access_route="paper_reference", tradable_live=False,
         legal_note="Synthetic paper reference to Binance BTCUSDT perpetual price; USDT treated as USD, fractional units, funding not simulated."),
    *(
        _row(
            f"KRAKEN_SPOT:{symbol}", symbol, "crypto", "KRAKEN", "crypto", "USD",
            tick_size="0.01", qty_step="0.00000001", feed_ids={"kraken": pair},
            access_route="crypto", tradable_live=True,
            legal_note="Crypto spot is available through the configured crypto route.",
        )
        for symbol, pair in _CRYPTO_PAIRS
    ),
    _row("NSE_INDEX:NIFTY50", "NIFTY50", "index", "NSE", "nse", "INR", tick_size="0.05",
         feed_ids={"yahoo": "^NSEI"}, access_route="domestic", tradable_live=False,
         legal_note="Index data is paper research only in this stage."),
    _row("NSE_INDEX:BANKNIFTY", "BANKNIFTY", "index", "NSE", "nse", "INR", tick_size="0.05",
         feed_ids={"yahoo": "^NSEBANK"}, access_route="domestic", tradable_live=False,
         legal_note="Index data is paper research only in this stage."),
    *(
        _row(
            f"NSE_EQ:{symbol}", symbol, "equity", "NSE", "nse", "INR", tick_size="0.05",
            broker_ids={"dhan": {"security_id": security_id, "exchange_segment": "NSE_EQ"}},
            feed_ids={"yahoo": yahoo}, access_route="domestic", tradable_live=True,
            legal_note="NSE cash equity through the domestic broker route.",
        )
        for symbol, security_id, yahoo, _name, _label in _NSE_EQUITIES
    ),
    _row("NSE_FX:USDINR", "USDINR", "fx", "NSE", "fx", "INR", tick_size="0.0001",
         feed_ids={"yahoo": "USDINR=X"}, access_route="domestic", tradable_live=False,
         legal_note="Paper research uses an INR currency quote."),
    _row("NSE_FX:EURINR", "EURINR", "fx", "NSE", "fx", "INR", tick_size="0.0001",
         feed_ids={"yahoo": "EURINR=X"}, access_route="domestic", tradable_live=False,
         legal_note="Paper research uses an INR currency quote."),
    _row("COMEX:XAUUSD", "XAUUSD", "commodity", "COMEX", "commodity", "USD", tick_size="0.1",
         feed_ids={"yahoo": "GC=F"}, access_route="domestic", tradable_live=False,
         legal_note="Priced from COMEX GC=F for paper research only; offshore spot gold is not permitted for Indian residents under FEMA."),
    # CME Group futures (NQ/ES, crude and platinum). Yahoo's continuous front-month prices, delayed and
    # OHLCV only: no order book or aggressor volume. Paper research only.
    *(
        _row(
            f"{venue}:{symbol}", symbol, "future", venue, "cme_future", "USD", tick_size=tick,
            feed_ids={"yahoo": yahoo}, access_route="paper_reference", tradable_live=False,
            legal_note="Continuous front-month price for paper research only; overseas exchange-traded "
                       "derivatives are not a permitted LRS route for Indian residents.",
        )
        for symbol, venue, yahoo, tick in (
            ("ES", "CME", "ES=F", "0.25"), ("NQ", "CME", "NQ=F", "0.25"),
            ("CL", "NYMEX", "CL=F", "0.01"), ("PL", "NYMEX", "PL=F", "0.1"),
        )
    ),
    *(
        _row(
            f"{venue}:{symbol}", symbol, "equity", venue, "us_equity", "USD", tick_size="0.01",
            feed_ids={"yahoo": symbol}, access_route="lrs", tradable_live=False,
            legal_note="US equity access requires the LRS route; this stage is paper-only.",
        )
        for symbol, venue in (("AAPL", "NASDAQ"), ("MSFT", "NASDAQ"), ("SPY", "NYSEARCA"))
    ),
)
