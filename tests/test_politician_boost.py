"""
Tests for how politician (STOCK Act) data feeds the trader: a small, capped,
admission-only boost plus prompt context — never a trigger.

Requires the agent dependencies (importing main pulls in alpaca/anthropic/pandas).
"""

import os

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

main = pytest.importorskip("main")
from agent.decision_engine import AIDecisionEngine  # noqa: E402


def act(buyers=2, sellers=0, weighted=None, **over):
    a = {
        "buyers": buyers,
        "sellers": sellers,
        "weighted_buyers": float(buyers if weighted is None else weighted),
        "buy_amount": 100_000,
        "sell_amount": 0,
        "last_disclosure": "2026-11-30",
        "max_lag_days": 12,
        "buyer_names": ["Alice A", "Bob B"][:buyers],
        "net_buy": buyers > sellers,
    }
    a.update(over)
    return a


class FakeStore:
    def __init__(self, signals):
        self._signals = signals

    def get_all_active(self):
        return self._signals


def sig(symbol, conviction, signal_type="FUNDAMENTAL", summary="neutral text", **kw):
    d = {"symbol": symbol, "conviction": conviction, "signal_type": signal_type, "summary": summary}
    d.update(kw)
    return d


# ── bump ─────────────────────────────────────────────────────────────────────

def test_bump_is_capped_and_needs_net_buying():
    assert main.politician_bump({"X": act(buyers=1)}, "X") == pytest.approx(0.05)
    assert main.politician_bump({"X": act(buyers=1, weighted=1.5)}, "X") == pytest.approx(0.075)
    assert main.politician_bump({"X": act(buyers=5, weighted=6.0)}, "X") == pytest.approx(0.10)  # cap
    assert main.politician_bump({"X": act(buyers=1, sellers=2)}, "X") == 0.0  # net sellers
    assert main.politician_bump({}, "X") == 0.0
    assert main.politician_bump(None, "X") == 0.0


# ── admission gates ──────────────────────────────────────────────────────────

def test_bump_lifts_low_conviction_universe_symbol_over_the_gate():
    store = FakeStore([sig("AAA", 0.40)])
    base, _, _ = main.get_dynamic_symbols(store, ["AAA"], min_conviction=0.45)
    assert "AAA" not in base
    boosted, _, _ = main.get_dynamic_symbols(
        store, ["AAA"], min_conviction=0.45, politician_activity={"AAA": act(buyers=2)},
    )
    assert "AAA" in boosted


def test_net_selling_gives_no_boost():
    store = FakeStore([sig("AAA", 0.40)])
    out, _, _ = main.get_dynamic_symbols(
        store, ["AAA"], min_conviction=0.45,
        politician_activity={"AAA": act(buyers=1, sellers=3)},
    )
    assert "AAA" not in out


def test_research_signals_map_is_not_mutated_by_the_bump():
    store = FakeStore([sig("AAA", 0.40)])
    _, _, sigs = main.get_dynamic_symbols(
        store, ["AAA"], min_conviction=0.45, politician_activity={"AAA": act(buyers=2)},
    )
    assert sigs["AAA"]["conviction"] == 0.40  # risk/AI see the real research conviction


def test_news_discovery_needs_tradeable_catalyst_even_with_bump():
    pol = {"NWS": act(buyers=1)}
    below = main.NEWS_SWEEP_THRESHOLD - 0.03
    good = FakeStore([sig("NWS", below, "NEWS_SENTIMENT", catalyst_type="FDA_EVENT")])
    out, disc, _ = main.get_dynamic_symbols(good, [], politician_activity=pol)
    assert "NWS" in out and "NWS" in disc  # 0.05 bump lifts it over the news floor

    noise = FakeStore([sig("NWS", 0.95, "NEWS_SENTIMENT", catalyst_type="GENERAL_NEWS")])
    out, _, _ = main.get_dynamic_symbols(noise, [], politician_activity=pol)
    assert "NWS" not in out  # watch-only stays watch-only


def test_bump_cannot_create_a_scanner_hit():
    # raw 0.45 with neutral wording is not a scanner hit; +0.10 must not make it one.
    store = FakeStore([sig("SCN", 0.45, "TECHNICAL", summary="quiet drift")])
    out, _, _ = main.get_dynamic_symbols(
        store, [], politician_activity={"SCN": act(buyers=2)},
    )
    assert "SCN" not in out


# ── politician-only discoveries ──────────────────────────────────────────────

def test_politician_only_discovery_requires_two_net_buyers():
    store = FakeStore([])
    out, disc, _ = main.get_dynamic_symbols(
        store, [],
        politician_activity={
            "TWO": act(buyers=2),
            "ONE": act(buyers=1),
            "SELL": act(buyers=2, sellers=3),
        },
    )
    assert "TWO" in out and "TWO" in disc
    assert "ONE" not in out
    assert "SELL" not in out


def test_politician_discovery_never_overrides_an_existing_signal():
    # HAS has a (low) research signal: it was rejected on its own merits and the
    # politician data must not smuggle it back in via the discovery path.
    store = FakeStore([sig("HAS", 0.20, "TECHNICAL")])
    out, _, _ = main.get_dynamic_symbols(
        store, [], politician_activity={"HAS": act(buyers=3)},
    )
    assert "HAS" not in out


def test_politician_discoveries_are_capped_per_sweep():
    pol = {f"T{i}": act(buyers=2, weighted=2.0 + i) for i in range(12)}
    out, disc, _ = main.get_dynamic_symbols(FakeStore([]), [], politician_activity=pol)
    assert len(disc) == main.POLITICIAN_MAX_DISCOVERIES
    # highest weighted buyers first
    assert "T11" in disc and "T0" not in disc


def test_held_and_universe_symbols_are_not_listed_as_discoveries():
    out, disc, _ = main.get_dynamic_symbols(
        FakeStore([]), ["UNI"], positions_map={"HELD": {}},
        politician_activity={"UNI": act(buyers=3), "HELD": act(buyers=3)},
    )
    assert "UNI" not in disc and "HELD" not in disc


# ── cache ────────────────────────────────────────────────────────────────────

def test_activity_cache_hits_db_once_within_ttl(monkeypatch):
    calls = {"n": 0}

    class S:
        def get_politician_activity(self, days=30):
            calls["n"] += 1
            return {"X": act()}

    monkeypatch.setitem(main._politician_cache, "ts", 0.0)
    s = S()
    assert "X" in main.get_politician_activity_cached(s)
    assert "X" in main.get_politician_activity_cached(s)
    assert calls["n"] == 1


def test_activity_cache_swallows_db_errors(monkeypatch):
    class S:
        def get_politician_activity(self, days=30):
            raise RuntimeError("db down")

    monkeypatch.setitem(main._politician_cache, "ts", 0.0)
    assert main.get_politician_activity_cached(S()) == {}


# ── AI prompt context ────────────────────────────────────────────────────────

def _engine(provider):
    eng = AIDecisionEngine.__new__(AIDecisionEngine)
    eng._politician_provider = provider
    return eng


def test_prompt_lines_warn_about_the_delay():
    lines = _engine(lambda s: act(buyers=2, sellers=1))._politician_prompt_lines("AAA")
    text = "\n".join(lines)
    assert "POLITICIAN TRADES" in text
    assert "2 politician(s) BOUGHT" in text and "1 politician(s) SOLD" in text
    assert "SLOW" in text and "never as the reason to buy on its own" in text


def test_prompt_lines_empty_without_data_or_provider():
    assert _engine(None)._politician_prompt_lines("AAA") == []
    assert _engine(lambda s: None)._politician_prompt_lines("AAA") == []
    assert _engine(lambda s: {})._politician_prompt_lines("AAA") == []
    assert _engine(lambda s: (_ for _ in ()).throw(RuntimeError("x")))._politician_prompt_lines("AAA") == []


def test_opportunity_sell_blocked_for_politician_sourced_buys():
    class D:
        symbol = "NEW"
        confidence = 0.70

    positions = [{"symbol": f"P{i}", "market_value": 10, "unrealized_plpc": -0.2} for i in range(5)]
    pm = {p["symbol"]: p for p in positions}
    out_pos, out_map = main.execute_opportunity_sell(
        D(), positions, pm, {}, executor=None, risk=None, store=None,
        data_fetcher=None, source="politician",
    )
    assert out_pos is positions and out_map is pm  # returned untouched, nothing sold
