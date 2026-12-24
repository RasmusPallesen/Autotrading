"""Daily evaluation: pairing, per-trade metrics, flags, report assembly, analysis validation, rendering."""
import json
import os
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

from evaluator import analysis, metrics, render, run, sources

ET = ZoneInfo("America/New_York")
DAY = date(2026, 12, 3)


def at(h, m=0, day=DAY):
    return datetime(day.year, day.month, day.day, h, m, tzinfo=ET).astimezone(timezone.utc)


def fill(oid, sym, side, qty, px, ts, kind="market"):
    return {"order_id": oid, "symbol": sym, "side": side, "qty": qty, "price": px, "ts": ts, "kind": kind}


def bar(ts, o, h, l, c, v=1000):
    return {"ts": ts, "o": o, "h": h, "l": l, "c": c, "v": v}


# ── pairing ──────────────────────────────────────────────────────────────────

def test_fifo_pairs_partial_lots_across_days():
    fills = [fill("b1", "X", "BUY", 3, 10.0, at(10, day=date(2026, 12, 1))), fill("b2", "X", "BUY", 2, 11.0, at(10)),
             fill("s1", "X", "SELL", 4, 12.0, at(14))]
    matches, open_lots = metrics.pair_fifo(fills)
    assert [(m["qty"], m["entry_px"]) for m in matches] == [(3, 10.0), (1, 11.0)]
    assert open_lots[0]["qty"] == 1 and open_lots[0]["px"] == 11.0


def test_sell_without_known_buy_is_flagged_unknown():
    matches, _ = metrics.pair_fifo([fill("s1", "X", "SELL", 2, 5.0, at(14))])
    assert matches[0]["entry_px"] is None


# ── reviews ──────────────────────────────────────────────────────────────────

DAYBAR = {"o": 10.0, "h": 12.0, "l": 9.0, "c": 11.0, "vwap": 10.5, "prev_c": 9.8}


def test_buy_review_close_excursions_and_range_position():
    f = fill("b1", "X", "BUY", 2, 10.0, at(10))
    bars = [bar(at(9, 59), 9, 9.5, 8.5, 9), bar(at(10, 1), 10, 12.0, 9.5, 11), bar(at(11), 11, 11.5, 9.0, 10.8)]
    r = metrics.review_buy(f, bars, DAYBAR, [])
    assert r["return_to_close"] == pytest.approx(0.10)
    assert r["mfe"] == pytest.approx(0.20) and r["mae"] == pytest.approx(-0.10)      # the 08:30 bar is before the fill
    assert r["range_position"] == pytest.approx(1 / 3) and r["vs_day_vwap"] == pytest.approx(10 / 10.5 - 1)
    assert r["status"] == "open" and r["time_et"] == "10:00"


def test_buy_review_attaches_the_exit():
    b = fill("b1", "X", "BUY", 2, 10.0, at(10))
    s = fill("s1", "X", "SELL", 2, 10.5, at(11), "stop")
    matches, _ = metrics.pair_fifo([b, s])
    r = metrics.review_buy(b, [], DAYBAR, matches)
    assert r["status"] == "closed" and r["exit_price"] == 10.5 and r["realized"] == pytest.approx(0.05) and r["hold_minutes"] == 60


def test_sell_review_measures_what_happened_after():
    m = metrics.pair_fifo([fill("b1", "X", "BUY", 2, 10.0, at(10)), fill("s1", "X", "SELL", 2, 9.5, at(11), "stop")])[0][0]
    bars = [bar(at(10, 30), 10, 10.1, 9.4, 9.6), bar(at(12), 9.6, 11.2, 9.5, 11.0)]
    r = metrics.review_sell(m, bars, DAYBAR)
    assert r["realized"] == pytest.approx(-0.05) and r["realized_usd"] == pytest.approx(-1.0)
    assert r["vs_close"] == pytest.approx(11 / 9.5 - 1) and r["high_after"] == pytest.approx(11.2 / 9.5 - 1)


def test_summary_totals():
    buys = [{"qty": 2, "price": 10, "close": 11}, {"qty": 1, "price": 5, "close": 4}]
    sells = [{"qty": 2, "price": 9.5, "close": 11, "realized": -0.05, "realized_usd": -1.0},
             {"qty": 1, "price": 8, "close": 8, "realized": 0.1, "realized_usd": 0.8}]
    s = metrics.summarise(buys, sells, [{"unrealized_pl": 2.5}], 0.01, 0.005)
    assert s["realized_usd"] == -0.2 and s["wins"] == 1 and s["losses"] == 1 and s["buys_green_at_close"] == 1
    assert s["buys_to_close_usd"] == 1.0 and s["held_to_close_delta_usd"] == 3.0 and s["unrealized_usd"] == 2.5


# ── flags ────────────────────────────────────────────────────────────────────

def test_flags_cover_the_patterns_seen_in_production():
    buys = [{"symbol": "ARVN", "time_et": "13:07", "vs_vwap_at_decision": 0.03, "return_to_close": -0.02, "mae": -0.06,
             "rationale_mismatch": "rationale says -1.08% vs VWAP, snapshot has +3.00%"}]
    sells = [{"symbol": "ARVN", "time_et": "12:54", "kind": "stop", "price": 7.7, "close": 8.2, "entry_price": 8.0,
              "vs_close": 0.065, "hold_minutes": 40, "realized": -0.04}]
    codes = {f["code"] for f in metrics.compute_flags(buys, sells, [{"symbol": "UMAC", "count": 20, "first": "09:55", "last": "16:07"}], {})}
    assert codes == {"approved_not_executed", "short_holds", "sold_before_rally", "stopped_then_recovered", "bought_extended",
                     "rebuy_after_sale", "deep_adverse_move", "rationale_vs_context"}


def test_no_flags_on_a_quiet_day():
    assert metrics.compute_flags([], [], [], {}) == []


# ── broker orders ────────────────────────────────────────────────────────────

def order(oid, side, qty, px, ts, otype="market", cid="x", klass="simple"):
    e = lambda v: SimpleNamespace(value=v)
    return SimpleNamespace(id=oid, symbol="X", side=e(side), filled_qty=str(qty), filled_avg_price=str(px), filled_at=ts,
                           order_type=e(otype), client_order_id=cid, order_class=e(klass))


def test_orders_become_fills_with_kinds():
    fills = sources.orders_to_fills([
        order("1", "buy", 2, 10, at(10)), order("2", "sell", 2, 9.5, at(11), "stop", klass="bracket"),
        order("3", "sell", 1, 11, at(12), "limit", klass="bracket"), order("4", "sell", 1, 9, at(13), "stop", cid="protect-X-1"),
        order("5", "buy", 0, 0, at(14))])
    assert [(f["order_id"], f["side"], f["kind"]) for f in fills] == [("1", "BUY", "market"), ("2", "SELL", "stop"),
                                                                        ("3", "SELL", "target"), ("4", "SELL", "protective_stop")]


def test_agent_sells_are_labelled_from_the_executions_table():
    fills = [fill("s1", "X", "SELL", 1, 9, at(11)), fill("s2", "X", "SELL", 1, 9, at(12)), fill("s3", "X", "SELL", 1, 9, at(13))]
    sources.refine_kinds(fills, {"s1": {"extra": {"source": "stop_monitor", "reason": "stop-loss"}},
                                 "s2": {"extra": {"source": "opportunity_sell"}}})
    assert [f["kind"] for f in fills] == ["software_stop", "opportunity_sell", "market"]


# ── journal normalisation ────────────────────────────────────────────────────

def test_log_lines_group_after_masking_numbers_and_symbols():
    a = sources.normalise("2026-12-03 14:50:49,750  WARNING  execution.alpaca_executor BUY NVO skipped - bracket qty=0 at price=$41.80")
    b = sources.normalise("2026-12-03 14:55:00,100  WARNING  execution.alpaca_executor BUY AMD skipped - bracket qty=0 at price=$195.20")
    assert a[0] == "WARNING" and "qty=N" in a[1] and "$41.80" not in a[1]
    assert sources.normalise("plain text without a level") is None


# ── report assembly ──────────────────────────────────────────────────────────

class FakeBars:
    feed_used = "sip"

    def daily(self, sym, day):
        return {"SPY": {"o": 600, "h": 606, "l": 599, "c": 603, "vwap": 602, "prev_c": 600}}.get(sym, DAYBAR)

    def minute(self, sym, day):
        return [bar(at(10, 1), 10, 12.0, 9.5, 11)]


def decision(sym, action, approved, ts, conf=0.8, reason="Approved", rationale="r"):
    return {"ts": ts, "symbol": sym, "action": action, "confidence": conf, "rationale": rationale, "urgency": "MEDIUM",
            "approved": approved, "approval_reason": reason, "notional": 12}


def make_report():
    fills = [fill("b1", "X", "BUY", 2, 10.0, at(10)), fill("s1", "X", "SELL", 2, 10.5, at(11), "stop"),
             fill("b2", "Y", "BUY", 1, 20.0, at(13))]
    decisions = [decision("X", "BUY", 1, at(9, 59)), decision("Y", "BUY", 1, at(12, 59)),
                 decision("U", "BUY", 1, at(10)), decision("U", "BUY", 1, at(15)),
                 decision("B", "BUY", 0, at(11), reason="Trade notional $7.39 below minimum $10"),
                 decision("X", "SELL", 1, at(10, 59))]
    positions = [{"symbol": "Y", "qty": 1, "avg_entry": 20, "price": 21, "unrealized_pl": 1.0, "unrealized_plpc": 0.05, "market_value": 21}]
    execs = {"b1": {"extra": {"source": "news_hot"}, "stop": 9.4, "target": 12.0}}
    return run.build_report(DAY, fills, execs, decisions, positions, FakeBars(), [{"agent": "trading", "calls": 100, "tokens": 5}],
                            {"trading": {"warnings": []}}, 0.012, [])


def test_report_assembly():
    r = make_report()
    assert r["date"] == "2026-12-03" and r["market"]["feed"] == "sip" and r["market"]["spy_return"] == pytest.approx(0.005)
    buys = [t for t in r["trades"] if t["side"] == "BUY"]
    assert {b["symbol"] for b in buys} == {"X", "Y"} and buys[0]["source"] == "news_hot" and buys[0]["confidence"] == 0.8
    assert r["summary"]["realized_usd"] == pytest.approx(1.0) and r["summary"]["equity_return"] == 0.012
    assert r["missed"]["unexecuted_approvals"] == [{"symbol": "U", "count": 2, "first": "10:00", "last": "15:00", "reason": None}]
    assert r["missed"]["blocked_buys"][0]["symbol"] == "B" and r["missed"]["blocked_buys"][0]["day_return"] == pytest.approx(0.10)
    assert {f["code"] for f in r["flags"]} >= {"approved_not_executed"}
    json.dumps(r, default=str)


def test_buy_is_judged_by_the_rationale_stored_with_its_own_order():
    """INTC 22 Dec: a news_hot order at 15:52 was compared with the rationale of a blocked 14:51 decision and wrongly flagged."""
    old = {**decision("X", "BUY", 1, at(9, 0)), "rationale": "RSI 35.2 (oversold)"}
    extra = {"source": "news_hot", "ctx": {"rsi": 48.2}, "rationale": "RSI 48.2 neutral", "confidence": 0.71, "urgency": "HIGH"}

    def buy(extra):
        r = run.build_report(DAY, [fill("b1", "X", "BUY", 2, 10.0, at(10))], {"b1": {"extra": extra}}, [old], [], FakeBars(), [],
                             {"trading": {"warnings": []}}, 0.0, [])
        return next(t for t in r["trades"] if t["side"] == "BUY")

    b = buy(extra)
    assert b["rationale"] == "RSI 48.2 neutral" and b["confidence"] == 0.71 and "rationale_mismatch" not in b
    assert buy({"source": "watchlist", "ctx": {"rsi": 48.2}})["rationale_mismatch"]      # orders without a stored rationale: as before


def test_buy_rejected_by_the_decision_engine_is_listed_as_blocked():
    d = {**decision("TSLA", "HOLD", 1, at(10)), "rationale": "BUY rejected: rationale RSI 25.9 vs snapshot RSI 41.9. Model rationale: x"}
    r = run.build_report(DAY, [], {}, [d], [], FakeBars(), [], {"trading": {"warnings": []}}, 0.0, [])
    b = r["missed"]["blocked_buys"][0]
    assert b["symbol"] == "TSLA" and b["reason"].startswith("blocked: rationale RSI 25.9") and not r["missed"]["unexecuted_approvals"]


def test_unexecuted_approval_carries_the_agents_reason():
    """16 Dec: approved pre-market BUYs ended without an order; the order tracker journals why."""
    fills = []
    decisions = [decision("LLY", "BUY", 1, at(9, 2)),
                 decision("LLY", "BUY", 0, at(9, 3), reason="not executed: watchdog: no order 61s after risk approval (watchlist)")]
    r = run.build_report(DAY, fills, {}, decisions, [], FakeBars(), [], {"trading": {"warnings": []}}, 0.0, [])
    u = r["missed"]["unexecuted_approvals"][0]
    assert u["symbol"] == "LLY" and u["reason"].startswith("not executed: watchdog")
    assert r["missed"]["blocked_buys"] == []           # not double-counted as a blocked buy
    flag = next(f for f in r["flags"] if f["code"] == "approved_not_executed")
    assert "watchdog: no order" in flag["evidence"][0]


# ── analysis ─────────────────────────────────────────────────────────────────

def test_analysis_output_is_validated_and_clamped():
    raw = {"headline": "x" * 900, "summary": ["a"] * 20, "trade_reviews": [{"order_id": "b1", "verdict": "super", "comment": "ok"},
                                                                          {"order_id": "ghost", "verdict": "god", "comment": "?"}],
           "findings": [{"title": "t", "area": "trading", "severity": "kritisk", "evidence": "e", "repeated": 1, "suggestion": "s"}] * 9,
           "prompts": [{"title": "p", "priority": "høj", "files": ["a.py"], "prompt": "do it"}, {"title": "no prompt"}]}
    v = analysis.validate(raw, {"b1"})
    assert len(v["headline"]) == 300 and len(v["summary"]) == 6 and len(v["findings"]) == analysis.MAX_FINDINGS
    assert v["trade_reviews"] == [{"order_id": "b1", "verdict": "neutral", "comment": "ok"}]
    assert v["findings"][0]["severity"] == "middel" and v["prompts"] == [{"title": "p", "priority": "høj", "files": ["a.py"], "prompt": "do it"}]


def test_extract_json_handles_fences_and_noise():
    assert analysis.extract_json("```json\n{\"a\": 1}\n```") == {"a": 1}
    assert analysis.extract_json("Here you go: {\"a\": 2} thanks") == {"a": 2}
    assert analysis.extract_json("no json") is None


class LLM:
    def __init__(self, text=None, boom=False):
        self.text, self.boom, self.prompts = text, boom, []

    def complete(self, system, user, model=None, max_tokens=0):
        self.prompts.append((system, user))
        if self.boom:
            raise RuntimeError("cli paused")
        return SimpleNamespace(text=self.text)


def test_llm_analysis_and_fallback():
    r = make_report()
    llm = LLM(json.dumps({"headline": "h", "summary": ["s"], "trade_reviews": [{"order_id": "b1", "verdict": "god", "comment": "fin"}],
                          "findings": [], "prompts": [{"title": "p", "prompt": "ændr main.py"}]}))
    out = analysis.analyse(llm, "m", r, [{"date": "2026-12-02"}])
    assert out["source"] == "llm" and out["prompts"][0]["prompt"] == "ændr main.py"
    system, user = llm.prompts[0]
    assert "Danish" in system and "REPOSITORY MAP" in user and "2026-12-02" in user and "approved_not_executed" in user
    assert analysis.analyse(LLM(boom=True), "m", r) is None and analysis.analyse(LLM("nonsense"), "m", r) is None
    rules = analysis.rules_analysis(r)
    assert rules["source"] == "rules" and rules["findings"] and rules["prompts"] == []


def test_merge_reviews_puts_verdicts_on_the_trades():
    r = make_report()
    run.merge_reviews(r, {"trade_reviews": [{"order_id": "b1", "verdict": "god", "comment": "fin"}]})
    assert next(t for t in r["trades"] if t["order_id"] == "b1")["verdict"] == "god"


# ── rendering and storage ────────────────────────────────────────────────────

def test_site_files_and_email(tmp_path):
    r = make_report()
    r["analysis"] = analysis.rules_analysis(r)
    r["analysis"]["prompts"] = [{"title": "T", "priority": "høj", "files": [], "prompt": "<b>do</b> it"}]
    render.write_site([r], str(tmp_path))
    data = tmp_path / "evalueringer" / "data"
    assert json.loads((data / "2026-12-03.json").read_text())["date"] == "2026-12-03"
    idx = json.loads((data / "index.json").read_text())
    assert idx[0]["date"] == "2026-12-03" and idx[0]["buys"] == 2
    assert "2026-12-03" in render.email_subject(r) and "PROMPT-FORSLAG" in render.email_text(r)
    html = render.email_html(r)
    assert "&lt;b&gt;do&lt;/b&gt; it" in html and "<b>do</b> it" not in html           # prompts are escaped


def test_store_roundtrip(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from storage import trade_store as ts_mod
    monkeypatch.setattr(ts_mod, "DB_PATH", tmp_path / "t" / "trades.db")      # never touch the project's own database
    st = run.EvalStore(ts_mod.TradeStore())
    r = make_report(); r["analysis"] = analysis.rules_analysis(r)
    assert not st.exists(DAY)
    st.save(r); st.save(r)
    assert st.exists(DAY) and len(st.load_all()) == 1


# ── which day ────────────────────────────────────────────────────────────────

class Cal:
    def __init__(self, closed=()):
        self.closed = set(closed)

    def day_info(self, d):
        from common.market_schedule import DayInfo
        return DayInfo(d.weekday() < 5 and d not in self.closed)


def test_target_day_waits_for_the_close_and_skips_holidays():
    thu = datetime(2026, 12, 3, 16, 29, tzinfo=ET)
    assert run.target_day(Cal(), thu) == date(2026, 12, 2)                                 # not 16:30 yet
    assert run.target_day(Cal(), thu + timedelta(minutes=2)) == date(2026, 12, 3)
    sat = datetime(2026, 12, 5, 12, 0, tzinfo=ET)
    assert run.target_day(Cal(), sat) == date(2026, 12, 4)
    assert run.target_day(Cal(closed=[date(2026, 12, 4)]), sat) == date(2026, 12, 3)


def test_fetch_fills_builds_a_valid_broker_request():
    pytest.importorskip("alpaca")
    seen = {}

    class Client:
        def get_orders(self, req):
            seen["req"] = req
            return [order("1", "buy", 2, 10, at(10))]

    fills = sources.fetch_fills(Client(), DAY)
    req = seen["req"]
    assert fills[0]["symbol"] == "X" and req.limit == 500 and req.nested is False
    assert req.after < req.until and (req.until - req.after).days == sources.LOOKBACK_DAYS + 1


def test_bar_source_falls_back_to_iex_and_parses_daily_bars():
    pytest.importorskip("alpaca")

    class Resp:
        def __init__(self, bars):
            self.data = {"X": bars}

    def b(d, c):
        return SimpleNamespace(timestamp=datetime(d.year, d.month, d.day, 4, tzinfo=timezone.utc), open=c, high=c + 1, low=c - 1, close=c, volume=100, vwap=c)

    class Client:
        feeds = []

        def get_stock_bars(self, req):
            Client.feeds.append(req.feed.value if hasattr(req.feed, "value") else req.feed)
            if len(Client.feeds) == 1:
                raise RuntimeError("subscription does not permit SIP")
            return Resp([b(DAY - timedelta(days=1), 9.0), b(DAY, 10.0)])

    src = sources.BarSource(Client())
    d = src.daily("X", DAY)
    assert d["c"] == 10.0 and d["prev_c"] == 9.0 and src.feed_used == "iex" and len(Client.feeds) == 2


def test_sip_request_never_reaches_into_recent_data_and_is_not_retried_when_the_plan_lacks_it():
    pytest.importorskip("alpaca")
    seen = []

    class Resp:
        data = {"X": []}

    class Client:
        def get_stock_bars(self, req):
            feed = req.feed.value if hasattr(req.feed, "value") else req.feed
            end = req.end.replace(tzinfo=timezone.utc) if req.end.tzinfo is None else req.end     # the request stores naive UTC
            seen.append((feed, end))
            if feed == "sip" and end > datetime.now(timezone.utc) - timedelta(minutes=15):
                raise RuntimeError('{"message":"subscription does not permit querying recent SIP data"}')
            return Resp()

    past_day = (datetime.now(ET) - timedelta(days=5)).date()
    src = sources.BarSource(Client())
    src.minute("X", past_day)                              # a day in the past: SIP is fine
    assert seen[0][0] == "sip" and src.feed_used == "sip"
    future_day = (datetime.now(ET) + timedelta(days=1)).date()
    src2 = sources.BarSource(Client())
    seen.clear()
    src2.daily("X", future_day)                            # end would be in the future: clamped, so no refusal
    assert all(end <= datetime.now(timezone.utc) - timedelta(minutes=15) for feed, end in seen if feed == "sip")


def test_plan_without_sip_switches_to_iex_once():
    pytest.importorskip("alpaca")
    feeds = []

    class Resp:
        data = {"X": []}

    class Client:
        def get_stock_bars(self, req):
            feed = req.feed.value if hasattr(req.feed, "value") else req.feed
            feeds.append(feed)
            if feed == "sip":
                raise RuntimeError("subscription does not permit querying recent SIP data")
            return Resp()

    past_day = (datetime.now(ET) - timedelta(days=5)).date()
    src = sources.BarSource(Client())
    src.minute("X", past_day); src.minute("Y", past_day); src.daily("X", past_day)
    assert feeds == ["sip", "iex", "iex", "iex"] and src.feed_used == "iex"


# ── email ────────────────────────────────────────────────────────────────────

def test_stored_report_can_be_emailed_again(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from storage import trade_store as ts_mod
    monkeypatch.setattr(ts_mod, "DB_PATH", tmp_path / "t" / "trades.db")
    st = run.EvalStore(ts_mod.TradeStore())
    r = make_report(); r["analysis"] = analysis.rules_analysis(r)
    sent = []
    assert run.resend_stored(st, DAY, send=lambda *a: sent.append(a) or True) is False and not sent     # nothing stored yet
    st.save(r)
    assert run.resend_stored(st, DAY, send=lambda subj, html, text: sent.append((subj, html, text)) or True) is True
    assert "2026-12-03" in sent[0][0] and "PROMPT" in sent[0][2] or "FUND" in sent[0][2] or sent[0][2]


class Resp:
    def __init__(self, code=200, body=None, text=""):
        self.status_code, self._body, self.text = code, body or {}, text

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(str(self.status_code))


def test_mailer_reports_status_and_failures(monkeypatch, caplog):
    from common import mailer
    monkeypatch.setenv("RESEND_API_KEY", "re_x")
    monkeypatch.setenv("EVALUATOR_EMAIL_TO", "me@example.com")
    monkeypatch.setattr(mailer.time, "sleep", lambda s: None)
    calls = {}
    monkeypatch.setattr(mailer.requests, "post", lambda url, **kw: calls.setdefault("post", kw) and Resp(200, {"id": "abc"}))
    monkeypatch.setattr(mailer.requests, "get", lambda url, **kw: Resp(200, {"last_event": "delivered"}))
    import logging
    with caplog.at_level(logging.INFO):
        assert mailer.send_email("s", "<b>h</b>", "t") is True
    assert "status: delivered" in caplog.text and "m***@example.com" in caplog.text and "me@example.com" not in caplog.text
    assert "onboarding@resend.dev" in caplog.text                                 # the spam warning for the shared sender

    monkeypatch.setattr(mailer.requests, "get", lambda url, **kw: Resp(200, {"last_event": "bounced"}))
    assert mailer.send_email("s", "h") is False

    monkeypatch.setattr(mailer.requests, "post", lambda url, **kw: Resp(403, text="only your own address"))
    assert mailer.send_email("s", "h") is False


def test_mailer_without_key_does_nothing(monkeypatch):
    from common import mailer
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    assert mailer.send_email("s", "h") is False
