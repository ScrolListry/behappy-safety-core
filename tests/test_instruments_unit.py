"""Unit coverage for the Stage 1 canonical instrument universe."""

from decimal import Decimal

import pytest

from behappy.instruments import INSTRUMENTS, resolve, round_qty

# Added 2026-10-03: paper-only CME Group futures.
CME_FUTURES = {"ES", "NQ", "CL", "PL"}








@pytest.mark.parametrize("raw", ["0", "0.000000019", "1.234567891", "25.9"])
def test_round_qty_always_returns_a_qty_step_multiple(raw: str) -> None:
    for instrument in INSTRUMENTS.values():
        rounded = round_qty(instrument, Decimal(raw))
        assert rounded % instrument.qty_step == 0


def test_xauusd_is_permanently_not_live_tradable() -> None:
    assert resolve("XAUUSD").tradable_live is False


