"""
Turns the day's facts into findings and ready-to-use change prompts.

The numbers in the report are computed by code (metrics.py). The language model only interprets them:
it classifies trades, groups the findings and writes the change prompts. If it is unavailable the report
is still produced from the rule-based flags.
"""

import json
import logging
import re
from typing import List, Optional

logger = logging.getLogger(__name__)

MAX_FINDINGS, MAX_PROMPTS, MAX_REVIEWS = 6, 4, 40

AGENT_MAP = """\
Repository 'Autotrading' (Python). Where behaviour lives:
- main.py: trading loop. Constants NEWS_HOT_THRESHOLD 0.70, NEWS_SWEEP_THRESHOLD 0.55, NEWS_CHASE_LIMIT 0.15, CHASE_LIMIT 0.08
  (buy skipped if already +8% on the day), REENTRY_COOLDOWN 1800 s after software stop-outs, MODEL_SELL_COOLDOWN 3600 s after any sale,
  MIN_TRADE_NOTIONAL 10, TRADEABLE_CATALYSTS. Functions: buy_is_unfundable, price_exceeds_position_cap, chase_blocked, _check_software_stops
  (stop-monitor, 60 s cooldown per symbol), execute_opportunity_sell (rotation at max positions), protect_unbracketed_positions (overnight GTC stops).
- risk/risk_manager.py: RiskManager.check sizing (1% equity risk at a 2x daily-ATR stop, caps 10%/15% of equity, max 5 positions),
  compute_stop_and_target (stop clamped 3-10%, target 2.5x), T+2 settlement, 4% daily drawdown kill switch, whole-share check.
- agent/decision_engine.py: the trading model's system prompt (RSI/VWAP/EMA patterns, confidence rules, sector bias) and the prompt blocks
  (snapshot, daily context, regime, symbol history, research signal). min_confidence is 0.50 in config.py.
- signals/technical.py and signals/daily_context.py: indicators, VWAP, data-quality note, daily trend/gap/relative strength.
- execution/alpaca_executor.py: bracket orders (whole shares), extended-hours limit orders, fractional market orders, protective stops.
- news_agent.py + data/news_scanner.py: keyword pre-filter, catalyst classification prompt, conviction, signal TTLs.
- research/research_agent.py + research/analyst.py: research cycles (prep/session/post), analysis prompt and cache (10 h, re-analysis on new items);
  storage/research_store.py write_signal (one active signal per symbol; protect_existing precedence).
- common/market_schedule.py: windows for news (04-20 ET) and research. config.py + watchlist.json: risk limits and the universe.
"""

SYSTEM = """\
You are the evaluation agent for an autonomous equity-trading system (a news agent, a research agent and a live trading agent working
a small real-money account). Every evening you receive FACTS for one trading day: each order with prices, the day's closing price, how far
the stock moved in favour and against the position after the fill (mfe/mae), what the agents decided and why, blocked decisions, warnings in the logs,
and rule-based flags. Your job is to find what the agents should do differently, with evidence.

Rules
- Write in Danish. Keep tickers, code identifiers and file names as they are.
- Use ONLY numbers present in FACTS. Never invent prices, returns or counts. Quote the numbers you rely on.
- `vs_day_vwap` is the entry price against the WHOLE day's VWAP, known only at the close. It is NOT what the model saw. The numbers the model
  saw are in `ctx` (price, vwap, vs_vwap = running VWAP at the decision, rsi). Never call a rationale wrong or "hallucinated" by comparing it with
  day-level values; only a `rationale_mismatch` (checked against `ctx`) or a clear contradiction with `ctx` is evidence of that.
- One day is a tiny sample. Separate what is repeated (compare with PREVIOUS days when given) from a single observation, and say so.
  Label hypotheses as hypotheses. Do not propose a parameter change from one trade.
- Prefer a few high-value, concrete changes over many small ones. A finding may be "no change needed".
- A change prompt is for another coding assistant that can read and edit the repository. Make it self-contained: context and evidence with dates and numbers,
  the goal, the files/functions to change (use the repository map), constraints (keep the risk framework, add tests, no PR unless asked),
  and how to verify the effect in coming days' evaluations.

Return ONLY a JSON object:
{
 "headline": "one sentence: how the day went and the main lesson",
 "summary": ["3-5 short bullets"],
 "trade_reviews": [{"order_id": "...", "verdict": "god|neutral|dårlig", "comment": "one sentence"}],
 "findings": [{"title": "...", "area": "trading|news|research|risk|execution|data", "severity": "høj|middel|lav",
               "evidence": "numbers from FACTS", "repeated": true|false, "suggestion": "what to change"}],
 "prompts": [{"title": "...", "priority": "høj|middel|lav", "files": ["path"], "prompt": "the full prompt text"}]
}
"""


def trim_facts(report: dict, previous: Optional[List[dict]] = None) -> dict:
    """The part of the report the model needs, small enough for one call."""
    trades = report.get("trades", [])[:MAX_REVIEWS]
    keep = ("side", "symbol", "order_id", "time_et", "price", "qty", "close", "return_to_close", "mfe", "mae", "range_position",
            "vs_day_vwap", "vs_vwap_at_decision", "ctx", "rationale_mismatch", "status", "exit_price", "exit_time_et", "exit_kind", "realized", "hold_minutes", "kind", "entry_price",
            "realized_usd", "vs_close", "high_after", "low_after", "source", "confidence", "urgency", "rationale", "stop", "target")
    compact = [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in t.items() if k in keep and v is not None} for t in trades]
    return {
        "date": report["date"], "market": report.get("market"), "summary": report.get("summary"),
        "trades": compact, "open_positions": report.get("open_positions", [])[:15],
        "missed": report.get("missed"), "health": report.get("health"), "flags": report.get("flags"),
        "data_quality": report.get("data_quality"),
        "previous_days": previous or [],
    }


def build_user_prompt(facts: dict) -> str:
    return ("REPOSITORY MAP\n" + AGENT_MAP + "\nFACTS (JSON)\n" + json.dumps(facts, default=str, separators=(",", ":")))


def extract_json(text: str) -> Optional[dict]:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except Exception:
        return None


def _s(v, n) -> str:
    return str(v or "").strip()[:n]


def validate(raw: dict, valid_order_ids: set) -> dict:
    """Clamp sizes and types so a malformed answer cannot break the report or the page."""
    sev = {"høj", "middel", "lav"}
    out = {
        "headline": _s(raw.get("headline"), 300),
        "summary": [_s(x, 300) for x in (raw.get("summary") or [])[:6]],
        "trade_reviews": [], "findings": [], "prompts": [], "source": "llm",
    }
    for r in (raw.get("trade_reviews") or [])[:MAX_REVIEWS]:
        if isinstance(r, dict) and str(r.get("order_id")) in valid_order_ids:
            v = r.get("verdict") if r.get("verdict") in ("god", "neutral", "dårlig") else "neutral"
            out["trade_reviews"].append({"order_id": str(r["order_id"]), "verdict": v, "comment": _s(r.get("comment"), 300)})
    for f in (raw.get("findings") or [])[:MAX_FINDINGS]:
        if isinstance(f, dict) and f.get("title"):
            out["findings"].append({
                "title": _s(f["title"], 160), "area": _s(f.get("area"), 20) or "trading",
                "severity": f.get("severity") if f.get("severity") in sev else "middel",
                "evidence": _s(f.get("evidence"), 700), "repeated": bool(f.get("repeated")),
                "suggestion": _s(f.get("suggestion"), 700)})
    for p in (raw.get("prompts") or [])[:MAX_PROMPTS]:
        if isinstance(p, dict) and p.get("prompt"):
            out["prompts"].append({
                "title": _s(p.get("title"), 160), "priority": p.get("priority") if p.get("priority") in sev else "middel",
                "files": [_s(x, 120) for x in (p.get("files") or [])[:8]], "prompt": _s(p["prompt"], 6000)})
    return out


def analyse(llm, model: str, report: dict, previous: Optional[List[dict]] = None) -> Optional[dict]:
    facts = trim_facts(report, previous)
    try:
        result = llm.complete(SYSTEM, build_user_prompt(facts), model=model, max_tokens=6000)
    except Exception as e:
        logger.warning("Evaluation model unavailable (%s) - using rule-based findings only", e)
        return None
    raw = extract_json(result.text)
    if not raw:
        logger.warning("Evaluation model returned no parseable JSON")
        return None
    return validate(raw, {t["order_id"] for t in report.get("trades", [])})


def rules_analysis(report: dict) -> dict:
    """Fallback when the model is unavailable: the deterministic flags, without interpretation."""
    s = report.get("summary", {})
    flags = report.get("flags", [])
    sev = {"high": "høj", "medium": "middel", "low": "lav"}
    return {
        "headline": f"Automatisk opsummering (uden sprogmodel): {s.get('buys', 0)} køb, {s.get('sells', 0)} salg, "
                    f"realiseret {s.get('realized_usd', 0):+.2f} USD, {len(flags)} regelbaserede fund.",
        "summary": [f["text"] for f in flags[:5]] or ["Ingen regelbaserede fund i dag."],
        "trade_reviews": [], "prompts": [], "source": "rules",
        "findings": [{"title": f["text"][:160], "area": f["area"], "severity": sev.get(f["severity"], "middel"),
                      "evidence": "; ".join(f["evidence"])[:700], "repeated": False, "suggestion": ""} for f in flags[:MAX_FINDINGS]],
    }
