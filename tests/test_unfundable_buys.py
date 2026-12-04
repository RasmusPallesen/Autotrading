"""
Don't pay for Claude calls that cannot lead to a trade.

With the account fully invested (buying power $0.38) every decision about an unheld symbol ended in
HOLD, and the first sweep of the trading agent on the subscription used 25 calls, ~125,000 tokens,
for nothing. The rule: skip an UNHELD symbol when there is no money to buy it and no way to free
any. Money is only freed by portfolio rotation (sell the weakest holding), which
execute_opportunity_sell does only in the regular session and only at max_open_positions.

The funds test mirrors RiskManager.check (max(cash, buying_power) vs the $10 minimum trade), so the
filter must never skip anything the risk manager would have approved.
"""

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

BROKE = {"equity": 166.41, "cash": 0.38, "buying_power": 0.38}
FUNDED = {"equity": 166.41, "cash": 100.0, "buying_power": 100.0}


@pytest.fixture(autouse=True)
def fresh_evaluation_clock():
    main._last_evaluated.clear()          # the hot path now skips symbols evaluated in the last few minutes
    yield
    main._last_evaluated.clear()


def held(*symbols):
    return {s: {"symbol": s} for s in symbols}


@pytest.fixture
def closed(monkeypatch):
    monkeypatch.setattr(main, "is_market_open", lambda: False)


@pytest.fixture
def open_market(monkeypatch):
    monkeypatch.setattr(main, "is_market_open", lambda: True)


@pytest.fixture(autouse=True)
def five_max_positions(monkeypatch):
    monkeypatch.setattr(main.config.risk, "max_open_positions", 5)


# ── the rule ─────────────────────────────────────────────────────────────────

def test_unheld_symbol_without_funds_is_skipped_when_market_is_closed(closed):
    assert main.buy_is_unfundable("NEW", BROKE, held("A", "B")) is True


def test_held_symbols_are_never_skipped(closed):
    assert main.buy_is_unfundable("A", BROKE, held("A", "B")) is False   # the model may want to SELL it


def test_funded_account_is_never_filtered(closed):
    assert main.buy_is_unfundable("NEW", FUNDED, {}) is False


@pytest.mark.parametrize("cash,bp,expected", [
    (0.0, 9.99, True), (9.99, 0.0, True), (0.0, 10.0, False), (10.0, 0.0, False),
    (0.0, 50.0, False), (20.0, 0.0, False), (None, None, True), (0.0, 0.0, True),
])
def test_funds_threshold_mirrors_the_risk_manager(closed, cash, bp, expected):
    pf = {"equity": 166.41, "cash": cash, "buying_power": bp}
    assert main.buy_is_unfundable("NEW", pf, {}) is expected


def test_missing_keys_count_as_no_money(closed):
    assert main.buy_is_unfundable("NEW", {}, {}) is True


def test_rotation_possible_in_regular_hours_at_max_positions(open_market):
    five = held("A", "B", "C", "D", "E")
    assert main.buy_is_unfundable("NEW", BROKE, five) is False          # a strong buy may rotate the weakest out


def test_no_rotation_in_regular_hours_below_max_positions(open_market):
    three = held("A", "B", "C")
    assert main.buy_is_unfundable("NEW", BROKE, three) is True          # not at max: nothing can be rotated


def test_no_rotation_outside_regular_hours_even_at_max_positions(closed):
    five = held("A", "B", "C", "D", "E")
    assert main.buy_is_unfundable("NEW", BROKE, five) is True           # sells of holdings are not allowed now


def test_never_skips_what_risk_manager_would_approve(closed):
    """Property: whenever cash or buying power >= $10 (risk's own funds test) nothing is filtered."""
    for cash in (0, 5, 9.99, 10, 11, 100):
        for bp in (0, 5, 9.99, 10, 11, 100):
            pf = {"cash": cash, "buying_power": bp}
            if max(cash, bp) >= 10:
                assert main.buy_is_unfundable("X", pf, {}) is False


# ── sweep filter ─────────────────────────────────────────────────────────────

def test_sweep_filter_keeps_held_and_drops_the_rest(closed):
    snaps = [SimpleNamespace(symbol=s) for s in ("A", "B", "NEW1", "NEW2")]
    kept, skipped = main.drop_unfundable_buys(snaps, BROKE, held("A", "B"))
    assert [s.symbol for s in kept] == ["A", "B"]
    assert skipped == ["NEW1", "NEW2"]


def test_sweep_filter_keeps_everything_when_funded(closed):
    snaps = [SimpleNamespace(symbol=s) for s in ("A", "NEW1")]
    kept, skipped = main.drop_unfundable_buys(snaps, FUNDED, held("A"))
    assert len(kept) == 2 and skipped == []


def test_run_loop_applies_the_filter_before_asking_claude():
    tree = ast.parse((Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8"))
    run_loop = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_loop")
    line = {}
    for n in ast.walk(run_loop):
        if isinstance(n, ast.Call):
            f = n.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
            if name in ("drop_unfundable_buys", "decide_batch"):
                line.setdefault(name, n.lineno)
    assert set(line) == {"drop_unfundable_buys", "decide_batch"}
    assert line["drop_unfundable_buys"] < line["decide_batch"]


# ── hot queue ────────────────────────────────────────────────────────────────

def _bars(n=60):
    rng = np.random.default_rng(7)
    close = 10.0 * np.exp(np.cumsum(rng.normal(0.0012, 0.0015, n)))
    idx = pd.date_range("2026-12-02 14:30", periods=n, freq="1min", tz="UTC")
    return pd.DataFrame({"open": np.r_[10.0, close[:-1]], "high": close * 1.001, "low": close * 0.999,
                         "close": close, "volume": np.full(n, 5000.0)}, index=idx)


class Stream:
    def __init__(self, n):
        self.hot_queue = queue.Queue()
        now = datetime.now(timezone.utc)
        for i in range(n):
            self.hot_queue.put((f"S{i}", {"timestamp": now - timedelta(seconds=1), "open": 10.0, "close": 10.1}))
        self._df = _bars()

    def get_bars_df(self, symbol):
        return self._df


class Engine:
    calls = 0

    def decide(self, *a, **k):
        self.calls += 1
        return SimpleNamespace(action="HOLD", confidence=0.3, urgency="LOW")


class Fetcher:
    def __init__(self, portfolio, positions=()):
        self._pf, self._pos = portfolio, list(positions)
        self.bar_requests = 0

    def get_account(self):
        return dict(self._pf)

    def get_positions(self):
        return list(self._pos)

    def get_bars(self, *a, **k):
        self.bar_requests += 1
        return {}

    def get_premarket_move(self, symbol):
        return 0.0     # only reached when the test happens to run pre-market


def test_hot_queue_makes_no_claude_call_for_unfundable_symbols(closed):
    stream, engine = Stream(4), Engine()
    main._drain_hot_queue(stream, Fetcher(BROKE), engine, None, None, None, None, None, max_per_tick=2)
    assert engine.calls == 0
    assert stream.hot_queue.qsize() == 0          # drained: skipped events are cheap and cost no budget


def test_hot_queue_still_evaluates_when_funded(closed):
    stream, engine = Stream(4), Engine()
    main._drain_hot_queue(stream, Fetcher(FUNDED), engine, None, None, None, None, None, max_per_tick=2)
    assert engine.calls == 2


def test_hot_queue_still_evaluates_held_symbols_without_funds(closed):
    stream, engine = Stream(1), Engine()
    pos = [{"symbol": "S0", "qty": 1, "market_value": 10.0, "avg_entry_price": 10.0,
            "current_price": 10.1, "unrealized_plpc": 0.01, "unrealized_pl": 0.1}]
    main._drain_hot_queue(stream, Fetcher(BROKE, pos), engine, None, None, None, None, None, max_per_tick=2)
    assert engine.calls == 1


# ── news hot path ────────────────────────────────────────────────────────────

class NewsStore:
    def get_signals_since(self, since):
        return [{"symbol": "NEWS", "conviction": 0.9, "sentiment": "BULLISH", "signal_type": "NEWS_SENTIMENT",
                 "catalyst_type": "FDA_EVENT"}]

    def get_signal(self, symbol):
        return None


def _run_news(portfolio):
    main._last_news_drain = 0.0
    main._last_evaluated.clear()
    fetcher, engine = Fetcher(portfolio), Engine()
    main._drain_news_signals(NewsStore(), fetcher, engine, None, None, None, None)
    return fetcher, engine


def test_news_hot_path_skips_unfundable_symbol_before_fetching_anything(closed):
    fetcher, engine = _run_news(BROKE)
    assert engine.calls == 0
    assert fetcher.bar_requests == 0              # never even got as far as market data


def test_news_hot_path_proceeds_when_funded(closed):
    fetcher, engine = _run_news(FUNDED)
    assert fetcher.bar_requests == 1              # control: the guard is the only thing that stopped it above


def test_news_hot_path_skips_bearish_signal_on_unheld_symbol(closed):
    class BearishStore(NewsStore):
        def get_signals_since(self, since):
            return [{"symbol": "NEWS", "conviction": 0.9, "sentiment": "BEARISH",
                     "signal_type": "FUNDAMENTAL", "catalyst_type": None}]

    main._last_news_drain = 0.0
    main._last_evaluated.clear()
    fetcher, engine = Fetcher(FUNDED), Engine()
    main._drain_news_signals(BearishStore(), fetcher, engine, None, None, None, None)
    assert engine.calls == 0 and fetcher.bar_requests == 0
