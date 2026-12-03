"""
Builds data.json for the external performance page (trader.hookup.dk).

Only AGGREGATES leave this script: a cash-flow-adjusted return series, risk statistics, a benchmark,
activity counters and the configured risk limits. No symbols, positions, order details, account
numbers, or keys. Run by a systemd timer; the web server only serves the resulting static files.

Return figures come from the broker's equity history (the authoritative number). They are
time-weighted: deposits and withdrawals are removed, so adding money to the account does not look
like performance. The executions table is deliberately NOT used for performance (it stores
intended notionals, not fills).

    python -m trader_site.build_data --out /var/www/trader/data.json
    python -m trader_site.build_data --demo --out /tmp/data.json      # synthetic, labelled DEMO
"""

import argparse
import json
import math
import os
import statistics
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

TRANSFER_TYPES = {"CSD", "CSW", "JNLC", "JNLS", "ACATC", "ACATS", "CSR", "WIRE", "ACH"}
MIN_DAYS_FOR_RISK_STATS = 20
SHORT_TRACK_DAYS = 90


# ── pure calculations (unit tested) ───────────────────────────────────────────

def et_date(epoch_seconds: float) -> date:
    """Calendar date of a broker timestamp. +12 h makes both 00:00 UTC and 00:00 ET stamps land on the right day."""
    return (datetime.fromtimestamp(float(epoch_seconds), tz=timezone.utc) + timedelta(hours=12)).date()


def transfer_flows(cashflow: dict, n: int) -> list:
    """Per-day sum of deposits/withdrawals from a portfolio-history `cashflow` object."""
    flows = [0.0] * n
    for kind, values in (cashflow or {}).items():
        if str(kind).upper() not in TRANSFER_TYPES:
            continue
        for i, v in enumerate((values or [])[:n]):
            flows[i] += float(v or 0)
    return flows


def twr_series(dates, equity, flows):
    """
    Time-weighted return index (base 100) from equity and same-day net deposits.
    r_t = (E_t - CF_t) / E_(t-1) - 1. Leading days without capital are dropped.
    Returns (dates, index, daily_returns) aligned; daily_returns[0] is 0.
    """
    start = next((i for i, e in enumerate(equity) if e and e > 0), None)
    if start is None:
        return [], [], []
    d, idx, rets = [dates[start]], [100.0], [0.0]
    for i in range(start + 1, len(equity)):
        prev, cur = equity[i - 1], equity[i]
        if not prev or prev <= 0 or cur is None:
            continue
        r = (cur - (flows[i] if i < len(flows) else 0.0)) / prev - 1.0
        d.append(dates[i])
        rets.append(r)
        idx.append(idx[-1] * (1.0 + r))
    return d, idx, rets


def rebase(series_dates, series_values, onto_dates):
    """Benchmark index (base 100 at the first common date), carried forward over gaps."""
    by_date = dict(zip(series_dates, series_values))
    out, last, base = [], None, None
    for dt in onto_dates:
        v = by_date.get(dt, last)
        if v is not None:
            last = v
            if base is None:
                base = v
        out.append(None if (v is None or base is None) else round(v / base * 100.0, 3))
    return out


def max_drawdown(index) -> float:
    peak, worst = -math.inf, 0.0
    for v in index:
        peak = max(peak, v)
        worst = min(worst, v / peak - 1.0)
    return worst


def compute_stats(dates, index, rets) -> dict:
    n = len(index)
    stats = {"days": n, "start": dates[0].isoformat() if dates else None,
             "total_return": (index[-1] / 100.0 - 1.0) if n else None}
    daily = rets[1:]
    if n >= 2:
        stats["max_drawdown"] = max_drawdown(index)
        stats["best_day"] = max(daily)
        stats["worst_day"] = min(daily)
        stats["positive_days_pct"] = sum(1 for r in daily if r > 0) / len(daily)
    if len(daily) >= MIN_DAYS_FOR_RISK_STATS:
        stats["volatility_annualised"] = statistics.pstdev(daily) * math.sqrt(252)
    if n:
        year = dates[-1].year
        prior = [i for i, dt in enumerate(dates) if dt.year < year]
        base = index[prior[-1]] if prior else 100.0     # last close of the previous year, else inception
        stats["ytd_return"] = index[-1] / base - 1.0
    return stats


def monthly_returns(dates, rets) -> dict:
    """{ 'YYYY': {1: r, ..., 12: r, 'year': r} } compounding daily returns."""
    months: dict = {}
    for dt, r in zip(dates[1:], rets[1:]):
        months.setdefault((dt.year, dt.month), []).append(r)
    out: dict = {}
    for (y, m), rs in sorted(months.items()):
        out.setdefault(str(y), {})[str(m)] = math.prod(1 + r for r in rs) - 1
    for y, ms in out.items():
        ms["year"] = math.prod(1 + v for k, v in ms.items() if k != "year") - 1
    return out


def quality_notes(days: int, cashflow_adjusted: bool, benchmark_ok: bool) -> list:
    notes = []
    if days < SHORT_TRACK_DAYS:
        notes.append(f"Short track record ({days} trading days): results are not statistically meaningful.")
    if not cashflow_adjusted:
        notes.append("Cash-flow adjustment unavailable: returns may include deposits/withdrawals.")
    if not benchmark_ok:
        notes.append("Benchmark unavailable.")
    return notes


def build_payload(dates, equity, flows, bench_dates, bench_close, activity, risk, extras=None,
                  cashflow_adjusted=True, demo=False, show_equity=False) -> dict:
    d, idx, rets = twr_series(dates, equity, flows)
    bench = rebase(bench_dates, bench_close, d) if bench_close else [None] * len(d)
    stats = compute_stats(d, idx, rets)
    valid_b = [b for b in bench if b is not None]
    if valid_b:
        stats["benchmark_return"] = valid_b[-1] / 100.0 - 1.0
        stats["benchmark_max_drawdown"] = max_drawdown(valid_b)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "demo": bool(demo),
        "series": [{"d": dt.isoformat(), "p": round(i, 3), "b": b} for dt, i, b in zip(d, idx, bench)],
        "stats": stats,
        "monthly": monthly_returns(d, rets),
        "activity": activity,
        "risk": risk,
        "quality": quality_notes(len(d), cashflow_adjusted, bool(valid_b)),
        "benchmark_name": "S&P 500 (SPY)",
    }
    if extras:
        payload.update(extras)
    if show_equity and equity:
        payload["equity"] = round(float(equity[-1]), 2)
    return payload


# ── data sources ──────────────────────────────────────────────────────────────

def risk_params() -> dict:
    import config
    r = config.risk
    return {
        "max_position_pct": r.max_position_pct,
        "high_conviction_position_pct": r.high_conviction_position_pct,
        "max_open_positions": r.max_open_positions,
        "daily_drawdown_limit_pct": r.max_daily_drawdown_pct,
        "stop_loss_fallback_pct": r.stop_loss_pct,
        "risk_per_trade_pct": 0.01,
        "target_reward_to_risk": 2.5,
        "stop_atr_multiple": 2.0,
        "universe_size": len(config.watchlist.all_symbols),
    }


def fetch_alpaca():
    """(dates, equity, flows, cashflow_adjusted, account_extras) from the live account."""
    from alpaca.trading.client import TradingClient
    from alpaca.trading.requests import GetPortfolioHistoryRequest
    import config
    client = TradingClient(config.alpaca.api_key, config.alpaca.secret_key, paper=config.alpaca.paper)
    adjusted = True
    try:
        hist = client.get_portfolio_history(GetPortfolioHistoryRequest(period="1A", timeframe="1D", cashflow_types="ALL"))
    except Exception:
        adjusted = False
        hist = client.get_portfolio_history(GetPortfolioHistoryRequest(period="1A", timeframe="1D"))
    dates = [et_date(t) for t in hist.timestamp]
    equity = [None if e is None else float(e) for e in hist.equity]
    flows = transfer_flows(getattr(hist, "cashflow", None), len(equity))
    if adjusted and getattr(hist, "cashflow", None) is None:
        adjusted = False
    extras = {}
    try:
        acct = client.get_account()
        eq = float(acct.equity)
        cash = float(acct.cash)
        extras["exposure"] = {
            "invested_pct": max(0.0, min(1.0, (eq - cash) / eq)) if eq > 0 else None,
            "open_positions": len(client.get_all_positions()),
        }
    except Exception:
        pass
    return dates, equity, flows, adjusted, extras


def fetch_benchmark(symbol="SPY", bars=400):
    from data.alpaca_fetcher import AlpacaDataFetcher
    import config
    df = AlpacaDataFetcher(config.alpaca).get_bars([symbol], lookback_bars=bars, timeframe="1Day").get(symbol)
    if df is None or df.empty:
        return [], []
    return [et_date(ts.timestamp()) for ts in df.index], [float(c) for c in df["close"]]


def fetch_activity() -> dict:
    """Aggregate counters from the agents' own tables (no content)."""
    from storage.trade_store import TradeStore
    store = TradeStore()
    one = lambda sql: (store._fetchall(sql, ()) or [{}])[0]
    usage = one("SELECT MIN(ts) AS since, "
                "SUM(CASE WHEN agent='news_agent' THEN 1 ELSE 0 END) AS news, "
                "SUM(CASE WHEN agent='research' THEN 1 ELSE 0 END) AS research, "
                "SUM(CASE WHEN agent='trading' THEN 1 ELSE 0 END) AS trading FROM api_usage")
    decisions = one("SELECT COUNT(*) AS n FROM decisions")
    orders = one("SELECT COUNT(*) AS n FROM executions WHERE side IN ('BUY','SELL')")
    since = usage.get("since")
    return {
        "news_analyses": int(usage.get("news") or 0),
        "research_reports": int(usage.get("research") or 0),
        "trading_evaluations": int(usage.get("trading") or 0),
        "decisions_logged": int(decisions.get("n") or 0),
        "orders": int(orders.get("n") or 0),
        "since": str(since)[:10] if since else None,
    }


# ── demo data (design preview only; the page marks it as DEMO) ────────────────

def demo_inputs(days=170, seed=7):
    import random
    rnd = random.Random(seed)
    start = date.today() - timedelta(days=int(days * 1.45))
    dates, eq, spy = [], [], []
    e, s = 166.0, 590.0
    d = start
    while len(dates) < days:
        d += timedelta(days=1)
        if d.weekday() >= 5:
            continue
        e *= 1 + rnd.gauss(0.0016, 0.012)
        s *= 1 + rnd.gauss(0.0006, 0.008)
        dates.append(d); eq.append(e); spy.append(s)
    activity = {"news_analyses": 6002, "research_reports": 2857, "trading_evaluations": 14380,
                "decisions_logged": 22402, "orders": 421, "since": "2026-05-01"}
    return dates, eq, [0.0] * len(dates), spy, activity


# ── main ──────────────────────────────────────────────────────────────────────

def write_atomic(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args(argv)
    show_equity = os.getenv("TRADER_SITE_SHOW_EQUITY", "") == "1"
    if args.demo:
        dates, equity, flows, spy, activity = demo_inputs()
        payload = build_payload(dates, equity, flows, dates, spy, activity,
                                {"max_position_pct": 0.10, "high_conviction_position_pct": 0.15, "max_open_positions": 5,
                                 "daily_drawdown_limit_pct": 0.04, "stop_loss_fallback_pct": 0.05, "risk_per_trade_pct": 0.01,
                                 "target_reward_to_risk": 2.5, "stop_atr_multiple": 2.0, "universe_size": 53},
                                {"exposure": {"invested_pct": 0.62, "open_positions": 3}}, demo=True, show_equity=show_equity)
    else:
        dates, equity, flows, adjusted, extras = fetch_alpaca()
        try:
            bd, bc = fetch_benchmark()
        except Exception as e:
            print(f"benchmark failed: {e}", file=sys.stderr)
            bd, bc = [], []
        try:
            activity = fetch_activity()
        except Exception as e:
            print(f"activity failed: {e}", file=sys.stderr)
            activity = {}
        payload = build_payload(dates, equity, flows, bd, bc, activity, risk_params(), extras,
                                cashflow_adjusted=adjusted, show_equity=show_equity)
    write_atomic(Path(args.out), payload)
    print(f"wrote {args.out}: {len(payload['series'])} days, generated {payload['generated_at']}")


if __name__ == "__main__":
    main()
