"""NIO 8 Dec: sold by the mini loop at -0.59 % while research was BULLISH 0.65; it then rose +2.9 %. "Mini-exit" is the model
answering SELL (no price threshold), so with an active bullish thesis a SELL must be confirmed by the model's next evaluation."""
import ast
import os
import queue
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import numpy as np
import pandas as pd
import pytest

main = pytest.importorskip("main")

BULL = {"sentiment": "BULLISH", "conviction": 0.65}
POS = {"symbol": "NIO", "qty": 4, "unrealized_plpc": -0.0059, "market_value": 9.1}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    main._sell_confirm.clear(); main._last_evaluated.clear(); main._recent_sells.clear()
    t = {"now": 1_000_000.0}
    monkeypatch.setattr(main.time, "time", lambda: t["now"])
    yield t
    main._sell_confirm.clear(); main._last_evaluated.clear(); main._recent_sells.clear()


# ── the rule ─────────────────────────────────────────────────────────────────

def test_first_sell_is_delayed_and_a_second_one_confirms(clean, caplog):
    import logging
    with caplog.at_level(logging.INFO):
        assert main.sell_needs_confirmation("NIO", POS, BULL, "mini") is True
    assert "mini-exit delayed: active bullish conviction 0.65" in caplog.text
    clean["now"] += 180                                                        # next mini evaluation, 3 min later
    assert main.sell_needs_confirmation("NIO", POS, BULL, "mini") is False     # confirmed: sell now


def test_a_hold_in_between_cancels_the_pending_sale(clean):
    assert main.sell_needs_confirmation("NIO", POS, BULL, "mini") is True
    main.note_decision("NIO", "HOLD")
    clean["now"] += 180
    assert main.sell_needs_confirmation("NIO", POS, BULL, "mini") is True      # starts over


def test_a_late_second_sell_starts_over(clean):
    assert main.sell_needs_confirmation("NIO", POS, BULL, "mini") is True
    clean["now"] += main.SELL_CONFIRM_WINDOW + 1
    assert main.sell_needs_confirmation("NIO", POS, BULL, "mini") is True


@pytest.mark.parametrize("signal", [None, {}, {"sentiment": "BEARISH", "conviction": 0.9}, {"sentiment": "BULLISH", "conviction": 0.59},
                                    {"sentiment": "NEUTRAL", "conviction": 0.8}])
def test_unchanged_behaviour_without_an_active_bullish_thesis(signal):
    assert main.sell_needs_confirmation("NIO", POS, signal, "mini") is False


def test_losses_news_and_switch_off_are_never_delayed(monkeypatch):
    assert main.sell_needs_confirmation("NIO", {**POS, "unrealized_plpc": -0.031}, BULL, "mini") is False
    assert main.sell_needs_confirmation("NIO", POS, BULL, "news_hot") is False
    monkeypatch.setattr(main, "SELL_CONFIRM_CONVICTION", 0.0)
    assert main.sell_needs_confirmation("NIO", POS, BULL, "mini") is False


def test_symbols_are_tracked_separately(clean):
    assert main.sell_needs_confirmation("NIO", POS, BULL, "mini") is True
    assert main.sell_needs_confirmation("PLUG", POS, BULL, "mini") is True
    clean["now"] += 120
    assert main.sell_needs_confirmation("NIO", POS, BULL, "hot_bar") is False  # a confirming SELL may come from another path


# ── wiring ───────────────────────────────────────────────────────────────────

def test_every_model_sell_path_uses_the_confirmation_and_resets_on_other_answers():
    tree = ast.parse((Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8"))
    for name in ("run_loop", "run_mini_loop", "_drain_hot_queue"):
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
        calls = {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        assert {"sell_needs_confirmation", "note_decision"} <= calls, name
    stops = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_check_software_stops")
    assert "sell_needs_confirmation" not in {c.func.id for c in ast.walk(stops) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}


# ── through the hot path, end to end ─────────────────────────────────────────

def bars(n=60):
    rng = np.random.default_rng(7)
    close = 10.0 * np.exp(np.cumsum(rng.normal(0.0012, 0.0015, n)))
    idx = pd.date_range("2026-12-08 14:30", periods=n, freq="1min", tz="UTC")
    return pd.DataFrame({"open": np.r_[10.0, close[:-1]], "high": close * 1.001, "low": close * 0.999, "close": close,
                         "volume": np.full(n, 5000.0)}, index=idx)


class Stream:
    def __init__(self):
        self.hot_queue = queue.Queue()
        self.hot_queue.put(("NIO", {"timestamp": datetime.now(timezone.utc) - timedelta(seconds=1), "open": 10.0, "close": 10.1}))

    def get_bars_df(self, symbol):
        return bars()


class Engine:
    def decide(self, *a, **k):
        return SimpleNamespace(symbol="NIO", action="SELL", confidence=0.8, urgency="MEDIUM", rationale="r", sector="GENERAL",
                               suggested_position_pct=0.1, suggested_stop_loss_pct=0.05, suggested_take_profit_pct=0.15)


class Fetcher:
    def get_account(self):
        return {"equity": 170.0, "cash": 0.0, "buying_power": 0.0}

    def get_positions(self):
        return [{"symbol": "NIO", "qty": 4, "market_value": 9.1, "avg_entry_price": 2.287, "current_price": 2.2735,
                 "unrealized_plpc": -0.0059, "unrealized_pl": -0.05}]

    def get_latest_price(self, s):
        return 2.2735


class Executor:
    is_pdt_blocked = False

    def __init__(self):
        self.sells = 0

    def sell(self, *a, **k):
        self.sells += 1
        return {"order_id": "s1"}


class Store:
    def get_symbol_history(self, *a, **k):
        return {"entry_ts": None}

    def log_execution(self, *a, **k):
        pass

    def bought_today(self, s):
        return False


class Research:
    def get_signal(self, s):
        return dict(BULL)


def test_hot_path_needs_two_sells(monkeypatch, clean):
    from risk.risk_manager import RiskManager
    monkeypatch.setattr(main, "is_market_open", lambda: True)
    monkeypatch.setattr(main, "is_extended_hours", lambda: False)
    monkeypatch.delenv("LLM_BACKEND_TRADING", raising=False)
    ex, risk = Executor(), RiskManager(main.config.risk)
    main._drain_hot_queue(Stream(), Fetcher(), Engine(), ex, risk, Store(), Research(), None, max_per_tick=1)
    assert ex.sells == 0 and "NIO" in main._sell_confirm
    clean["now"] += main.HOT_MIN_GAP_HELD + 1
    main._drain_hot_queue(Stream(), Fetcher(), Engine(), ex, risk, Store(), Research(), None, max_per_tick=1)
    assert ex.sells == 1
