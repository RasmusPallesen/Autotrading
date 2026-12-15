"""14 Dec log: EVD / EMSN / BRKH / RNO / EOAN / RMV / BZU each logged 'No data returned' ~25 times in one day.
After N consecutive empty responses a symbol is skipped for the rest of the ET day, with one WARNING."""
import logging
import os
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

from data import dead_symbols
from data.dead_symbols import DeadSymbolTracker

ET = ZoneInfo("America/New_York")


class Clock:
    def __init__(self, dt):
        self.t = dt.timestamp()

    def __call__(self):
        return self.t


def make(threshold=5, dt=datetime(2026, 12, 14, 10, 0, tzinfo=ET)):
    clock = Clock(dt)
    return DeadSymbolTracker(threshold=threshold, clock=clock), clock


def test_deactivated_after_n_misses_with_one_warning(caplog):
    t, _ = make()
    t.record_success("AAPL", "1Min")
    with caplog.at_level(logging.WARNING, logger="data.dead_symbols"):
        results = [t.record_no_data("EOAN", "1Min") for _ in range(5)]
        assert results == [False, False, False, False, True]
        assert t.is_skipped("EOAN")
        assert t.record_no_data("EOAN", "1Min") is False        # already off: no second warning
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == ["Symbol EOAN deactivated for today after 5 consecutive no-data responses"]


def test_success_resets_the_counter():
    t, _ = make()
    t.record_success("AAPL", "1Min")
    for _ in range(4):
        t.record_no_data("THIN", "1Min")
    t.record_success("THIN", "1Min")
    for _ in range(4):
        t.record_no_data("THIN", "1Min")
    assert not t.is_skipped("THIN")


def test_market_closed_or_outage_does_not_count():
    t, clock = make()
    for _ in range(10):                                         # nobody has data: closed market / API down
        t.record_no_data("AAPL", "1Min")
    assert not t.is_skipped("AAPL")
    t.record_success("SPY", "1Day")                             # another timeframe is no evidence
    for _ in range(10):
        t.record_no_data("AAPL", "1Min")
    assert not t.is_skipped("AAPL")
    t.record_success("MSFT", "1Min")
    clock.t += 3600                                             # peer success too old
    for _ in range(10):
        t.record_no_data("AAPL", "1Min")
    assert not t.is_skipped("AAPL")


def test_list_resets_at_midnight_et():
    t, clock = make(threshold=2, dt=datetime(2026, 12, 14, 23, 50, tzinfo=ET))
    t.record_success("AAPL", "1Day")
    t.record_no_data("RNO", "1Day")
    t.record_no_data("RNO", "1Day")
    assert t.is_skipped("RNO")
    clock.t = datetime(2026, 12, 15, 0, 1, tzinfo=ET).timestamp()
    assert not t.is_skipped("RNO")
    assert t.skipped() == set()


class FakeDataClient:
    def __init__(self, have):
        self.have, self.calls = have, []

    def get_stock_bars(self, request):
        sym = request.symbol_or_symbols
        self.calls.append(sym)
        if sym not in self.have:
            return SimpleNamespace(data={})
        bar = SimpleNamespace(timestamp=datetime(2026, 12, 14, 15, 0), open=1, high=1, low=1, close=1, volume=100)
        return SimpleNamespace(data={sym: [bar]})


def test_fetcher_stops_requesting_and_warning(monkeypatch, caplog):
    pytest.importorskip("alpaca")
    from data.alpaca_fetcher import AlpacaDataFetcher

    t, _ = make()
    monkeypatch.setattr(dead_symbols, "tracker", t)
    f = AlpacaDataFetcher.__new__(AlpacaDataFetcher)
    f.data_client = FakeDataClient(have={"AAPL"})
    f._StockBarsRequest = lambda **kw: SimpleNamespace(**kw)
    f._Sort = SimpleNamespace(DESC="desc")

    with caplog.at_level(logging.WARNING):
        for _ in range(25):                                      # one trading day of cycles
            out = f.get_bars(["AAPL", "EOAN"], lookback_bars=5)
            assert "AAPL" in out and "EOAN" not in out
    no_data = [r for r in caplog.records if r.getMessage() == "No data returned for EOAN"]
    assert len(no_data) == 5
    assert f.data_client.calls.count("EOAN") == 5
    assert f.data_client.calls.count("AAPL") == 25
    assert t.skipped() == {"EOAN"}
