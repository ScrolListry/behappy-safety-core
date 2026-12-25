# BE-HAPPY safety core

The risk and order-safety layer of BE-HAPPY Trading, a trading app I build and run for Indian markets (NSE through Dhan, plus paper trading).

This repository is an extract. The full system (API server, worker, strategies, mobile app, deployment) is private. What is here is the part that decides whether an order may go out, how big it may be, and whether what the broker reports matches what the app believes. Every module is pure enough to test without a database, a broker or a clock.

## What is in it

| Module | What it does |
|---|---|
| `behappy/risk_floor.py` | Cascading loss limits: daily, weekly, monthly and a lifetime floor. A daily limit alone resets every midnight and can be hit thirty days running, so the limits nest. |
| `behappy/live_guard.py` | The checks a live order must pass before it reaches a broker: instrument tradable live, venue open, no duplicate signal, fresh quote, limit price near the reference, per-order and daily notional caps, pending and open position limits, funds, and no open reconciliation mismatch. Each refusal carries a code and a reason. |
| `behappy/dhan_safety.py` | Fail-closed live limits read from the environment. A segment with no rule cannot trade. |
| `behappy/sizing.py` | Turns a strategy quantity into an executable one. Rounds down to whole lots and rejects an order smaller than one lot instead of rounding up. |
| `behappy/reconcile.py` | Compares local orders and positions with the broker's. Does not believe "broker says flat" on a single reading. |
| `behappy/brokers/base.py` | Broker-neutral contracts: order request, acknowledgement, status, position, funds. |
| `behappy/brokers/dhan.py` | Dhan adapter: order placement, status, positions, with safe error mapping. |
| `behappy/quotes.py`, `behappy/fx.py` | Timestamped quotes and USD/INR. A missing or stale rate is never used silently: the fallback is explicit and recorded, and callers on a trading path can ask for no rate at all. |
| `behappy/instruments.py`, `behappy/instrument_seed.py` | Instrument registry: venue, tick, lot, currency, whether it may trade live. |
| `behappy/logging_setup.py` | Log redaction. Tokens and database passwords are masked before a line is written. |
| `behappy/shutdown.py` | Shutdown gate: stop taking new orders on a signal, let in-flight requests drain. |
| `behappy/settings.py`, `behappy/audit.py`, `behappy/ai_service.py` | Typed settings with safe defaults, audit trail writer, assistant client. |

About 3,000 lines of Python, 203 tests.

## Design rules

- Fail closed. An unknown setting, a missing rule or a stale quote means no order.
- Limits are checked before the broker is called, and again against what the broker reports.
- A refusal always carries a reason a person can read.
- Money is `Decimal` on the order path.
- Tests encode real failures. Several docstrings name the date a gap was found and what it would have cost.

## Run the tests

```bash
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
.venv/bin/ruff check .
```

Python 3.11 or newer. Expected: `203 passed` and `All checks passed!`.

## What is not here

Strategies, backtests, the API server, the worker, the paper broker, the mobile app and deployment scripts. Some tests were written against the full server; only the ones that exercise these modules on their own are included, so a few files hold fewer tests than their names suggest.

## Licence

MIT. See `LICENSE`.

## Disclaimer

This is not investment advice and not a ready-to-run trading system. Live trading carries risk of loss.
