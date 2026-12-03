"""Fixes: bars must be newest-first-limited; sells must replace bracket legs and never log phantoms;
whole-share price above the largest allowed position must skip the Claude call."""
import os
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pandas as pd
import pytest

main = pytest.importorskip("main")
alpaca = pytest.importorskip("alpaca")

from data.alpaca_fetcher import AlpacaDataFetcher

PF = {"equity": 166.41, "cash": 100.0, "buying_power": 100.0}


def test_get_bars_requests_newest_first_and_returns_ascending():
    captured = {}
    idx = pd.date_range("2026-12-02 15:00", periods=5, freq="1min", tz="UTC")

    class Bars:
        def __init__(self):
            self.data = {"X": SimpleNamespace(df=pd.DataFrame(
                {"open": 1.0, "high": 1.0, "low": 1.0, "close": range(5), "volume": 1.0}, index=idx[::-1]))}

    class Client:
        def get_stock_bars(self, req):
            captured["req"] = req
            return Bars()

    f = AlpacaDataFetcher.__new__(AlpacaDataFetcher)
    from alpaca.data.requests import StockBarsRequest
    from alpaca.common.enums import Sort
    f._StockBarsRequest, f._Sort, f.data_client = StockBarsRequest, Sort, Client()
    out = f.get_bars(["X"], lookback_bars=3)
    assert captured["req"].sort == Sort.DESC
    assert out["X"].index.is_monotonic_increasing and len(out["X"]) == 3


def test_sell_filled_rejects_skipped_and_none():
    assert main.sell_filled({"order_id": "1"}) is True
    assert main.sell_filled({"order_id": "1", "skipped": "already_pending"}) is False
    assert main.sell_filled(None) is False


def test_expensive_unheld_symbol_is_skipped_even_with_cash():
    assert main.buy_is_unfundable("NVDA", PF, {}, price=180.0) is True
    assert main.buy_is_unfundable("SOUN", PF, {}, price=9.0) is False
    assert main.buy_is_unfundable("NVDA", PF, {}, price=None) is False   # unknown price never skips


def test_held_symbol_never_skipped_for_price():
    assert main.buy_is_unfundable("NVDA", PF, {"NVDA": {}}, price=180.0) is False


def test_cap_boundary_uses_high_conviction_cap():
    cap = 166.41 * main.config.risk.high_conviction_position_pct
    assert main.price_exceeds_position_cap("A", cap - 0.01, PF, {}) is False
    assert main.price_exceeds_position_cap("A", cap + 0.01, PF, {}) is True


def test_sweep_filter_drops_expensive_snapshots():
    snaps = [SimpleNamespace(symbol="NVDA", current_price=180.0), SimpleNamespace(symbol="SOUN", current_price=9.0)]
    kept, skipped = main.drop_unfundable_buys(snaps, PF, {})
    assert [s.symbol for s in kept] == ["SOUN"] and skipped == ["NVDA"]
