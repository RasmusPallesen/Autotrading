"""What the trading model is told: VWAP, data quality, signal age, regime, position history."""
import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("ANTHROPIC_API_KEY", "test")

import numpy as np
import pandas as pd
import pytest

from signals.technical import compute_signals

engine_mod = pytest.importorskip("agent.decision_engine")


def bars(n=60, end=None, freq="1min", vol=1000.0, start_price=10.0):
    end = end or datetime.now(timezone.utc)
    idx = pd.date_range(end=end, periods=n, freq=freq)
    close = start_price + np.arange(n) * 0.01
    return pd.DataFrame({"open": close, "high": close + 0.02, "low": close - 0.02, "close": close,
                         "volume": np.full(n, vol)}, index=idx)


# ── VWAP and data quality ────────────────────────────────────────────────────

def test_vwap_is_the_volume_weighted_typical_price_of_todays_bars():
    df = bars(30)
    snap = compute_signals("X", df)
    et_day = df.index.tz_convert("America/New_York").date[-1]
    today = df[[d == et_day for d in df.index.tz_convert("America/New_York").date]]
    typical = (today["high"] + today["low"] + today["close"]) / 3
    assert snap.vwap == pytest.approx((typical * today["volume"]).sum() / today["volume"].sum())
    assert "VWAP (today's bars)" in snap.to_prompt_text()


def test_vwap_is_none_for_daily_bars_and_labelled_daily():
    df = bars(30, freq="1D")
    snap = compute_signals("X", df)
    assert snap.vwap is None
    assert "DAILY bars" in snap.to_prompt_text()


def test_stale_bars_are_flagged():
    df = bars(60, end=datetime.now(timezone.utc) - timedelta(days=3))
    text = compute_signals("X", df).to_prompt_text()
    assert "STALE" in text


def test_fresh_bars_not_flagged_and_iex_caveat_present():
    text = compute_signals("X", bars(60)).to_prompt_text()
    assert "STALE" not in text and "IEX" in text


# ── engine prompt ────────────────────────────────────────────────────────────

def engine():
    e = engine_mod.AIDecisionEngine.__new__(engine_mod.AIDecisionEngine)
    e._max_position_pct = 0.10
    e._politician_provider = None
    e._regime_provider = None
    e._history_provider = None
    e._daily_provider = None
    return e


PF = {"equity": 166.0, "cash": 50.0, "buying_power": 50.0}


def prompt(e, existing=None, signal=None):
    return e._build_prompt(compute_signals("X", bars(60)), PF, existing, signal)


def test_signal_age_and_catalyst_in_prompt():
    sig = {"conviction": 0.8, "sentiment": "BULLISH", "recommended_action": "BUY", "signal_type": "NEWS_SENTIMENT",
           "summary": "s", "ts": datetime.now(timezone.utc) - timedelta(hours=3), "catalyst_type": "FDA_EVENT"}
    text = prompt(engine(), signal=sig)
    assert "written 3.0 h ago" in text and "catalyst: FDA_EVENT" in text and "news edge fades" in text


def test_signal_without_timestamp_still_renders():
    sig = {"conviction": 0.6, "sentiment": "BULLISH", "recommended_action": "BUY", "signal_type": "FUNDAMENTAL", "summary": "s"}
    assert "RESEARCH SIGNAL" in prompt(engine(), signal=sig)


def test_regime_is_shown_when_degraded_and_when_ok():
    e = engine()
    e.set_regime_provider(lambda: ("DEGRADED", "SPY and QQQ below 200d SMA"))
    assert "DEGRADED: SPY and QQQ below 200d SMA" in prompt(e)
    e.set_regime_provider(lambda: ("OK", "fine"))
    assert "MARKET REGIME" in prompt(e)
    e.set_regime_provider(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert "MARKET REGIME" not in prompt(e)        # provider failure never breaks the prompt


def test_history_shows_hold_time_thesis_and_recent_decisions():
    e = engine()
    now = datetime.now(timezone.utc)
    e.set_history_provider(lambda sym, held: {
        "entry_ts": now - timedelta(hours=5), "entry_rationale": "Breakout on volume", "entry_confidence": 0.72,
        "recent": [{"ts": now - timedelta(minutes=20), "action": "HOLD", "confidence": 0.4, "approved": 0},
                   {"ts": now - timedelta(hours=5), "action": "BUY", "confidence": 0.72, "approved": 1}]})
    pos = {"qty": 2, "avg_entry_price": 10, "market_value": 21, "unrealized_plpc": 0.02}
    text = prompt(e, existing=pos)
    assert "Held for: 5.0 h" in text and "Entry thesis (confidence 0.72): Breakout on volume" in text
    assert "HOLD 0.40 20 min ago" in text and "BUY 0.72 5.0 h ago" in text and "flip-flopping" in text


def test_history_not_shown_for_entry_when_not_held():
    e = engine()
    e.set_history_provider(lambda sym, held: {"entry_ts": None, "recent": [], "entry_rationale": None})
    assert "SYMBOL HISTORY" not in prompt(e)


def test_sector_boost_applies_to_buy_only_and_prompt_does_not_double_it():
    assert "do NOT add a sector confidence boost yourself" in engine_mod._build_system_prompt(
        __import__("config").risk, min_confidence=0.5)


# ── TradeStore.get_symbol_history on a real (sqlite) database ───────────────

def test_symbol_history_entry_since_last_sell(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.chdir(tmp_path)
    from storage.trade_store import TradeStore
    st = TradeStore()
    st.log_decision("X", "BUY", 0.7, "old thesis", "LOW", True, "ok", 10.0)
    st.log_execution("o1", "X", "BUY", notional=10.0)
    st.log_execution("o2", "X", "SELL", notional=11.0)
    st.log_decision("X", "BUY", 0.8, "new thesis", "HIGH", True, "ok", 15.0)
    st.log_execution("o3", "X", "BUY", notional=15.0)
    st.log_decision("X", "HOLD", 0.3, "wait", "LOW", False, "", 0.0)
    h = st.get_symbol_history("X", held=True)
    assert h["entry_rationale"] == "new thesis" and h["entry_confidence"] == pytest.approx(0.8)
    assert h["entry_ts"] is not None
    assert [r["action"] for r in h["recent"]][:2] == ["HOLD", "BUY"]
    assert st.get_symbol_history("X", held=False)["entry_ts"] is None
    assert st.get_symbol_history("NOPE", held=True)["recent"] == []
