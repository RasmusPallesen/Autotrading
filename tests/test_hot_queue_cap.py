"""
The hot-queue drain must bound the number of blocking Claude calls per 5-second tick.

Before: the cap of 10 was only counted when a trade followed. A HOLD result (the most common
answer) did `continue` and skipped the counter, so the number of Claude calls per tick was bounded
only by the queue length. Harmless at ~1 s per call on the API; on the subscription CLI
(~3-4 s) a long queue would hold up the rest of the tick, including the stop-monitor.
"""

import os
import queue
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import numpy as np
import pandas as pd
import pytest

main = pytest.importorskip("main")


@pytest.fixture(autouse=True)
def fresh_evaluation_clock():
    main._last_evaluated.clear()          # the hot path now skips symbols evaluated in the last few minutes
    yield
    main._last_evaluated.clear()


def uptrend_bars(n=60):
    """Rising 1-minute bars, so the 'unowned + bearish context' shortcut (which skips Claude) is not taken."""
    rng = np.random.default_rng(7)
    close = 10.0 * np.exp(np.cumsum(rng.normal(0.0012, 0.0015, n)))
    idx = pd.date_range("2026-12-02 14:30", periods=n, freq="1min", tz="UTC")
    return pd.DataFrame({
        "open": np.r_[10.0, close[:-1]], "high": close * 1.001, "low": close * 0.999,
        "close": close, "volume": np.full(n, 5000.0),
    }, index=idx)


class FakeStream:
    def __init__(self, ages_seconds):
        self.hot_queue = queue.Queue()
        self._df = uptrend_bars()
        now = datetime.now(timezone.utc)
        for i, age in enumerate(ages_seconds):
            self.hot_queue.put((f"S{i}", {"timestamp": now - timedelta(seconds=age), "open": 10.0, "close": 10.1}))

    def get_bars_df(self, symbol):
        return self._df


class CountingEngine:
    def __init__(self):
        self.calls = 0

    def decide(self, *a, **k):
        self.calls += 1
        return SimpleNamespace(action="HOLD", confidence=0.3, urgency="LOW")


class Fetcher:
    def get_account(self):
        return {"equity": 200.0, "cash": 100.0, "buying_power": 100.0}

    def get_positions(self):
        return []


def drain(stream, engine, **kw):
    main._drain_hot_queue(stream, Fetcher(), engine, None, None, None, None, None, **kw)


def test_hold_results_count_toward_the_cap():
    stream, engine = FakeStream([1] * 6), CountingEngine()
    drain(stream, engine, max_per_tick=2)
    assert engine.calls == 2
    assert stream.hot_queue.qsize() == 4          # untouched events stay queued for the next tick


def test_default_cap_is_ten():
    stream, engine = FakeStream([1] * 12), CountingEngine()
    drain(stream, engine)
    assert engine.calls == 10
    assert stream.hot_queue.qsize() == 2


def test_stale_events_do_not_use_up_the_budget():
    # five events older than 90 s are thrown away cheaply; the three fresh ones still get the 2 calls
    stream, engine = FakeStream([200] * 5 + [1] * 3), CountingEngine()
    drain(stream, engine, max_per_tick=2)
    assert engine.calls == 2
    assert stream.hot_queue.qsize() == 1


def test_empty_queue_makes_no_calls():
    engine = CountingEngine()
    drain(FakeStream([]), engine, max_per_tick=2)
    assert engine.calls == 0


@pytest.mark.parametrize("backend,expected", [("api", 10), ("cli", 2), ("hybrid", 2)])
def test_cap_follows_the_backend(monkeypatch, backend, expected):
    monkeypatch.delenv("HOT_QUEUE_MAX_PER_TICK", raising=False)
    monkeypatch.delenv("LLM_BACKEND", raising=False)
    monkeypatch.setenv("LLM_BACKEND_TRADING", backend)
    assert main.hot_queue_cap() == expected


def test_cap_defaults_to_api_behaviour_when_nothing_is_set(monkeypatch):
    for k in ("HOT_QUEUE_MAX_PER_TICK", "LLM_BACKEND", "LLM_BACKEND_TRADING"):
        monkeypatch.delenv(k, raising=False)
    assert main.hot_queue_cap() == 10


def test_explicit_override_wins_and_bad_values_are_ignored(monkeypatch):
    monkeypatch.setenv("LLM_BACKEND_TRADING", "cli")
    monkeypatch.setenv("HOT_QUEUE_MAX_PER_TICK", "5")
    assert main.hot_queue_cap() == 5
    for bad in ("0", "-3", "abc", ""):
        monkeypatch.setenv("HOT_QUEUE_MAX_PER_TICK", bad)
        assert main.hot_queue_cap() == 2          # falls back to the backend default
