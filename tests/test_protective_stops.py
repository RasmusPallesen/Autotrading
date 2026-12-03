"""Overnight protective stops placed before the session-guard shutdown."""
import os
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

main = pytest.importorskip("main")
pytest.importorskip("alpaca")

from execution.alpaca_executor import AlpacaExecutor


def order(oid, kind="limit", tif="day", cid="x"):
    return SimpleNamespace(id=oid, order_type=SimpleNamespace(value=kind), time_in_force=SimpleNamespace(value=tif),
                           client_order_id=cid)


class Client:
    def __init__(self, orders=None):
        self.orders = orders or []
        self.submitted, self.cancelled = [], []

    def get_orders(self, req):
        syms = getattr(req, "symbols", None)
        return list(self.orders)

    def cancel_order_by_id(self, oid):
        self.cancelled.append(oid)

    def submit_order(self, req):
        self.submitted.append(req)
        return SimpleNamespace(id="new-1")


def make_executor(client):
    from alpaca.trading.enums import OrderSide, TimeInForce, QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest, StopOrderRequest
    ex = AlpacaExecutor.__new__(AlpacaExecutor)
    ex.client = client
    ex._OrderSide, ex._TimeInForce, ex._QueryOrderStatus = OrderSide, TimeInForce, QueryOrderStatus
    ex._GetOrdersRequest, ex._StopOrderRequest = GetOrdersRequest, StopOrderRequest
    return ex


# ── executor ─────────────────────────────────────────────────────────────────

def test_gtc_stop_leg_counts_as_protection_day_legs_do_not():
    assert make_executor(Client([order("1", "stop", "gtc")])).has_gtc_stop("X") is True
    assert make_executor(Client([order("1", "stop", "day")])).has_gtc_stop("X") is False      # expires at the close
    assert make_executor(Client([order("1", "limit", "gtc")])).has_gtc_stop("X") is False     # a target is no stop
    assert make_executor(Client([])).has_gtc_stop("X") is False


def test_place_protective_stop_cancels_day_legs_and_submits_a_gtc_stop():
    c = Client([order("leg1", "stop", "day"), order("leg2", "limit", "day")])
    oid = make_executor(c).place_protective_stop("X", 3.7, 9.456)
    assert oid == "new-1" and c.cancelled == ["leg1", "leg2"]
    req = c.submitted[0]
    assert req.qty == 3 and float(req.stop_price) == 9.46 and req.client_order_id.startswith("protect-X-")
    assert str(req.time_in_force.value) == "gtc" and str(req.side.value) == "sell"


def test_no_stop_for_less_than_one_share():
    c = Client()
    assert make_executor(c).place_protective_stop("X", 0.6, 9.0) is None and c.submitted == []


def test_cancel_protective_stops_only_touches_tagged_orders():
    c = Client([order("a", cid="protect-X-1"), order("b", cid="other"), order("c", cid="protect-Y-1")])
    assert make_executor(c).cancel_protective_stops() == 2 and c.cancelled == ["a", "c"]


# ── main.protect_unbracketed_positions ───────────────────────────────────────

class Fetcher:
    def __init__(self, positions):
        self.positions = positions

    def get_positions(self):
        return self.positions


class Store:
    def __init__(self, stops):
        self.stops = stops

    def get_latest_stops(self, symbols):
        return {s: {"stop_loss": v} for s, v in self.stops.items() if s in symbols}


class Exec:
    def __init__(self, gtc=()):
        self.gtc, self.placed = set(gtc), []

    def has_gtc_stop(self, symbol):
        return symbol in self.gtc

    def place_protective_stop(self, symbol, qty, stop):
        self.placed.append((symbol, qty, round(stop, 4)))
        return f"o-{symbol}"


def pos(sym, qty=5, avg=10.0, price=10.5, side="long"):
    return {"symbol": sym, "qty": qty, "avg_entry_price": avg, "current_price": price, "side": side}


def test_unprotected_position_gets_its_entry_stop():
    ex = Exec()
    out = main.protect_unbracketed_positions(Fetcher([pos("A")]), ex, Store({"A": 9.4}))
    assert ex.placed == [("A", 5, 9.4)] and out[0]["order_id"] == "o-A"


def test_position_with_a_working_gtc_stop_is_left_alone():
    ex = Exec(gtc={"A"})
    assert main.protect_unbracketed_positions(Fetcher([pos("A")]), ex, Store({"A": 9.4})) == [] and ex.placed == []


def test_fallback_to_percentage_stop_when_no_entry_stop_is_stored():
    ex = Exec()
    main.protect_unbracketed_positions(Fetcher([pos("A", avg=10.0)]), ex, Store({}))
    assert ex.placed[0][2] == pytest.approx(10.0 * (1 - main.config.risk.stop_loss_pct))


def test_price_already_below_the_stop_uses_three_percent_under_market():
    ex = Exec()
    main.protect_unbracketed_positions(Fetcher([pos("A", price=9.0)]), ex, Store({"A": 9.4}))
    assert ex.placed[0][2] == pytest.approx(9.0 * 0.97)


def test_fractional_and_short_positions_are_skipped():
    ex = Exec()
    main.protect_unbracketed_positions(Fetcher([pos("A", qty=0.5), pos("B", side="short")]), ex, Store({}))
    assert ex.placed == []


def test_one_failure_does_not_stop_the_others():
    class Boom(Exec):
        def has_gtc_stop(self, symbol):
            if symbol == "A":
                raise RuntimeError("api")
            return False
    ex = Boom()
    out = main.protect_unbracketed_positions(Fetcher([pos("A"), pos("B")]), ex, Store({"B": 9.4}))
    assert [o["symbol"] for o in out] == ["B"]
