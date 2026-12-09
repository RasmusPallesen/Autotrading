"""
Data access for the daily evaluation: broker fills and bars, the agents' tables, the journal.
Everything is read-only. Failures degrade a section of the report instead of aborting the run.
"""

import json
import logging
import re
import subprocess
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
LOOKBACK_DAYS = 10          # orders older than the day itself, needed to pair today's sells with their buys


def day_bounds_utc(day: date):
    start = datetime.combine(day, time(0, 0), tzinfo=ET).astimezone(timezone.utc)
    return start, start + timedelta(days=1)


def bar_date(ts: datetime) -> date:
    """Calendar date of a daily bar stamp (00:00 UTC or 00:00 ET both map to the right day)."""
    return (ts.astimezone(timezone.utc) + timedelta(hours=12)).date()


# ── orders -> fills ───────────────────────────────────────────────────────────

def _val(x) -> str:
    return str(getattr(x, "value", x) or "").lower()


def order_kind(o) -> str:
    if str(getattr(o, "client_order_id", "") or "").startswith("protect-"):
        return "protective_stop"
    otype = _val(getattr(o, "order_type", None) or getattr(o, "type", None))
    if otype in ("stop", "stop_limit", "trailing_stop"):
        return "stop"
    if _val(getattr(o, "side", None)) == "sell" and otype == "limit" and _val(getattr(o, "order_class", None)) in ("bracket", "oco", "oto"):
        return "target"
    return otype or "market"


def orders_to_fills(orders) -> List[dict]:
    fills = []
    for o in orders:
        try:
            qty = float(getattr(o, "filled_qty", 0) or 0)
            px = getattr(o, "filled_avg_price", None)
            ts = getattr(o, "filled_at", None)
            if qty <= 0 or px is None or ts is None:
                continue
            fills.append({
                "order_id": str(o.id), "symbol": o.symbol, "side": "BUY" if _val(o.side) == "buy" else "SELL",
                "qty": qty, "price": float(px), "ts": ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc),
                "kind": order_kind(o),
            })
        except Exception as e:
            logger.warning("Skipping unreadable order: %s", e)
    return fills


def refine_kinds(fills: List[dict], executions_by_order: Dict[str, dict]) -> None:
    """Label sells placed by the agent's own stop-monitor / rotation using the executions table."""
    for f in fills:
        if f["side"] != "SELL" or f["kind"] not in ("market", "limit"):
            continue
        extra = (executions_by_order.get(f["order_id"]) or {}).get("extra") or {}
        src = extra.get("source")
        if src == "stop_monitor":
            f["kind"] = "software_stop" if "stop" in str(extra.get("reason", "stop")).lower() else "software_target"
        elif src:
            f["kind"] = src                                  # opportunity_sell, mini, hot_bar, news_hot, ...


def fetch_fills(trading_client, day: date) -> List[dict]:
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest
    try:
        from alpaca.common.enums import Sort
    except ImportError:                      # older alpaca-py
        from alpaca.trading.enums import Sort
    start, end = day_bounds_utc(day - timedelta(days=LOOKBACK_DAYS))[0], day_bounds_utc(day)[1]
    orders = trading_client.get_orders(GetOrdersRequest(
        status=QueryOrderStatus.CLOSED, after=start, until=end, limit=500, direction=Sort.ASC, nested=False))
    return orders_to_fills(orders)


def fetch_open_positions(trading_client) -> List[dict]:
    out = []
    for p in trading_client.get_all_positions():
        out.append({"symbol": p.symbol, "qty": float(p.qty), "avg_entry": float(p.avg_entry_price),
                    "price": float(p.current_price), "unrealized_pl": float(p.unrealized_pl),
                    "unrealized_plpc": float(p.unrealized_plpc), "market_value": float(p.market_value)})
    return out


# ── market data ───────────────────────────────────────────────────────────────

class BarSource:
    """Daily and 1-minute bars. Tries the consolidated feed first (historical SIP is available with a
    15-minute delay, so after the close it gives the official prices) and falls back to IEX."""

    def __init__(self, data_client=None, feeds=("sip", "iex")):
        if data_client is None:
            import config
            from alpaca.data.historical import StockHistoricalDataClient
            data_client = StockHistoricalDataClient(config.alpaca.api_key, config.alpaca.secret_key)
        self.client, self.feeds, self.feed_used = data_client, list(feeds), None

    SIP_DELAY = timedelta(minutes=16)      # the free plan serves consolidated data only when it is older than 15 minutes

    def _request(self, symbol, timeframe, start, end):
        from alpaca.data.requests import StockBarsRequest
        last = None
        for feed in self.feeds:
            req_end = end
            if feed == "sip":
                if getattr(self, "_sip_blocked", False):
                    continue
                req_end = min(end, datetime.now(timezone.utc) - self.SIP_DELAY)   # a request reaching into "recent" data is refused
                if start >= req_end:
                    continue
            try:
                resp = self.client.get_stock_bars(StockBarsRequest(
                    symbol_or_symbols=symbol, timeframe=timeframe, start=start, end=req_end, feed=feed))
                self.feed_used = self.feed_used or feed
                data = getattr(resp, "data", resp)
                return list(data.get(symbol, [])), feed
            except Exception as e:
                last = e
                if feed == "sip" and "subscription" in str(e).lower():
                    self._sip_blocked = True            # no point asking again for every symbol
                    logger.info("SIP data is not included in this Alpaca plan - using IEX (%s)", e)
                else:
                    logger.debug("Bars for %s via %s failed (%s)", symbol, feed, e)
        if last is None:
            last = RuntimeError(f"no bar feed available for {symbol}")
        raise last

    def daily(self, symbol: str, day: date) -> Optional[dict]:
        from alpaca.data.timeframe import TimeFrame
        start = datetime.combine(day - timedelta(days=3), time(0), tzinfo=timezone.utc)
        bars, _ = self._request(symbol, TimeFrame.Day, start, start + timedelta(days=6))
        prev = None
        for b in sorted(bars, key=lambda x: x.timestamp):
            if bar_date(b.timestamp) == day:
                return {"o": float(b.open), "h": float(b.high), "l": float(b.low), "c": float(b.close),
                        "vwap": float(getattr(b, "vwap", 0) or 0) or None, "prev_c": prev}
            if bar_date(b.timestamp) < day:
                prev = float(b.close)
        return None

    def minute(self, symbol: str, day: date) -> List[dict]:
        from alpaca.data.timeframe import TimeFrame
        o = datetime.combine(day, time(4, 0), tzinfo=ET).astimezone(timezone.utc)
        c = datetime.combine(day, time(20, 0), tzinfo=ET).astimezone(timezone.utc)
        bars, _ = self._request(symbol, TimeFrame.Minute, o, c)
        return [{"ts": b.timestamp, "o": float(b.open), "h": float(b.high), "l": float(b.low), "c": float(b.close),
                 "v": float(b.volume)} for b in bars]


# ── the agents' tables ────────────────────────────────────────────────────────

def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _as_dt(v) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def fetch_decisions(store, day: date) -> List[dict]:
    start, end = day_bounds_utc(day)
    rows = store._fetchall(
        "SELECT ts, symbol, action, confidence, rationale, urgency, approved, approval_reason, notional "
        "FROM decisions WHERE ts >= %s AND ts < %s ORDER BY ts", (_iso(start), _iso(end)))
    out = []
    for r in rows:
        r = dict(r)
        r["ts"] = _as_dt(r["ts"])
        out.append(r)
    return out


def fetch_executions(store, day: date) -> Dict[str, dict]:
    """order_id -> {symbol, side, stop, target, extra, ts} for the look-back window."""
    start = day_bounds_utc(day - timedelta(days=LOOKBACK_DAYS))[0]
    end = day_bounds_utc(day)[1]
    rows = store._fetchall(
        "SELECT ts, order_id, symbol, side, notional, stop_loss, take_profit, extra_json FROM executions "
        "WHERE ts >= %s AND ts < %s AND side IN ('BUY','SELL') ORDER BY ts", (_iso(start), _iso(end)))
    out = {}
    for r in rows:
        try:
            extra = json.loads(r.get("extra_json") or "{}")
        except Exception:
            extra = {}
        if r.get("order_id"):
            out[str(r["order_id"])] = {"symbol": r["symbol"], "side": r["side"], "stop": r.get("stop_loss"),
                                       "target": r.get("take_profit"), "extra": extra, "ts": _as_dt(r["ts"])}
    return out


def fetch_usage(store, day: date) -> List[dict]:
    start, end = day_bounds_utc(day)
    rows = store._fetchall(
        "SELECT agent, COUNT(*) AS calls, SUM(input_tokens + output_tokens + cache_creation_tokens + cache_read_tokens) AS tokens "
        "FROM api_usage WHERE ts >= %s AND ts < %s GROUP BY agent ORDER BY agent", (_iso(start), _iso(end)))
    return [{"agent": r["agent"], "calls": int(r["calls"] or 0), "tokens": int(r["tokens"] or 0)} for r in rows]


# ── journal ───────────────────────────────────────────────────────────────────

_TS = re.compile(r"^\d{4}-\d{2}-\d{2}[ T][\d:,.]+\s+")
_LEVEL = re.compile(r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+")
_NUM = re.compile(r"\$?-?\d[\d,.:]*%?")
_SYM = re.compile(r"\[[A-Z]{1,5}\]")
_HEX = re.compile(r"\b[0-9a-f]{8,}(?:-[0-9a-f]{4,})*\b")
INTERESTING = ("qty=0", "chase guard", "cooldown", "blocked", "skipped", "T+2", "PDT", "OVERNIGHT RISK", "PROTECTIVE", "kill switch",
               "budget used up", "LLM budget:", "cache-only", "cached verdict", "LLM CLI PAUSED", "rationale_mismatch")


def normalise(line: str) -> Optional[tuple]:
    """(level, template) for a log line; numbers, ids and bracketed symbols are masked so repeats group."""
    text = _TS.sub("", line.strip())
    m = _LEVEL.match(text)
    if not m:
        return None
    level, text = m.group(1), _LEVEL.sub("", text, count=1)
    text = _SYM.sub("[SYM]", _HEX.sub("ID", _NUM.sub("N", text)))
    text = re.sub(r"^\S+\s+(?=\S)", lambda mm: mm.group(0) if "." not in mm.group(0) else "", text, count=1)  # drop module column
    return level, text[:160]


def journal_summary(units: Dict[str, str], day: date, top: int = 8) -> Dict[str, dict]:
    """{label: {warnings:[{count,level,text}], notable:{pattern:count}}} for the ET day."""
    start, end = day_bounds_utc(day)
    out = {}
    for label, unit in units.items():
        try:
            raw = subprocess.run(
                ["journalctl", "-u", unit, "--since", start.strftime("%Y-%m-%d %H:%M:%S UTC"),
                 "--until", end.strftime("%Y-%m-%d %H:%M:%S UTC"), "-o", "cat", "--no-pager"],
                capture_output=True, text=True, timeout=60).stdout
        except Exception as e:
            out[label] = {"error": type(e).__name__}
            continue
        counts, notable, lines = Counter(), Counter(), 0
        for line in raw.splitlines():
            lines += 1
            for key in INTERESTING:
                if key in line:
                    notable[key] += 1
            parsed = normalise(line)
            if parsed and parsed[0] in ("WARNING", "ERROR", "CRITICAL"):
                counts[parsed] += 1
        out[label] = {
            "lines": lines,
            "warnings": [{"count": n, "level": lvl, "text": txt} for (lvl, txt), n in counts.most_common(top)],
            "notable": dict(notable),
        }
    return out
