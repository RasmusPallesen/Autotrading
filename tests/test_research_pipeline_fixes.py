"""Research pipeline fixes: cache bypass, signal precedence, DST-aware hours, intraday summary."""
import os
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

os.environ.setdefault("ANTHROPIC_API_KEY", "test")

import pytest

# research_agent.py imports its siblings as top-level modules (it is started from research/)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "research"))

from storage.research_store import keeps_existing_signal

analyst_mod = pytest.importorskip("research.analyst")
agent_mod = pytest.importorskip("research.research_agent")


# ── precedence ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("old_s,old_c,new_s,new_c,keep", [
    ("BEARISH", 0.5, "BULLISH", 0.9, True),    # a bullish blip must not erase the reason to sell
    ("BEARISH", 0.5, "BEARISH", 0.9, False),   # stronger bearish replaces
    ("BULLISH", 0.8, "BULLISH", 0.65, True),   # weaker technical does not replace strong signal
    ("BULLISH", 0.65, "BULLISH", 0.65, True),  # equal: keep what is there
    ("BULLISH", 0.5, "BULLISH", 0.7, False),
    ("NEUTRAL", 0.4, "BEARISH", 0.6, False),
])
def test_keeps_existing_signal(old_s, old_c, new_s, new_c, keep):
    assert keeps_existing_signal(old_s, old_c, new_s, new_c) is keep


# ── analyst cache ────────────────────────────────────────────────────────────

class Item:
    def __init__(self, source, published_at):
        self.source, self.published_at = source, published_at


def test_new_news_since_cached_verdict_is_material():
    cached = datetime.now(timezone.utc) - timedelta(minutes=30)
    items = [Item("news", cached + timedelta(minutes=5))]
    got = analyst_mod.ResearchAnalyst._newest_material_item(items, cached.isoformat())
    assert got is items[0]


def test_technical_items_stamped_now_do_not_force_reanalysis():
    cached = datetime.now(timezone.utc) - timedelta(minutes=30)
    items = [Item("intraday_monitor", datetime.now(timezone.utc)), Item("institutional", datetime.now(timezone.utc))]
    assert analyst_mod.ResearchAnalyst._newest_material_item(items, cached.isoformat()) is None


def test_old_news_is_not_material():
    cached = datetime.now(timezone.utc)
    items = [Item("news", cached - timedelta(hours=2))]
    assert analyst_mod.ResearchAnalyst._newest_material_item(items, cached.isoformat()) is None


def _analyst(monkeypatch, calls):
    a = analyst_mod.ResearchAnalyst.__new__(analyst_mod.ResearchAnalyst)
    a.model = "m"
    a._trade_store = None

    class LLM:
        def complete(self, *args, **kw):
            calls.append(1)
            return SimpleNamespace(text='{"overall_sentiment":"BULLISH","conviction":0.8,"summary":"s",'
                                        '"key_points":[],"risk_factors":[],"recommended_action":"BUY",'
                                        '"sources_used":1,"confidence_explanation":""}')
    a.llm = LLM()
    monkeypatch.setattr(analyst_mod, "_CACHE", {})
    monkeypatch.setattr(analyst_mod, "_save_cache", lambda c: None)
    return a


def _news(minutes_ago=0):
    return SimpleNamespace(source="news", symbol="X", title="t", summary="s", url="u",
                           published_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))


def test_cache_hit_flags_report_and_force_fresh_really_bypasses(monkeypatch):
    calls = []
    a = _analyst(monkeypatch, calls)
    first = a.analyse("X", [_news(60)])
    assert len(calls) == 1 and first.from_cache is False
    again = a.analyse("X", [_news(60)])
    assert len(calls) == 1 and again.from_cache is True
    forced = a.analyse("X", [_news(60)], force_fresh=True)
    assert len(calls) == 2 and forced.from_cache is False       # used to be a no-op


def test_new_news_triggers_reanalysis_inside_the_cache_window(monkeypatch):
    calls = []
    a = _analyst(monkeypatch, calls)
    a.analyse("X", [_news(60)])
    a.analyse("X", [_news(60), _news(0)])
    assert len(calls) == 2


# ── market hours ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("iso,expected", [
    ("2026-12-03T09:31:00", True), ("2026-12-03T09:00:00", False), ("2026-12-03T15:59:00", True),
    ("2026-12-03T16:01:00", False), ("2026-07-01T09:31:00", True), ("2026-12-05T11:00:00", False),
])
def test_is_market_open_follows_eastern_time(monkeypatch, iso, expected):
    fixed = datetime.fromisoformat(iso).replace(tzinfo=ZoneInfo("America/New_York"))

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed
    monkeypatch.setattr(agent_mod, "datetime", FakeDT)
    assert agent_mod.is_market_open() is expected


# ── intraday summary ─────────────────────────────────────────────────────────

def test_intraday_summary_keeps_volume_change_and_fund_note():
    from data.intraday_monitor import IntradaySignal
    sig = IntradaySignal.__new__(IntradaySignal)
    sig.__dict__.update(dict(signal_type="DIP", symbol="X", rationale="r", price=10.0, rsi=30.0,
                             volume_ratio=2.0, price_change_1h=-1.5, has_fundamental=False))
    text = sig.to_summary()
    assert "RSI: 30.0" in text and "Volume: 2.0x" in text and "1h change: -1.50%" in text and "smaller position" in text


# ── fast intraday cycle (used to raise TypeError on every call) ──────────────

def test_fast_cycle_calls_scan_with_the_real_signature_and_protects_existing(monkeypatch):
    monkeypatch.setattr(agent_mod, "is_market_open", lambda: True)
    seen, written = {}, []

    class Monitor:
        def scan(self, symbols, bars_1min, research_signals):
            seen.update(symbols=symbols, bars=bars_1min, sigs=research_signals)
            return [SimpleNamespace(symbol="X", sentiment="BULLISH", conviction=0.7, recommended_action="BUY",
                                    to_summary=lambda: "s", rationale="r", ttl_hours=1, signal_type="DIP",
                                    price=10.0, price_change_1h=1.0)]

    class Store:
        def write_signal(self, **kw):
            written.append(kw)
            return True

    agent_mod.run_fast_intraday_cycle(Monitor(), Store(), [], {"X": {}}, alpaca_config=None)
    assert seen["bars"] == {} and seen["sigs"] == {"X": {}}
    assert written and written[0]["protect_existing"] is True
