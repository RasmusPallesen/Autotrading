"""Research out of budget on 7-8 Dec. A failed or skipped analysis used to return a NEUTRAL 0 % placeholder that was written as
the symbol's signal, erasing the existing thesis. Now: cached verdict (up to 24 h) or no report at all."""
import ast
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

os.environ.setdefault("ANTHROPIC_API_KEY", "test")

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "research"))
analyst_mod = pytest.importorskip("research.analyst")
from common import llm_gate, token_budget as tb

ET = ZoneInfo("America/New_York")


def make_analyst(monkeypatch, cache, llm=None):
    a = analyst_mod.ResearchAnalyst.__new__(analyst_mod.ResearchAnalyst)
    a.model, a._trade_store = "m", None
    a.llm = llm or SimpleNamespace(complete=lambda *x, **k: (_ for _ in ()).throw(AssertionError("no call expected")))
    monkeypatch.setattr(analyst_mod, "_CACHE", cache)
    monkeypatch.setattr(analyst_mod, "_CACHE_LOADED", True)
    monkeypatch.setattr(analyst_mod, "_save_cache", lambda c: None)
    return a


def entry(hours_ago, conviction=0.8, summary="Strong insider buying"):
    return {"cached_at": (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat(), "overall_sentiment": "BULLISH",
            "conviction": conviction, "summary": summary, "key_points": ["k"], "risk_factors": ["r"],
            "recommended_action": "BUY", "sources_used": 3, "confidence_explanation": ""}


def item(minutes_ago=5):
    return SimpleNamespace(source="news", symbol="X", title="t", summary="s", url="u",
                           published_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))


# ── cache-only mode ──────────────────────────────────────────────────────────

def test_budget_used_up_returns_the_cached_verdict_without_calling_the_model(monkeypatch):
    a = make_analyst(monkeypatch, {"X": entry(2)})
    r = a.analyse("X", [item()], llm_allowed=False)
    assert r.from_cache and r.conviction == 0.8 and r.summary == "Strong insider buying"


def test_an_old_cached_verdict_is_labelled_with_its_age(monkeypatch):
    a = make_analyst(monkeypatch, {"X": entry(15)})
    r = a.analyse("X", [item()], llm_allowed=False)
    assert r.summary.startswith("[Cached analysis, 15 h old - model unavailable]")


def test_too_old_or_missing_cache_gives_no_report_rather_than_a_zero_signal(monkeypatch):
    assert make_analyst(monkeypatch, {"X": entry(30)}).analyse("X", [item()], llm_allowed=False) is None
    assert make_analyst(monkeypatch, {}).analyse("X", [item()], llm_allowed=False) is None


def test_a_failed_model_call_falls_back_to_cache_and_never_returns_a_neutral_placeholder(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("CLI paused (rate limit / usage limit)")
    a = make_analyst(monkeypatch, {"X": entry(12)}, llm=SimpleNamespace(complete=boom))
    r = a.analyse("X", [item(1)])                                    # stale cache -> model is tried, fails
    assert r is not None and r.from_cache and r.conviction == 0.8
    a = make_analyst(monkeypatch, {}, llm=SimpleNamespace(complete=boom))
    assert a.analyse("X", [item(1)]) is None                          # before: NEUTRAL, conviction 0.0, written as the signal


def test_analyse_all_drops_symbols_without_a_report(monkeypatch):
    a = make_analyst(monkeypatch, {"X": entry(2)})
    items = [item(), SimpleNamespace(source="news", symbol="Y", title="t", summary="s", url="u", published_at=datetime.now(timezone.utc))]
    reports = a.analyse_all(items, ["X", "Y"], llm_allowed=False)
    assert [r.symbol for r in reports] == ["X"]


# ── gate status ──────────────────────────────────────────────────────────────

def test_status_reports_the_reason(monkeypatch):
    monkeypatch.delenv("LLM_BACKEND_RESEARCH", raising=False)
    monkeypatch.delenv("LLM_BACKEND", raising=False)
    ok = tb.TokenBudget(lambda s: 10, budget=1000, soft=1.0, hard=1.0)
    spent = tb.TokenBudget(lambda s: 1000, budget=1000, soft=1.0, hard=1.0)
    assert llm_gate.make_status("research", ok)() == "ok"
    assert llm_gate.make_status("research", spent)() == "budget"
    monkeypatch.setenv("LLM_BACKEND_RESEARCH", "cli")
    monkeypatch.setattr("llm.cli_pause_reason", lambda: "rate limit / usage limit")
    assert llm_gate.make_status("research", ok)() == "paused"


# ── midnight reset ───────────────────────────────────────────────────────────

def test_usage_is_re_read_when_the_eastern_date_changes(monkeypatch):
    current = {"d": None}

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            d = current["d"]
            return datetime(d.year, d.month, d.day, 23, 59, tzinfo=tz or ET)

    monkeypatch.setattr(tb, "datetime", FakeDT)
    seen = []
    usage = {"2026-12-08": 1000, "2026-12-09": 0}

    def used(since):
        seen.append(since)
        return usage[since.astimezone(ET).date().isoformat()]

    b = tb.TokenBudget(used, budget=1000, soft=1.0, hard=1.0, ttl=3600, clock=lambda: 0.0)
    current["d"] = date(2026, 12, 8)
    assert b.mode() == "stop" and b.mode() == "stop" and len(seen) == 1    # cached within the day
    current["d"] = date(2026, 12, 9)
    assert b.mode() == "normal" and len(seen) == 2                          # new ET day: counted from midnight again
    assert seen[1] == datetime(2026, 12, 9, 5, 0, tzinfo=timezone.utc)


# ── wiring ───────────────────────────────────────────────────────────────────

def test_research_loop_passes_the_cache_only_flag():
    src = (Path(__file__).resolve().parent.parent / "research" / "research_agent.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    calls = [c for c in ast.walk(tree) if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "run_research_cycle"]
    assert calls and all(any(k.arg == "llm_allowed" for k in c.keywords) for c in calls)
    assert "analyse_all(all_items, all_symbols, force_invalidate=force_invalidate_symbols, llm_allowed=llm_allowed)" in src
