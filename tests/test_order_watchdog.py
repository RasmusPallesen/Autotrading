"""16 Dec 2026: CRSP, LLY, LMT, QCOM and RYTM were approved by the risk manager at 09:02 and 09:19 ET and never
became orders (approved_not_executed; KTOS and TSM the same way on 11 Dec). Every approved BUY is now followed
risk_approved -> order_submitted -> order_confirmed, and a watchdog logs an ERROR for an approval without an order."""
import logging
import os
import threading
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

from execution.order_tracker import ApprovalTracker, start_watchdog


class Clock:
    def __init__(self, t=1_000.0):
        self.t = t

    def __call__(self):
        return self.t


# ── the watchdog ─────────────────────────────────────────────────────────────

def test_approved_signal_without_order_is_logged_as_error_after_60s(caplog):
    clock = Clock()
    tr = ApprovalTracker(clock=clock)
    with caplog.at_level(logging.INFO):
        tr.approved("LLY", "watchlist", 17.02)
    assert "risk_approved LLY" in caplog.text

    clock.t += 30                                  # first watchdog pass: still within the deadline
    assert tr.check() == [] and "LLY" in tr.pending()

    clock.t += 31                                  # 61 s after approval, still no order
    with caplog.at_level(logging.ERROR):
        reported = tr.check()
    assert [e["symbol"] for e in reported] == ["LLY"]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    msg = errors[0].getMessage()
    assert "[WATCHDOG]" in msg and "LLY" in msg and "no order 61s after risk approval" in msg
    assert "last stage: risk_approved" in msg
    assert tr.pending() == {}                      # reported once, not on every pass
    assert tr.check() == []
    journal = tr.drain_journal()
    assert journal[0]["symbol"] == "LLY" and journal[0]["reason"].startswith("watchdog: no order")


def test_submitted_and_confirmed_order_is_not_reported(caplog):
    clock = Clock()
    status = {"o-1": "accepted"}
    tr = ApprovalTracker(clock=clock, status_lookup=status.get)
    with caplog.at_level(logging.INFO):
        tr.approved("RTX", "watchlist", 17.12)
        clock.t += 2
        tr.submitted("RTX", "o-1")
        clock.t += 60
        assert tr.check() == []
        status["o-1"] = "filled"
        clock.t += 30
        assert tr.check() == []
    text = caplog.text
    assert text.index("risk_approved RTX") < text.index("order_submitted RTX | order_id=o-1") \
        < text.index("order_confirmed RTX | order_id=o-1")
    assert "order_filled RTX" in text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert tr.pending() == {} and tr.drain_journal() == []


def test_order_cancelled_by_broker_is_an_error(caplog):
    clock = Clock()
    tr = ApprovalTracker(clock=clock, status_lookup=lambda oid: "rejected")
    tr.approved("QCOM", "hot_bar", 16.97)
    tr.submitted("QCOM", "o-9")
    with caplog.at_level(logging.ERROR):
        assert [e["symbol"] for e in tr.check()] == ["QCOM"]
    assert "ended as 'rejected'" in caplog.text


def test_unconfirmed_order_is_an_error_after_the_confirm_deadline(caplog):
    clock = Clock()
    tr = ApprovalTracker(clock=clock, confirm_timeout=300, status_lookup=lambda oid: None)
    tr.approved("CRSP", "mini", 17.0)
    tr.submitted("CRSP", "o-2")
    clock.t += 200
    assert tr.check() == []
    clock.t += 101
    with caplog.at_level(logging.ERROR):
        assert tr.check()
    assert "not confirmed by Alpaca" in caplog.text


def test_known_reason_is_a_warning_and_journalled_not_a_watchdog_error(caplog):
    clock = Clock()
    tr = ApprovalTracker(clock=clock)
    tr.approved("LMT", "watchlist", 17.02)
    with caplog.at_level(logging.WARNING):
        tr.not_executed("LMT", "chase guard")
    clock.t += 120
    assert tr.check() == []
    assert "approved BUY LMT not executed" in caplog.text and "chase guard" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert tr.drain_journal()[0]["reason"] == "chase guard"
    tr.approved("LMT", "watchlist", 17.02)
    tr.not_executed("LMT", "buy guard", journal=False)        # the guard journals itself
    assert tr.drain_journal() == []


def test_watchdog_thread_runs_check_on_its_interval():
    calls = threading.Event()

    class T:
        timeout = 60

        def check(self):
            calls.set()
    t = start_watchdog(T(), interval=0.01)
    try:
        assert calls.wait(2.0)
    finally:
        t.stop_event.set()


# ── wiring in main.py ────────────────────────────────────────────────────────

main = pytest.importorskip("main")


class FakeStore:
    def __init__(self):
        self.rows = []

    def log_decision(self, **kw):
        self.rows.append(kw)


@pytest.fixture
def tracker(monkeypatch):
    clock = Clock()
    tr = ApprovalTracker(clock=clock)
    monkeypatch.setattr(main, "_tracker", tr)
    return tr, clock


def test_executor_qty0_is_journalled_with_its_reason(tracker, caplog):
    tr, _ = tracker

    class Exec:
        last_skip_reason = None

        def buy(self, **kw):
            self.last_skip_reason = "extended hours: one share ($1000.00) costs more than the position ($17.02)"
            return None
    main.track_approved("LLY", "watchlist", 17.02)
    with caplog.at_level(logging.WARNING):
        assert main.submit_tracked_buy(Exec(), "LLY", 17.02, 900.0, 1100.0, True, 1000.0, 1000.0) is None
    store = FakeStore()
    assert main.flush_order_journal(store) == 1
    row = store.rows[0]
    assert row["approved"] is False and row["action"] == "BUY"
    assert row["approval_reason"].startswith("not executed: extended hours: one share ($1000.00)")
    assert tr.pending() == {}


def test_submitted_order_moves_to_order_submitted(tracker):
    tr, _ = tracker

    class Exec:
        def buy(self, **kw):
            return {"order_id": "abc", "symbol": "RTX"}
    main.track_approved("RTX", "watchlist", 17.0)
    main.submit_tracked_buy(Exec(), "RTX", 17.0, 190.0, 210.0, False, None, 196.0)
    assert tr.pending()["RTX"]["stage"] == "order_submitted" and tr.pending()["RTX"]["order_id"] == "abc"


def test_alpaca_error_is_journalled(tracker):
    tr, _ = tracker
    err = SimpleNamespace(is_pdt=False, code=40310000, message="insufficient buying power")
    main.track_approved("RYTM", "news_hot", 25.5)
    main.submit_tracked_buy(SimpleNamespace(buy=lambda **kw: err), "RYTM", 25.5, 80.0, 110.0, False, None, 95.0)
    assert "code=40310000" in tr.drain_journal()[0]["reason"]


# ── root cause: no fractional pre-market, so the risk manager must refuse a share it cannot buy ──

def test_fractional_check_is_off_outside_the_regular_session(monkeypatch):
    ex = SimpleNamespace(is_fractionable=lambda s: True)
    check = main.session_fractionable_checker(ex)
    monkeypatch.setattr(main, "is_extended_hours", lambda: True)
    assert check("LLY") is False
    monkeypatch.setattr(main, "is_extended_hours", lambda: False)
    assert check("LLY") is True


def test_premarket_buy_above_the_position_size_is_refused_by_risk(monkeypatch):
    """LLY pre-market: $17 position, one share ~$1000. Before: approved, qty=0, no order. Now: refused with a reason."""
    from risk.risk_manager import RiskManager
    import config
    risk = RiskManager(config.risk)
    risk.allow_fractional = True
    risk.set_fractionable_checker(main.session_fractionable_checker(SimpleNamespace(is_fractionable=lambda s: True)))
    dec = SimpleNamespace(symbol="LLY", action="BUY", confidence=0.77, urgency="MEDIUM",
                          suggested_position_pct=0.10, rationale="r")
    portfolio = {"equity": 171.0, "cash": 171.0, "buying_power": 171.0}
    risk.reset_daily(171.0)

    monkeypatch.setattr(main, "is_extended_hours", lambda: True)
    pre = risk.check(decision=dec, portfolio=portfolio, positions=[], min_confidence=0.6, atr=None, current_price=1000.0)
    assert pre.approved is False and "whole share" in pre.reason

    monkeypatch.setattr(main, "is_extended_hours", lambda: False)
    regular = risk.check(decision=dec, portfolio=portfolio, positions=[], min_confidence=0.6, atr=None, current_price=1000.0)
    assert regular.approved is True                # regular session: fractional order, as before


def test_every_approved_buy_path_is_tracked():
    """All four paths that execute an approved BUY register it and submit through the tracker."""
    import inspect
    for fn in (main.run_loop, main.run_mini_loop, main._drain_hot_queue, main._drain_news_signals):
        src = inspect.getsource(fn)
        assert "track_approved(" in src, fn.__name__
        assert "submit_tracked_buy(" in src, fn.__name__
        assert "executor.buy(" not in src, fn.__name__
