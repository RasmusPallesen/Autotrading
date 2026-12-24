"""AVAV 7 Dec: the rationale said 'price 1.08% below VWAP' and the evaluation showed +1.69% vs VWAP. The evaluation compared with
the whole day's VWAP at the close; the model saw the running VWAP at the decision. The validator compares with what the model saw."""
import logging
import os
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

from agent import decision_engine as de

v = de.validate_rationale_vs_snapshot


# ── (a) a correct rationale passes ───────────────────────────────────────────

def test_correct_rationale_passes():
    snap = {"vs_vwap": -0.0108, "rsi": 37.6}
    assert v("DIP setup: price 1.08% below VWAP, RSI 37.6 near the recovery zone, oversold bounce", snap) == (True, "")
    assert v("price 4.08% above VWAP with RSI 59.4 (momentum zone)", {"vs_vwap": 0.0409, "rsi": 59.0}) == (True, "")


# ── (b) VWAP contradiction ───────────────────────────────────────────────────

def test_vwap_percentage_and_direction_contradiction():
    ok, why = v("price 1.08% below VWAP, good dip entry", {"vs_vwap": 0.0169, "rsi": 50})
    assert ok is False and "-1.08% vs VWAP" in why and "+1.69%" in why
    assert v("price 1.08% below VWAP", {"vs_vwap": -0.0090})[0] is True            # within half a point
    assert v("price 1.08% below VWAP", {"vs_vwap": -0.0200})[0] is False           # 0.9 points off
    ok, why = v("trading above VWAP support", {"vs_vwap": -0.01})
    assert ok is False and "above VWAP" in why
    assert v("sitting below VWAP", {"vs_vwap": 0.01})[0] is False


# ── (c) RSI contradiction ────────────────────────────────────────────────────

def test_rsi_contradiction_and_oversold():
    ok, why = v("RSI 28 oversold bounce", {"vs_vwap": 0.0, "rsi": 61.0})
    assert ok is False and "RSI 28" in why and "61.0" in why and "oversold" in why
    assert v("RSI 62.5 with rising volume", {"rsi": 61.0})[0] is True              # inside ±5
    assert v("RSI (14) at 70", {"rsi": 61.0})[0] is False
    assert v("14-day RSI fine, RSI 14-day neutral", {"rsi": 61.0})[0] is True      # an indicator period, not a reading
    assert v("oversold", {"rsi": 35.0})[0] is True and v("oversold", {"rsi": 40.0})[0] is False


# ── it must not cry wolf ─────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "VWAP reclaim after dipping below VWAP earlier",             # direction words inside a reclaim story
    "price recovered from below VWAP",
    "RSI 59 neutral, not oversold",
    "RSI 30-45 weak momentum zone",                              # a range, not a reading
    "RSI < 35 mean reversion rule",                              # a threshold, not a reading
    "strong conviction and a volume surge",                      # nothing checkable
    "",
])
def test_vague_or_negated_wording_is_never_a_mismatch(text):
    assert v(text, {"vs_vwap": 0.0169, "rsi": 59.0}) == (True, "")


def test_missing_snapshot_values_are_not_a_mismatch():
    assert v("price 1.08% below VWAP, RSI 20 oversold", {}) == (True, "")


# ── the validator only reports; it never changes the decision ────────────────

def decision(rationale):
    return de.TradeDecision(symbol="AVAV", action="BUY", confidence=0.73, rationale=rationale, sector="DRONE",
                            suggested_position_pct=0.1, suggested_stop_loss_pct=0.05, suggested_take_profit_pct=0.15, urgency="MEDIUM")


def test_snapshot_facts_are_compact_and_computed_from_the_snapshot():
    snap = SimpleNamespace(current_price=101.0, vwap=100.0, rsi_14=55.123, volume_ratio=1.456, last_bar_age_min=0.8)
    f = de.snapshot_facts(snap)
    assert f == {"price": 101.0, "vwap": 100.0, "vs_vwap": 0.01, "rsi": 55.1, "volume_ratio": 1.456, "bar_age_min": 0.8}
    assert de.snapshot_facts(SimpleNamespace(current_price=10.0, vwap=None, rsi_14=None)) == {"price": 10.0}


def engine_decides(rationale, confidence, rsi=None, boost=0.0, sector="GENERAL"):
    """Run decide() on a stubbed model answer; rsi overrides the snapshot's RSI."""
    import json
    import numpy as np, pandas as pd
    from datetime import datetime, timezone
    from signals.technical import compute_signals
    idx = pd.date_range(end=datetime.now(timezone.utc), periods=60, freq="1min")
    c = 10 + np.arange(60) * 0.01
    snap = compute_signals("AVAV", pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 1000.0}, index=idx))
    e = de.AIDecisionEngine.__new__(de.AIDecisionEngine)
    e._max_position_pct, e._system_prompt, e.model, e.max_tokens = 0.1, "s", "m", 100
    e._politician_provider = e._regime_provider = e._history_provider = e._daily_provider = None
    if rsi is not None:
        snap.rsi_14 = rsi
    text = json.dumps({"action": "BUY", "confidence": confidence, "rationale": rationale, "sector": sector, "suggested_position_pct": 0.1,
                       "suggested_stop_loss_pct": 0.05, "suggested_take_profit_pct": 0.15, "urgency": "MEDIUM"})
    e.llm = SimpleNamespace(complete=lambda *a, **k: SimpleNamespace(text=text))
    return e.decide(snap, {"equity": 170, "cash": 50, "buying_power": 50}, None, boost)


def test_engine_flags_the_mismatch_without_touching_confidence_or_text(caplog):
    with caplog.at_level(logging.WARNING):
        d = engine_decides("price 9.99% below VWAP", 0.73)
    assert d.action == "BUY" and d.confidence == pytest.approx(0.73) and d.rationale.startswith("price 9.99% below VWAP")
    assert d.rationale_mismatch and "rationale_mismatch" in caplog.text and d.snapshot["price"] > 0


# ── an RSI more than 15 points off rejects the BUY below 0.75 confidence ─────

TSLA = "Research signal shows RSI 25.9 (extreme oversold) with 2.4x volume; current snapshot RSI 41.9 reflects partial recovery"


@pytest.mark.parametrize("rsi", [41.9, 45.0, 56.9])                                  # exact, close, exactly 15.0 apart
def test_rsi_within_15_points_is_accepted(rsi):
    d = engine_decides("RSI 41.9 with rising volume", 0.68, rsi=rsi)
    assert d.action == "BUY" and d.confidence == pytest.approx(0.68)


def test_rsi_gap_with_low_confidence_is_rejected(caplog):
    with caplog.at_level(logging.WARNING):
        d = engine_decides(TSLA, 0.68, rsi=41.9)                                     # the real TSLA buy of 23 Dec
    assert d.action == "HOLD" and d.suggested_position_pct == 0 and d.rationale_mismatch
    assert d.rationale.startswith(de.REJECTED_BUY_PREFIX) and "25.9" in d.rationale and "41.9" in d.rationale
    assert "BUY rejected, REASON" in caplog.text and "rationale_mismatch" in caplog.text


def test_rsi_gap_with_high_confidence_is_allowed_but_flagged(caplog):
    with caplog.at_level(logging.WARNING):
        d = engine_decides(TSLA, 0.80, rsi=41.9)
    assert d.action == "BUY" and d.confidence == pytest.approx(0.80) and d.rationale_mismatch
    assert "BUY allowed despite wrong RSI" in caplog.text


def test_the_confidence_floor_is_inclusive_and_uses_the_boosted_confidence():
    assert engine_decides(TSLA, 0.75, rsi=41.9).action == "BUY"
    assert engine_decides(TSLA, 0.70, rsi=41.9, boost=0.05, sector="AI_CHIPS").action == "BUY"
    assert engine_decides(TSLA, 0.69, rsi=41.9, boost=0.05, sector="AI_CHIPS").action == "HOLD"


def test_the_rsi_rejection_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(de, "RSI_REJECT_POINTS", 0.0)
    assert engine_decides(TSLA, 0.68, rsi=41.9).action == "BUY"
    monkeypatch.setattr(de, "RSI_REJECT_POINTS", 15.0)
    monkeypatch.setattr(de, "RATIONALE_CHECK", "off")
    assert engine_decides(TSLA, 0.68, rsi=41.9).action == "BUY"


def test_main_stores_the_context_and_blocks_only_in_block_mode(monkeypatch):
    pytest.importorskip("main")
    import main
    d = decision("price 1% below VWAP")
    d.snapshot, d.rationale_mismatch = {"price": 10.0, "vwap": 10.2, "vs_vwap": -0.0196}, "rationale says -1.00% vs VWAP, snapshot has +1.90%"
    extra = main.buy_extra("hot_bar", d)
    assert extra["rationale"] == "price 1% below VWAP" and extra["confidence"] == 0.73
    assert extra["ctx"]["vs_vwap"] == -0.0196 and extra["rationale_mismatch"] and extra["source"] == "hot_bar"
    monkeypatch.setattr(de, "RATIONALE_CHECK", "log")
    assert main.rationale_blocks_buy("AVAV", d) is False                             # default: observe only
    monkeypatch.setattr(de, "RATIONALE_CHECK", "block")
    assert main.rationale_blocks_buy("AVAV", d) is True
    d.rationale_mismatch = None
    assert main.rationale_blocks_buy("AVAV", d) is False


def test_every_buy_path_stores_the_context_and_honours_the_block():
    import ast
    from pathlib import Path
    tree = ast.parse((Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8"))
    for name in ("run_loop", "run_mini_loop", "_drain_hot_queue", "_drain_news_signals"):
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
        calls = {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        assert {"buy_extra", "rationale_blocks_buy"} <= calls, name
