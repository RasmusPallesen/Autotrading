"""7 Dec: another usage-limit pause (15 'LLM paused' in trading, 52 'Claude call error: CLI paused' in news, 3.64 M tokens).
The shared CLI breaker already existed; the news and research agents did not consult it, and only trading had a budget."""
import asyncio
import importlib
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import numpy as np
import pandas as pd
import pytest

from common import llm_gate
from common.token_budget import TokenBudget


def budget(used, total=1000):
    return TokenBudget(lambda since: used, budget=total, soft=1.0, hard=1.0, clock=lambda: 0.0)


# ── defaults ─────────────────────────────────────────────────────────────────

def test_default_budgets_add_up_to_two_million(monkeypatch):
    for v in llm_gate.ENV.values():
        monkeypatch.delenv(v, raising=False)
    assert sum(llm_gate.DEFAULTS.values()) == 2_000_000


def test_budget_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("NEWS_DAILY_TOKEN_BUDGET", "123456")
    assert llm_gate.make_budget("news_agent", SimpleNamespace(_fetchall=lambda *a: [{"t": 0}])).budget == 123456


# ── gate ─────────────────────────────────────────────────────────────────────

def test_gate_opens_when_nothing_is_wrong(monkeypatch):
    monkeypatch.delenv("LLM_BACKEND_NEWS_AGENT", raising=False)
    monkeypatch.delenv("LLM_BACKEND", raising=False)
    assert llm_gate.make_gate("news_agent", budget(10))() is True


def test_gate_closes_while_the_cli_is_paused_and_logs_once(monkeypatch, caplog):
    monkeypatch.setenv("LLM_BACKEND_NEWS_AGENT", "cli")
    monkeypatch.setattr("llm.cli_pause_reason", lambda: "rate limit / usage limit")
    now = {"t": 1000.0}
    gate = llm_gate.make_gate("news_agent", None, clock=lambda: now["t"])
    with caplog.at_level(logging.WARNING):
        assert [gate() for _ in range(50)] == [False] * 50
    assert caplog.text.count("LLM paused") == 1                    # 50 articles, one line (was one error per article)
    now["t"] += 601
    with caplog.at_level(logging.WARNING):
        gate()
    assert caplog.text.count("LLM paused") == 2


def test_hybrid_backend_is_not_gated_by_the_cli_pause(monkeypatch):
    monkeypatch.setenv("LLM_BACKEND_NEWS_AGENT", "hybrid")
    monkeypatch.setattr("llm.cli_pause_reason", lambda: "rate limit / usage limit")
    assert llm_gate.make_gate("news_agent", None)() is True       # the client falls back to the API by itself


def test_gate_closes_when_the_daily_budget_is_used_up(monkeypatch, caplog):
    monkeypatch.delenv("LLM_BACKEND_NEWS_AGENT", raising=False)
    monkeypatch.delenv("LLM_BACKEND", raising=False)
    with caplog.at_level(logging.WARNING):
        assert llm_gate.make_gate("research", budget(1000))() is False
    assert "daily LLM budget used up" in caplog.text
    assert llm_gate.make_gate("research", budget(999))() is True


# ── news handler ─────────────────────────────────────────────────────────────

@pytest.fixture
def news_agent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    sys.modules.pop("news_agent", None)
    mod = importlib.import_module("news_agent")
    yield mod
    sys.modules.pop("news_agent", None)


def article(i):
    return SimpleNamespace(id=i, headline="FDA approves drug", summary="", source="x", symbols=["XYZ"], url="",
                           created_at=datetime.now(timezone.utc), content="")


def test_paused_llm_means_no_analysis_and_nothing_marked_seen(news_agent):
    seen = set()
    handler = news_agent._make_news_handler(None, None, None, seen, llm_ok=lambda: False)
    asyncio.run(handler(article("a1")))
    assert seen == set()
    handler = news_agent._make_news_handler(None, None, None, seen, llm_ok=lambda: True)
    asyncio.run(handler(article("a2")))
    assert "a2" in seen


# ── prompt ───────────────────────────────────────────────────────────────────

agent_mod = pytest.importorskip("agent.decision_engine")


def engine():
    e = agent_mod.AIDecisionEngine.__new__(agent_mod.AIDecisionEngine)
    e._max_position_pct = 0.10
    e._politician_provider = e._regime_provider = e._history_provider = e._daily_provider = None
    return e


def snapshot():
    from signals.technical import compute_signals
    idx = pd.date_range(end=datetime.now(timezone.utc), periods=60, freq="1min")
    c = 10 + np.arange(60) * 0.01
    return compute_signals("X", pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 1000.0}, index=idx))


PF = {"equity": 170.0, "cash": 50.0, "buying_power": 50.0}


def test_long_research_summary_is_capped():
    sig = {"conviction": 0.8, "sentiment": "BULLISH", "recommended_action": "BUY", "signal_type": "FUNDAMENTAL",
           "summary": "A" * 5000, "key_points": [], "risk_factors": []}
    text = engine()._build_prompt(snapshot(), PF, None, sig)
    assert "A" * agent_mod.RESEARCH_SUMMARY_CHARS in text and "A" * (agent_mod.RESEARCH_SUMMARY_CHARS + 1) not in text


def test_a_normal_prompt_is_small_and_does_not_warn(caplog):
    with caplog.at_level(logging.WARNING):
        text = engine()._build_prompt(snapshot(), PF, None)
    assert len(text) // 4 < 700 and "decision prompt is" not in caplog.text


def test_an_oversized_prompt_warns(monkeypatch, caplog):
    monkeypatch.setattr(agent_mod, "PROMPT_WARN_TOKENS", 100)
    e = engine()
    e.set_history_provider(lambda s, h: {"recent": [], "entry_ts": None, "entry_rationale": None})
    with caplog.at_level(logging.WARNING):
        e._build_prompt(snapshot(), PF, None)
    assert "decision prompt is ~" in caplog.text


def test_the_breaker_trip_is_logged_loudly(monkeypatch, caplog, tmp_path):
    from llm import client
    monkeypatch.setenv("LLM_CLI_CWD", str(tmp_path))
    b = client._Breaker()
    with caplog.at_level(logging.ERROR):
        b.trip("rate limit / usage limit", 1800)
    assert "LLM CLI PAUSED until" in caplog.text and "rate limit / usage limit" in caplog.text
