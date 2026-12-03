"""
Daily-timeframe context for the trading model.

The model's technicals come from 1-minute bars (EMA50 there is a 50-minute average). It needs the
daily picture to judge a setup: where yesterday closed, whether the stock gapped, the multi-week
trend, where it sits in its recent range, and whether it is leading or lagging the market.
"""

from datetime import date
from typing import Dict, List, Optional

import pandas as pd


def build_daily_context(df: pd.DataFrame, today: Optional[date] = None) -> Optional[Dict]:
    """
    Derive daily context from daily OHLCV bars (ascending). Only COMPLETED sessions are used:
    a bar dated `today` (US/Eastern) is a partial day and is dropped. Returns None when there is
    too little history.
    """
    if df is None or len(df) < 6 or "close" not in df.columns:
        return None
    try:
        idx = df.index
        if isinstance(idx, pd.DatetimeIndex):
            if idx.tz is None:
                idx = idx.tz_localize("UTC")
            dates = idx.tz_convert("America/New_York").date
            if today is None:
                today = pd.Timestamp.now(tz="America/New_York").date()
            df = df[[d < today for d in dates]]
            dates = [d for d in dates if d < today]
        else:
            dates = [None] * len(df)
        if len(df) < 6:
            return None
        closes: List[float] = [float(c) for c in df["close"]]
        highs = [float(h) for h in df["high"]]
        lows = [float(l) for l in df["low"]]
        n = len(closes)
        sma20 = sum(closes[-20:]) / 20 if n >= 20 else None
        sma50 = sum(closes[-50:]) / 50 if n >= 50 else None
        span = min(n, 60)
        return {
            "prev_close": closes[-1],
            "prev_date": dates[-1].isoformat() if dates and dates[-1] else None,
            "sma20": sma20,
            "sma50": sma50,
            "range_high": max(highs[-span:]),
            "range_low": min(lows[-span:]),
            "range_sessions": span,
            "ret_5d": closes[-1] / closes[-6] - 1,                      # last 5 completed sessions
            "ret_20d": closes[-1] / closes[-21] - 1 if n >= 21 else None,
        }
    except Exception:
        return None


def _pct(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x * 100:+.1f}%"


def daily_context_lines(ctx: Optional[Dict], price: float, spy: Optional[Dict] = None) -> List[str]:
    """Prompt lines for a symbol's daily context ([] when unavailable)."""
    if not ctx or not price or price <= 0:
        return []
    prev = ctx["prev_close"]
    move = price / prev - 1
    lines = ["", "=== DAILY CONTEXT (completed daily bars) ===",
             f"Previous close: ${prev:.2f} | today's move vs previous close: {_pct(move)}"]

    trend = []
    if ctx.get("sma20"):
        trend.append(f"{'above' if price >= ctx['sma20'] else 'below'} 20-day average (${ctx['sma20']:.2f})")
    if ctx.get("sma50"):
        trend.append(f"{'above' if price >= ctx['sma50'] else 'below'} 50-day average (${ctx['sma50']:.2f})")
    if ctx.get("sma20") and ctx.get("sma50"):
        trend.append("20d average " + ("above" if ctx["sma20"] >= ctx["sma50"] else "below") + " 50d average")
    if trend:
        lines.append("Daily trend: price " + "; ".join(trend))

    hi, lo = ctx["range_high"], ctx["range_low"]
    if hi > lo:
        pos = (price - lo) / (hi - lo)
        lines.append(
            f"Range, last {ctx['range_sessions']} sessions: ${lo:.2f} - ${hi:.2f}; price is at "
            f"{min(max(pos, 0), 1) * 100:.0f}% of the range ({_pct(price / hi - 1)} from the high)"
        )

    rs = []
    for key, label in (("ret_5d", "5d"), ("ret_20d", "20d")):
        mine = ctx.get(key)
        if mine is None:
            continue
        part = f"{label}: {_pct(mine)}"
        theirs = (spy or {}).get(key)
        if theirs is not None:
            part += f" vs SPY {_pct(theirs)} ({'leading' if mine >= theirs else 'lagging'} by {abs(mine - theirs) * 100:.1f} pts)"
        rs.append(part)
    if rs:
        lines.append("Performance to previous close - " + " | ".join(rs))
    return lines
