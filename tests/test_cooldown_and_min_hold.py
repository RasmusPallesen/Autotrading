"""ANT 4 Dec: sold 10:43, bought again 12:12 (89 min later, so outside the 60-minute cooldown) and sold 12:15 at 0.0%.
The cooldown itself worked; what was missing is its survival across restarts and broker-side exits, a log line with the
time left, and a minimum hold before a MODEL-driven sale."""
import logging
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

main = pytest.importorskip("main")
ET = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    main._recent_sells.clear(); main._recent_stopouts.clear()
    monkeypatch.setattr(main, "_broker_sells_checked", 0.0)
    yield
    main._recent_sells.clear(); main._recent_stopouts.clear()


def at(h, m, s=0):
    return datetime(2026, 12, 4, h, m, s, tzinfo=ET).timestamp()


def clock(monkeypatch, t):
    monkeypatch.setattr(main.time, "time", lambda: t)


# ── the cooldown windows ─────────────────────────────────────────────────────

def test_sell_at_10_00_blocks_until_11_00_and_not_after(monkeypatch):
    main._recent_sells["X"] = at(10, 0)
    for t, blocked in ((at(10, 30), True), (at(10, 59, 59), True), (at(11, 0, 1), False), (at(11, 30), False)):
        clock(monkeypatch, t)
        assert main._in_reentry_cooldown("X") is blocked


def test_the_4_dec_ant_rebuy_was_outside_the_window(monkeypatch):
    main._recent_sells["ANT"] = at(10, 43)
    clock(monkeypatch, at(12, 12))
    assert (at(12, 12) - at(10, 43)) == 89 * 60 > main.MODEL_SELL_COOLDOWN
    assert main._in_reentry_cooldown("ANT") is False                  # allowed by design: 5,340 s have passed


def test_both_trackers_count_and_the_longer_remaining_time_is_reported(monkeypatch):
    clock(monkeypatch, at(11, 0))
    main._recent_stopouts["X"] = at(10, 50)        # 30-minute tracker: 20 min left
    main._recent_sells["X"] = at(10, 30)           # 60-minute tracker: 30 min left
    assert main.cooldown_remaining("X") == (1800, "MODEL_SELL_COOLDOWN")
    main._recent_sells.clear()
    assert main.cooldown_remaining("X") == (1200, "REENTRY_COOLDOWN")


def test_blocked_buy_logs_the_time_left_for_every_source(monkeypatch, caplog):
    clock(monkeypatch, at(10, 30))
    main._recent_sells["X"] = at(10, 0)
    with caplog.at_level(logging.INFO):
        for tag in ("[SWEEP]", "[MINI]", "[HOT PATH]", "[NEWS HOT]"):
            assert main.buy_blocked_by_cooldown("X", None, tag) is True
    assert caplog.text.count("MODEL_SELL_COOLDOWN active for X, 1800s remaining") == 4
    assert main.buy_blocked_by_cooldown("Y", None, "[SWEEP]") is False


def test_every_buy_path_and_every_sell_path_use_the_helpers():
    import ast
    from pathlib import Path
    tree = ast.parse((Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8"))

    def calls_in(name):
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
        return {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}

    for buyer in ("run_loop", "run_mini_loop", "_drain_hot_queue", "_drain_news_signals"):
        assert "buy_blocked_by_cooldown" in calls_in(buyer), buyer           # every buy source checks both cooldowns
    for seller in ("run_loop", "run_mini_loop", "_drain_hot_queue", "_drain_news_signals", "execute_opportunity_sell"):
        assert "_mark_sold" in calls_in(seller), seller                      # every sell kind starts the 60-minute cooldown
    for seller in ("run_loop", "run_mini_loop", "_drain_hot_queue", "execute_opportunity_sell"):
        assert "model_sell_too_early" in calls_in(seller), seller            # news_hot is deliberately exempt


# ── survives a restart and sees broker-side exits ───────────────────────────

class Exec:
    def __init__(self, fills):
        self.fills = fills

    def recent_sell_fills(self, within):
        return dict(self.fills)


def test_broker_fills_feed_the_tracker(monkeypatch):
    clock(monkeypatch, at(11, 0))
    main.refresh_recent_sells(Exec({"STOPPED": at(10, 40)}), force=True)
    assert main.cooldown_remaining("STOPPED") == (2400, "MODEL_SELL_COOLDOWN")        # a broker bracket stop counts too


def test_broker_lookup_is_rate_limited_and_failures_are_harmless(monkeypatch):
    clock(monkeypatch, at(11, 0))
    calls = []

    class Counting(Exec):
        def recent_sell_fills(self, within):
            calls.append(1)
            return {}
    ex = Counting({})
    main.refresh_recent_sells(ex); main.refresh_recent_sells(ex)
    assert len(calls) == 1

    class Broken(Exec):
        def recent_sell_fills(self, within):
            raise RuntimeError("api down")
    main.refresh_recent_sells(Broken({}), force=True)                                  # no exception


def test_restart_rebuilds_the_tracker_from_executions_and_the_broker(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from storage import trade_store as ts
    monkeypatch.setattr(ts, "DB_PATH", tmp_path / "t" / "trades.db")
    store = ts.TradeStore()
    store.log_execution("o1", "ANT", "SELL", notional=100.0)
    store.log_execution("o2", "OLD", "SELL", notional=10.0)
    # make OLD two hours old
    store._execute("UPDATE executions SET ts = %s WHERE order_id = %s", ((datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(), "o2"))
    main.seed_recent_sells(store, Exec({"BRACKET": datetime.now(timezone.utc).timestamp() - 600}))
    assert "ANT" in main._recent_sells and "BRACKET" in main._recent_sells and "OLD" not in main._recent_sells
    assert main.cooldown_remaining("ANT")[1] == "MODEL_SELL_COOLDOWN"


# ── minimum hold before a model-driven sale ──────────────────────────────────

class Store:
    def __init__(self, entry_ts):
        self.entry_ts = entry_ts

    def get_symbol_history(self, symbol, held=False):
        return {"entry_ts": self.entry_ts}


def pos(plpc=0.0):
    return {"symbol": "ANT", "unrealized_plpc": plpc}


def minutes_ago(m):
    return (datetime.now(timezone.utc) - timedelta(minutes=m)).isoformat()


def test_a_sale_three_minutes_after_the_buy_is_ignored():
    assert main.model_sell_too_early("ANT", pos(0.0), Store(minutes_ago(3)), "mini") is True      # the 12:12 -> 12:15 round trip


def test_later_sales_losses_news_and_switch_off_are_not_blocked(monkeypatch):
    assert main.model_sell_too_early("ANT", pos(0.0), Store(minutes_ago(31)), "mini") is False
    assert main.model_sell_too_early("ANT", pos(-0.031), Store(minutes_ago(3)), "mini") is False   # cut a real loss at once
    assert main.model_sell_too_early("ANT", pos(0.0), Store(minutes_ago(3)), "news_hot") is False  # bad news is actionable
    assert main.model_sell_too_early("ANT", pos(0.0), Store(None), "mini") is False                 # unknown entry: do not block
    monkeypatch.setattr(main, "MIN_HOLD_BEFORE_MODEL_SELL", 0)
    assert main.model_sell_too_early("ANT", pos(0.0), Store(minutes_ago(3)), "mini") is False


def test_a_failing_history_lookup_never_blocks_a_sale():
    class Broken:
        def get_symbol_history(self, *a, **k):
            raise RuntimeError("db down")
    assert main.model_sell_too_early("ANT", pos(0.0), Broken(), "mini") is False
