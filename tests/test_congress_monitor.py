"""Tests for the congress (STOCK Act) monitor and its storage/aggregation."""

from datetime import date, datetime, timedelta, timezone

import pytest

from data import congress_monitor as cm


TODAY = date(2026, 12, 1)


def _iso(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).isoformat()


def _us(days_ago: int) -> str:
    d = TODAY - timedelta(days=days_ago)
    return d.strftime("%m/%d/%Y")


# ── pure parsing helpers ──────────────────────────────────────────────────────

def test_parse_amount_ranges():
    assert cm.parse_amount("$1,001 - $15,000") == (1001, 15000)
    assert cm.parse_amount("$15,001 - $50,000") == (15001, 50000)
    assert cm.parse_amount("Over $50,000,000") == (50000000, 50000000)
    assert cm.parse_amount("") is None
    assert cm.parse_amount("n/a") is None


def test_parse_date_both_formats():
    assert cm.parse_date("2026-11-20") == date(2026, 11, 20)
    assert cm.parse_date("11/20/2026") == date(2026, 11, 20)
    assert cm.parse_date("garbage") is None
    assert cm.parse_date(None) is None


def test_parse_side_ignores_exchanges():
    assert cm.parse_side("purchase") == "buy"
    assert cm.parse_side("Purchase") == "buy"
    assert cm.parse_side("sale_full") == "sell"
    assert cm.parse_side("Sale (Partial)") == "sell"
    assert cm.parse_side("exchange") is None


def test_normalise_ticker():
    assert cm.normalise_ticker("nvda") == "NVDA"
    assert cm.normalise_ticker("BRK.B") == "BRK.B"
    assert cm.normalise_ticker("--") is None
    assert cm.normalise_ticker("N/A") is None
    assert cm.normalise_ticker("TOOLONGX") is None
    assert cm.normalise_ticker(None) is None


def test_clean_name_strips_honorific():
    assert cm.clean_name("Hon. Nancy  Pelosi") == "Nancy Pelosi"
    assert cm.clean_name("Sen. Jane Doe") == "Jane Doe"


def test_weight_for_matches_case_insensitive_substring():
    default, weights = 1.0, {"nancy pelosi": 1.5}
    assert cm.weight_for("Nancy Pelosi", default, weights) == 1.5
    assert cm.weight_for("Hon. Nancy Pelosi", default, weights) == 1.5
    assert cm.weight_for("Someone Else", default, weights) == 1.0


# ── record filtering ─────────────────────────────────────────────────────────

def _house(**over):
    rec = {
        "representative": "Hon. Jane Doe",
        "ticker": "NVDA",
        "type": "purchase",
        "amount": "$15,001 - $50,000",
        "transaction_date": _iso(20),
        "disclosure_date": _us(5),
    }
    rec.update(over)
    return rec


def test_parse_records_keeps_valid_house_purchase():
    out = cm.parse_records([_house()], "house", today=TODAY)
    assert len(out) == 1
    t = out[0]
    assert (t.politician, t.ticker, t.side) == ("Jane Doe", "NVDA", "buy")
    assert (t.amount_min, t.amount_max) == (15001, 50000)
    assert t.trade_date == _iso(20)
    assert t.disclosure_date == _iso(5)
    assert t.disclosure_est is False


def test_parse_records_filters():
    recs = [
        _house(ticker="--"),                        # no ticker
        _house(type="exchange"),                    # not buy/sell
        _house(amount="$1,001 - $15,000"),          # too small
        _house(transaction_date=_iso(90)),          # trade too old
        _house(disclosure_date=_us(60)),            # disclosed too long ago
        _house(transaction_date=_iso(-3)),          # trade in the future
        _house(representative=""),                  # no name
        "not-a-dict",
    ]
    assert cm.parse_records(recs, "house", today=TODAY) == []


def test_parse_records_senate_skips_non_stock_assets():
    sen = {
        "senator": "Sen. John Roe",
        "ticker": "AAPL",
        "type": "Sale (Full)",
        "asset_type": "Corporate Bond",
        "amount": "$50,001 - $100,000",
        "transaction_date": _us(10),
    }
    assert cm.parse_records([sen], "senate", today=TODAY) == []
    sen["asset_type"] = "Stock"
    out = cm.parse_records([sen], "senate", today=TODAY)
    assert len(out) == 1 and out[0].side == "sell"


def test_parse_records_missing_disclosure_date_is_estimated():
    sen = {
        "senator": "John Roe", "ticker": "AAPL", "type": "Purchase",
        "asset_type": "Stock", "amount": "$15,001 - $50,000",
        "transaction_date": _us(10),
    }
    out = cm.parse_records([sen], "senate", today=TODAY)
    assert len(out) == 1
    assert out[0].disclosure_est is True
    assert out[0].disclosure_date == TODAY.isoformat()
    # An old trade with no disclosure date must not be trusted as "new".
    sen["transaction_date"] = _us(50)
    assert cm.parse_records([sen], "senate", today=TODAY) == []


def test_parse_records_applies_weights():
    out = cm.parse_records(
        [_house(representative="Hon. Nancy Pelosi")], "house", today=TODAY,
        default_weight=1.0, weights={"nancy pelosi": 1.5},
    )
    assert out[0].weight == 1.5


# ── storage + aggregation (SQLite in a temp dir) ─────────────────────────────

@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from storage import research_store as rs
    monkeypatch.setattr(rs, "DATABASE_URL", "")
    monkeypatch.setattr(rs, "DB_PATH", tmp_path / "t.db")
    s = rs.ResearchStore()
    yield s
    s.close()


def _trades():
    recs = [
        _house(representative="Hon. Alice A", ticker="NVDA", transaction_date=_iso(20), disclosure_date=_us(5)),
        _house(representative="Hon. Bob B", ticker="NVDA", transaction_date=_iso(18), disclosure_date=_us(4)),
        _house(representative="Hon. Cara C", ticker="NVDA", type="sale_full", transaction_date=_iso(15), disclosure_date=_us(3)),
        _house(representative="Hon. Alice A", ticker="MSFT", transaction_date=_iso(25), disclosure_date=_us(10)),
    ]
    return [t.to_dict() for t in cm.parse_records(recs, "house", today=TODAY)]


def test_store_dedupes_and_counts_new(store):
    trades = _trades()
    assert len(trades) == 4
    assert store.write_politician_trades(trades) == 4
    # Writing the same trades again inserts nothing.
    assert store.write_politician_trades(trades) == 0


def test_aggregation_per_ticker(store, monkeypatch):
    # Aggregation is relative to "now"; build trades relative to real today.
    real_today = datetime.now(timezone.utc).date()
    recs = [
        {"representative": "Hon. Alice A", "ticker": "NVDA", "type": "purchase",
         "amount": "$15,001 - $50,000",
         "transaction_date": (real_today - timedelta(days=12)).isoformat(),
         "disclosure_date": (real_today - timedelta(days=5)).isoformat()},
        {"representative": "Hon. Bob B", "ticker": "NVDA", "type": "purchase",
         "amount": "$50,001 - $100,000",
         "transaction_date": (real_today - timedelta(days=10)).isoformat(),
         "disclosure_date": (real_today - timedelta(days=2)).isoformat()},
        {"representative": "Hon. Cara C", "ticker": "NVDA", "type": "sale_full",
         "amount": "$15,001 - $50,000",
         "transaction_date": (real_today - timedelta(days=9)).isoformat(),
         "disclosure_date": (real_today - timedelta(days=1)).isoformat()},
    ]
    trades = [t.to_dict() for t in cm.parse_records(
        recs, "house", today=real_today, weights={"alice a": 1.5})]
    assert len(trades) == 3
    store.write_politician_trades(trades)

    act = store.get_politician_activity(days=30)
    nv = act["NVDA"]
    assert nv["buyers"] == 2
    assert nv["sellers"] == 1
    assert nv["weighted_buyers"] == pytest.approx(2.5)  # 1.5 + 1.0
    assert nv["net_buy"] is True
    # midpoints: (15001+50000)/2 + (50001+100000)/2 = 32500.5 + 75000.5
    assert nv["buy_amount"] == 107501
    assert nv["sell_amount"] == 32500
    assert nv["max_lag_days"] == 8
    assert nv["last_disclosure"] == (real_today - timedelta(days=1)).isoformat()
    assert nv["buyer_names"] == ["Alice A", "Bob B"]


def test_activity_empty_when_nothing_stored(store):
    assert store.get_politician_activity(days=30) == {}


# ── monitor throttling & resilience ──────────────────────────────────────────

def test_refresh_survives_dead_feeds(store, tmp_path):
    def boom(url):
        raise RuntimeError("feed down")

    mon = cm.CongressMonitor(fetch_json=boom, state_path=tmp_path / "state.json")
    assert mon.refresh(store, force=True) == 0
    # A failed attempt must not count as a success, so the next try is retried
    # (after the retry gap) rather than waiting REFRESH_HOURS.
    st = mon._load_state()
    assert "last_attempt" in st and "last_success" not in st


def test_refresh_throttles_after_success(store, tmp_path):
    real_today = datetime.now(timezone.utc).date()
    feed = [{
        "representative": "Hon. Alice A", "ticker": "NVDA", "type": "purchase",
        "amount": "$15,001 - $50,000",
        "transaction_date": (real_today - timedelta(days=10)).isoformat(),
        "disclosure_date": (real_today - timedelta(days=3)).isoformat(),
    }]
    calls = {"n": 0}

    def fetch(url):
        calls["n"] += 1
        return feed

    mon = cm.CongressMonitor(
        house_url="http://h", senate_url="", fetch_json=fetch,
        state_path=tmp_path / "state.json",
    )
    assert mon.refresh(store, force=True) == 1
    assert calls["n"] == 1
    # Not due again within REFRESH_HOURS.
    assert mon.due() is False
    assert mon.refresh(store) == 0
    assert calls["n"] == 1
