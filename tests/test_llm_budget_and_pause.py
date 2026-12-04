"""4 Dec: 1,202 trading calls / 4.56 M tokens, CLI usage limit around 13:00 ET, 396 failed calls. The agent now
spends a daily budget in priority order, skips work while the CLI is paused, and never evaluates the same symbol
every minute. Stops do not depend on the model."""
import ast
import os
import queue
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import numpy as np
import pandas as pd
import pytest

main = pytest.importorskip("main")
from common import token_budget as tb

ET = ZoneInfo("America/New_York")


# ── budget modes ─────────────────────────────────────────────────────────────

def budget(used, total=1000, ttl=60.0, clock=None):
    box = {"used": used}
    b = tb.TokenBudget(lambda since: box["used"], budget=total, ttl=ttl, clock=clock or (lambda: 0.0))
    return b, box


@pytest.mark.parametrize("used,mode", [(0, "normal"), (699, "normal"), (700, "conserve"), (999, "conserve"),
                                       (1000, "held_only"), (1199, "held_only"), (1200, "stop")])
def test_modes(used, mode):
    assert budget(used)[0].mode() == mode


def test_priorities_by_mode():
    b, box = budget(0)
    assert b.allows(False, "hot") and b.allows(True, "hot")
    box["used"] = 800; b._cache = (0.0, 0, None)
    assert not b.allows(False, "hot") and not b.allows(False, "sweep")          # unheld scans are the first to go
    assert b.allows(True, "hot") and b.allows(False, "news_hot")                 # held positions and news stay
    box["used"] = 1100; b._cache = (0.0, 0, None)
    assert b.allows(True, "mini") and not b.allows(False, "news_hot")
    box["used"] = 1300; b._cache = (0.0, 0, None)
    assert not b.allows(True, "mini") and not b.allows(False, "hot")


def test_usage_is_cached_and_a_failing_read_never_blocks_trading():
    calls = []
    now = {"t": 0.0}
    b = tb.TokenBudget(lambda s: calls.append(1) or 100, budget=1000, ttl=60, clock=lambda: now["t"])
    b.mode(); b.mode(); b.mode()
    assert len(calls) == 1
    now["t"] = 61; b.mode()
    assert len(calls) == 2

    def boom(since):
        raise RuntimeError("db down")
    assert tb.TokenBudget(boom, budget=1000).mode() == "normal"


def test_budget_counts_since_midnight_eastern():
    start = tb.et_midnight_utc(datetime(2026, 12, 4, 15, 30, tzinfo=ET))
    assert start == datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc)             # 00:00 EST = 05:00 UTC
    assert tb.et_midnight_utc(datetime(2026, 7, 1, 1, 0, tzinfo=ET)) == datetime(2026, 7, 1, 4, 0, tzinfo=timezone.utc)


def test_counter_reads_the_usage_table(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from storage import trade_store as ts
    monkeypatch.setattr(ts, "DB_PATH", tmp_path / "t" / "trades.db")
    store = ts.TradeStore()
    usage = lambda n: SimpleNamespace(input_tokens=n, output_tokens=10, cache_creation_input_tokens=0, cache_read_input_tokens=0)
    store.log_api_usage("trading", "sub:claude-haiku-4-5", usage(1000))
    store.log_api_usage("trading", "sub:claude-haiku-4-5", usage(500))
    store.log_api_usage("research", "sub:claude-sonnet-4-6", usage(9999))
    count = tb.trade_store_counter(store, "trading")
    assert count(datetime.now(timezone.utc) - timedelta(days=2)) == 1520          # only the trading agent's tokens
    assert count(datetime.now(timezone.utc) + timedelta(days=2)) == 0


# ── gate and pause ───────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def clean(monkeypatch):
    main._last_evaluated.clear()
    monkeypatch.setattr(main, "_budget", None)
    monkeypatch.setattr(main, "_pause_logged_at", 0.0)
    yield
    main._last_evaluated.clear()


def test_gate_is_open_by_default(monkeypatch):
    monkeypatch.delenv("LLM_BACKEND_TRADING", raising=False)
    assert main.llm_gate("X", False) is True


def test_cli_pause_closes_the_gate_only_for_the_pure_subscription_backend(monkeypatch):
    monkeypatch.setattr("llm.cli_pause_reason", lambda: "rate limit / usage limit")
    monkeypatch.setenv("LLM_BACKEND_TRADING", "cli")
    assert main.llm_gate("X", True) is False and main.llm_paused() == "rate limit / usage limit"
    monkeypatch.setenv("LLM_BACKEND_TRADING", "hybrid")                           # falls back to the API by itself
    assert main.llm_gate("X", True) is True


def test_budget_closes_the_gate_by_priority(monkeypatch):
    monkeypatch.delenv("LLM_BACKEND_TRADING", raising=False)
    b, box = budget(800)
    monkeypatch.setattr(main, "_budget", b)
    assert main.llm_gate("X", False, "hot") is False and main.llm_gate("X", True, "hot") is True


# ── hot path ─────────────────────────────────────────────────────────────────

def bars(n=60):
    rng = np.random.default_rng(7)
    close = 10.0 * np.exp(np.cumsum(rng.normal(0.0012, 0.0015, n)))
    idx = pd.date_range("2026-12-02 14:30", periods=n, freq="1min", tz="UTC")
    return pd.DataFrame({"open": np.r_[10.0, close[:-1]], "high": close * 1.001, "low": close * 0.999, "close": close,
                         "volume": np.full(n, 5000.0)}, index=idx)


class Stream:
    def __init__(self, symbols):
        self.hot_queue = queue.Queue()
        now = datetime.now(timezone.utc)
        for s in symbols:
            self.hot_queue.put((s, {"timestamp": now - timedelta(seconds=1), "open": 10.0, "close": 10.1}))
        self.df = bars()

    def get_bars_df(self, symbol):
        return self.df


class Engine:
    calls = 0

    def decide(self, *a, **k):
        self.calls += 1
        return SimpleNamespace(action="HOLD", confidence=0.3, urgency="LOW")


class Fetcher:
    def __init__(self, positions=()):
        self.pos = list(positions)

    def get_account(self):
        return {"equity": 200.0, "cash": 100.0, "buying_power": 100.0}

    def get_positions(self):
        return list(self.pos)


def drain(symbols, positions=(), cap=10):
    s, e = Stream(symbols), Engine()
    main._drain_hot_queue(s, Fetcher(positions), e, None, None, None, None, None, max_per_tick=cap)
    return e.calls


def held(sym):
    return {"symbol": sym, "qty": 1, "market_value": 10.0, "avg_entry_price": 10.0, "current_price": 10.1,
            "unrealized_plpc": 0.01, "unrealized_pl": 0.1}


def test_same_symbol_is_not_evaluated_every_minute():
    assert drain(["AMZN"]) == 1
    assert drain(["AMZN"]) == 0                                    # evaluated moments ago
    main._last_evaluated["AMZN"] = datetime.now().timestamp() - main.HOT_MIN_GAP_NEW - 1
    assert drain(["AMZN"]) == 1


def test_held_symbols_are_re_evaluated_sooner():
    main._last_evaluated["HELD"] = datetime.now().timestamp() - main.HOT_MIN_GAP_HELD - 5
    assert main.HOT_MIN_GAP_HELD < main.HOT_MIN_GAP_NEW
    assert drain(["HELD"], positions=[held("HELD")]) == 1


def test_paused_cli_makes_no_calls_and_fetches_nothing(monkeypatch):
    monkeypatch.setattr("llm.cli_pause_reason", lambda: "rate limit / usage limit")
    monkeypatch.setenv("LLM_BACKEND_TRADING", "cli")
    assert drain(["AMZN", "GOOGL"]) == 0


def test_budget_conserve_skips_unheld_scans_but_keeps_held_positions(monkeypatch):
    monkeypatch.delenv("LLM_BACKEND_TRADING", raising=False)
    monkeypatch.setattr(main, "_budget", budget(800)[0])
    assert drain(["NEW"]) == 0
    assert drain(["OWN"], positions=[held("OWN")]) == 1


# ── stops never depend on the model ──────────────────────────────────────────

def test_stop_monitor_has_no_access_to_the_language_model():
    tree = ast.parse((Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_check_software_stops")
    used = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
    assert not used & {"decide", "decide_batch", "ai_engine", "llm", "LLMClient", "complete", "llm_gate", "_budget"}
    assert [a.arg for a in fn.args.args] == ["data_fetcher", "executor", "risk", "store", "locked_symbols"]
