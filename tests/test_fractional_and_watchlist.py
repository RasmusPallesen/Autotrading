"""Fractional buys for names above the position size; SPCX and ANT on the watchlist."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

main = pytest.importorskip("main")
pytest.importorskip("alpaca")

from agent.decision_engine import SECTOR_MAP
from execution.alpaca_executor import AlpacaExecutor
from risk.risk_manager import RiskManager
from agent.decision_engine import TradeDecision

ROOT = Path(__file__).resolve().parent.parent


# ── watchlist ────────────────────────────────────────────────────────────────

def test_spcx_and_ant_are_on_the_watchlist_with_sectors():
    names = [s for v in json.loads((ROOT / "watchlist.json").read_text()).values() for s in v]
    assert "SPCX" in names and "ANT" in names and len(names) == len(set(names)) == 57
    assert SECTOR_MAP["SPCX"] == "DRONE" and SECTOR_MAP["ANT"] == "AI_SOFTWARE"


# ── executor ─────────────────────────────────────────────────────────────────

class Client:
    def __init__(self, fractionable=True, tradable=True):
        self.submitted = []
        self.asset = SimpleNamespace(tradable=tradable, fractionable=fractionable)
        self.lookups = 0

    def get_asset(self, symbol):
        self.lookups += 1
        return self.asset

    def submit_order(self, req):
        self.submitted.append(req)
        return SimpleNamespace(id="o-1")


def executor(client):
    from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass
    from alpaca.trading.requests import MarketOrderRequest, LimitOrderRequest, StopLossRequest, TakeProfitRequest
    ex = AlpacaExecutor.__new__(AlpacaExecutor)
    ex.client, ex.paper, ex._notify, ex._pdt_blocked, ex._fractionable_cache = client, False, False, False, {}
    ex._OrderSide, ex._TimeInForce, ex._OrderClass = OrderSide, TimeInForce, OrderClass
    ex._MarketOrderRequest, ex._LimitOrderRequest = MarketOrderRequest, LimitOrderRequest
    ex._StopLossRequest, ex._TakeProfitRequest = StopLossRequest, TakeProfitRequest
    return ex


def buy(ex, price=140.0, notional=12.0, **kw):
    return ex.buy("SPCX", notional, 130.0, 170.0, current_price=price, **kw)


def test_expensive_stock_gets_a_fractional_market_order_without_bracket(monkeypatch):
    monkeypatch.delenv("FRACTIONAL_BUYS", raising=False)
    c = Client()
    res = buy(executor(c))
    req = c.submitted[0]
    assert res["fractional"] is True and float(req.notional) == 12.0 and req.qty is None
    assert req.order_class is None and req.stop_loss is None             # Alpaca allows no bracket here


def test_affordable_stock_still_gets_the_whole_share_bracket(monkeypatch):
    monkeypatch.delenv("FRACTIONAL_BUYS", raising=False)
    c = Client()
    res = executor(c).buy("PLUG", 12.0, 1.1, 1.6, current_price=1.3)
    assert "fractional" not in res and c.submitted[0].qty == 9 and str(c.submitted[0].order_class.value) == "bracket"
    assert c.lookups == 0                                                 # no asset lookup needed


def test_not_fractionable_symbol_is_skipped():
    c = Client(fractionable=False)
    assert buy(executor(c)) is None and c.submitted == []


def test_switch_off_restores_whole_share_only(monkeypatch):
    monkeypatch.setenv("FRACTIONAL_BUYS", "0")
    c = Client()
    assert buy(executor(c)) is None and c.submitted == []


def test_extended_hours_never_goes_fractional(monkeypatch):
    monkeypatch.delenv("FRACTIONAL_BUYS", raising=False)
    c = Client()
    assert buy(executor(c), extended_hours=True, limit_price=140.0) is None and c.submitted == []


def test_asset_lookup_is_cached_and_fails_closed():
    c = Client()
    ex = executor(c)
    assert ex.is_fractionable("SPCX") and ex.is_fractionable("SPCX") and c.lookups == 1

    class Broken(Client):
        def get_asset(self, s):
            raise RuntimeError("down")
    assert executor(Broken()).is_fractionable("X") is False


# ── risk manager and filters ─────────────────────────────────────────────────

PF = {"equity": 171.10, "cash": 120.0, "buying_power": 120.0}


def decision(symbol="SPCX"):
    return TradeDecision(symbol=symbol, action="BUY", confidence=0.8, rationale="r", sector="DRONE",
                         suggested_position_pct=0.1, suggested_stop_loss_pct=0.05,
                         suggested_take_profit_pct=0.15, urgency="MEDIUM")


def test_risk_accepts_a_fraction_when_enabled_and_fractionable():
    risk = RiskManager(main.config.risk)
    assert risk.check(decision(), PF, [], 0.5, atr=4.0, current_price=140.0).approved is False   # no checker yet
    risk.set_fractionable_checker(lambda s: s == "SPCX")
    risk.allow_fractional = True
    assert risk.check(decision(), PF, [], 0.5, atr=4.0, current_price=140.0).approved is True
    assert risk.check(decision("OTHER"), PF, [], 0.5, atr=4.0, current_price=140.0).approved is False


def test_risk_respects_the_switch():
    risk = RiskManager(main.config.risk)
    risk.set_fractionable_checker(lambda s: True)
    risk.allow_fractional = False
    assert risk.check(decision(), PF, [], 0.5, atr=4.0, current_price=140.0).approved is False


def test_prefilter_lets_fractional_names_through(monkeypatch):
    monkeypatch.setattr(main, "_fractional_checker", lambda s: s == "SPCX")
    monkeypatch.setattr(main.config.risk, "allow_fractional", True)
    monkeypatch.setattr(main, "is_market_open", lambda: False)
    assert main.price_exceeds_position_cap("SPCX", 140.0, PF, {}, atr=4.0) is False
    assert main.price_exceeds_position_cap("NVDA", 140.0, PF, {}, atr=4.0) is True
    monkeypatch.setattr(main.config.risk, "allow_fractional", False)
    assert main.price_exceeds_position_cap("SPCX", 140.0, PF, {}, atr=4.0) is True
