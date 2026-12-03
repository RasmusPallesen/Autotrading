"""UMAC: 20 'approved' BUYs, no order (one share costs more than the sized notional).
ARVN: sold at a loss, bought again 13 minutes later, twice. PLUG/UMAC: bought after a +10% day."""
import os
import time
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

main = pytest.importorskip("main")

from agent.decision_engine import TradeDecision
from risk.risk_manager import RiskManager

PF = {"equity": 171.10, "cash": 120.0, "buying_power": 120.0}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    main._recent_sells.clear()
    main._recent_stopouts.clear()
    monkeypatch.setattr(main, "is_market_open", lambda: False)
    yield
    main._recent_sells.clear()
    main._recent_stopouts.clear()


def buy(symbol="UMAC", conf=0.83):
    return TradeDecision(symbol=symbol, action="BUY", confidence=conf, rationale="r", sector="GENERAL",
                         suggested_position_pct=0.1, suggested_stop_loss_pct=0.05,
                         suggested_take_profit_pct=0.15, urgency="MEDIUM")


# ── risk manager: a whole share must fit ─────────────────────────────────────

def test_risk_rejects_when_one_share_costs_more_than_the_sized_notional():
    risk = RiskManager(main.config.risk)
    v = risk.check(buy(), PF, [], min_confidence=0.5, atr=0.9, current_price=14.0)
    assert v.approved is False and "One share" in v.reason


def test_risk_still_approves_when_one_share_fits():
    risk = RiskManager(main.config.risk)
    v = risk.check(buy(), PF, [], min_confidence=0.5, atr=0.05, current_price=1.30)
    assert v.approved is True and v.adjusted_notional >= 1.30


def test_risk_without_a_price_is_unchanged():
    risk = RiskManager(main.config.risk)
    assert risk.check(buy(), PF, [], min_confidence=0.5).approved is True


# ── pre-Claude filter mirrors the ATR sizing ─────────────────────────────────

def test_filter_uses_atr_sizing_not_only_the_position_cap():
    # cap alone would allow $14 (limit 15% x 171 = $25.7) but ATR sizing gives ~$11
    assert main.price_exceeds_position_cap("UMAC", 14.0, PF, {}) is False
    assert main.price_exceeds_position_cap("UMAC", 14.0, PF, {}, atr=0.9) is True
    assert main.price_exceeds_position_cap("PLUG", 1.3, PF, {}, atr=0.1) is False


def test_sweep_filter_uses_the_atr_lookup_for_unheld_symbols_only():
    snaps = [SimpleNamespace(symbol="UMAC", current_price=14.0), SimpleNamespace(symbol="PLUG", current_price=1.3)]
    kept, skipped = main.drop_unfundable_buys(snaps, PF, {}, atr_lookup=lambda s: 0.9 if s == "UMAC" else 0.1)
    assert [s.symbol for s in kept] == ["PLUG"] and skipped == ["UMAC"]


# ── re-entry cooldown after any sale ─────────────────────────────────────────

def test_no_cooldown_before_any_sale():
    assert main._in_reentry_cooldown("ARVN") is False


def test_cooldown_after_a_model_sale_blocks_buying_back():
    main._mark_sold("ARVN")
    assert main._in_reentry_cooldown("ARVN") is True
    assert main.buy_is_unfundable("ARVN", PF, {}) is True        # no Claude call is wasted on it
    assert main._in_reentry_cooldown("OTHER") is False


def test_cooldown_expires_after_an_hour(monkeypatch):
    main._recent_sells["ARVN"] = time.time() - main.MODEL_SELL_COOLDOWN - 1
    assert main._in_reentry_cooldown("ARVN") is False


def test_stop_out_cooldown_still_30_minutes():
    main._recent_stopouts["X"] = time.time() - 1000
    assert main._in_reentry_cooldown("X") is True
    main._recent_stopouts["X"] = time.time() - main.REENTRY_COOLDOWN - 1
    assert main._in_reentry_cooldown("X") is False


def test_held_symbol_in_cooldown_can_still_be_evaluated_for_sale():
    main._mark_sold("ARVN")
    assert main.buy_is_unfundable("ARVN", PF, {"ARVN": {}}) is False


# ── chase guard ──────────────────────────────────────────────────────────────

class Fetcher:
    def __init__(self, move):
        self.move = move

    def get_premarket_move(self, symbol):
        if isinstance(self.move, Exception):
            raise self.move
        return self.move


@pytest.mark.parametrize("move,blocked", [(0.108, True), (0.08, True), (0.079, False), (-0.05, False), (None, False)])
def test_chase_guard_threshold(move, blocked):
    assert main.chase_blocked("UMAC", Fetcher(move)) is blocked


def test_chase_guard_never_blocks_on_data_errors():
    assert main.chase_blocked("UMAC", Fetcher(RuntimeError("api down"))) is False


def test_news_path_keeps_its_wider_limit():
    assert main.NEWS_CHASE_LIMIT > main.CHASE_LIMIT
