"""Daily context for the trading model."""
import os
from datetime import date

os.environ.setdefault("ANTHROPIC_API_KEY", "test")

import numpy as np
import pandas as pd
import pytest

from signals.daily_context import build_daily_context, daily_context_lines

TODAY = date(2026, 12, 3)


def daily(n=70, end="2026-12-03", step=0.1, start=20.0):
    idx = pd.bdate_range(end=end, periods=n, tz="America/New_York").tz_convert("UTC")
    close = start + np.arange(n) * step
    return pd.DataFrame({"open": close, "high": close + 0.5, "low": close - 0.5, "close": close,
                         "volume": 1000.0}, index=idx)


def test_partial_todays_bar_is_dropped():
    df = daily()
    ctx = build_daily_context(df, today=TODAY)
    assert ctx["prev_close"] == pytest.approx(float(df["close"].iloc[-2]))
    assert ctx["prev_date"] == "2026-12-02"


def test_values_from_completed_sessions():
    df = daily()
    closes = df["close"].iloc[:-1].tolist()
    ctx = build_daily_context(df, today=TODAY)
    assert ctx["sma20"] == pytest.approx(sum(closes[-20:]) / 20)
    assert ctx["sma50"] == pytest.approx(sum(closes[-50:]) / 50)
    assert ctx["ret_5d"] == pytest.approx(closes[-1] / closes[-6] - 1)
    assert ctx["range_sessions"] == 60 and ctx["range_high"] == pytest.approx(max(closes[-60:]) + 0.5)


def test_too_little_history_returns_none():
    assert build_daily_context(daily(n=4), today=TODAY) is None
    assert build_daily_context(None) is None


def test_short_history_omits_sma50_and_20d_return():
    ctx = build_daily_context(daily(n=15), today=TODAY)
    assert ctx["sma50"] is None and ctx["sma20"] is None and ctx["ret_20d"] is None


def test_prompt_lines_cover_gap_trend_range_and_relative_strength():
    ctx = build_daily_context(daily(), today=TODAY)
    spy = {"ret_5d": 0.01, "ret_20d": 0.02}
    text = "\n".join(daily_context_lines(ctx, price=ctx["prev_close"] * 1.06, spy=spy))
    assert "today's move vs previous close: +6.0%" in text
    assert "above 20-day average" in text and "20d average above 50d average" in text
    assert "of the range" in text and "vs SPY +1.0%" in text and "leading" in text


def test_lines_empty_without_context_or_price():
    assert daily_context_lines(None, 10.0) == []
    ctx = build_daily_context(daily(), today=TODAY)
    assert daily_context_lines(ctx, 0) == []


def test_downtrend_labels():
    df = daily(step=-0.1, start=40.0)
    ctx = build_daily_context(df, today=TODAY)
    text = "\n".join(daily_context_lines(ctx, price=ctx["prev_close"] * 0.97))
    assert "below 20-day average" in text and "20d average below 50d average" in text


def test_engine_adds_block_and_survives_provider_errors():
    engine_mod = pytest.importorskip("agent.decision_engine")
    from signals.technical import compute_signals
    e = engine_mod.AIDecisionEngine.__new__(engine_mod.AIDecisionEngine)
    e._max_position_pct = 0.10
    e._politician_provider = e._regime_provider = e._history_provider = None
    idx = pd.date_range(end=pd.Timestamp.now(tz="UTC"), periods=60, freq="1min")
    c = 10 + np.arange(60) * 0.01
    snap = compute_signals("X", pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 1000.0}, index=idx))
    pf = {"equity": 100.0, "cash": 50.0, "buying_power": 50.0}
    ctx = build_daily_context(daily(start=9.0, step=0.01), today=TODAY)
    e.set_daily_provider(lambda sym: (ctx, None))
    assert "DAILY CONTEXT" in e._build_prompt(snap, pf, None)
    e.set_daily_provider(lambda sym: (_ for _ in ()).throw(RuntimeError("api down")))
    assert "DAILY CONTEXT" not in e._build_prompt(snap, pf, None)
    e._daily_provider = None
    assert "DAILY CONTEXT" not in e._build_prompt(snap, pf, None)


def test_fetcher_caches_per_day_and_retries_failures_later(monkeypatch):
    pytest.importorskip("alpaca")
    from data.alpaca_fetcher import AlpacaDataFetcher
    f = AlpacaDataFetcher.__new__(AlpacaDataFetcher)
    f._daily_ctx_cache = {}
    calls = []

    def fake_get_bars(symbols, lookback_bars, timeframe):
        calls.append(symbols[0])
        return {symbols[0]: daily(end=str(pd.Timestamp.now(tz="America/New_York").date()))}

    monkeypatch.setattr(f, "get_bars", fake_get_bars)
    assert f.get_daily_context("X") is not None
    f.get_daily_context("X")
    assert calls == ["X"]                                   # second call served from the cache

    def broken(symbols, lookback_bars, timeframe):
        calls.append("fail")
        raise RuntimeError("down")

    monkeypatch.setattr(f, "get_bars", broken)
    assert f.get_daily_context("Y") is None
    f.get_daily_context("Y")
    assert calls.count("fail") == 1                         # failure not hammered within 15 minutes
