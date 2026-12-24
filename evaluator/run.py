"""
Daily evaluation agent. Runs once after the US close (systemd timer), then:
  1. compares every fill of the day with the closing price (and the move after the fill),
  2. asks the language model for findings and ready-to-use change prompts,
  3. stores the report, publishes it under /evalueringer/ on the performance site, and emails it.

    python -m evaluator.run                      # latest completed trading day, skipped if already done
    python -m evaluator.run --date 2026-12-03 --force --no-email
    python -m evaluator.run --no-llm --dry-run   # rule-based only, print the report, write nothing
"""

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from evaluator import analysis, metrics, render, sources

logger = logging.getLogger("evaluator")
ET = ZoneInfo("America/New_York")
JOURNAL_UNITS = {"trading": "trading-live", "research": "trading-research", "news": "trading-news"}


# ── store (DB copy of every report: history for the next evaluation, backup of the site files) ──

class EvalStore:
    def __init__(self, trade_store):
        self.db = trade_store
        self.db._execute("CREATE TABLE IF NOT EXISTS evaluations (day TEXT PRIMARY KEY, created_at TEXT, report_json TEXT)", ())

    def exists(self, day: date) -> bool:
        return bool(self.db._fetchall("SELECT 1 FROM evaluations WHERE day = %s", (day.isoformat(),)))

    def save(self, report: dict) -> None:
        self.db._execute("DELETE FROM evaluations WHERE day = %s", (report["date"],))
        self.db._execute("INSERT INTO evaluations (day, created_at, report_json) VALUES (%s, %s, %s)",
                         (report["date"], report["generated_at"], json.dumps(report, default=str)))

    def load_all(self, limit: int = 120) -> List[dict]:
        rows = self.db._fetchall("SELECT report_json FROM evaluations ORDER BY day DESC LIMIT %s", (limit,))
        return [json.loads(r["report_json"]) for r in rows]


# ── report ───────────────────────────────────────────────────────────────────

def _decision_for(decisions: List[dict], symbol: str, action: str, before, approved: Optional[bool] = None) -> Optional[dict]:
    cands = [d for d in decisions if d["symbol"] == symbol and d["action"] == action and d["ts"] and d["ts"] <= before
             and (approved is None or bool(d["approved"]) == approved)]
    return cands[-1] if cands else None


def _et_hm(ts) -> str:
    return ts.astimezone(ET).strftime("%H:%M")


def build_report(day: date, fills: List[dict], executions: Dict[str, dict], decisions: List[dict],
                 positions: List[dict], bars, usage: List[dict], journal: Dict[str, dict],
                 equity_return: Optional[float], notes: Optional[List[str]] = None) -> dict:
    """Assemble the report from already-fetched inputs. `bars` offers daily(symbol, day) / minute(symbol, day)."""
    notes = list(notes or [])
    start, end = sources.day_bounds_utc(day)
    sources.refine_kinds(fills, executions)
    matches, _open = metrics.pair_fifo(fills)
    todays_buys = [f for f in fills if f["side"] == "BUY" and start <= f["ts"] < end]
    todays_matches = [m for m in matches if start <= m["exit_ts"] < end]

    symbols = sorted({f["symbol"] for f in todays_buys} | {m["symbol"] for m in todays_matches} | {p["symbol"] for p in positions})
    daily, minute = {}, {}
    for sym in symbols:
        try:
            daily[sym] = bars.daily(sym, day)
            minute[sym] = bars.minute(sym, day)
        except Exception as e:
            notes.append(f"Ingen kursdata for {sym} ({type(e).__name__}).")
            daily.setdefault(sym, None)
            minute.setdefault(sym, [])

    buys = []
    for f in todays_buys:
        r = metrics.review_buy(f, minute.get(f["symbol"], []), daily.get(f["symbol"]), matches)
        ex = executions.get(f["order_id"], {})
        dec = _decision_for(decisions, f["symbol"], "BUY", f["ts"], approved=True)
        extra = ex.get("extra") or {}
        if extra.get("rationale"):                  # stored with the order: the journal may only hold an older decision
            dec = {k: extra.get(k) for k in ("confidence", "urgency", "rationale")}
        r.update({"source": extra.get("source"), "stop": ex.get("stop"), "target": ex.get("target")})
        ctx = extra.get("ctx")                      # the numbers the model was shown, stored with the order
        if ctx:
            r["ctx"] = ctx
            r["vs_vwap_at_decision"] = ctx.get("vs_vwap")
        if dec:
            r.update({"confidence": dec["confidence"], "urgency": dec["urgency"], "rationale": (dec["rationale"] or "")[:300]})
            if ctx and dec["rationale"]:
                from agent.decision_engine import validate_rationale_vs_snapshot
                ok, why = validate_rationale_vs_snapshot(dec["rationale"], ctx)
                if not ok:
                    r["rationale_mismatch"] = why
        buys.append(r)
    sells = []
    for m in todays_matches:
        r = metrics.review_sell(m, minute.get(m["symbol"], []), daily.get(m["symbol"]))
        ex = executions.get(m["exit_order_id"], {})
        r["source"] = (ex.get("extra") or {}).get("source")
        dec = _decision_for(decisions, m["symbol"], "SELL", m["exit_ts"])
        if dec:
            r.update({"confidence": dec["confidence"], "rationale": (dec["rationale"] or "")[:300]})
        if m["entry_px"] is None:
            notes.append(f"Salget af {m['symbol']} kunne ikke parres med et køb inden for opslagsvinduet (indgangskurs ukendt).")
        sells.append(r)

    # decisions that did not lead to a trade
    bought_symbols = {b["symbol"] for b in buys}
    approved: Dict[str, List[dict]] = {}
    blocked: Dict[tuple, dict] = {}
    not_executed_reason: Dict[str, str] = {}
    from agent.decision_engine import REJECTED_BUY_PREFIX
    for d in decisions:
        if d["action"] == "HOLD" and (d["rationale"] or "").startswith(REJECTED_BUY_PREFIX):
            # journalled as a HOLD by the decision engine, but the model wanted to buy
            d = {**d, "action": "BUY", "approved": 0, "approval_reason": "blocked: " + d["rationale"][len(REJECTED_BUY_PREFIX):].strip()}
        if d["action"] != "BUY":
            continue
        reason = d["approval_reason"] or ""
        if not d["approved"] and reason.startswith(("not executed:", "blocked:")):
            not_executed_reason[d["symbol"]] = reason      # the agent's own explanation (latest wins)
        if not d["approved"] and reason.startswith("not executed:"):
            continue                                       # shown with the unexecuted approval, not as a blocked buy
        if d["approved"]:
            approved.setdefault(d["symbol"], []).append(d)
        else:
            key = (d["symbol"], (d["approval_reason"] or "")[:90])
            b = blocked.setdefault(key, {"symbol": d["symbol"], "reason": key[1], "count": 0, "max_conf": 0.0})
            b["count"] += 1
            b["max_conf"] = max(b["max_conf"], float(d["confidence"] or 0))
    unexecuted = [{"symbol": s, "count": len(ds), "first": _et_hm(ds[0]["ts"]), "last": _et_hm(ds[-1]["ts"]),
                   "reason": not_executed_reason.get(s)}
                  for s, ds in sorted(approved.items()) if s not in bought_symbols and s not in {p["symbol"] for p in positions}]
    blocked_list = sorted(blocked.values(), key=lambda b: -b["count"])[:12]
    for b in blocked_list:
        try:
            dbar = daily.get(b["symbol"]) or bars.daily(b["symbol"], day)
            b["day_return"] = metrics.pct(dbar["o"], dbar["c"]) if dbar else None
        except Exception:
            b["day_return"] = None

    spy = None
    try:
        sd = bars.daily("SPY", day)
        spy = metrics.pct(sd["prev_c"], sd["c"]) if sd and sd.get("prev_c") else None
    except Exception:
        notes.append("Ingen S&P 500-data (SPY).")

    summary = metrics.summarise(buys, sells, positions, equity_return, spy)
    flags = metrics.compute_flags(buys, sells, unexecuted, {})
    for u in positions:
        u["close"] = (daily.get(u["symbol"]) or {}).get("c")
    return {
        "date": day.isoformat(), "generated_at": datetime.now(ET).astimezone().isoformat(timespec="seconds"), "version": 1,
        "market": {"feed": getattr(bars, "feed_used", None), "spy_return": spy},
        "summary": summary, "trades": buys + sells, "open_positions": positions,
        "missed": {"unexecuted_approvals": unexecuted, "blocked_buys": blocked_list},
        "health": {"usage": usage, "journal": journal}, "flags": flags, "data_quality": notes,
    }


def merge_reviews(report: dict, analysis_result: dict) -> None:
    by_id = {r["order_id"]: r for r in analysis_result.get("trade_reviews", [])}
    for t in report["trades"]:
        r = by_id.get(t["order_id"])
        if r:
            t["verdict"], t["comment"] = r["verdict"], r["comment"]


def previous_summaries(reports: List[dict], day: date, n: int = 3) -> List[dict]:
    out = []
    for r in sorted((x for x in reports if x["date"] < day.isoformat()), key=lambda x: x["date"], reverse=True)[:n]:
        a = r.get("analysis") or {}
        out.append({"date": r["date"], "headline": a.get("headline"), "flags": [f["code"] for f in r.get("flags", [])],
                    "findings": [f["title"] for f in a.get("findings", [])], "prompts": [p["title"] for p in a.get("prompts", [])]})
    return out


# ── which day ────────────────────────────────────────────────────────────────

def target_day(calendar, now: Optional[datetime] = None, post_delay_min: int = 30) -> date:
    """Latest trading day whose close + delay has passed."""
    now = (now or datetime.now(ET)).astimezone(ET)
    d = now.date()
    for _ in range(10):
        info = calendar.day_info(d)
        if info.is_trading_day:
            done = datetime.combine(d, info.close_et, tzinfo=ET) + timedelta(minutes=post_delay_min)
            if now >= done:
                return d
        d -= timedelta(days=1)
    return d


def resend_stored(estore: "EvalStore", day: date, send=None) -> bool:
    """Email the already stored report for `day` (no recomputation, no model call)."""
    report = next((r for r in estore.load_all() if r["date"] == day.isoformat()), None)
    if report is None:
        logger.error("No stored report for %s - run the evaluation first", day)
        return False
    if send is None:
        from common.mailer import send_email as send
    return bool(send(render.email_subject(report), render.email_html(report), render.email_text(report)))


# ── main ─────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--email-only", action="store_true", help="send the stored report for the day by email again; compute nothing")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--site-dir", default=os.getenv("EVALUATOR_SITE_DIR", "/var/www/trader"))
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(message)s", stream=sys.stdout)

    import config
    from alpaca.trading.client import TradingClient
    from common.market_schedule import MarketCalendar
    from storage.trade_store import TradeStore
    from trader_site import build_data

    client = TradingClient(config.alpaca.api_key, config.alpaca.secret_key, paper=config.alpaca.paper)
    calendar = MarketCalendar(client)
    day = date.fromisoformat(args.date) if args.date else target_day(calendar)
    if not calendar.day_info(day).is_trading_day:
        logger.info("%s was not a trading day - nothing to evaluate", day)
        return 0

    trade_store = TradeStore()
    estore = EvalStore(trade_store)
    if args.email_only:
        return 0 if resend_stored(estore, day) else 1
    if estore.exists(day) and not args.force and not args.dry_run:
        logger.info("%s has already been evaluated (use --force to redo it)", day)
        return 0

    notes: List[str] = []
    fills = sources.fetch_fills(client, day)
    executions = sources.fetch_executions(trade_store, day)
    decisions = sources.fetch_decisions(trade_store, day)
    positions = sources.fetch_open_positions(client)
    bars = sources.BarSource()
    try:
        usage = sources.fetch_usage(trade_store, day)
    except Exception as e:
        usage, notes = [], notes + [f"Forbrug kunne ikke hentes ({type(e).__name__})."]
    journal = sources.journal_summary(JOURNAL_UNITS, day)
    equity_return = None
    try:
        dates, equity, flows, adjusted, _ = build_data.fetch_alpaca()
        d, idx, rets = build_data.twr_series(dates, equity, flows)
        if d and d[-1] == day:
            equity_return = rets[-1]
        if not adjusted:
            notes.append("Indskud/udbetalinger kunne ikke trækkes fra dagens afkast.")
    except Exception as e:
        notes.append(f"Kontoens dagsafkast kunne ikke beregnes ({type(e).__name__}).")

    report = build_report(day, fills, executions, decisions, positions, bars, usage, journal, equity_return, notes)
    if bars.feed_used and bars.feed_used != "sip":
        report["data_quality"].append(f"Kursdata fra {bars.feed_used.upper()} (ikke den konsoliderede lukkekurs).")

    previous = previous_summaries(estore.load_all(), day)
    result = None
    if not args.no_llm:
        from llm import LLMClient
        # Subscription CLI unless you chose otherwise for this agent (LLM_BACKEND_EVALUATOR): the generic
        # LLM_BACKEND default is the paid API, which is not what this agent should silently use.
        llm = LLMClient("evaluator", default_model=os.getenv("EVALUATOR_MODEL", "claude-sonnet-4-6"), trade_store=trade_store,
                        backend=(os.getenv("LLM_BACKEND_EVALUATOR") or "cli").strip().lower(),
                        # one long call per day: the default 90 s (made for trading decisions) is too short for a
                        # full day's analysis, and a timeout here must not pause the CLI for the trading agents
                        cli_timeout=int(os.getenv("EVALUATOR_LLM_TIMEOUT", "600")), trip_on_timeout=False)
        result = analysis.analyse(llm, os.getenv("EVALUATOR_MODEL", "claude-sonnet-4-6"), report, previous)
    report["analysis"] = result or analysis.rules_analysis(report)
    merge_reviews(report, report["analysis"])

    if args.dry_run:
        print(json.dumps(report, indent=2, default=str))
        return 0
    estore.save(report)
    all_reports = estore.load_all()
    render.write_site(all_reports, args.site_dir)
    logger.info("Report for %s stored and published (%d trades, %d findings, %d prompts)", day, len(report["trades"]),
                len(report["analysis"]["findings"]), len(report["analysis"]["prompts"]))
    if not args.no_email:
        from common.mailer import send_email
        if not send_email(render.email_subject(report), render.email_html(report), render.email_text(report)):
            logger.error("The report is published but the email was NOT delivered - see the lines above. "
                         "Resend it with: python -m evaluator.run --date %s --email-only", day)
    return 0


if __name__ == "__main__":
    sys.exit(main())
