"""
Pure calculations for the daily evaluation (no network, no database) so they can be tested.

Vocabulary
  fill     one executed order: {order_id, symbol, side BUY|SELL, qty, price, ts (UTC datetime), kind}
  match    a sell paired (FIFO) with the buy lot(s) it closes
  bars     [{ts, o, h, l, c, v}] one-minute bars (ts = UTC datetime)
  day      {o, h, l, c, vwap} the daily bar
"""

from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def pct(a: Optional[float], b: Optional[float]) -> Optional[float]:
    """b/a - 1, None when undefined."""
    if a is None or b is None or a == 0:
        return None
    return b / a - 1.0


# ── pairing ───────────────────────────────────────────────────────────────────

def pair_fifo(fills: List[dict]):
    """
    FIFO pairing of sells against earlier buys of the same symbol (across days).
    Returns (matches, open_lots). A sell larger than the known lots yields a match with entry_px None
    (the position pre-dates the look-back window).
    """
    lots: Dict[str, deque] = defaultdict(deque)
    matches = []
    for f in sorted(fills, key=lambda x: x["ts"]):
        sym = f["symbol"]
        if f["side"] == "BUY":
            lots[sym].append({"qty": f["qty"], "px": f["price"], "ts": f["ts"], "order_id": f["order_id"]})
            continue
        remaining = f["qty"]
        while remaining > 1e-9:
            if lots[sym]:
                lot = lots[sym][0]
                take = min(remaining, lot["qty"])
                matches.append({
                    "symbol": sym, "qty": take, "entry_px": lot["px"], "entry_ts": lot["ts"], "entry_order_id": lot["order_id"],
                    "exit_px": f["price"], "exit_ts": f["ts"], "exit_order_id": f["order_id"], "exit_kind": f.get("kind", "market"),
                })
                lot["qty"] -= take
                remaining -= take
                if lot["qty"] <= 1e-9:
                    lots[sym].popleft()
            else:
                matches.append({
                    "symbol": sym, "qty": remaining, "entry_px": None, "entry_ts": None, "entry_order_id": None,
                    "exit_px": f["price"], "exit_ts": f["ts"], "exit_order_id": f["order_id"], "exit_kind": f.get("kind", "market"),
                })
                remaining = 0
    open_lots = [{"symbol": s, **lot} for s, q in lots.items() for lot in q]
    return matches, open_lots


# ── per-fill reviews ──────────────────────────────────────────────────────────

def _bars_after(bars: List[dict], ts: datetime) -> List[dict]:
    return [b for b in bars if b["ts"] >= ts]


def excursions(bars: List[dict], ts: datetime, ref_px: float):
    """(max favourable, max adverse) move since `ts` relative to ref_px, from the bars' highs and lows."""
    after = _bars_after(bars, ts)
    if not after or not ref_px:
        return None, None
    return max(b["h"] for b in after) / ref_px - 1.0, min(b["l"] for b in after) / ref_px - 1.0


def range_position(px: float, day: Optional[dict]) -> Optional[float]:
    """0 = bought at the day's low, 1 = at the day's high."""
    if not day or day["h"] == day["l"]:
        return None
    return (px - day["l"]) / (day["h"] - day["l"])


def review_buy(fill: dict, bars: List[dict], day: Optional[dict], matches: List[dict]) -> dict:
    entry = fill["price"]
    close = day["c"] if day else None
    mfe, mae = excursions(bars, fill["ts"], entry)
    exits = [m for m in matches if m["entry_order_id"] == fill["order_id"]]
    out = {
        "side": "BUY", "symbol": fill["symbol"], "order_id": fill["order_id"], "qty": fill["qty"],
        "time_et": fill["ts"].astimezone(ET).strftime("%H:%M"), "price": entry, "notional": round(entry * fill["qty"], 2),
        "close": close, "return_to_close": pct(entry, close),
        "mfe": mfe, "mae": mae,
        "range_position": range_position(entry, day),
        # entry vs the WHOLE day's VWAP, known only at the close. Not what the model saw: a stock that falls after the entry pulls
        # the day's VWAP down, so a buy that was below the running VWAP can look "above VWAP" here. See vs_vwap_at_decision.
        "vs_day_vwap": pct(day["vwap"], entry) if day and day.get("vwap") else None,
        "status": "open",
    }
    if exits:
        qty = sum(m["qty"] for m in exits)
        avg_exit = sum(m["qty"] * m["exit_px"] for m in exits) / qty
        last = max(exits, key=lambda m: m["exit_ts"])
        out.update({
            "status": "closed" if abs(qty - fill["qty"]) < 1e-6 else "partly_closed",
            "exit_price": avg_exit, "exit_time_et": last["exit_ts"].astimezone(ET).strftime("%H:%M"),
            "exit_kind": last["exit_kind"], "realized": pct(entry, avg_exit),
            "hold_minutes": round((last["exit_ts"] - fill["ts"]).total_seconds() / 60),
        })
    return out


def review_sell(match: dict, bars: List[dict], day: Optional[dict]) -> dict:
    exit_px, close = match["exit_px"], day["c"] if day else None
    after = _bars_after(bars, match["exit_ts"])
    out = {
        "side": "SELL", "symbol": match["symbol"], "order_id": match["exit_order_id"], "qty": match["qty"],
        "time_et": match["exit_ts"].astimezone(ET).strftime("%H:%M"), "price": exit_px,
        "notional": round(exit_px * match["qty"], 2), "kind": match["exit_kind"],
        "entry_price": match["entry_px"], "realized": pct(match["entry_px"], exit_px),
        "realized_usd": None if match["entry_px"] is None else round((exit_px - match["entry_px"]) * match["qty"], 2),
        "close": close, "vs_close": pct(exit_px, close),
        "high_after": (max(b["h"] for b in after) / exit_px - 1.0) if after else None,
        "low_after": (min(b["l"] for b in after) / exit_px - 1.0) if after else None,
    }
    if match["entry_ts"] is not None:
        out["hold_minutes"] = round((match["exit_ts"] - match["entry_ts"]).total_seconds() / 60)
    return out


# ── day summary ───────────────────────────────────────────────────────────────

def summarise(buys: List[dict], sells: List[dict], open_positions: List[dict],
              equity_return: Optional[float], spy_return: Optional[float]) -> dict:
    realized = [s for s in sells if s["realized_usd"] is not None]
    wins = [s for s in realized if s["realized_usd"] > 0]
    losses = [s for s in realized if s["realized_usd"] < 0]
    left_on_table = sum(s["qty"] * (s["close"] - s["price"]) for s in sells if s["close"] is not None)
    buys_with_close = [b for b in buys if b["close"] is not None]
    return {
        "equity_return": equity_return, "spy_return": spy_return,
        "buys": len(buys), "sells": len(sells),
        "realized_usd": round(sum(s["realized_usd"] for s in realized), 2),
        "wins": len(wins), "losses": len(losses),
        "avg_realized": (sum(s["realized"] for s in realized) / len(realized)) if realized else None,
        "buys_green_at_close": sum(1 for b in buys_with_close if b["close"] > b["price"]),
        "buys_to_close_usd": round(sum(b["qty"] * (b["close"] - b["price"]) for b in buys_with_close), 2),
        # positive: the stocks sold went up after the sale (selling cost money versus holding to the close)
        "held_to_close_delta_usd": round(left_on_table, 2),
        "open_positions": len(open_positions),
        "unrealized_usd": round(sum(p.get("unrealized_pl", 0.0) for p in open_positions), 2),
    }


# ── deterministic findings (work without the language model) ──────────────────

def compute_flags(buys: List[dict], sells: List[dict], unexecuted: List[dict],
                  decisions_by_symbol: Dict[str, dict]) -> List[dict]:
    flags = []

    def add(code, severity, area, text, evidence):
        flags.append({"code": code, "severity": severity, "area": area, "text": text, "evidence": evidence})

    if unexecuted:
        add("approved_not_executed", "high", "execution",
            f"{len(unexecuted)} BUY decision(s) were approved by the risk manager but never became an order.",
            [f"{u['symbol']}: {u['count']} approved, first {u['first']} ET, last {u['last']} ET"
             + (f" - {u['reason']}" if u.get("reason") else " - no reason journalled")
             for u in unexecuted[:8]])

    quick = [s for s in sells if s.get("hold_minutes") is not None and s["hold_minutes"] <= 60]
    if quick:
        add("short_holds", "medium", "trading",
            f"{len(quick)} position(s) were closed within an hour of entry (target holding period is 1-3 days).",
            [f"{s['symbol']}: {s['hold_minutes']} min, {s['realized']*100:+.1f}%" for s in quick[:8] if s["realized"] is not None])

    early = [s for s in sells if s["vs_close"] is not None and s["vs_close"] >= 0.03]
    if early:
        add("sold_before_rally", "medium", "trading",
            f"{len(early)} sale(s) were followed by a move of at least +3% to the close.",
            [f"{s['symbol']}: sold {s['price']:.2f}, closed {s['close']:.2f} ({s['vs_close']*100:+.1f}%)" for s in early[:8]])

    stopped_recovered = [s for s in sells if s["kind"] in ("stop", "protective_stop", "software_stop")
                         and s["entry_price"] and s["close"] and s["close"] > s["entry_price"]]
    if stopped_recovered:
        add("stopped_then_recovered", "medium", "risk",
            f"{len(stopped_recovered)} stop-out(s) closed the day above the entry price.",
            [f"{s['symbol']}: stop {s['price']:.2f}, entry {s['entry_price']:.2f}, close {s['close']:.2f}" for s in stopped_recovered[:8]])

    # only the VWAP the model actually saw counts here (recorded with the order); the day's final VWAP says nothing about the decision
    chasing = [b for b in buys if b.get("vs_vwap_at_decision") is not None and b["vs_vwap_at_decision"] > 0.02
               and b["return_to_close"] is not None and b["return_to_close"] < 0]
    if chasing:
        add("bought_extended", "medium", "trading",
            f"{len(chasing)} buy(s) were more than 2% above the VWAP the model saw and closed below the entry.",
            [f"{b['symbol']}: {b['vs_vwap_at_decision']*100:+.1f}% vs VWAP at the decision, {b['return_to_close']*100:+.1f}% to close" for b in chasing[:8]])

    mismatched = [b for b in buys if b.get("rationale_mismatch")]
    if mismatched:
        add("rationale_vs_context", "medium", "trading",
            f"{len(mismatched)} buy rationale(s) contradicted the numbers the model was shown at the decision.",
            [f"{b['symbol']}: {b['rationale_mismatch']}" for b in mismatched[:8]])

    rebuys = defaultdict(list)
    for b in buys:
        rebuys[b["symbol"]].append(b)
    for sym, bs in rebuys.items():
        sold_times = sorted(s["time_et"] for s in sells if s["symbol"] == sym)
        for b in bs:
            if any(t < b["time_et"] for t in sold_times):
                add("rebuy_after_sale", "medium", "trading",
                    f"{sym} was bought again after being sold earlier the same day.",
                    [f"{sym}: sold {', '.join(sold_times)} ET, bought {b['time_et']} ET"])
                break

    late_losers = [b for b in buys if b["mae"] is not None and b["mae"] <= -0.05]
    if late_losers:
        add("deep_adverse_move", "low", "risk",
            f"{len(late_losers)} buy(s) fell at least 5% below the entry at some point after the fill.",
            [f"{b['symbol']}: worst {b['mae']*100:.1f}%, close {b['return_to_close']*100:+.1f}%" if b["return_to_close"] is not None else b["symbol"]
             for b in late_losers[:8]])
    return flags
