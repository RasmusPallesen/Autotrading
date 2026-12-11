"""8-10 Dec: buys with almost no volume behind the price (NVO 0.29, CGNT 0.26, AVGO 0.01, SPCX 0.05), and AVGO's own rationale
said 'volume very low ... suggest wait for intraday confirmation'."""
import ast
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import numpy as np
import pandas as pd
import pytest

main = pytest.importorskip("main")


def decision(vr=None, vr5=None, rationale="breakout on rising volume"):
    ctx = {k: v for k, v in {"volume_ratio": vr, "volume_ratio_5": vr5}.items() if v is not None}
    return SimpleNamespace(snapshot=ctx, rationale=rationale)


# ── the requested cases (defaults 0.10 / 0.05) ──────────────────────────────

def test_avgo_and_spcx_are_blocked_with_the_default_floor(caplog):
    with caplog.at_level(logging.WARNING):
        assert main.buy_guard_blocks("AVGO", decision(vr=0.01), "hot_bar") is True
        assert main.buy_guard_blocks("SPCX", decision(vr=0.05), "watchlist") is True
    assert "volume_ratio 0.010 < 0.10" in caplog.text and "volume_ratio 0.050 < 0.10" in caplog.text


def test_news_hot_with_0_06_passes():
    assert main.buy_guard_blocks("XYZ", decision(vr=0.06), "news_hot") is False
    assert main.buy_guard_blocks("XYZ", decision(vr=0.04), "news_hot") is True


def test_normal_volume_and_missing_data_pass():
    assert main.buy_guard_blocks("NVO", decision(vr=0.29), "watchlist") is False      # above the floor
    assert main.buy_guard_blocks("X", decision(), "watchlist") is False               # no data never blocks


def test_the_five_bar_ratio_is_preferred_over_one_noisy_bar():
    assert main.buy_guard_blocks("X", decision(vr=0.01, vr5=0.6), "watchlist") is False   # one empty IEX minute
    assert main.buy_guard_blocks("X", decision(vr=1.5, vr5=0.05), "watchlist") is True    # five quiet minutes


def test_floors_are_configurable(monkeypatch):
    monkeypatch.setattr(main.config, "MIN_VOLUME_RATIO_BUY", 0.0)
    assert main.buy_guard_blocks("AVGO", decision(vr=0.01), "hot_bar") is False


# ── a BUY whose own rationale says wait ──────────────────────────────────────

@pytest.mark.parametrize("text", [
    "volume very low on IEX; suggest wait for intraday confirmation",
    "Setup forming but better to wait for a close above VWAP",
    "needs confirmation before entering",
    "Would wait for the open range to settle",
])
def test_hedged_buys_are_blocked(text, caplog):
    with caplog.at_level(logging.WARNING):
        assert main.buy_guard_blocks("AVGO", decision(vr=1.0, vr5=1.0, rationale=text), "watchlist") is True
    assert "advises waiting" in caplog.text


@pytest.mark.parametrize("text", [
    "Breakout confirmed on 2.4x volume after waiting in a tight range",
    "Strong insider buying and a confirmed VWAP reclaim",
    "",
])
def test_decisive_rationales_pass(text):
    assert main.buy_guard_blocks("X", decision(vr=1.0, rationale=text), "watchlist") is False


def test_hedge_check_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("BLOCK_HEDGED_BUYS", "0")
    assert main.buy_guard_blocks("X", decision(vr=1.0, rationale="suggest wait for confirmation"), "watchlist") is False


# ── the measure and the wiring ───────────────────────────────────────────────

def test_snapshot_carries_the_five_bar_ratio_into_the_order_context():
    from signals.technical import compute_signals
    from agent.decision_engine import snapshot_facts
    idx = pd.date_range(end=datetime.now(timezone.utc), periods=40, freq="1min")
    vol = np.r_[np.full(35, 1000.0), np.full(5, 100.0)]
    c = 10 + np.arange(40) * 0.01
    snap = compute_signals("X", pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": vol}, index=idx))
    assert snap.volume_ratio_5 == pytest.approx(100.0 / snap.volume_sma_20)
    assert "last 5 bars" in snap.to_prompt_text()
    assert snapshot_facts(snap)["volume_ratio_5"] == pytest.approx(round(100.0 / snap.volume_sma_20, 3))


def test_every_buy_path_uses_the_guard():
    tree = ast.parse((Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8"))
    for name in ("run_loop", "run_mini_loop", "_drain_hot_queue", "_drain_news_signals"):
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
        calls = {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        assert "buy_guard_blocks" in calls, name
