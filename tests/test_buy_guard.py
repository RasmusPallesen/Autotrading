"""16 Dec: GNSS bought on a 17-hour-old bar at volume ratio 0.478. 8-10 Dec: buys with almost no volume behind the price (NVO 0.29, CGNT 0.26, AVGO 0.01, SPCX 0.05), and AVGO's own rationale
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


def decision(vr=None, vr5=None, rationale="breakout on rising volume", age=None):
    ctx = {k: v for k, v in {"volume_ratio": vr, "volume_ratio_5": vr5, "bar_age_min": age}.items() if v is not None}
    return SimpleNamespace(snapshot=ctx, rationale=rationale, confidence=0.8, urgency="HIGH")


class FakeStore:
    def __init__(self):
        self.rows = []

    def log_decision(self, **kw):
        self.rows.append(kw)


# ── stale bar + thin volume (GNSS 16 Dec: bar 1030.7 min old, volume_ratio 0.478) ───────────

def test_gnss_like_signal_is_blocked_and_journalled(caplog):
    store = FakeStore()
    with caplog.at_level(logging.WARNING):
        assert main.buy_guard_blocks("GNSS", decision(vr=0.4, age=1031), "news_hot", store) is True
    assert "bar_age_min 1031.0 > 60" in caplog.text
    assert len(store.rows) == 1
    row = store.rows[0]
    assert row["action"] == "BUY" and row["approved"] is False
    assert row["approval_reason"].startswith("blocked: stale bar")


@pytest.mark.parametrize("source", ["news_hot", "hot_bar", "watchlist", "mini"])
def test_stale_bar_alone_blocks_every_source(source):
    assert main.buy_guard_blocks("X", decision(vr=2.0, vr5=2.0, age=61), source) is True
    assert main.buy_guard_blocks("X", decision(vr=2.0, vr5=2.0, age=60), source) is False


@pytest.mark.parametrize("source", ["news_hot", "hot_bar", "watchlist", "mini"])
def test_volume_below_half_blocks_every_source(source):
    store = FakeStore()
    assert main.buy_guard_blocks("X", decision(vr=0.478, age=1.0), source, store) is True
    assert "low volume: volume_ratio 0.478 < 0.50" in store.rows[0]["approval_reason"]
    assert main.buy_guard_blocks("X", decision(vr=0.5, age=1.0), source) is False


def test_both_volume_measures_must_clear_the_floor():
    assert main.buy_guard_blocks("X", decision(vr=0.3, vr5=0.9), "watchlist") is True     # ctx volume_ratio is what the evaluation checks
    assert main.buy_guard_blocks("X", decision(vr=1.5, vr5=0.2), "watchlist") is True     # five quiet minutes
    assert main.buy_guard_blocks("X", decision(vr=0.0), "hot_bar") is True                # zero volume is not "missing"


def test_normal_volume_and_missing_data_pass():
    store = FakeStore()
    assert main.buy_guard_blocks("X", decision(vr=1.2, vr5=0.8, age=2.0), "watchlist", store) is False
    assert main.buy_guard_blocks("X", decision(), "watchlist", store) is False            # no data never blocks
    assert store.rows == []


def test_thresholds_are_configurable(monkeypatch):
    monkeypatch.setattr(main.config, "MIN_VOLUME_RATIO_BUY", 0.0)
    monkeypatch.setattr(main.config, "MAX_BAR_AGE_MIN_BUY", 0.0)
    assert main.buy_guard_blocks("X", decision(vr=0.01, age=1031), "hot_bar") is False


def test_a_failing_journal_never_breaks_the_guard():
    class Broken:
        def log_decision(self, **kw):
            raise RuntimeError("db down")
    assert main.buy_guard_blocks("X", decision(vr=0.1), "hot_bar", Broken()) is True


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


def test_snapshot_keeps_a_zero_volume_ratio():
    from agent.decision_engine import snapshot_facts
    assert snapshot_facts(SimpleNamespace(volume_ratio=0.0, last_bar_age_min=1030.7)) == {"volume_ratio": 0.0, "bar_age_min": 1030.7}


def test_every_buy_path_uses_the_guard():
    tree = ast.parse((Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8"))
    for name in ("run_loop", "run_mini_loop", "_drain_hot_queue", "_drain_news_signals"):
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
        calls = {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        assert "buy_guard_blocks" in calls, name
        guard = [c for c in ast.walk(fn) if isinstance(c, ast.Call) and getattr(c.func, "id", None) == "buy_guard_blocks"]
        assert all(len(c.args) == 4 for c in guard), f"{name} must pass the store so blocks are journalled"


def test_every_buy_path_runs_the_pre_filter_before_the_risk_manager():
    """... and, in the sweep, before a holding can be sold to make room for the BUY."""
    tree = ast.parse((Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8"))
    for name in ("run_loop", "run_mini_loop", "_drain_hot_queue", "_drain_news_signals"):
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
        calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
        pre = [c for c in calls if getattr(c.func, "id", None) == "pre_execution_skips"]
        risk = [c.lineno for c in calls if isinstance(c.func, ast.Attribute) and c.func.attr == "check"
                and getattr(c.func.value, "id", None) == "risk"]
        rotate = [c.lineno for c in calls if getattr(c.func, "id", None) == "execute_opportunity_sell"]
        assert len(pre) == 1 and len(pre[0].args) == 4, name
        assert risk and pre[0].lineno < min(risk + rotate), name


@pytest.mark.parametrize("source", ["news_hot", "hot_bar", "watchlist", "mini"])
@pytest.mark.parametrize("ctx, expected", [
    ({"volume_ratio": 0.352, "bar_age_min": 5}, (False, "low volume: volume_ratio 0.352 < 0.50")),
    ({"volume_ratio": 2.0, "bar_age_min": 1024.9}, (False, "stale bar: bar_age_min 1024.9 > 60")),
    ({"volume_ratio": 0.60, "bar_age_min": 5}, (True, "")),
    ({}, (True, "")),
    (None, (True, "")),
])
def test_pre_execution_guard(source, ctx, expected):
    assert main.pre_execution_guard("BEAM", ctx, source) == expected


def test_pre_execution_guard_reads_the_threshold_of_the_source(monkeypatch):
    monkeypatch.setattr(main.config, "MIN_VOLUME_RATIO_NEWS_HOT", 0.2)
    assert main.pre_execution_guard("X", {"volume_ratio": 0.35}, "news_hot")[0] is True
    assert main.pre_execution_guard("X", {"volume_ratio": 0.35}, "watchlist")[0] is False


# ── DEGRADED regime: the size is halved on a copy of the decision, which used to lose ctx (every check above passed) ──

def model_buy(ctx, mismatch=None):
    from agent.decision_engine import TradeDecision
    d = TradeDecision(symbol="GNSS", action="BUY", confidence=0.8, rationale="breakout on rising volume", sector="GENERAL",
                      suggested_position_pct=0.10, suggested_stop_loss_pct=0.05, suggested_take_profit_pct=0.15, urgency="HIGH")
    d.snapshot, d.rationale_mismatch = ctx, mismatch
    return d


def test_a_resized_decision_keeps_what_the_guards_need():
    """The sweep and the hot path both resize with dataclasses.replace()."""
    import dataclasses
    half = dataclasses.replace(model_buy({"volume_ratio": 0.4}, "RSI is wrong"), suggested_position_pct=0.05)
    assert half.snapshot == {"volume_ratio": 0.4} and half.rationale_mismatch == "RSI is wrong"
    assert main.buy_guard_blocks("GNSS", half, "watchlist") is True


def run_hot_path(monkeypatch, regime, ctx):
    """One BUY through the real _drain_hot_queue. Returns (orders, executions, journalled blocks, position size risk saw)."""
    import queue
    orders, executions, sizes, store = [], [], [], FakeStore()
    store.log_execution = lambda **kw: executions.append(kw)
    idx = pd.date_range(end=datetime.now(timezone.utc), periods=40, freq="1min")
    c = 10 + np.arange(40) * 0.01
    bars = pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": np.full(40, 1000.0)}, index=idx)
    stream = SimpleNamespace(hot_queue=queue.Queue(), get_bars_df=lambda s: bars)
    stream.hot_queue.put(("GNSS", {"timestamp": datetime.now(timezone.utc), "open": 10.0, "close": 10.4}))
    fetcher = SimpleNamespace(get_account=lambda: {"equity": 200.0, "cash": 100.0, "buying_power": 100.0},
                              get_positions=lambda: [], get_latest_price=lambda s: 10.4)

    def check(decision, *a, **k):
        sizes.append(decision.suggested_position_pct)
        return SimpleNamespace(approved=True, adjusted_notional=20.0, reason="ok")

    risk = SimpleNamespace(check=check, compute_stop_and_target=lambda *a, **k: (9.9, 12.0))
    executor = SimpleNamespace(buy=lambda **kw: orders.append(kw) or {"order_id": "o-1"})
    monkeypatch.setattr(main, "_regime_cache", (regime, "test", 0.0))
    monkeypatch.setattr(main, "_last_evaluated", {})
    monkeypatch.setattr(main, "_tracker", main.ApprovalTracker())
    monkeypatch.setattr(main, "_risk_atr", lambda *a, **k: None)
    monkeypatch.setattr(main, "llm_gate", lambda *a, **k: True)
    monkeypatch.setattr(main, "buy_is_unfundable", lambda *a, **k: False)
    monkeypatch.setattr(main, "buy_blocked_by_cooldown", lambda *a, **k: False)
    monkeypatch.setattr(main, "chase_blocked", lambda *a, **k: False)
    monkeypatch.setattr(main, "is_extended_hours", lambda: False)
    main._drain_hot_queue(stream, fetcher, SimpleNamespace(decide=lambda *a, **k: model_buy(ctx)), executor, risk, store, None, None)
    return orders, executions, store.rows, sizes


@pytest.mark.parametrize("regime", ["OK", "DEGRADED"])
@pytest.mark.parametrize("ctx, reason", [
    ({"volume_ratio": 2.0, "bar_age_min": 1031.0}, "stale bar"),
    ({"volume_ratio": 0.4, "bar_age_min": 1.0}, "low volume"),
])
def test_hot_path_blocks_bad_buys_in_every_regime(monkeypatch, regime, ctx, reason):
    orders, executions, blocked, _ = run_hot_path(monkeypatch, regime, ctx)
    assert orders == [] and executions == []
    assert len(blocked) == 1 and blocked[0]["approval_reason"].startswith(f"blocked: {reason}")


def test_hot_path_still_buys_at_half_size_when_degraded(monkeypatch):
    ctx = {"volume_ratio": 1.2, "bar_age_min": 1.0}
    orders, executions, blocked, sizes = run_hot_path(monkeypatch, "DEGRADED", ctx)
    assert len(orders) == 1 and blocked == [] and sizes == [pytest.approx(0.05)]
    assert executions[0]["extra"]["ctx"] == ctx                # stored with the order, so the evaluation sees it too


@pytest.mark.parametrize("ctx, reason", [
    ({"volume_ratio": 0.35, "bar_age_min": 5.0}, "blocked: low volume"),
    ({"volume_ratio": 2.0, "bar_age_min": 1025.0}, "blocked: stale bar"),
])
def test_impossible_buys_never_reach_the_risk_manager(monkeypatch, caplog, ctx, reason):
    with caplog.at_level(logging.WARNING):
        orders, _, blocked, risk_calls = run_hot_path(monkeypatch, "OK", ctx)
    assert risk_calls == [] and orders == []
    assert len(blocked) == 1 and blocked[0]["approved"] is False and blocked[0]["approval_reason"].startswith(reason)
    assert "BUY SKIP (pre-filter)" in caplog.text


def test_a_possible_buy_reaches_the_risk_manager(monkeypatch):
    orders, _, blocked, risk_calls = run_hot_path(monkeypatch, "OK", {"volume_ratio": 0.60, "bar_age_min": 5.0})
    assert len(risk_calls) == 1 and len(orders) == 1 and blocked == []
