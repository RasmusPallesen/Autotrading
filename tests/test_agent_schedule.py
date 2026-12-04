"""News window (04-20 ET) and research windows (prep / session / post), calendar handling, cache reuse."""
import asyncio
import importlib
import os
import sys
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

from common import market_schedule as ms

ET = ZoneInfo("America/New_York")
TRADING = ms.DayInfo(True)
EARLY = ms.DayInfo(True, time(9, 30), time(13, 0))
CLOSED = ms.DayInfo(False)


def et(h, m=0, d=3):                     # Thu 3 Dec 2026 unless d is given
    return datetime(2026, 12, d, h, m, tzinfo=ET)


# ── news window ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("h,m,expected", [(3, 59, False), (4, 0, True), (9, 30, True), (19, 59, True), (20, 0, False), (23, 0, False)])
def test_news_window(h, m, expected):
    assert ms.news_window_open(et(h, m), TRADING) is expected


def test_news_never_on_a_non_trading_day():
    assert ms.news_window_open(et(10), CLOSED) is False


def test_news_window_env_override(monkeypatch):
    monkeypatch.setenv("NEWS_WINDOW_START", "06:00")
    monkeypatch.setenv("NEWS_WINDOW_END", "18:00")
    assert not ms.news_window_open(et(5), TRADING) and ms.news_window_open(et(17, 59), TRADING)
    assert not ms.news_window_open(et(18), TRADING)


# ── research phases ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("h,m,prep,post,expected", [
    (7, 29, False, False, "idle"),
    (7, 30, False, False, "prep"),
    (8, 45, False, False, "prep"),          # a late start still preps
    (8, 45, True, False, "idle"),
    (9, 29, True, False, "idle"),
    (9, 30, True, False, "session"),
    (15, 59, True, False, "session"),
    (16, 0, True, False, "idle"),           # waiting for the post-close run
    (16, 29, True, False, "idle"),
    (16, 30, True, False, "post"),
    (16, 30, True, True, "idle"),
    (19, 59, True, False, "post"),
    (20, 0, True, False, "idle"),
    (2, 0, False, False, "idle"),           # the night
])
def test_research_action(h, m, prep, post, expected):
    assert ms.research_action(et(h, m), TRADING, prep, post) == expected


def test_early_close_moves_the_post_run():
    assert ms.research_action(et(12, 59), EARLY, True, False) == "session"
    assert ms.research_action(et(13, 0), EARLY, True, False) == "idle"
    assert ms.research_action(et(13, 29), EARLY, True, False) == "idle"
    assert ms.research_action(et(13, 30), EARLY, True, False) == "post"


def test_research_idle_on_holidays_and_weekends():
    assert ms.research_action(et(10), CLOSED, False, False) == "idle"


def test_schedule_can_be_switched_off(monkeypatch):
    assert ms.schedule_enabled() is True
    monkeypatch.setenv("SCHEDULE_ENABLED", "0")
    assert ms.schedule_enabled() is False


# ── calendar ─────────────────────────────────────────────────────────────────

class Client:
    def __init__(self, days=None, fail=False):
        self.days, self.fail, self.calls = days or [], fail, 0

    def get_calendar(self, req):
        self.calls += 1
        if self.fail:
            raise RuntimeError("api down")
        return self.days


def cal_day(d, o=(9, 30), c=(16, 0)):
    return SimpleNamespace(date=d, open=datetime(d.year, d.month, d.day, *o), close=datetime(d.year, d.month, d.day, *c))


def test_calendar_reads_early_close_and_caches():
    d = date(2026, 11, 27)
    cl = Client([cal_day(d, c=(13, 0))])
    cal = ms.MarketCalendar(cl)
    assert cal.day_info(d) == ms.DayInfo(True, time(9, 30), time(13, 0))
    cal.day_info(d)
    assert cl.calls == 1


def test_calendar_holiday_is_not_a_trading_day():
    assert ms.MarketCalendar(Client([])).day_info(date(2026, 12, 25)).is_trading_day is False


def test_calendar_falls_back_to_weekdays_when_the_api_fails():
    cal = ms.MarketCalendar(Client(fail=True))
    assert cal.day_info(date(2026, 12, 3)).is_trading_day is True      # Thursday
    assert cal.day_info(date(2026, 12, 5)).is_trading_day is False     # Saturday


def test_calendar_retries_only_after_a_pause(monkeypatch):
    cl = Client(fail=True)
    cal = ms.MarketCalendar(cl)
    cal.day_info(date(2026, 12, 3)); cal.day_info(date(2026, 12, 3))
    assert cl.calls == 1


# ── news handler gating ──────────────────────────────────────────────────────

@pytest.fixture
def news_agent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    sys.modules.pop("news_agent", None)
    mod = importlib.import_module("news_agent")
    yield mod
    sys.modules.pop("news_agent", None)


def article(i="1"):
    return SimpleNamespace(id=i, headline="FDA approves drug", summary="", source="x", symbols=["XYZ"], url="",
                           created_at=datetime.now(timezone.utc), content="")


def test_outside_the_window_articles_are_dropped_and_not_marked_seen(news_agent):
    seen = set()
    handler = news_agent._make_news_handler(None, None, None, seen, window_open=lambda: False)
    asyncio.run(handler(article("a1")))
    assert seen == set()                       # still analysable once the window opens


def test_inside_the_window_processing_starts(news_agent):
    seen = set()
    handler = news_agent._make_news_handler(None, None, None, seen, window_open=lambda: True)
    asyncio.run(handler(article("a2")))
    assert "a2" in seen                        # got past the gate (the rest needs live services and is swallowed)


# ── analysis cache ───────────────────────────────────────────────────────────

analyst_mod = pytest.importorskip("research.analyst")


def _analyst(monkeypatch, calls):
    a = analyst_mod.ResearchAnalyst.__new__(analyst_mod.ResearchAnalyst)
    a.model, a._trade_store = "m", None

    class LLM:
        def complete(self, *args, **kw):
            calls.append(1)
            return SimpleNamespace(text='{"overall_sentiment":"BULLISH","conviction":0.8,"summary":"s","key_points":[],'
                                        '"risk_factors":[],"recommended_action":"BUY","sources_used":1,"confidence_explanation":""}')
    a.llm = LLM()
    monkeypatch.setattr(analyst_mod, "_CACHE", {})
    monkeypatch.setattr(analyst_mod, "_save_cache", lambda c: None)
    return a


def news_item(minutes_ago=60):
    return SimpleNamespace(source="news", symbol="X", title="t", summary="s", url="u",
                           published_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))


def test_key_is_just_the_symbol():
    assert analyst_mod._make_key("X", []) == "X" == analyst_mod._make_key("X", [news_item()])


def test_verdict_survives_a_bucket_boundary_but_not_its_max_age(monkeypatch):
    calls = []
    a = _analyst(monkeypatch, calls)
    a.analyse("X", [news_item(300)])
    entry = analyst_mod._CACHE["X"]
    entry["cached_at"] = (datetime.now(timezone.utc) - timedelta(hours=9)).isoformat()      # 9 h old: still fresh
    again = a.analyse("X", [news_item(600)])
    assert len(calls) == 1 and again.from_cache is True
    entry["cached_at"] = (datetime.now(timezone.utc) - timedelta(hours=11)).isoformat()     # 11 h old: expired
    a.analyse("X", [news_item(600)])
    assert len(calls) == 2


def test_new_material_news_still_triggers_a_fresh_analysis(monkeypatch):
    calls = []
    a = _analyst(monkeypatch, calls)
    a.analyse("X", [news_item(120)])
    a.analyse("X", [news_item(120), news_item(-1)])   # published after the cached verdict
    assert len(calls) == 2
