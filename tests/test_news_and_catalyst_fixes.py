"""
Regression tests for three bugs found in production logs:

1. news_agent built its market-context fetcher with `from config import config`, which
   always failed (config.py has no `config` object), so the agent silently ran without
   price / 5-day-return context ever since the feature was added.
2. The catalyst gate treated "no catalyst" and "GENERAL_NEWS" alike once the column
   existed: write_signal() stamped every non-news signal with GENERAL_NEWS, so the hot
   path would have started dropping research/technical signals.
3. (covered via 2) the gate must only ever block real, watch-only NEWS catalysts.
"""

import importlib
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

main = pytest.importorskip("main")


@pytest.fixture
def news_agent(tmp_path, monkeypatch):
    """Import news_agent in a scratch cwd: it opens logs/news_agent.log relative to cwd at import."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    sys.modules.pop("news_agent", None)
    mod = importlib.import_module("news_agent")
    yield mod
    sys.modules.pop("news_agent", None)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from storage import research_store as rs
    monkeypatch.setattr(rs, "DATABASE_URL", "")
    monkeypatch.setattr(rs, "DB_PATH", tmp_path / "t.db")
    s = rs.ResearchStore()
    yield s
    s.close()


# ── 1. market-context fetcher ────────────────────────────────────────────────

def test_make_data_fetcher_uses_the_real_config_object(news_agent, monkeypatch):
    import config
    import data.alpaca_fetcher as af

    seen = {}

    class FakeFetcher:
        def __init__(self, alpaca_cfg):
            seen["cfg"] = alpaca_cfg

    monkeypatch.setattr(af, "AlpacaDataFetcher", FakeFetcher)
    fetcher = news_agent._make_data_fetcher()
    assert isinstance(fetcher, FakeFetcher), "market context must be enabled, not silently disabled"
    assert seen["cfg"] is config.alpaca


def test_make_data_fetcher_failure_is_not_fatal(news_agent, monkeypatch):
    import data.alpaca_fetcher as af

    def boom(_cfg):
        raise RuntimeError("no keys")

    monkeypatch.setattr(af, "AlpacaDataFetcher", boom)
    assert news_agent._make_data_fetcher() is None


def test_market_context_returns_price_and_five_day_return(news_agent):
    import pandas as pd

    class F:
        def get_latest_price(self, symbol):
            return 110.0

        def get_bars(self, symbols, lookback_bars=6, timeframe="1Day"):
            assert timeframe == "1Day"
            return {symbols[0]: pd.DataFrame({"close": [100, 102, 104, 106, 108, 110]})}

    price, pct = news_agent._get_market_context(F(), "AAA")
    assert price == 110.0
    assert pct == pytest.approx(10.0)
    assert news_agent._get_market_context(None, "AAA") == (None, None)


# ── 2/3. catalyst gate ───────────────────────────────────────────────────────

def test_catalyst_gate_semantics():
    assert main.catalyst_allows_trade(None) is True          # not a news signal / no column yet
    for c in main.TRADEABLE_CATALYSTS:
        assert main.catalyst_allows_trade(c) is True
    assert main.catalyst_allows_trade("GENERAL_NEWS") is False   # watch-only
    assert main.catalyst_allows_trade("SOMETHING_NEW") is False  # unknown news categories are not traded


def test_non_news_signals_are_not_stamped_with_a_catalyst(store):
    """The regression: research/technical signals used to be stored as GENERAL_NEWS."""
    assert store._has_catalyst_type
    store.write_signal("FUN", "BULLISH", 0.9, "BUY", "s", [], [], 1, signal_type="FUNDAMENTAL")
    store.write_signal("TEC", "BULLISH", 0.9, "BUY", "s", [], [], 1, signal_type="TECHNICAL")
    store.write_signal("NWS", "BULLISH", 0.9, "BUY", "s", [], [], 1,
                       signal_type="NEWS_SENTIMENT", catalyst_type="FDA_EVENT")
    store.write_signal("NOI", "BULLISH", 0.9, "WATCH", "s", [], [], 1,
                       signal_type="NEWS_SENTIMENT", catalyst_type="GENERAL_NEWS")

    rows = {r["symbol"]: r for r in store.get_signals_since(datetime.now(timezone.utc) - timedelta(minutes=5))}
    assert rows["FUN"]["catalyst_type"] is None
    assert rows["TEC"]["catalyst_type"] is None
    assert rows["NWS"]["catalyst_type"] == "FDA_EVENT"
    assert rows["NOI"]["catalyst_type"] == "GENERAL_NEWS"

    # what the hot path / sweep actually do with those rows
    allowed = {s: main.catalyst_allows_trade(r["catalyst_type"]) for s, r in rows.items()}
    assert allowed == {"FUN": True, "TEC": True, "NWS": True, "NOI": False}


def test_sweep_admits_off_universe_news_only_for_tradeable_catalysts(store):
    store.write_signal("FDA", "BULLISH", 0.80, "BUY", "s", [], [], 1,
                       signal_type="NEWS_SENTIMENT", catalyst_type="FDA_EVENT")
    store.write_signal("NOI", "BULLISH", 0.95, "WATCH", "s", [], [], 1,
                       signal_type="NEWS_SENTIMENT", catalyst_type="GENERAL_NEWS")
    active, discovered, _ = main.get_dynamic_symbols(store, [])
    assert "FDA" in active and "FDA" in discovered
    assert "NOI" not in active


def test_fresh_database_has_no_catalyst_default(store):
    """A row inserted without the column must read back as NULL, never GENERAL_NEWS."""
    store._execute(
        "INSERT INTO research_signals (ts, symbol, sentiment, conviction, recommended_action, expires_at) "
        "VALUES (%s,%s,%s,%s,%s,%s)",
        (datetime.now(timezone.utc).isoformat(), "RAW", "NEUTRAL", 0.5, "HOLD",
         (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()),
    )
    row = store.get_signal("RAW")
    assert row["catalyst_type"] is None
