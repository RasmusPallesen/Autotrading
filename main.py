"""
Main agent loop.
Ties together data fetching, signal computation, AI decisions, risk checks, and execution.
Dynamically expands watchlist with high-conviction scanner discoveries each tick.
Run with: python main.py
"""

import logging
import signal
import sys
import time
from typing import Optional
from datetime import datetime, timedelta, timezone

import config
from agent.decision_engine import AIDecisionEngine
from data.alpaca_fetcher import AlpacaDataFetcher
from execution.alpaca_executor import AlpacaExecutor
from execution.order_tracker import ApprovalTracker, start_watchdog
from risk.risk_manager import RiskManager
from signals.technical import compute_signals
from storage.trade_store import TradeStore
from storage.research_store import ResearchStore
from data.massive_indicators import MassiveIndicatorFetcher
from data.earnings_calendar import EarningsCalendar
from data.alpaca_stream import AlpacaBarStream
try:
    from notifier import notify_startup, notify_shutdown
    _NOTIFY = True
except ImportError as _e:
    logger.warning("notifier.py not found -- push notifications disabled: %s", _e)
    _NOTIFY = False
from data.clinical_catalyst_calendar import ClinicalCatalystCalendar

# Logging setup
# Create logs directory if it doesn't exist (needed for local runs)
import os as _os
_os.makedirs("logs", exist_ok=True)

logging.basicConfig(
    level=getattr(logging, config.agent.log_level, logging.INFO),
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    handlers=[
        # closefd=False: don't let this wrapper close the real stdout fd when it is collected
        logging.StreamHandler(open(sys.stdout.fileno(), mode='w', encoding='utf-8', buffering=1, closefd=False)),
        logging.FileHandler("logs/agent.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("main")

# Minimum conviction for a scanner discovery to be traded
SCANNER_TRADE_THRESHOLD = float(config.agent.min_confidence)

# Loop cadence constants (module-level so run_mini_loop and _drain_hot_queue can reference them)
MINI_INTERVAL  = 180  # seconds — re-evaluate held positions (3 min; hot path covers urgent moves)
SWEEP_INTERVAL = 900  # seconds — full symbol sweep (hot path is primary discovery)

MIN_TRADE_NOTIONAL = 10.0   # the minimum trade RiskManager.check enforces


def buy_extra(source: str, decision, **more) -> dict:
    """extra_json for a BUY: what the model saw at the decision (compared by the evaluation) and any rationale mismatch."""
    from agent.decision_engine import RATIONALE_CHECK
    extra = {"source": source, **more}
    ctx = getattr(decision, "snapshot", None)
    if ctx:
        extra["ctx"] = ctx
    # Only the sweep journals its decisions; without this the evaluation pairs a hot-path order with an older rationale.
    if getattr(decision, "rationale", None):
        extra["rationale"] = decision.rationale
        extra["confidence"] = decision.confidence
        extra["urgency"] = getattr(decision, "urgency", None)
    if getattr(decision, "rationale_mismatch", None):
        extra["rationale_mismatch"] = decision.rationale_mismatch
    return extra


def rationale_blocks_buy(symbol: str, decision) -> bool:
    """RATIONALE_CHECK=block: a BUY whose rationale contradicts the snapshot the model was shown is not executed."""
    from agent.decision_engine import RATIONALE_CHECK
    why = getattr(decision, "rationale_mismatch", None)
    if why and RATIONALE_CHECK == "block":
        logger.warning("[%s] BUY blocked: rationale_mismatch - %s", symbol, why)
        return True
    return False


_WAIT_RE = __import__("re").compile(
    r"\b(wait(?:ing)? for|await(?:ing)?|suggest(?:s|ed)? (?:to )?wait|better to wait|hold off|would wait|prefer to wait|"
    r"not yet|needs? (?:intraday |further |more )?confirmation|before entering)\b", __import__("re").I)


def pre_execution_guard(symbol: str, ctx: Optional[dict], source: str) -> tuple:
    """(True, "") when a BUY may go on to the risk manager, else (False, reason). Checks only what is already known from
    the snapshot the model saw, so a BUY that can never be executed is not approved first (BEAM 23 Dec: approved 09:52,
    then refused on volume_ratio 0.352):
    1. the newest bar must be from this session (GNSS 16 Dec: bought on a bar 1030 min old, price not current);
    2. the volume behind the price must not be thin (GNSS 0.478, BEAM 0.281, KTOS 0.405; AVGO 0.01 on 10 Dec).
    Thresholds come from config. Missing data never blocks."""
    ctx = ctx or {}
    age = ctx.get("bar_age_min")
    if age is not None and config.MAX_BAR_AGE_MIN_BUY > 0 and float(age) > config.MAX_BAR_AGE_MIN_BUY:
        return False, f"stale bar: bar_age_min {float(age):.1f} > {config.MAX_BAR_AGE_MIN_BUY:.0f}"
    floor = config.MIN_VOLUME_RATIO_NEWS_HOT if source == "news_hot" else config.MIN_VOLUME_RATIO_BUY
    if floor > 0:
        for label in ("volume_ratio", "volume_ratio_5"):
            vr = ctx.get(label)
            if vr is not None and float(vr) < floor:
                return False, f"low volume: {label} {float(vr):.3f} < {floor:.2f}"
    return True, ""


def pre_execution_skips(symbol: str, decision, source: str, store=None) -> bool:
    """True when pre_execution_guard stops this BUY. Call BEFORE risk.check() (and before an opportunity sell, so no
    holding is sold for a BUY that cannot be executed). Journalled like the buy guard's blocks."""
    ok, why = pre_execution_guard(symbol, getattr(decision, "snapshot", None), source)
    if ok:
        return False
    logger.warning("[%s] BUY SKIP (pre-filter): blocked before the risk manager - %s (%s)", symbol, why, source)
    _journal_blocked_buy(symbol, decision, why, source, store)
    return True


def _journal_blocked_buy(symbol: str, decision, why: str, source: str, store) -> None:
    """A rejected BUY decision ('blocked: <reason>'), which the daily evaluation lists under blocked buys."""
    if store is None:
        return
    try:
        store.log_decision(
            symbol=symbol, action="BUY",
            confidence=getattr(decision, "confidence", None),
            rationale=getattr(decision, "rationale", None),
            urgency=getattr(decision, "urgency", None),
            approved=False, approval_reason=f"blocked: {why} ({source})", notional=None,
        )
    except Exception as exc:
        logger.debug("[%s] could not journal blocked BUY: %s", symbol, exc)


def buy_guard_reason(symbol: str, decision, source: str) -> Optional[str]:
    """Why a BUY must not be executed despite model and risk-manager approval, or None. Hard pre-trade checks:
    1-2. bar age and volume, see pre_execution_guard (already run before the risk manager; repeated as the last line);
    3. the rationale must not itself advise waiting ("volume very low ... suggest wait for intraday confirmation")."""
    ok, why = pre_execution_guard(symbol, getattr(decision, "snapshot", None), source)
    if not ok:
        return why
    m = _WAIT_RE.search(getattr(decision, "rationale", "") or "")
    if m and _os.getenv("BLOCK_HEDGED_BUYS", "1") != "0":
        return f"the rationale itself advises waiting ('{m.group(0)}')"
    return None


def buy_guard_blocks(symbol: str, decision, source: str, store=None) -> bool:
    """True when buy_guard_reason blocks this BUY. The block is logged, and journalled as a rejected BUY decision
    ('blocked: <reason>') so the daily evaluation lists it under blocked buys."""
    why = buy_guard_reason(symbol, decision, source)
    if not why:
        return False
    logger.warning("[%s] BUY blocked: %s (%s)", symbol, why, source)
    _journal_blocked_buy(symbol, decision, why, source, store)
    return True


# ── approved BUY → order tracking (risk_approved → order_submitted → order_confirmed) ──────────────
# Every BUY the risk manager approves is registered here; every way it can end without an order says
# why (WARNING + journal), and the watchdog thread (start_watchdog in main) logs an ERROR for any
# approval that has no order 60 s later. 16 Dec: five pre-market approvals vanished silently.
_tracker = ApprovalTracker()


def track_approved(symbol: str, source: str, notional) -> None:
    _tracker.approved(symbol, source, notional)


def track_not_executed(symbol: str, reason: str, journal: bool = True) -> None:
    """An approved BUY was stopped by a known check. journal=False when the check journals itself (buy guard)."""
    _tracker.not_executed(symbol, reason, journal=journal)


def submit_tracked_buy(executor, symbol: str, notional, stop_loss_price, take_profit_price,
                       extended_hours: bool, limit_price, current_price):
    """executor.buy() for an approved BUY, recording order_submitted or why there is no order."""
    result = executor.buy(
        symbol=symbol, notional=notional,
        stop_loss_price=stop_loss_price, take_profit_price=take_profit_price,
        extended_hours=extended_hours, limit_price=limit_price, current_price=current_price,
    )
    if isinstance(result, dict) and result.get("order_id"):
        _tracker.submitted(symbol, result["order_id"])
    elif result is not None and hasattr(result, "is_pdt"):
        _tracker.not_executed(symbol, f"Alpaca refused the order (code={getattr(result, 'code', '?')}): "
                                      f"{getattr(result, 'message', result)}")
    else:
        _tracker.not_executed(symbol, getattr(executor, "last_skip_reason", None)
                              or f"executor returned no order ({result!r})")
    return result


def flush_order_journal(store) -> int:
    """Write the tracker's 'not executed' outcomes to the decisions journal (main thread only)."""
    rows = _tracker.drain_journal()
    for row in rows:
        try:
            store.log_decision(
                symbol=row["symbol"], action="BUY", confidence=None, rationale=None, urgency=None,
                approved=False, approval_reason=f"not executed: {row['reason']} ({row['source']})"[:500],
                notional=None,
            )
        except Exception as exc:
            logger.warning("[%s] could not journal unexecuted BUY: %s", row["symbol"], exc)
    return len(rows)


def sell_filled(result) -> bool:
    """True only when a SELL order was really placed.

    executor.sell() returns a truthy dict {"skipped": ...} when it declines to act
    (e.g. an open order is already pending), and None on failure. Callers used to
    treat any truthy result as a sale, which logged phantom SELLs and booked
    phantom proceeds.
    """
    return isinstance(result, dict) and not result.get("skipped")


# ── LLM budget and pause awareness ────────────────────────────────────────────
# Stops, targets and broker orders never depend on the language model (_check_software_stops has no LLM
# access), so skipping evaluations when the budget is spent or the CLI is paused costs discretionary entries and
# exits only. See common/token_budget.py for the incident this guards against.
HOT_MIN_GAP_NEW = 300       # seconds between hot-bar evaluations of the same unheld symbol
HOT_MIN_GAP_HELD = 120      # ... of a held symbol
_budget = None              # common.token_budget.TokenBudget, created in main()
_pause_logged_at = 0.0


def llm_paused() -> Optional[str]:
    """Reason the trading LLM is unavailable right now (None = available). Only the pure subscription backend
    is affected: with `hybrid` the client falls back to the API by itself."""
    from llm import cli_pause_reason, resolve_backend
    if resolve_backend("trading") != "cli":
        return None
    reason = cli_pause_reason()
    global _pause_logged_at
    if reason and time.time() - _pause_logged_at > 600:
        _pause_logged_at = time.time()
        logger.warning("LLM paused (%s) - skipping evaluations; stops, targets and broker orders are unaffected", reason)
    return reason


def llm_gate(symbol: str, held: bool, source: str = "hot") -> bool:
    """May we spend an LLM call on this evaluation? False while the CLI is paused or the daily budget is used up
    (lowest-value calls are dropped first)."""
    if llm_paused():
        return False
    if _budget is not None and not _budget.allows(held, source):
        logger.debug("[BUDGET] %s (%s%s) skipped - daily LLM budget mode %s", symbol, source, ", held" if held else "", _budget.mode())
        return False
    return True


_fractional_checker = None   # callable symbol -> bool (broker asset lookup), set in main()


def fractional_ok(symbol: str) -> bool:
    """A fractional buy is possible: enabled in the config and the broker lists the symbol as fractionable."""
    if _fractional_checker is None or not config.risk.allow_fractional:
        return False
    try:
        return bool(_fractional_checker(symbol))
    except Exception:
        return False


def price_exceeds_position_cap(symbol: str, price, portfolio: dict, positions_map: dict, atr=None) -> bool:
    """
    True when one whole share of an UNHELD symbol costs more than the largest position the risk
    manager can ever allow (the high-conviction cap, % of equity).

    Orders are whole shares, so such a symbol always ends in qty=0: the executor returns None and
    nothing is bought, but the Claude call was paid for and the decision logged as approved. With
    ~$166 equity the cap is ~$24.90, which rules out most large caps on the watchlist.
    Unknown price or equity never skips anything.
    """
    if symbol in positions_map:
        return False
    if fractional_ok(symbol):
        return False        # a fraction of a share can always be bought
    try:
        price = float(price)
        equity = float(portfolio.get("equity", 0) or 0)
    except (TypeError, ValueError):
        return False
    if price <= 0 or equity <= 0:
        return False
    ceiling = equity * config.risk.high_conviction_position_pct
    # Risk sizing (1% of equity risked at a 2x daily-ATR stop) is usually the binding limit on a
    # small account: UMAC was "approved" 20 times at ~$11 but one share cost more, so nothing was
    # ever bought. Mirror RiskManager's sizing so such symbols are skipped before the Claude call.
    try:
        atr = float(atr) if atr else 0.0
    except (TypeError, ValueError):
        atr = 0.0
    if atr > 0:
        ceiling = min(ceiling, equity * 0.01 / (atr * 2.0) * price)
    return price > ceiling


def buy_is_unfundable(symbol: str, portfolio: dict, positions_map: dict, price=None, atr=None) -> bool:
    """
    True when asking Claude about `symbol` cannot lead to a trade, so the call is wasted tokens.

    That is the case for a symbol we do not hold when there is no money to buy it and no way to
    free any. Money can only be freed by portfolio rotation (sell the weakest holding to fund a
    better buy), and execute_opportunity_sell only does that in the regular session and only when
    the account is already at max_open_positions.

    The funds test mirrors RiskManager.check (max(cash, buying_power) against the $10 minimum), so
    this never skips a symbol the risk manager would have approved. Held symbols are never skipped:
    the model may want to sell them.
    """
    if symbol in positions_map:
        return False
    if _in_reentry_cooldown(symbol):
        return True    # just sold / stopped out: the BUY would be refused after the Claude call anyway
    if price is not None and price_exceeds_position_cap(symbol, price, portfolio, positions_map, atr=atr):
        return True    # one share is above any allowed position size: cannot buy, rotation does not help
    if is_market_open() and len(positions_map) >= config.risk.max_open_positions:
        return False   # rotation can free cash
    available = max(float(portfolio.get("cash", 0) or 0), float(portfolio.get("buying_power", 0) or 0))
    return available < MIN_TRADE_NOTIONAL


def drop_unfundable_buys(snapshots: list, portfolio: dict, positions_map: dict, atr_lookup=None) -> tuple:
    """Sweep filter: (snapshots worth asking Claude about, symbols skipped), via buy_is_unfundable()."""
    kept, skipped = [], []
    for snap in snapshots:
        atr = atr_lookup(snap.symbol) if atr_lookup and snap.symbol not in positions_map else None
        if buy_is_unfundable(snap.symbol, portfolio, positions_map, getattr(snap, "current_price", None), atr=atr):
            skipped.append(snap.symbol)
        else:
            kept.append(snap)
    return kept, skipped


def hot_queue_cap() -> int:
    """
    Max Claude decisions per 5-second tick drained from the hot queue.

    The trading loop is single-threaded and every decision is a blocking call. On the API
    (~1 s) 10 per tick is fine; on the subscription CLI (~3-4 s) a full queue would hold up
    the rest of the tick (stop-monitor, news hot path) for ~40 s. Events that wait longer than
    90 s are discarded as stale anyway, so a lower cap loses nothing that was still valid.
    Override with HOT_QUEUE_MAX_PER_TICK.
    """
    env = _os.getenv("HOT_QUEUE_MAX_PER_TICK", "").strip()
    if env.isdigit() and int(env) >= 1:
        return int(env)
    from llm import resolve_backend
    return 10 if resolve_backend("trading") == "api" else 2


# News hot-path: immediately evaluate symbols with fresh high-conviction news signals
NEWS_HOT_THRESHOLD = 0.70   # min conviction to trigger immediate eval (raised 0.65→0.70 to match news agent BUY bar)
NEWS_HOT_OVERLAP   = 10     # seconds of lookback overlap to avoid boundary gaps

# News de-risk gates
NEWS_SWEEP_THRESHOLD = 0.55  # min conviction for a news discovery to enter the sweep (above scanner's 0.50)
# Only these Claude-classified catalysts are tradeable. GENERAL_NEWS is
# watch-only (shown on dashboard, never admitted to trading) because it is the
# noisiest, lowest-signal category.
TRADEABLE_CATALYSTS = frozenset({
    "FDA_EVENT", "EARNINGS_SURPRISE", "ANALYST_ACTION",
    "PARTNERSHIP", "GUIDANCE_CHANGE", "LEGAL_RISK",
})


def catalyst_allows_trade(catalyst) -> bool:
    """
    Catalyst gate shared by the sweep and the hot path.
    None = no catalyst information (not a news signal, or the column does not exist yet):
    allowed, so only conviction gating applies. A news catalyst must be in TRADEABLE_CATALYSTS;
    watch-only categories such as GENERAL_NEWS are not.
    """
    return catalyst is None or catalyst in TRADEABLE_CATALYSTS


# Chase guard: don't buy a news name that has already run up this much on the
# day (measured vs previous close). By the time the news feed surfaces the
# story the move is often mostly done — chasing it buys the top (CUPR/UUUU).
NEWS_CHASE_LIMIT = 0.15  # 15%

# Stop-monitor per-symbol action cooldown (seconds) — prevents 5s log/cancel spam
STOP_MON_COOLDOWN = 60
_stop_attempts: dict = {}

# Re-entry cooldown: don't re-buy a symbol we just stopped out of (anti-churn).
REENTRY_COOLDOWN = 1800  # 30 minutes
_recent_stopouts: dict = {}  # symbol -> unix ts of last stop-out exit


def _risk_atr(symbol: str, data_fetcher: AlpacaDataFetcher):
    """Daily ATR for risk sizing/stops (None → risk manager uses pct fallback)."""
    try:
        return data_fetcher.get_daily_atr(symbol)
    except Exception:
        return None


# After ANY sale (model SELL, rotation, ...) wait before buying the symbol back. ARVN was sold at
# a loss and bought again 13 minutes later, twice in one day; the 30-minute cooldown only covered
# software stop-outs.
MODEL_SELL_COOLDOWN = 3600   # 60 minutes
_recent_sells: dict = {}     # symbol -> unix ts of the last sale by the agent


def _mark_sold(symbol: str) -> None:
    _recent_sells[symbol] = time.time()


def cooldown_remaining(symbol: str):
    """(seconds left, name) of the longest active re-entry cooldown, or None. Two separate trackers:
    REENTRY_COOLDOWN (30 min, software stop-outs) and MODEL_SELL_COOLDOWN (60 min, ANY sale of the symbol)."""
    now = time.time()
    left = []
    ts = _recent_stopouts.get(symbol)
    if ts is not None and now - ts < REENTRY_COOLDOWN:
        left.append((REENTRY_COOLDOWN - (now - ts), "REENTRY_COOLDOWN"))
    ts = _recent_sells.get(symbol)
    if ts is not None and now - ts < MODEL_SELL_COOLDOWN:
        left.append((MODEL_SELL_COOLDOWN - (now - ts), "MODEL_SELL_COOLDOWN"))
    if not left:
        return None
    secs, name = max(left)
    return int(secs), name


def _in_reentry_cooldown(symbol: str) -> bool:
    return cooldown_remaining(symbol) is not None


_broker_sells_checked = 0.0


def refresh_recent_sells(executor, max_age: float = 30.0, force: bool = False) -> None:
    """Pull the broker's recent sell fills into _recent_sells. The in-memory tracker only knew about sales this process
    made itself: it was empty after a restart and never saw broker-side stop/target fills or sales you made by hand."""
    global _broker_sells_checked
    if not force and time.time() - _broker_sells_checked < max_age:
        return
    _broker_sells_checked = time.time()
    try:
        for sym, ts in executor.recent_sell_fills(MODEL_SELL_COOLDOWN).items():
            if ts > _recent_sells.get(sym, 0):
                _recent_sells[sym] = ts
    except Exception as e:
        logger.debug("Could not read recent sell fills from the broker: %s", e)


def seed_recent_sells(store, executor) -> None:
    """Start-up: rebuild the sale tracker from our own executions table and the broker's fills."""
    try:
        since = datetime.now(timezone.utc) - timedelta(seconds=MODEL_SELL_COOLDOWN)
        rows = store._fetchall("SELECT symbol, MAX(ts) AS ts FROM executions WHERE side = 'SELL' AND ts >= %s GROUP BY symbol",
                               (since.isoformat(),))
        for r in rows:
            t = _to_epoch(r["ts"])
            if t and t > _recent_sells.get(r["symbol"], 0):
                _recent_sells[r["symbol"]] = t
    except Exception as e:
        logger.warning("Could not seed the sale tracker from the executions table: %s", e)
    refresh_recent_sells(executor, force=True)
    if _recent_sells:
        logger.info("Re-entry tracker seeded: %s", {k: f"{int(time.time() - v)}s ago" for k, v in _recent_sells.items()})


def _to_epoch(v) -> Optional[float]:
    try:
        d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except Exception:
        return None


def buy_blocked_by_cooldown(symbol: str, executor=None, tag: str = "") -> bool:
    """True (and logged with the time left) when a BUY of `symbol` is still inside a re-entry cooldown."""
    if executor is not None:
        refresh_recent_sells(executor)
    left = cooldown_remaining(symbol)
    if not left:
        return False
    logger.info("%s[%s] BUY blocked: %s active for %s, %ds remaining", f"{tag} " if tag else "", symbol, left[1], symbol, left[0])
    return True


# A model-driven SELL right after the buy only pays the spread (ANT 4 Dec: bought 12:12, sold 12:15, 0.0%). Stops, targets,
# rotation of a clearly losing holding and bad news are not affected. MIN_HOLD_BEFORE_MODEL_SELL=0 switches it off.
MIN_HOLD_BEFORE_MODEL_SELL = int(_os.getenv("MIN_HOLD_BEFORE_MODEL_SELL", "1800"))
MIN_HOLD_LOSS_BYPASS = -0.03


# A model SELL of a position the research agent is still clearly bullish on must be confirmed by the model's NEXT
# evaluation (mini loop every 3 min, hot path every 2 min) before it is executed. "Mini-exit" has no price threshold:
# it is the model answering SELL, so the confirmation is a second SELL, not a second bar. Stops, targets, news-triggered
# sales and holdings already down 3 % or more are never delayed. SELL_CONFIRM_CONVICTION=0 switches it off.
SELL_CONFIRM_CONVICTION = float(_os.getenv("SELL_CONFIRM_CONVICTION", "0.60"))
SELL_CONFIRM_WINDOW = 1200            # a confirming SELL must come within 20 minutes
_sell_confirm: dict = {}              # symbol -> time of the first, delayed SELL


def note_decision(symbol: str, action: str) -> None:
    """Any non-SELL answer for a symbol cancels a pending sale confirmation."""
    if action != "SELL":
        _sell_confirm.pop(symbol, None)


def sell_needs_confirmation(symbol: str, position: dict, research_signal: Optional[dict], source: str) -> bool:
    """True = delay this sale (first SELL against an active bullish research thesis); False = sell now."""
    if SELL_CONFIRM_CONVICTION <= 0 or source == "news_hot":
        return False
    sig = research_signal or {}
    try:
        conviction = float(sig.get("conviction") or 0)
    except (TypeError, ValueError):
        conviction = 0.0
    if str(sig.get("sentiment", "")).upper() != "BULLISH" or conviction < SELL_CONFIRM_CONVICTION:
        _sell_confirm.pop(symbol, None)
        return False
    try:
        if float((position or {}).get("unrealized_plpc") or 0) <= MIN_HOLD_LOSS_BYPASS:
            _sell_confirm.pop(symbol, None)
            return False                              # a real loss is cut at once
    except (TypeError, ValueError):
        pass
    now = time.time()
    first = _sell_confirm.get(symbol)
    if first is not None and now - first <= SELL_CONFIRM_WINDOW:
        _sell_confirm.pop(symbol, None)
        logger.info("[%s] sale confirmed by a second SELL %.0f s later (bullish conviction %.2f)", symbol, now - first, conviction)
        return False
    _sell_confirm[symbol] = now
    logger.info("[%s] mini-exit delayed: active bullish conviction %.2f, awaiting a confirming SELL (%s)", symbol, conviction, source)
    return True


def model_sell_too_early(symbol: str, position: dict, store, source: str = "model") -> bool:
    if MIN_HOLD_BEFORE_MODEL_SELL <= 0 or source == "news_hot":
        return False
    try:
        if float((position or {}).get("unrealized_plpc") or 0) <= MIN_HOLD_LOSS_BYPASS:
            return False                                  # a real loss may be cut at once
        entry = store.get_symbol_history(symbol, held=True).get("entry_ts")
    except Exception:
        return False
    t = _to_epoch(entry) if entry else None
    if t is None:
        return False
    age = time.time() - t
    if age >= MIN_HOLD_BEFORE_MODEL_SELL:
        return False
    logger.info("[%s] SELL ignored (%s): held only %d min, minimum %d min before a model-driven sale",
                symbol, source, age // 60, MIN_HOLD_BEFORE_MODEL_SELL // 60)
    return True


# Do not buy what has already run up today (the model was told to be careful but still wrote
# "+10.8% daily move supports continuation"). News-driven buys keep their own, wider limit.
CHASE_LIMIT = 0.08   # 8% above the previous close


def session_fractionable_checker(executor):
    """Fractionable check for the risk manager and the pre-Claude filters that knows the session.

    Outside the regular session the executor sends whole-share limit orders only, so nothing is
    fractionable then. Before this, the risk manager approved pre-market BUYs whose one share cost
    more than the position (16 Dec 09:02/09:19 ET: CRSP, LLY, LMT, QCOM, RYTM at ~$17; 11 Dec: KTOS,
    TSM), the executor computed qty=0 and no order followed: the evaluation's approved_not_executed.
    Now such a BUY is refused by the risk manager's existing whole-share rule, with its reason."""
    def check(symbol: str) -> bool:
        if is_extended_hours():
            return False
        return bool(executor.is_fractionable(symbol))
    return check


def chase_blocked(symbol: str, data_fetcher, limit: float = None) -> bool:
    """True when the symbol is up at least `limit` today. Unknown move never blocks."""
    limit = CHASE_LIMIT if limit is None else limit
    try:
        move = data_fetcher.get_premarket_move(symbol)
    except Exception:
        return False
    if move is not None and move >= limit:
        logger.info("[%s] BUY skipped — already +%.1f%% on the day (chase guard, limit %.0f%%)",
                    symbol, move * 100, limit * 100)
        return True
    return False


# ── Politician (STOCK Act) boost ──────────────────────────────────────────────
# Disclosures lag the trades by up to 45 days, so this is a SLOW signal: it only
# nudges sweep admission (small, capped conviction bump) and adds context to the
# AI prompt. It never triggers a trade, never feeds the hot path and never
# changes risk sizing.
POLITICIAN_BUMP_PER_BUYER = 0.05   # per weighted distinct buyer
POLITICIAN_MAX_BUMP = 0.10
POLITICIAN_MIN_BUYERS_FOR_DISCOVERY = 2   # symbols with NO other signal need >= 2 buyers
POLITICIAN_MAX_DISCOVERIES = 5            # per sweep
POLITICIAN_CACHE_SECONDS = 600
_politician_cache: dict = {"ts": 0.0, "data": {}}


def get_politician_activity_cached(research_store) -> dict:
    """{ticker: activity} from the politician_trades table, cached for 10 minutes."""
    now = time.time()
    if now - _politician_cache["ts"] < POLITICIAN_CACHE_SECONDS:
        return _politician_cache["data"]
    data: dict = {}
    try:
        if research_store:
            data = research_store.get_politician_activity(days=30) or {}
    except Exception as e:
        logger.debug("Politician activity unavailable: %s", e)
    _politician_cache["ts"] = now
    _politician_cache["data"] = data
    return data


def politician_bump(activity: dict, symbol: str) -> float:
    """Capped conviction bump for admission only; 0 unless net buying by politicians."""
    a = (activity or {}).get(symbol)
    if not a or not a.get("net_buy"):
        return 0.0
    return min(POLITICIAN_MAX_BUMP, POLITICIAN_BUMP_PER_BUYER * float(a.get("weighted_buyers", 0.0)))

# ── Dynamic stream subscriptions ─────────────────────────────────────────────
# Symbols discovered by scanners that are not in the core watchlist.
# Subscribed to the WebSocket stream within 60 seconds of discovery so the
# hot path watches them immediately — long before the next full sweep.
_dynamic_stream_symbols: set = set()

# ── Dedup: last Claude evaluation timestamp per symbol ───────────────────────
# Updated by both the hot path and the mini loop after every AI decide() call.
# The mini loop checks this before evaluating — if the symbol was already
# evaluated within MINI_INTERVAL seconds (by the hot path or a prior mini tick),
# it skips the call to avoid paying for the same decision twice.
_last_evaluated: dict = {}  # symbol → float (time.time())
_last_news_drain: float = 0.0  # epoch seconds of last news-signal drain


_tradable = None   # common.us_symbols.TradableSymbols, created in main()


def us_symbol_ok(symbol: str) -> bool:
    """A symbol we can fetch, stream and trade: syntax always, and Alpaca's tradable-asset list once loaded."""
    from common.us_symbols import plausible
    if _tradable is None:
        return plausible(symbol)
    return _tradable.contains(symbol)


def _sync_dynamic_stream(bar_stream, research_store, core_symbols: set) -> None:
    """
    Fast-track scanner discoveries to the stream within 60s of being found.

    Any symbol in the research store with conviction >= 0.45 that isn't already
    in the core watchlist gets subscribed immediately, without waiting for the
    next full sweep (which runs every 15 minutes).
    """
    global _dynamic_stream_symbols
    try:
        active = research_store.get_all_active()
    except Exception:
        return
    new_symbols = {
        s["symbol"] for s in active
        if s["symbol"] not in core_symbols
        and float(s.get("conviction", 0)) >= 0.45
        and us_symbol_ok(s["symbol"])       # a foreign or invalid ticker makes the stream answer "invalid syntax (400)"
    }
    to_add = new_symbols - _dynamic_stream_symbols
    if to_add:
        all_current = core_symbols | _dynamic_stream_symbols | to_add
        bar_stream.update_symbols(list(all_current))
        _dynamic_stream_symbols.update(to_add)
        logger.info(
            "[STREAM] Fast-tracked %d discovered symbol(s) to stream: %s",
            len(to_add), sorted(to_add)[:5],
        )


from datetime import time as _dtime


# ── Market regime filter ──────────────────────────────────────────────────────
# Cached result: (regime_mode, reason, cached_at_unix)
# regime_mode: "OK" | "DEGRADED" | "BLOCKED"
#   OK        — full trading, no restrictions
#   DEGRADED  — both SPY+QQQ below 200d SMA but VIX not extreme;
#               BUYs allowed at half position size, max 5 open positions
#   BLOCKED   — both below 200d SMA AND VIX rank > 85 (panic/crash regime);
#               no new BUYs at all
_regime_cache: tuple = ("OK", "not yet computed", 0.0)
_REGIME_CACHE_TTL = 1800  # seconds — re-check every 30 minutes


def check_market_regime(alpaca_config) -> tuple:
    """
    Returns (regime_mode, reason_str).
    regime_mode is "OK", "DEGRADED", or "BLOCKED" — see cache comment above.

    Checks:
      1. SPY AND QQQ both below their 200-day SMA — if only one is below,
         regime is OK (sector rotation is normal; don't penalise tech BUYs
         when SPY dips but QQQ holds).
      2. VIX rank (percentile of past 252 days) above 85 = panic territory.
         High VIX alone does NOT block trading — volatility creates bigger
         moves which is good for 1-3 day momentum swings.

    Both checks fail gracefully — a data error returns ("OK", reason) so
    trading is never blocked by a missing API response.
    """
    import requests as _req
    import pandas as _pd

    global _regime_cache
    ok, reason, cached_at = _regime_cache
    if time.time() - cached_at < _REGIME_CACHE_TTL:
        return ok, reason

    headers = {
        "APCA-API-KEY-ID": alpaca_config.api_key,
        "APCA-API-SECRET-KEY": alpaca_config.secret_key,
    }

    def _sma200_check(ticker: str) -> tuple:
        """Returns (above_sma, detail_str). Fails open on error."""
        try:
            resp = _req.get(
                f"https://data.alpaca.markets/v2/stocks/{ticker}/bars",
                headers=headers,
                params={"timeframe": "1Day", "limit": 220, "adjustment": "raw", "feed": "iex"},
                timeout=8,
            )
            resp.raise_for_status()
            bars = resp.json().get("bars") or []
            if len(bars) >= 200:
                closes = _pd.Series([b["c"] for b in bars])
                sma200 = closes.rolling(200).mean().iloc[-1]
                price = closes.iloc[-1]
                above = price > sma200
                return above, f"{ticker} {price:.2f} {'>' if above else '<'} 200d SMA {sma200:.2f}"
            return True, f"{ticker} bars insufficient ({len(bars)})"
        except Exception as e:
            logger.debug("Regime %s check failed: %s", ticker, e)
            return True, f"{ticker} check error: {e}"

    # ── 1. SPY + QQQ 200-day SMA — block only if BOTH are below ──────────────
    spy_ok, spy_detail = _sma200_check("SPY")
    qqq_ok, qqq_detail = _sma200_check("QQQ")
    # Either above 200d SMA = sector rotation is fine; only both below = concern
    sma_ok = spy_ok or qqq_ok

    # ── 2. VIX rank (CBOE public CSV) — only matters when SMA is already bad ──
    vix_rank = 0.0
    vix_detail = "VIX check unavailable"
    try:
        resp = _req.get(
            "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv",
            timeout=8,
        )
        resp.raise_for_status()
        from io import StringIO
        df_vix = _pd.read_csv(StringIO(resp.text))
        df_vix.columns = [c.strip().upper() for c in df_vix.columns]
        close_col = next((c for c in df_vix.columns if "CLOSE" in c), None)
        if close_col:
            closes = _pd.to_numeric(df_vix[close_col], errors="coerce").dropna()
            if len(closes) >= 252:
                vix_now = closes.iloc[-1]
                window = closes.iloc[-252:]
                vix_rank = (vix_now - window.min()) / (window.max() - window.min()) * 100
                vix_detail = f"VIX {vix_now:.1f} rank {vix_rank:.0f}/100"
    except Exception as e:
        vix_detail = f"VIX check error: {e}"
        logger.debug("Regime VIX check failed: %s", e)

    # ── Determine regime mode ─────────────────────────────────────────────────
    # OK       — either index above 200d SMA (normal or sector-rotation market)
    # DEGRADED — both below 200d SMA, VIX not extreme (mild bear; trade smaller)
    # BLOCKED  — both below 200d SMA AND VIX rank > 85 (crash/panic; no new longs)
    if sma_ok:
        regime_mode = "OK"
    elif vix_rank > 85:
        regime_mode = "BLOCKED"
    else:
        regime_mode = "DEGRADED"

    reason = f"{spy_detail} | {qqq_detail} | {vix_detail}"
    if regime_mode == "OK":
        logger.info("[REGIME] OK. %s", reason)
    elif regime_mode == "DEGRADED":
        logger.warning("[REGIME] DEGRADED — BUYs at half size, max 5 positions. %s", reason)
    else:
        logger.warning("[REGIME] BLOCKED — BUYs paused (crash/panic). %s", reason)

    _regime_cache = (regime_mode, reason, time.time())
    return regime_mode, reason


def _now_et():
    """Current time in US/Eastern (DST-aware). The sessions below were hardcoded in UTC, which is
    only right in summer: in winter every boundary was an hour early, so the agent treated
    08:30-09:30 ET as regular hours and 15:00-16:00 ET as post-market."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York"))


def is_market_open() -> bool:
    """True during the NYSE regular session, Mon-Fri 09:30-16:00 ET (no holiday calendar)."""
    now = _now_et()
    if now.weekday() >= 5:
        return False
    return _dtime(9, 30) <= now.time() < _dtime(16, 0)


def is_pre_market() -> bool:
    """True during Alpaca's pre-market session, Mon-Fri 04:00-09:30 ET (limit orders only)."""
    now = _now_et()
    if now.weekday() >= 5:
        return False
    return _dtime(4, 0) <= now.time() < _dtime(9, 30)


def is_post_market() -> bool:
    """True during Alpaca's post-market session, Mon-Fri 16:00-20:00 ET (limit orders only)."""
    now = _now_et()
    if now.weekday() >= 5:
        return False
    return _dtime(16, 0) <= now.time() < _dtime(20, 0)


def is_extended_hours() -> bool:
    """True during pre-market (04:00–09:30 ET) or post-market (16:00–20:00 ET)."""
    return is_pre_market() or is_post_market()


def is_trading_hours() -> bool:
    """Returns True during regular market hours, pre-market, or post-market."""
    return is_market_open() or is_pre_market() or is_post_market()


# ── Session guard: only run around the trading day ────────────────────────────
# With TRADING_SESSION_ONLY=1 (set for trading-live by deploy/install_live_schedule.sh) the agent
# runs from SESSION_LEAD_MINUTES before the open until the close and then exits by itself.
# The Alpaca clock is used, so holidays and early-close days are handled; a timer starts it.
SESSION_LEAD_MINUTES = 30
SESSION_CHECK_INTERVAL = 60   # seconds between clock checks


def session_guard_enabled() -> bool:
    return _os.getenv("TRADING_SESSION_ONLY", "").strip().lower() in ("1", "true", "yes", "on")


def session_window_open(clock, lead_minutes: int = SESSION_LEAD_MINUTES) -> bool:
    """True while the market is open, or opens within `lead_minutes` (Alpaca clock object)."""
    from datetime import timedelta
    if clock.is_open:
        return True
    return (clock.next_open - clock.timestamp) <= timedelta(minutes=lead_minutes)


def check_session_window(data_fetcher):
    """True/False for inside/outside the session window; None when the clock cannot be read
    (the agent then keeps running: a broken clock must not stop a live agent)."""
    try:
        return session_window_open(data_fetcher.get_clock())
    except Exception as e:
        logger.warning("Session guard: could not read the Alpaca clock (%s) - not stopping", e)
        return None


def protect_unbracketed_positions(data_fetcher, executor, store) -> list:
    """
    Before the session-guard shutdown: give every long position without a surviving (GTC) stop a
    protective stop-market order, because nothing watches it until the next session. Typical case:
    a pre-market entry (limit order, no bracket) or a bracket whose DAY legs expire at the close.
    The stop is the one set at entry; if the price is already at or below it, 3% under the market.
    The orders are tagged (client_order_id "protect-...") and cancelled at the next start-up, when
    the software stop-monitor takes over again. Returns a list of {symbol, stop, order_id}.
    """
    import math
    out = []
    try:
        positions = [p for p in data_fetcher.get_positions() if p.get("side", "long") == "long"]
    except Exception as e:
        logger.warning("Protective stops: could not read positions: %s", e)
        return out
    if not positions:
        return out
    try:
        entry_stops = store.get_latest_stops([p["symbol"] for p in positions])
    except Exception:
        entry_stops = {}
    for p in positions:
        sym = p["symbol"]
        try:
            if math.floor(abs(float(p["qty"]))) < 1:
                logger.warning("OVERNIGHT RISK: %s (%.4f shares) is a fractional position: no stop order can be placed, "
                               "it stays unprotected until the next session", sym, abs(float(p["qty"])))
                continue
            if executor.has_gtc_stop(sym):
                logger.info("Protective stop %s not needed - a GTC stop is already working", sym)
                continue
            price = float(p.get("current_price") or 0)
            stop = (entry_stops.get(sym) or {}).get("stop_loss")
            if not stop:
                stop = float(p["avg_entry_price"]) * (1 - config.risk.stop_loss_pct)
            if price > 0 and float(stop) >= price * 0.998:
                logger.warning("Protective stop %s: price $%.2f is already at/below its stop $%.2f - using 3%% below market",
                               sym, price, float(stop))
                stop = price * 0.97
            order_id = executor.place_protective_stop(sym, p["qty"], float(stop))
            if order_id:
                out.append({"symbol": sym, "stop": round(float(stop), 2), "order_id": order_id})
        except Exception as e:
            logger.warning("Protective stop %s failed: %s", sym, e)
    if out:
        logger.info("Overnight protective stops placed: %s", out)
    return out


def find_weakest_position(positions: list, positions_map: dict,
                           research_signals: dict) -> dict | None:
    """
    Find the weakest current position to potentially sell.
    Scores each position by combining:
    - Current P&L % (negative = weaker)
    - Research signal conviction (low conviction = weaker)
    - Days held (longer with poor performance = weaker)
    Returns the weakest position dict or None.
    """
    if not positions:
        return None

    scored = []
    for pos in positions:
        symbol = pos.get("symbol", "")
        pnl_pct = float(pos.get("unrealized_plpc", 0)) * 100

        # Research conviction for this position (lower = weaker hold)
        research = research_signals.get(symbol, {})
        research_conviction = float(research.get("conviction", 0.5))
        research_action = research.get("recommended_action", "HOLD")

        # Score: lower is weaker (more sellable)
        # Negative P&L hurts score, low research conviction hurts score
        # If research says SELL that really hurts score
        action_penalty = -0.3 if research_action == "SELL" else 0
        score = (pnl_pct / 100) + (research_conviction - 0.5) + action_penalty

        scored.append((score, pos))
        logger.debug(
            "Position score [%s]: pnl=%.1f%% research=%.0f%% action=%s -> score=%.3f",
            symbol, pnl_pct, research_conviction * 100,
            research_action, score,
        )

    # Return the position with the lowest score (weakest)
    scored.sort(key=lambda x: x[0])
    return scored[0][1] if scored else None


def should_opportunity_sell(
    new_signal_confidence: float,
    weakest_position: dict,
    research_signals: dict,
    min_confidence_gap: float = 0.10,  # CHANGED: 10% gap instead of 15% for faster rotation
    earnings_events: dict = None,
) -> tuple:
    """
    Decide whether to sell the weakest position to fund a new opportunity.
    Returns (should_sell: bool, reason: str)

    Rules (adjusted for short-term cycling):
    - New signal must be at least 10% more confident than weakest position conviction
    - Only protect positions >20% profitable (short-term cycling wants to rotate capital)
    - Earnings beat protection REMOVED for short-term cycling
    - Never sell if weakest position has exceptional research BULLISH signal (≥0.80)
    """
    symbol = weakest_position.get("symbol", "")
    pnl_pct = float(weakest_position.get("unrealized_plpc", 0)) * 100

    # Protect any winner >10% (raised from >20%) — don't churn healthy holdings.
    if pnl_pct > 10.0:
        return False, f"{symbol} is up {pnl_pct:.1f}% -- protecting winner"

    # REMOVED: Earnings beat protection (counter to short-term cycling)
    # Short-term trading wants to participate in volatility, not avoid it

    # Get current research conviction for weakest position
    research = research_signals.get(symbol, {})
    pos_conviction = float(research.get("conviction", 0.5))
    pos_sentiment = research.get("sentiment", "NEUTRAL")

    # CHANGED: Only protect exceptional BULLISH signals (≥0.80), not just ≥0.70
    if pos_sentiment == "BULLISH" and pos_conviction >= 0.80:
        return False, f"{symbol} has exceptional BULLISH research signal ({pos_conviction:.0%})"

    # Check confidence gap
    confidence_gap = new_signal_confidence - pos_conviction
    if confidence_gap < min_confidence_gap:
        return False, (
            f"Confidence gap too small: new={new_signal_confidence:.0%} "
            f"vs {symbol}={pos_conviction:.0%} (gap={confidence_gap:.0%} < {min_confidence_gap:.0%})"
        )

    return True, (
        f"Opportunity sell: {symbol} (pnl={pnl_pct:.1f}%, conviction={pos_conviction:.0%}) "
        f"replaced by higher-conviction opportunity (gap={confidence_gap:.0%})"
    )


def execute_opportunity_sell(
    decision,
    positions: list,
    positions_map: dict,
    research_signals: dict,
    executor: AlpacaExecutor,
    risk: RiskManager,
    store: TradeStore,
    data_fetcher: AlpacaDataFetcher,
    earnings_events: dict = None,
    locked_symbols: frozenset = frozenset(),
    source: str = "watchlist",
) -> tuple:
    """
    If at max positions and a new BUY signal arrives for an unheld symbol,
    evaluate and potentially sell the weakest position to make room.

    Must be called BEFORE risk.check() so that freed cash is visible
    to the risk manager when it evaluates the incoming BUY.

    Returns (positions, positions_map) — refreshed from Alpaca if a sell
    executed, unchanged otherwise.
    """
    current_count = len({p["symbol"] for p in positions})
    symbol_held = decision.symbol in positions_map

    if current_count < config.risk.max_open_positions or symbol_held:
        return positions, positions_map

    # A news-sourced buy must not churn the portfolio unless it is exceptionally
    # high-conviction — news is the noisiest source and shouldn't force-liquidate
    # an existing holding on a routine signal.
    if source in ("news", "politician") and decision.confidence < 0.80:
        logger.info(
            "Opportunity sell skipped — %s-sourced buy for %s (conf %.0f%%) "
            "below 80%% may not displace a holding",
            source, decision.symbol, decision.confidence * 100,
        )
        return positions, positions_map

    sellable = [p for p in positions if p["symbol"] not in locked_symbols]
    if not sellable:
        return positions, positions_map
    sellable_map = {p["symbol"]: p for p in sellable}
    weakest = find_weakest_position(sellable, sellable_map, research_signals)
    if not weakest:
        return positions, positions_map

    should_sell, sell_reason = should_opportunity_sell(
        decision.confidence, weakest, research_signals,
        earnings_events=earnings_events,
    )

    if not should_sell:
        logger.info("Opportunity sell declined: %s", sell_reason)
        return positions, positions_map

    # PDT guard: don't sell a position opened today — that's a day trade
    if model_sell_too_early(weakest["symbol"], positions_map.get(weakest["symbol"]) or weakest, store, "rotation"):
        return positions, positions_map
    if store and store.bought_today(weakest["symbol"]):
        logger.info(
            "[%s] Opportunity sell skipped — position opened today (PDT protection)",
            weakest["symbol"],
        )
        return positions, positions_map

    if not is_market_open():
        logger.info("Opportunity sell skipped — held-position sells only during market hours")
        return positions, positions_map

    logger.info("OPPORTUNITY SELL triggered: %s", sell_reason)
    sell_result = executor.sell(symbol=weakest["symbol"], close_all=True, replace_pending=True)

    if not sell_filled(sell_result):
        logger.warning("Opportunity sell order failed for %s", weakest["symbol"])
        return positions, positions_map

    _mark_sold(weakest["symbol"])
    sold_val = float(weakest.get("market_value") or 0)
    risk.record_sale(sold_val)
    store.log_execution(
        order_id=sell_result.get("order_id", ""),
        symbol=weakest["symbol"],
        side="SELL",
        notional=sold_val,
        extra={"source": "opportunity_sell", "for_symbol": decision.symbol},
    )
    store.log_decision(
        symbol=weakest["symbol"],
        action="SELL",
        confidence=0.70,
        rationale=f"Opportunity sell: {sell_reason}",
        urgency="MEDIUM",
        approved=True,
        approval_reason="Sold to fund higher-conviction opportunity",
        notional=sold_val,
    )

    # Optimistically remove the sold position from local state immediately.
    # This guarantees risk.check() sees the correct count even if Alpaca's
    # API hasn't reflected the sell yet (race condition — both events at 17:01).
    sold_symbol = weakest["symbol"]
    positions = [p for p in positions if p["symbol"] != sold_symbol]
    positions_map = {p["symbol"]: p for p in positions}
    logger.debug(
        "Optimistic position removal: %s removed locally, count now %d",
        sold_symbol, len(positions),
    )

    # Attempt a live refresh from Alpaca to get accurate cash/buying_power.
    # Retry once after a short delay to give Alpaca time to process the order.
    # Only accept the refresh if Alpaca has actually dropped the position —
    # if the order is still pending, keep our optimistic local state instead.
    import time as _time
    for attempt in range(2):
        try:
            refreshed = data_fetcher.get_positions()
            if not any(p["symbol"] == sold_symbol for p in refreshed):
                positions = refreshed
                positions_map = {p["symbol"]: p for p in positions}
                logger.debug(
                    "Alpaca refresh confirmed sell: %d positions remaining",
                    len(positions),
                )
                break
            else:
                if attempt == 0:
                    logger.debug(
                        "Alpaca still shows %s -- retrying in 1s", sold_symbol
                    )
                    _time.sleep(1)
                else:
                    logger.info(
                        "Alpaca still shows %s after retry -- "
                        "using optimistic local state (%d positions)",
                        sold_symbol, len(positions),
                    )
        except Exception as e:
            logger.warning("Portfolio refresh after opportunity sell failed: %s", e)
            break

    return positions, positions_map


def validate_config():
    missing = []
    if not config.alpaca.api_key:
        missing.append("ALPACA_API_KEY")
    if not config.alpaca.secret_key:
        missing.append("ALPACA_SECRET_KEY")
    # The API key is needed for `api` and as the fallback in `hybrid`; only a pure
    # subscription (`cli`) setup can run without it.
    from llm import resolve_backend
    if not config.anthropic.api_key and resolve_backend("trading") != "cli":
        missing.append("ANTHROPIC_API_KEY")
    if missing:
        logger.critical("Missing environment variables: %s", ", ".join(missing))
        sys.exit(1)


# Minimum research conviction to include a symbol in the trading cycle
RESEARCH_GATE_THRESHOLD = 0.45  # CHANGED: was 0.55; lowered to match agent.min_confidence

def get_dynamic_symbols(
    research_store: ResearchStore,
    full_universe: list,
    positions_map: dict = None,
    min_conviction: float = RESEARCH_GATE_THRESHOLD,
    extended_universe: set = None,
    politician_activity: dict = None,
) -> tuple:
    """
    Build the active trading symbol list from research signals.

    Logic:
    - Held positions are ALWAYS included (can't miss a sell signal)
    - Symbols with adequate research conviction (>= min_conviction) are included
    - Symbols with active but LOW conviction signals are excluded (research flagged them)
    - Symbols with NO signal are skipped in the full sweep — the hot path (bar stream)
      handles discovery for those symbols based on real-time price/volume activity
    - extended_universe: dynamically-subscribed symbols (scanner discoveries fast-tracked
      to the stream); evaluated here when they have a conviction signal
    - politician_activity: STOCK Act aggregates; adds a small capped conviction bump to
      the ADMISSION gates only (never to risk or the hot path), and lets a few symbols
      with NO other signal into the sweep when >= 2 politicians bought
    - Returns (active_symbols, discovered_symbols, research_signals_map)
    """
    pol = politician_activity or {}
    research_signals = {}
    active_symbols = []
    discovered_symbols = []
    skipped = []
    unsignaled = []

    try:
        active_signals = research_store.get_all_active()
        research_signals = {s["symbol"]: s for s in active_signals}
    except Exception as e:
        logger.warning("Could not load research signals: %s", e)
        # Fall back to full universe if DB unavailable
        return full_universe, [], {}
    # discoveries must be tradable US listings (no bar requests or LLM calls for OCDO, SAF, AMV0, ...)
    _held = set(positions_map.keys()) if positions_map else set()
    _dropped = [s for s in research_signals if s not in full_universe and s not in _held and not us_symbol_ok(s)]
    for s in _dropped:
        research_signals.pop(s, None)
    if _dropped:
        logger.info("Ignored %d research signal(s) for symbols that are not tradable US listings: %s", len(_dropped), sorted(_dropped)[:10])

    # Held positions are always evaluated regardless of signal strength
    held_symbols = set(positions_map.keys()) if positions_map else set()

    for symbol in full_universe:
        signal = research_signals.get(symbol)
        if symbol in held_symbols:
            # Always evaluate held positions — never gate out a potential sell
            active_symbols.append(symbol)
            logger.debug("[%s] Included (held position)", symbol)
        elif signal:
            conviction = float(signal.get("conviction", 0)) + politician_bump(pol, symbol)
            if conviction >= min_conviction:
                active_symbols.append(symbol)
            else:
                skipped.append(f"{symbol}({conviction:.0%})")
        else:
            # No research signal yet = neutral, not bad. Collect for rotating batch.
            unsignaled.append(symbol)

    # Add dynamically-subscribed symbols that now have a signal
    if extended_universe:
        for symbol in extended_universe:
            if symbol in active_symbols:
                continue
            signal = research_signals.get(symbol)
            if signal:
                conviction = float(signal.get("conviction", 0)) + politician_bump(pol, symbol)
                if conviction >= min_conviction:
                    active_symbols.append(symbol)
                    if symbol not in full_universe:
                        discovered_symbols.append(symbol)
                    logger.debug("[%s] Extended universe symbol admitted (conviction=%.0f%%)", symbol, conviction * 100)

    # Add scanner/news discoveries not already in universe
    for symbol, signal in research_signals.items():
        if symbol not in full_universe:
            raw_conviction = float(signal.get("conviction", 0))
            conviction  = raw_conviction + politician_bump(pol, symbol)
            signal_type = signal.get("signal_type", "")
            summary     = signal.get("summary", "").lower()

            if signal_type == "NEWS_SENTIMENT":
                # News signals are pre-filtered by Claude — admit on conviction and
                # catalyst quality. The is_scanner_hit keyword check targets
                # price/volume vocabulary ("surge", "vwap", etc.) that never
                # appears in news summaries.
                catalyst = signal.get("catalyst_type")  # None if column not yet migrated
                if not catalyst_allows_trade(catalyst):
                    logger.debug(
                        "News discovery skipped (watch-only catalyst %s): %s", catalyst, symbol,
                    )
                elif conviction >= NEWS_SWEEP_THRESHOLD:
                    active_symbols.append(symbol)
                    discovered_symbols.append(symbol)
                    logger.info(
                        "News discovery added: %s (conviction=%.0f%%, catalyst=%s)",
                        symbol, conviction * 100, catalyst,
                    )
            else:
                is_scanner_hit = (
                    any(kw in summary for kw in [
                        "gainer", "volume", "scanner", "active", "explosive",
                        "surge", "spike", "rally", "turnaround", "upgrade",
                        "breakout", "momentum", "jump", "soar", "beat",
                        "record", "growth", "demand",
                        # Intraday monitor keywords
                        "intraday", "dip", "wave", "vwap", "capitulation",
                        "universe discovery", "sector sympathy",
                    ])
                    or raw_conviction >= 0.70   # raw: the politician bump must not create a "scanner hit"
                )
                if conviction >= SCANNER_TRADE_THRESHOLD and is_scanner_hit:
                    active_symbols.append(symbol)
                    discovered_symbols.append(symbol)
                    logger.info(
                        "Scanner discovery added: %s (conviction=%.0f%%)",
                        symbol, conviction * 100,
                    )

    # Politician-only discoveries: symbols with NO research signal at all that several
    # politicians have net-bought recently. Capped per sweep; the AI and risk rules
    # still decide — this only gets the symbol evaluated. A symbol that DOES have a
    # signal is never overridden here (it was admitted or rejected on its own merits).
    if pol:
        added = 0
        already = set(active_symbols) | held_symbols
        for ticker, a in sorted(pol.items(), key=lambda kv: kv[1].get("weighted_buyers", 0), reverse=True):
            if added >= POLITICIAN_MAX_DISCOVERIES:
                break
            if (
                ticker in already
                or ticker in full_universe
                or ticker in research_signals
                or not a.get("net_buy")
                or a.get("buyers", 0) < POLITICIAN_MIN_BUYERS_FOR_DISCOVERY
            ):
                continue
            active_symbols.append(ticker)
            discovered_symbols.append(ticker)
            added += 1
            logger.info(
                "Politician discovery added: %s (%d buyers, ~$%s, last disclosed %s)",
                ticker, a["buyers"], f"{a.get('buy_amount', 0):,}", a.get("last_disclosure"),
            )

    # Deduplicate while preserving order
    active_symbols = list(dict.fromkeys(active_symbols))

    if skipped:
        logger.info("Skipped (low conviction): %s", ", ".join(skipped[:10]))
    if unsignaled:
        logger.debug(
            "Unsignaled pool: %d symbols — covered by hot path (bar stream)",
            len(unsignaled),
        )

    return active_symbols, discovered_symbols, research_signals


def run_loop(
    data_fetcher: AlpacaDataFetcher,
    signal_engine,
    ai_engine: AIDecisionEngine,
    executor: AlpacaExecutor,
    risk: RiskManager,
    store: TradeStore,
    research_store: ResearchStore = None,
    massive_fetcher=None,
    earnings_cal=None,
    clinical_cal=None,
    fast_retry_symbols: list = None,
    bar_stream: "AlpacaBarStream | None" = None,
    regime_mode: str = "OK",
):
    logger.info("--- Agent loop tick ---")
    if llm_paused():
        return []                       # nothing in the sweep works without the model

    # 1. Portfolio state
    try:
        portfolio = data_fetcher.get_account()
        positions = data_fetcher.get_positions()
    except Exception as e:
        logger.error("Failed to fetch portfolio state: %s", e)
        return

    logger.info(
        "Portfolio: equity=$%.2f | cash=$%.2f | positions=%d",
        portfolio["equity"], portfolio["cash"], len(positions),
    )

    positions_map = {p["symbol"]: p for p in positions}

    # Load per-position locks — symbols the user has locked via the dashboard
    locked_symbols: set = set()
    try:
        if store:
            locked_symbols = store.get_locked_symbols()
            if locked_symbols:
                logger.debug("Locked symbols (sell blocked): %s", sorted(locked_symbols))
    except Exception:
        pass

    # 2. Build dynamic symbol list from full research universe
    # In fast retry mode, only evaluate the blocked HIGH urgency symbols
    # to minimise API cost and latency on the retry tick.
    full_universe = config.watchlist.all_symbols
    pol_activity = get_politician_activity_cached(research_store)
    if fast_retry_symbols:
        logger.info("Fast retry mode: evaluating only %s", fast_retry_symbols)
        all_symbols = fast_retry_symbols
        discovered_symbols = []
        try:
            active_signals = research_store.get_all_active() if research_store else []
            research_signals = {s["symbol"]: s for s in active_signals}
        except Exception:
            research_signals = {}
    else:
        all_symbols, discovered_symbols, research_signals = get_dynamic_symbols(
            research_store,
            full_universe,
            positions_map=positions_map,
            min_conviction=RESEARCH_GATE_THRESHOLD,
            extended_universe=_dynamic_stream_symbols,
            politician_activity=pol_activity,
        )
        # Outside regular market hours: drop scanner/news discoveries from the
        # sweep — they've already been evaluated once by _drain_news_signals()
        # when written. Re-evaluating stale signals every 15 min post-market
        # wastes API calls. Keep only held positions + core watchlist.
        if not is_market_open() and discovered_symbols:
            before = len(all_symbols)
            discovery_set = set(discovered_symbols)
            all_symbols = [s for s in all_symbols if s not in discovery_set]
            discovered_symbols = []
            logger.info(
                "Post-market sweep: dropped %d discovery symbol(s) — news hot-path handles new signals",
                before - len(all_symbols),
            )

    logger.info(
        "Active this tick: %d/%d symbols (research-gated) + %d scanner discoveries",
        len(all_symbols) - len(discovered_symbols),
        len(full_universe),
        len(discovered_symbols),
    )

    # 3. Sync stream subscriptions with active symbol list
    if bar_stream:
        held_set = set(positions_map.keys())
        bar_stream.update_symbols(all_symbols, held_symbols=held_set)

    # 3b. Fetch market data — prefer live stream buffer, fall back to REST
    bars: dict = {}
    rest_needed: list = []
    if bar_stream:
        for sym in all_symbols:
            df = bar_stream.get_bars_df(sym)
            if df is not None and len(df) >= 10:
                bars[sym] = df
                logger.debug("[BARS] Stream buffer for %s (%d bars)", sym, len(df))
            else:
                rest_needed.append(sym)
    else:
        rest_needed = list(all_symbols)

    if rest_needed:
        rest_bars = data_fetcher.get_bars(
            symbols=rest_needed,
            lookback_bars=config.agent.indicator_lookback,
            timeframe="1Min",
        )
        bars.update(rest_bars)
        if bar_stream and rest_needed:
            logger.debug("[BARS] REST fallback for %d symbols (buffers not yet full)", len(rest_needed))

    # 4. Compute technical signals
    snapshots = []
    for symbol in all_symbols:
        df = bars.get(symbol)
        snapshot = compute_signals(symbol, df)
        if snapshot:
            snapshots.append(snapshot)
        elif symbol in discovered_symbols:
            logger.warning(
                "Scanner discovery %s has no market data — skipping this tick",
                symbol,
            )

    # Fast lookup: symbol → snapshot (for ATR access during execution)
    snapshots_map = {s.symbol: s for s in snapshots}

    if not snapshots:
        logger.warning("No valid snapshots computed this tick.")
        return

    # 5. Fetch Massive end-of-day indicators for cross-validation
    massive_indicators = {}
    if massive_fetcher and massive_fetcher.api_key:
        for symbol in all_symbols[:2]:  # 2 symbols x 2 calls x 1.5s = ~6s per tick
            ind = massive_fetcher.fetch_all(symbol)
            if any(v is not None for v in [ind.rsi_14, ind.ema_9, ind.macd_value]):
                massive_indicators[symbol] = ind
                logger.debug("Massive indicators fetched for %s", symbol)

    # 6. Earnings calendar check
    earnings_events = {}
    pre_earnings_symbols = []
    post_earnings_symbols = []
    if earnings_cal:
        try:
            earnings_events = earnings_cal.get_events(all_symbols)
            pre_earnings_symbols = earnings_cal.get_pre_earnings_symbols(all_symbols)
            post_earnings_symbols = earnings_cal.get_post_earnings_symbols(all_symbols)
            if pre_earnings_symbols:
                logger.warning(
                    "PRE-EARNINGS CAUTION: %s reporting soon -- agent will be conservative",
                    pre_earnings_symbols,
                )
            if post_earnings_symbols:
                logger.info(
                    "POST-EARNINGS REACTION: %s reported recently -- checking for beat/miss",
                    post_earnings_symbols,
                )
        except Exception as e:
            logger.warning("Earnings calendar error: %s", e)

    # 7. Pre-flight check — skip symbols where notional < $10 regardless of cash.
    # Avoids wasting Claude API calls on positions the risk manager will block anyway.
    min_notional = 10.0
    tradeable_snapshots = []
    skipped_low_equity = []
    for snap in snapshots:
        max_notional = portfolio["equity"] * config.risk.max_position_pct
        if max_notional < min_notional:
            skipped_low_equity.append(snap.symbol)
        else:
            tradeable_snapshots.append(snap)

    if skipped_low_equity:
        logger.warning(
            "Skipping %d symbols — equity too low for minimum trade "
            "(equity=$%.2f x %.0f%% = $%.2f < $%.0f): %s",
            len(skipped_low_equity),
            portfolio["equity"],
            config.risk.max_position_pct * 100,
            portfolio["equity"] * config.risk.max_position_pct,
            min_notional,
            skipped_low_equity[:5],
        )
    snapshots = tradeable_snapshots

    if not snapshots:
        logger.warning(
            "No tradeable symbols this tick — account equity $%.2f too low "
            "to meet $%.0f minimum trade at %.0f%% position sizing. "
            "Add funds or increase max_position_pct.",
            portfolio["equity"], min_notional,
            config.risk.max_position_pct * 100,
        )
        return

    # 7b. Skip symbols we cannot buy and cannot fund by rotation: asking Claude about them can only
    # end in HOLD (or a risk-manager block), and each call costs ~5,000 subscription tokens.
    snapshots, _unfundable = drop_unfundable_buys(
        snapshots, portfolio, positions_map, atr_lookup=lambda sym: _risk_atr(sym, data_fetcher))
    snapshots = [sn for sn in snapshots if llm_gate(sn.symbol, sn.symbol in positions_map, "sweep")]
    if _unfundable:
        logger.info(
            "Skipping Claude for %d unheld symbol(s): cannot be funded or one share exceeds the position cap (cash=$%.2f, buying power=$%.2f, "
            "need $%.0f) and rotation is not possible right now",
            len(_unfundable), float(portfolio.get("cash", 0) or 0),
            float(portfolio.get("buying_power", 0) or 0), MIN_TRADE_NOTIONAL,
        )
    if not snapshots:
        logger.info("No symbol worth a Claude call this sweep (nothing held, nothing fundable)")
        return []

    # 7. AI decisions — pass research signals, Massive indicators, and earnings context
    decisions = ai_engine.decide_batch(
        snapshots,
        portfolio,
        positions_map,
        sector_bias_boost=config.agent.sector_bias_boost,
        research_signals=research_signals,
        massive_indicators=massive_indicators,
        earnings_events=earnings_events,
    )
    for _d in decisions:
        note_decision(_d.symbol, _d.action)

    # 8. Rank all decisions by conviction before acting
    # SELLs always go first (free up cash), then BUYs ranked by conviction
    # Held-position sells are only executed during regular market hours.
    _sell_allowed = is_market_open()
    sells = sorted(
        [
            d for d in decisions
            if d.action == "SELL"
            and d.symbol not in locked_symbols
            and (_sell_allowed or d.symbol not in positions_map)
        ],
        key=lambda d: d.confidence, reverse=True,
    )
    for d in decisions:
        if d.action == "SELL" and d.symbol in locked_symbols:
            logger.info("[%s] SELL evaluation suppressed — locked by user", d.symbol)
        elif d.action == "SELL" and not _sell_allowed and d.symbol in positions_map:
            logger.info("[%s] SELL suppressed — held-position sells only during market hours", d.symbol)

    # Urgency-weighted buy ranking.
    # Pure confidence ranking caused the PODD RSI-10.5 HIGH urgency signal on 05/04
    # to lose its queue position to MEDIUM urgency buys that consumed settled cash first.
    # Scoring: urgency tier (HIGH=3, MEDIUM=2, LOW=1) × 0.20 + confidence.
    # This means a HIGH urgency signal at 77% confidence scores 3×0.20 + 0.77 = 1.37,
    # beating a MEDIUM urgency signal at 90% confidence (2×0.20 + 0.90 = 1.30).
    # Effectively: HIGH urgency adds ~13% to the ranking score vs MEDIUM.
    _URGENCY_WEIGHT = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}

    def _buy_score(d) -> float:
        urgency_tier = _URGENCY_WEIGHT.get(getattr(d, "urgency", "MEDIUM"), 2)
        return urgency_tier * 0.20 + d.confidence

    buys = sorted(
        [d for d in decisions if d.action == "BUY"],
        key=_buy_score, reverse=True,
    )
    holds = [d for d in decisions if d.action == "HOLD"]

    logger.info(
        "Decision summary: %d SELLs | %d BUYs (urgency-weighted ranking) | %d HOLDs",
        len(sells), len(buys), len(holds),
    )
    if buys:
        logger.info(
            "BUY ranking: %s",
            " > ".join(
                f"{d.symbol}({d.confidence:.0%},{getattr(d,'urgency','?')},"
                f"score={_buy_score(d):.2f})"
                for d in buys
            ),
        )

    # Log HOLDs first (no action needed)
    for decision in holds:
        store.log_decision(
            symbol=decision.symbol,
            action=decision.action,
            confidence=decision.confidence,
            rationale=decision.rationale,
            urgency=decision.urgency,
            approved=True,
            approval_reason="HOLD -- no trade to validate.",
            notional=None,
        )

    # 9. Execute SELLs first to free up cash, then BUYs ranked by conviction
    for decision in sells + buys:
        is_discovery = decision.symbol in discovered_symbols
        _sig = research_signals.get(decision.symbol, {})
        _src = (
            "news" if _sig.get("signal_type") == "NEWS_SENTIMENT"
            else "politician" if (is_discovery and not _sig and decision.symbol in pol_activity)
            else "scanner" if is_discovery
            else "watchlist"
        )

        if is_discovery:
            logger.info(
                "*** SCANNER DISCOVERY [%s] %s conf=%.2f -- %s",
                decision.symbol, decision.action,
                decision.confidence, decision.rationale,
            )

        # Re-fetch portfolio state after each Claude-initiated SELL so
        # subsequent BUYs see the freed cash correctly
        if decision.action == "BUY" and sells:
            try:
                portfolio = data_fetcher.get_account()
                positions = data_fetcher.get_positions()
                positions_map = {p["symbol"]: p for p in positions}
            except Exception as e:
                logger.warning("Could not refresh portfolio state: %s", e)

        # Suppress new BUYs near clinical catalyst events (Phase 3 / PDUFA)
        # Wider window than earnings — 7 days by default via PRE_CATALYST_DAYS
        pre_catalyst_symbols = []
        if clinical_cal:
            try:
                pre_catalyst_symbols = clinical_cal.get_pre_catalyst_symbols(all_symbols)
                if pre_catalyst_symbols:
                    logger.warning(
                        "Clinical catalyst symbols in caution window: %s",
                        pre_catalyst_symbols,
                    )
            except Exception as _e:
                logger.debug("Clinical catalyst check error: %s", _e)

        if (decision.action == "BUY"
                and decision.symbol in pre_catalyst_symbols
                and decision.symbol not in positions_map):
            logger.info(
                "[%s] BUY suppressed -- clinical catalyst within caution window "
                "(Phase3/PDUFA binary risk)",
                decision.symbol,
            )
            store.log_decision(
                symbol=decision.symbol,
                action="HOLD",
                confidence=decision.confidence,
                rationale=f"Clinical catalyst caution: {decision.rationale}",
                urgency="LOW",
                approved=False,
                approval_reason="Clinical catalyst within caution window -- no new positions",
                notional=None,
            )
            continue

        # REMOVED: Pre-earnings trading pause (counter to short-term cycling)
        # Short-term strategy wants to trade volatility around catalysts, not avoid it
        # Keep clinical catalyst caution above (FDA events are truly binary), but allow earnings trading

        # ── Regime gate — restrict new BUYs in unfavorable macro conditions ──
        if decision.action == "BUY" and regime_mode != "OK":
            if regime_mode == "BLOCKED":
                logger.info(
                    "[%s] BUY blocked — regime BLOCKED (both indices below 200d SMA + VIX panic)",
                    decision.symbol,
                )
                store.log_decision(
                    symbol=decision.symbol,
                    action="HOLD",
                    confidence=decision.confidence,
                    rationale=decision.rationale,
                    urgency="LOW",
                    approved=False,
                    approval_reason="Regime BLOCKED: crash/panic conditions (both SPY+QQQ below 200d SMA, VIX rank >85)",
                    notional=None,
                )
                continue
            elif regime_mode == "DEGRADED":
                # Both indices below 200d SMA but not in panic — allow BUYs at
                # half size with a tighter position cap (5 instead of normal max)
                if decision.symbol not in positions_map and len(positions_map) >= 5:
                    logger.info(
                        "[%s] BUY skipped — regime DEGRADED, position cap (5 max in mild bear)",
                        decision.symbol,
                    )
                    continue
                import dataclasses as _dc
                decision = _dc.replace(
                    decision,
                    suggested_position_pct=decision.suggested_position_pct * 0.5,
                )
                logger.info(
                    "[%s] BUY in DEGRADED regime — position size halved (%.1f%% → %.1f%%)",
                    decision.symbol,
                    decision.suggested_position_pct * 2 * 100,
                    decision.suggested_position_pct * 100,
                )

        if decision.action == "BUY" and pre_execution_skips(decision.symbol, decision, _src, store):
            continue

        # ── Opportunity-cost sell ────────────────────────────────────────────
        # Runs BEFORE risk.check() so any freed cash is visible to the risk
        # manager. If a sell executes, positions/positions_map are refreshed
        # from Alpaca before we proceed. This is the single canonical location
        # for opportunity-sell logic — there is no second block below.
        if decision.action == "BUY":
            positions, positions_map = execute_opportunity_sell(
                decision=decision,
                positions=positions,
                positions_map=positions_map,
                research_signals=research_signals,
                executor=executor,
                risk=risk,
                store=store,
                data_fetcher=data_fetcher,
                earnings_events=earnings_events,
                locked_symbols=frozenset(locked_symbols),
                source=_src,
            )

        # ── Risk verdict (always sees post-sell portfolio state) ─────────────
        # Guard: skip SELL decisions for symbols not in the portfolio.
        # Claude evaluates all watchlist symbols — SELL on an unheld stock is noise,
        # not a trade signal. Drop it here before risk-check and logging so it
        # never appears in the dashboard as an "approved" SELL.
        if decision.action == "SELL" and decision.symbol not in positions_map:
            logger.debug("[%s] SELL signal skipped — symbol not held", decision.symbol)
            continue

        _snap = snapshots_map.get(decision.symbol)
        # Daily ATR for risk sizing/stops (1-min snapshot ATR is ~20x too small
        # and produces noise-level stops → churn). None → risk pct fallback.
        _atr = _risk_atr(decision.symbol, data_fetcher) if decision.action == "BUY" else (_snap.atr_14 if _snap else None)
        _snap_price = _snap.current_price if _snap else None
        verdict = risk.check(
            decision=decision,
            portfolio=portfolio,
            positions=positions,
            min_confidence=config.agent.min_confidence,
            atr=_atr,
            current_price=_snap_price,
        )

        store.log_decision(
            symbol=decision.symbol,
            action=decision.action,
            confidence=decision.confidence,
            rationale=decision.rationale,
            urgency=decision.urgency,
            approved=verdict.approved,
            approval_reason=verdict.reason,
            notional=verdict.adjusted_notional,
        )

        if not verdict.approved:
            logger.info("[%s] BLOCKED -- %s", decision.symbol, verdict.reason)
            continue
        _is_buy = decision.action == "BUY"
        if _is_buy:
            track_approved(decision.symbol, _src, verdict.adjusted_notional)

        current_price = data_fetcher.get_latest_price(decision.symbol)
        if not current_price:
            logger.warning("[%s] Could not fetch latest price, skipping.", decision.symbol)
            if _is_buy:
                track_not_executed(decision.symbol, "no latest price from Alpaca")
            continue

        stop_loss, take_profit = risk.compute_stop_and_target(current_price, decision, atr=_atr)
        notional = verdict.adjusted_notional

        # ── Execute BUY ──────────────────────────────────────────────────────
        if decision.action == "BUY":
            # Skip buy if PDT block is already active this session
            if executor.is_pdt_blocked:
                logger.warning(
                    "[%s] BUY skipped -- PDT block active this session",
                    decision.symbol,
                )
                track_not_executed(decision.symbol, "PDT block active this session")
                continue

            # Anti-churn: don't re-buy a symbol we just stopped out of.
            if buy_blocked_by_cooldown(decision.symbol, executor, "[SWEEP]"):
                track_not_executed(decision.symbol, "re-entry cooldown after a recent sale")
                continue

            if chase_blocked(decision.symbol, data_fetcher):
                track_not_executed(decision.symbol, "chase guard (already up too much today)")
                continue
            if rationale_blocks_buy(decision.symbol, decision):
                track_not_executed(decision.symbol, "rationale contradicts snapshot (RATIONALE_CHECK=block)")
                continue
            if buy_guard_blocks(decision.symbol, decision, _src, store):
                track_not_executed(decision.symbol, "buy guard", journal=False)
                continue

            _ext = is_extended_hours()
            result = submit_tracked_buy(
                executor, decision.symbol, notional, stop_loss, take_profit,
                extended_hours=_ext,
                limit_price=current_price if _ext else None,
                current_price=current_price,
            )
            if result and not hasattr(result, 'is_pdt'):
                store.log_execution(
                    order_id=result["order_id"],
                    symbol=decision.symbol,
                    side="BUY",
                    notional=notional,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    extra=buy_extra(_src, decision),
                )
                if is_discovery:
                    logger.info(
                        "*** SCANNER DISCOVERY TRADED: %s BUY $%.2f",
                        decision.symbol, notional,
                    )
                # Deduct from local portfolio cash estimate so subsequent
                # buys in this tick see updated available funds
                portfolio["cash"] = max(0, float(portfolio.get("cash", 0)) - notional)
                portfolio["buying_power"] = max(0, float(portfolio.get("buying_power", 0)) - notional)

        # ── Execute Claude-initiated SELL ────────────────────────────────────
        elif decision.action == "SELL":
            existing = positions_map.get(decision.symbol)
            if existing:
                # Lock guard: user has locked this position from the dashboard
                if decision.symbol in locked_symbols:
                    logger.info("[%s] SELL skipped — locked by user", decision.symbol)
                    continue
                if model_sell_too_early(decision.symbol, existing, store, "sweep"):
                    continue
                if sell_needs_confirmation(decision.symbol, existing, research_signals.get(decision.symbol), "sweep"):
                    continue
                # PDT guard: don't sell a position opened today
                if store and store.bought_today(decision.symbol):
                    logger.info(
                        "[%s] SELL skipped — position opened today (PDT protection)",
                        decision.symbol,
                    )
                    continue
                _ext = is_extended_hours()
                result = executor.sell(
                    symbol=decision.symbol,
                    close_all=True,
                    extended_hours=_ext,
                    limit_price=current_price if _ext else None,
                    replace_pending=True,
                )
                if sell_filled(result) and not hasattr(result, 'is_pdt'):
                    market_value = existing.get("market_value")
                    if not market_value:
                        qty = float(existing.get("qty", 0))
                        price = float(existing.get("current_price") or existing.get("avg_entry_price", 0))
                        market_value = qty * price
                    sold_value = float(market_value)
                    _mark_sold(decision.symbol)
                    risk.record_sale(sold_value)
                    store.log_execution(
                        order_id=result.get("order_id", ""),
                        symbol=decision.symbol,
                        side="SELL",
                        notional=sold_value,
                        extra={"source": _src, "fill_price": data_fetcher.get_latest_price(decision.symbol)},
                    )
                elif hasattr(result, 'is_pdt') and result.is_pdt:
                    logger.warning(
                        "[%s] SELL blocked by PDT -- position retained; "
                        "regular-hours entries carry a broker bracket, "
                        "extended-hours entries rely on the software stop-monitor",
                        decision.symbol,
                    )
            else:
                logger.info("[%s] SELL signal but no open position.", decision.symbol)

    # ── Collect blocked HIGH urgency BUYs for fast retry ──────────────────────
    # These are returned to main() so it can re-run the loop for just these
    # symbols after a 60-second wait, rather than waiting the full interval.
    high_urgency_blocked = []
    for decision in buys:
        if (decision.urgency == "HIGH"
                and decision.symbol not in [
                    d.symbol for d in decisions
                    if d.action == "BUY" and d.confidence >= config.agent.min_confidence
                    and d.symbol in (positions_map or {})
                ]):
            # Check if it was actually executed this tick
            was_executed = decision.symbol in {
                p["symbol"] for p in (positions or [])
                if p["symbol"] not in (positions_map or {})
            }
            if not was_executed and decision.action == "BUY":
                high_urgency_blocked.append(decision.symbol)

    if high_urgency_blocked:
        logger.info(
            "HIGH urgency BUYs not executed this tick: %s -- queued for fast retry",
            high_urgency_blocked,
        )

    logger.info("--- Tick complete ---")
    return high_urgency_blocked


def run_mini_loop(
    held_symbols: list,
    bar_stream: "AlpacaBarStream",
    data_fetcher: AlpacaDataFetcher,
    ai_engine: AIDecisionEngine,
    executor: AlpacaExecutor,
    risk: RiskManager,
    store: TradeStore,
    research_store,
    earnings_cal,
    locked_symbols: frozenset = frozenset(),
) -> None:
    """
    Lightweight 1-minute evaluation of held positions only.
    Uses stream buffer bars — no REST calls unless the buffer is empty.
    Ensures held positions are re-assessed every bar close, not just every 5 minutes.
    """
    if not held_symbols:
        return

    logger.info("[MINI] Evaluating %d held position(s): %s", len(held_symbols), held_symbols)

    try:
        portfolio = data_fetcher.get_account()
        positions = data_fetcher.get_positions()
    except Exception as e:
        logger.warning("[MINI] Portfolio fetch failed: %s", e)
        return

    positions_map = {p["symbol"]: p for p in positions}

    for symbol in held_symbols:
        if symbol in locked_symbols:
            logger.debug("[MINI] %s skipped — locked by user (sell evaluation suppressed)", symbol)
            continue

        if not llm_gate(symbol, True, "mini"):
            continue

        # Skip if the hot path already evaluated this symbol within the last
        # MINI_INTERVAL seconds — avoids paying for the same decision twice.
        last_eval = _last_evaluated.get(symbol, 0)
        if time.time() - last_eval < MINI_INTERVAL:
            logger.debug(
                "[MINI] %s skipped — hot path evaluated %.0fs ago",
                symbol, time.time() - last_eval,
            )
            continue

        df = bar_stream.get_bars_df(symbol)
        if df is None or len(df) < 10:
            # Buffer not warm yet — fall back to REST so newly-bought positions
            # are monitored immediately rather than left unprotected for ~200 minutes.
            try:
                rest_bars = data_fetcher.get_bars(
                    [symbol],
                    lookback_bars=config.agent.indicator_lookback,
                    timeframe="1Min",
                )
                df = rest_bars.get(symbol)
                if df is not None and len(df) >= 10:
                    logger.debug("[MINI] %s REST fallback (%d bars)", symbol, len(df))
                else:
                    logger.debug("[MINI] %s buffer + REST both unavailable — skipping", symbol)
                    continue
            except Exception as e:
                logger.debug("[MINI] %s REST fallback failed: %s — skipping", symbol, e)
                continue

        snapshot = compute_signals(symbol, df)
        if not snapshot:
            continue

        research_signal = None
        try:
            if research_store:
                research_signal = research_store.get_signal(symbol)
        except Exception:
            pass

        earnings_event = None
        try:
            if earnings_cal:
                earnings_event = earnings_cal.get_events([symbol]).get(symbol)
        except Exception:
            pass

        decision = ai_engine.decide(
            snapshot, portfolio, positions_map.get(symbol),
            research_signal=research_signal,
            earnings_event=earnings_event,
        )
        _last_evaluated[symbol] = time.time()
        note_decision(symbol, decision.action if decision else "HOLD")
        if not decision or decision.action == "HOLD":
            logger.debug(
                "[MINI] %s → HOLD (conf=%.0f%%)",
                symbol, (decision.confidence if decision else 0) * 100,
            )
            continue

        logger.info(
            "[MINI] %s → %s (conf=%.0f%%, urgency=%s)",
            symbol, decision.action, decision.confidence * 100,
            getattr(decision, "urgency", "?"),
        )

        _atr = _risk_atr(symbol, data_fetcher) if decision.action == "BUY" else (snapshot.atr_14 if snapshot else None)
        if decision.action == "BUY" and buy_blocked_by_cooldown(symbol, executor, "[MINI]"):
            continue
        if (decision.action == "BUY" and symbol not in positions_map
                and pre_execution_skips(symbol, decision, "mini", store)):
            continue
        verdict = risk.check(
            decision, portfolio, positions,
            min_confidence=config.agent.min_confidence,
            atr=_atr,
            current_price=snapshot.current_price if snapshot else None,
        )
        if not verdict.approved:
            logger.info("[MINI] %s %s blocked: %s", symbol, decision.action, verdict.reason)
            continue
        if decision.action == "BUY" and symbol not in positions_map:
            track_approved(symbol, "mini", verdict.adjusted_notional)

        price = data_fetcher.get_latest_price(symbol)
        _ext = is_extended_hours()
        if decision.action == "SELL" and symbol in positions_map:
            if symbol in locked_symbols:
                logger.info("[%s] [MINI] SELL skipped — locked by user", symbol)
                continue
            if model_sell_too_early(symbol, positions_map[symbol], store, "mini"):
                continue
            if sell_needs_confirmation(symbol, positions_map[symbol], research_signal, "mini"):
                continue
            result = executor.sell(symbol, close_all=True, extended_hours=_ext, limit_price=price if _ext else None, replace_pending=True)
            if sell_filled(result):
                _mark_sold(symbol)
                store.log_execution(
                    order_id=result.get("order_id", ""),
                    symbol=symbol,
                    side="SELL",
                    notional=float(positions_map[symbol]["market_value"]),
                    extra={"source": "mini", "fill_price": price},
                )
                logger.info("[MINI] SELL %s executed: %s", symbol, result)
            else:
                logger.warning("[MINI] SELL %s not placed: %s", symbol, result)
        elif decision.action == "BUY" and symbol not in positions_map:
            if chase_blocked(symbol, data_fetcher):
                track_not_executed(symbol, "chase guard (already up too much today)")
                continue
            if rationale_blocks_buy(symbol, decision):
                track_not_executed(symbol, "rationale contradicts snapshot (RATIONALE_CHECK=block)")
                continue
            if buy_guard_blocks(symbol, decision, "mini", store):
                track_not_executed(symbol, "buy guard", journal=False)
                continue
            if not price:
                track_not_executed(symbol, "no latest price from Alpaca")
                continue
            stop, target = risk.compute_stop_and_target(price, decision, atr=_atr)
            result = submit_tracked_buy(executor, symbol, verdict.adjusted_notional, stop, target, extended_hours=_ext, limit_price=price if _ext else None, current_price=price)
            if isinstance(result, dict) and result.get("order_id"):
                store.log_execution(
                    order_id=result.get("order_id", ""),
                    symbol=symbol,
                    side="BUY",
                    notional=verdict.adjusted_notional,
                    stop_loss=stop,
                    take_profit=target,
                    extra=buy_extra("mini", decision),
                )
                logger.info("[MINI] BUY %s executed: %s", symbol, result)
            else:
                logger.warning("[MINI] BUY %s not placed (no order): %s", symbol, result)


def _drain_hot_queue(
    bar_stream: "AlpacaBarStream",
    data_fetcher: AlpacaDataFetcher,
    ai_engine: AIDecisionEngine,
    executor: AlpacaExecutor,
    risk: RiskManager,
    store: TradeStore,
    research_store,
    earnings_cal,
    locked_symbols: frozenset = frozenset(),
    max_per_tick: int = 10,
) -> None:
    """
    Process any hot-symbol events that arrived since the last tick.
    Each hot event triggers a single-symbol decide → risk → execute pass
    without waiting for the next 5-minute tick.

    At most `max_per_tick` Claude decisions are made per call (see hot_queue_cap()). The
    cap counts every decision, including HOLD: it used to be counted only when a trade
    followed, so it never bounded the number of blocking Claude calls. Events older than
    90 seconds are discarded — the bar has aged out and the signal is stale.
    """
    processed = 0
    while processed < max_per_tick:
        try:
            symbol, bar_dict = bar_stream.hot_queue.get_nowait()
        except Exception:
            break

        # Discard stale events — bar closed more than 90s ago
        bar_ts = bar_dict.get("timestamp")
        if bar_ts is not None:
            try:
                ts_dt = bar_ts.to_pydatetime() if hasattr(bar_ts, "to_pydatetime") else bar_ts
                if isinstance(ts_dt, datetime):
                    if ts_dt.tzinfo is None:
                        ts_dt = ts_dt.replace(tzinfo=timezone.utc)
                    age = (datetime.now(timezone.utc) - ts_dt).total_seconds()
                    if age > 90:
                        logger.debug("[HOT PATH] Stale event for %s (age=%.0fs) — skipped", symbol, age)
                        continue
            except Exception:
                pass

        logger.info("[HOT PATH] %s triggered fast eval (close=%.2f)", symbol, bar_dict["close"])

        try:
            df = bar_stream.get_bars_df(symbol)
            if df is None or len(df) < 10:
                logger.debug("[HOT PATH] %s buffer too small, skipping", symbol)
                continue

            snapshot = compute_signals(symbol, df)
            if not snapshot:
                continue

            # Fetch portfolio state (lightweight — cached by SDK internally)
            try:
                portfolio  = data_fetcher.get_account()
                positions  = data_fetcher.get_positions()
            except Exception as e:
                logger.warning("[HOT PATH] Portfolio fetch failed: %s", e)
                continue

            positions_map = {p["symbol"]: p for p in positions}

            # Unheld symbol we cannot pay for (and cannot rotate into): a Claude call cannot lead to a trade
            if buy_is_unfundable(symbol, portfolio, positions_map, bar_dict.get("close"),
                                 atr=_risk_atr(symbol, data_fetcher) if symbol not in positions_map else None):
                logger.debug("[HOT PATH] %s skipped — cannot be funded, no rotation possible", symbol)
                continue

            # Skip evaluation entirely for locked held positions — no sell will fire anyway
            if symbol in locked_symbols and symbol in positions_map:
                logger.debug("[HOT PATH] %s skipped — locked by user (sell evaluation suppressed)", symbol)
                continue

            # LLM unavailable or budget spent: skip before any further work. Then at most one evaluation per
            # symbol per few minutes (AMZN alone was evaluated 78 times on 4 Dec).
            _held = symbol in positions_map
            if not llm_gate(symbol, _held, "hot"):
                continue
            _gap = HOT_MIN_GAP_HELD if _held else HOT_MIN_GAP_NEW
            if time.time() - _last_evaluated.get(symbol, 0) < _gap:
                logger.debug("[HOT PATH] %s skipped — evaluated %.0fs ago (min %ds)", symbol, time.time() - _last_evaluated.get(symbol, 0), _gap)
                continue

            # Skip Claude for unowned symbols on bearish bars — we only want BUY
            # signals for new entries; a SELL rec on an unowned stock is worthless.
            # Exception: if the triggering bar itself is a strong green candle (≥+0.5%
            # close vs open), call Claude regardless of the 1h rolling context. This
            # catches momentum waves that just started — the 1h change is still negative
            # but the breakout bar is the signal.
            _chg = snapshot.price_change_pct_1h
            _bar_chg = (bar_dict["close"] - bar_dict["open"]) / bar_dict["open"] * 100
            _is_bullish_bar = _bar_chg >= 0.5
            _bearish_context = (_chg is None or _chg < 0) and not _is_bullish_bar
            if symbol not in positions_map and _bearish_context:
                logger.debug(
                    "[HOT PATH] %s not held + bearish context (1h=%s bar=%+.2f%%) — skipping Claude",
                    symbol, f"{_chg:.2f}%" if _chg is not None else "N/A", _bar_chg,
                )
                continue

            # Research signal if available
            research_signal = None
            try:
                if research_store:
                    research_signal = research_store.get_signal(symbol)
            except Exception:
                pass

            # Earnings check
            earnings_events = {}
            if earnings_cal:
                try:
                    earnings_events = earnings_cal.get_events([symbol])
                except Exception:
                    pass

            processed += 1   # count the Claude call itself (HOLD results `continue` below)
            decision = ai_engine.decide(
                snapshot, portfolio, positions_map.get(symbol),
                research_signal=research_signal,
                earnings_event=earnings_events.get(symbol),
            )
            _last_evaluated[symbol] = time.time()
            note_decision(symbol, decision.action if decision else "HOLD")

            if not decision or decision.action == "HOLD":
                logger.debug("[HOT PATH] %s → HOLD (%.0f%% conf)", symbol, (decision.confidence if decision else 0) * 100)
                continue

            logger.info(
                "[HOT PATH] %s → %s (conf=%.0f%%, urgency=%s)",
                symbol, decision.action, decision.confidence * 100,
                getattr(decision, "urgency", "?"),
            )

            # Apply regime filter to BUYs — read cached value (no extra API call)
            if decision.action == "BUY":
                if buy_blocked_by_cooldown(symbol, executor, "[HOT PATH]"):
                    continue
                _hot_regime = _regime_cache[0]
                if _hot_regime == "BLOCKED":
                    logger.debug("[HOT PATH] BUY %s blocked — regime BLOCKED", symbol)
                    continue
                elif _hot_regime == "DEGRADED":
                    if symbol not in positions_map and len(positions_map) >= 5:
                        logger.debug("[HOT PATH] BUY %s skipped — regime DEGRADED, position cap", symbol)
                        continue
                    import dataclasses as _dc
                    decision = _dc.replace(
                        decision,
                        suggested_position_pct=decision.suggested_position_pct * 0.5,
                    )

            if (decision.action == "BUY" and symbol not in positions_map
                    and pre_execution_skips(symbol, decision, "hot_bar", store)):
                continue

            # Risk check + execution (same path as normal loop)
            _atr = _risk_atr(symbol, data_fetcher) if decision.action == "BUY" else (snapshot.atr_14 if snapshot else None)
            verdict = risk.check(
                decision, portfolio, positions,
                min_confidence=config.agent.min_confidence,
                atr=_atr,
                current_price=snapshot.current_price if snapshot else None,
            )
            if verdict.approved:
                if decision.action == "BUY" and symbol not in positions_map:
                    track_approved(symbol, "hot_bar", verdict.adjusted_notional)
                price = data_fetcher.get_latest_price(symbol)
                _ext = is_extended_hours()
                if decision.action == "BUY" and symbol not in positions_map:
                    if chase_blocked(symbol, data_fetcher):
                        track_not_executed(symbol, "chase guard (already up too much today)")
                        continue
                    if rationale_blocks_buy(symbol, decision):
                        track_not_executed(symbol, "rationale contradicts snapshot (RATIONALE_CHECK=block)")
                        continue
                    if buy_guard_blocks(symbol, decision, "hot_bar", store):
                        track_not_executed(symbol, "buy guard", journal=False)
                        continue
                    if not price:
                        track_not_executed(symbol, "no latest price from Alpaca")
                        continue
                    stop, target = risk.compute_stop_and_target(price, decision, atr=_atr)
                    result = submit_tracked_buy(executor, symbol, verdict.adjusted_notional, stop, target, extended_hours=_ext, limit_price=price if _ext else None, current_price=price)
                    if isinstance(result, dict) and result.get("order_id"):
                        store.log_execution(
                            order_id=result.get("order_id", ""),
                            symbol=symbol,
                            side="BUY",
                            notional=verdict.adjusted_notional,
                            stop_loss=stop,
                            take_profit=target,
                            extra=buy_extra("hot_bar", decision),
                        )
                        logger.info("[HOT PATH] BUY %s executed: %s", symbol, result)
                    else:
                        logger.warning("[HOT PATH] BUY %s not placed (no order): %s", symbol, result)
                elif decision.action == "SELL" and symbol in positions_map:
                    if symbol in locked_symbols:
                        logger.info("[%s] [HOT PATH] SELL skipped — locked by user", symbol)
                    elif not is_market_open():
                        logger.info("[%s] [HOT PATH] SELL skipped — held-position sells only during market hours", symbol)
                    elif model_sell_too_early(symbol, positions_map[symbol], store, "hot_bar"):
                        pass
                    elif sell_needs_confirmation(symbol, positions_map[symbol], research_signal, "hot_bar"):
                        pass
                    else:
                        result = executor.sell(symbol, close_all=True, extended_hours=_ext, limit_price=price if _ext else None, replace_pending=True)
                        if sell_filled(result):
                            _mark_sold(symbol)
                            store.log_execution(
                                order_id=result.get("order_id", ""),
                                symbol=symbol,
                                side="SELL",
                                notional=float(positions_map[symbol]["market_value"]),
                                extra={"source": "hot_bar", "fill_price": price},
                            )
                            logger.info("[HOT PATH] SELL %s executed: %s", symbol, result)
                        else:
                            logger.warning("[HOT PATH] SELL %s not placed: %s", symbol, result)
            else:
                logger.info("[HOT PATH] %s %s blocked: %s", symbol, decision.action, verdict.reason)

        except Exception as e:
            logger.warning("[HOT PATH] Error processing %s: %s", symbol, e)


def _drain_news_signals(
    research_store,
    data_fetcher: AlpacaDataFetcher,
    ai_engine: AIDecisionEngine,
    executor: AlpacaExecutor,
    risk: RiskManager,
    store: TradeStore,
    earnings_cal,
    locked_symbols: frozenset = frozenset(),
    bar_stream=None,
) -> None:
    """
    Poll for research signals written in the last tick and immediately evaluate
    any symbol whose conviction meets NEWS_HOT_THRESHOLD, without waiting for
    the next sweep or a bar-stream hot event.
    """
    global _last_news_drain
    now = time.time()
    since_dt = datetime.fromtimestamp(
        max(0.0, _last_news_drain - NEWS_HOT_OVERLAP), tz=timezone.utc
    )
    _last_news_drain = now

    try:
        recent = research_store.get_signals_since(since_dt)
    except Exception as e:
        logger.debug("[NEWS HOT] DB query failed: %s", e)
        return

    for sig in recent:
        symbol   = sig.get("symbol", "")
        conv     = float(sig.get("conviction", 0))
        sig_type = sig.get("signal_type", "")
        catalyst = sig.get("catalyst_type")  # None if column not yet migrated

        if conv < NEWS_HOT_THRESHOLD:
            continue
        if not catalyst_allows_trade(catalyst):
            # GENERAL_NEWS and other watch-only catalysts never trigger a trade.
            # (When catalyst is unknown/unmigrated, fall back to conviction gating.)
            continue
        if symbol in locked_symbols:
            continue
        last_eval = _last_evaluated.get(symbol, 0)
        if now - last_eval < 60:
            continue

        logger.info(
            "[NEWS HOT] %s — %s conv=%.0f%% type=%s — triggering immediate eval",
            symbol, sig.get("sentiment"), conv * 100, sig_type,
        )

        try:
            portfolio  = data_fetcher.get_account()
            positions  = data_fetcher.get_positions()
        except Exception as e:
            logger.warning("[NEWS HOT] Portfolio fetch failed: %s", e)
            continue
        positions_map = {p["symbol"]: p for p in positions}

        if buy_is_unfundable(symbol, portfolio, positions_map):
            logger.info("[NEWS HOT] %s skipped — cannot be funded and no rotation possible right now", symbol)
            continue
        if not llm_gate(symbol, symbol in positions_map, "news_hot"):
            continue
        # A bearish signal on a stock we do not own cannot lead to a trade (no shorting):
        # asking Claude would only produce a SELL that is then ignored.
        if str(sig.get("sentiment", "")).upper() == "BEARISH" and symbol not in positions_map:
            logger.info("[NEWS HOT] %s skipped — bearish signal and no position to sell", symbol)
            continue

        df = None
        if bar_stream:
            df = bar_stream.get_bars_df(symbol)
        if df is None or len(df) < 10:
            try:
                rest = data_fetcher.get_bars(
                    [symbol],
                    lookback_bars=config.agent.indicator_lookback,
                    timeframe="1Min",
                )
                df = rest.get(symbol)
            except Exception as e:
                logger.warning("[NEWS HOT] %s bar fetch failed: %s", symbol, e)
                continue

        if df is None or len(df) < 10:
            # Pre-market fallback for high-conviction news signals:
            # 1-min bars are sparse pre-open for micro/small-caps.
            # If there's a meaningful pre-market move, fall back to daily
            # bars so the AI can still evaluate with technical context.
            if is_pre_market() and sig_type == "NEWS_SENTIMENT":
                pm_move = data_fetcher.get_premarket_move(symbol)
                if pm_move is not None and abs(pm_move) >= 0.05:
                    logger.info(
                        "[NEWS HOT] %s pre-market move %.1f%% — falling back to daily bars",
                        symbol, pm_move * 100,
                    )
                    try:
                        daily = data_fetcher.get_bars([symbol], lookback_bars=30, timeframe="1Day")
                        df = daily.get(symbol)
                    except Exception as e:
                        logger.warning("[NEWS HOT] %s daily bar fallback failed: %s", symbol, e)
            if df is None or len(df) < 5:
                logger.debug("[NEWS HOT] %s insufficient bars — skipping", symbol)
                continue

        snapshot = compute_signals(symbol, df)
        if not snapshot:
            continue

        # One share costs more than the largest position we may ever hold: a BUY ends in qty=0.
        if price_exceeds_position_cap(symbol, snapshot.current_price, portfolio, positions_map,
                                      atr=_risk_atr(symbol, data_fetcher) if symbol not in positions_map else None):
            logger.info(
                "[NEWS HOT] %s skipped — one share ($%.2f) exceeds the largest allowed position",
                symbol, snapshot.current_price,
            )
            continue

        research_signal = None
        try:
            research_signal = research_store.get_signal(symbol)
        except Exception:
            pass

        earnings_event = None
        try:
            if earnings_cal:
                earnings_event = earnings_cal.get_events([symbol]).get(symbol)
        except Exception:
            pass

        decision = ai_engine.decide(
            snapshot, portfolio, positions_map.get(symbol),
            research_signal=research_signal,
            earnings_event=earnings_event,
        )
        _last_evaluated[symbol] = time.time()

        if not decision or decision.action == "HOLD":
            logger.info("[NEWS HOT] %s → HOLD", symbol)
            continue

        logger.info(
            "[NEWS HOT] %s → %s conf=%.0f%% urgency=%s",
            symbol, decision.action, decision.confidence * 100,
            getattr(decision, "urgency", "?"),
        )

        if (decision.action == "BUY" and symbol not in positions_map
                and pre_execution_skips(symbol, decision, "news_hot", store)):
            continue

        _atr = _risk_atr(symbol, data_fetcher) if decision.action == "BUY" else (snapshot.atr_14 if snapshot else None)
        verdict = risk.check(
            decision, portfolio, positions,
            min_confidence=config.agent.min_confidence,
            atr=_atr,
            current_price=snapshot.current_price if snapshot else None,
        )
        if not verdict.approved:
            logger.info("[NEWS HOT] %s blocked: %s", symbol, verdict.reason)
            continue
        if decision.action == "BUY" and symbol not in positions_map:
            track_approved(symbol, "news_hot", verdict.adjusted_notional)

        price = data_fetcher.get_latest_price(symbol)
        _ext = is_extended_hours()

        if decision.action == "BUY" and symbol not in positions_map:
            if executor.is_pdt_blocked:
                track_not_executed(symbol, "PDT block active this session")
                continue
            if buy_blocked_by_cooldown(symbol, executor, "[NEWS HOT]"):
                track_not_executed(symbol, "re-entry cooldown after a recent sale")
                continue
            # Chase guard — skip if the stock has already run up too far today.
            try:
                day_move = data_fetcher.get_premarket_move(symbol)
            except Exception:
                day_move = None
            if day_move is not None and day_move >= NEWS_CHASE_LIMIT:
                logger.info(
                    "[NEWS HOT] %s BUY skipped — already +%.0f%% on the day (chase guard, limit %.0f%%)",
                    symbol, day_move * 100, NEWS_CHASE_LIMIT * 100,
                )
                track_not_executed(symbol, f"chase guard (+{day_move * 100:.0f}% on the day)")
                continue
            if rationale_blocks_buy(symbol, decision):
                track_not_executed(symbol, "rationale contradicts snapshot (RATIONALE_CHECK=block)")
                continue
            if buy_guard_blocks(symbol, decision, "news_hot", store):
                track_not_executed(symbol, "buy guard", journal=False)
                continue
            if not price:
                track_not_executed(symbol, "no latest price from Alpaca")
                continue
            stop, target = risk.compute_stop_and_target(price, decision, atr=_atr)
            result = submit_tracked_buy(
                executor, symbol, verdict.adjusted_notional, stop, target,
                extended_hours=_ext, limit_price=price if _ext else None,
                current_price=price,
            )
            if result and not hasattr(result, "is_pdt"):
                store.log_execution(
                    order_id=result["order_id"], symbol=symbol, side="BUY",
                    notional=verdict.adjusted_notional, stop_loss=stop, take_profit=target,
                    extra=buy_extra("news_hot", decision, catalyst=catalyst),
                )
                logger.info("[NEWS HOT] BUY %s executed: %s", symbol, result)

        elif decision.action == "SELL" and symbol in positions_map:
            if symbol in locked_symbols:
                continue
            if not is_market_open():
                logger.info("[NEWS HOT] %s SELL skipped — held-position sells only during market hours", symbol)
                continue
            result = executor.sell(
                symbol, close_all=True,
                extended_hours=_ext, limit_price=price if _ext else None,
                replace_pending=True,
            )
            if sell_filled(result) and not hasattr(result, "is_pdt"):
                _mark_sold(symbol)
                store.log_execution(
                    order_id=result.get("order_id", ""), symbol=symbol, side="SELL",
                    notional=float(positions_map[symbol]["market_value"]),
                    extra={"source": "news_hot", "fill_price": price},
                )
                logger.info("[NEWS HOT] SELL %s executed: %s", symbol, result)


def _check_software_stops(
    data_fetcher: AlpacaDataFetcher,
    executor: AlpacaExecutor,
    risk: RiskManager,
    store: TradeStore,
    locked_symbols: frozenset = frozenset(),
) -> None:
    """
    Software stop-loss / take-profit monitor. Runs every tick during all
    trading hours (regular + extended).

    Purpose: extended-hours positions cannot carry an Alpaca bracket order, so
    without this they have zero protection until the regular-hours open. This
    monitor compares each held position's live price against the stop/target
    recorded on its most recent BUY execution and exits when breached —
    crucially bypassing the is_market_open() gate that blocks all other
    held-position sells, so a pre/post-market entry can actually be stopped out.

    Regular hours: the broker bracket is live and fills on its own, so the
    monitor defers to it (executor.sell skips a symbol with a pending order).

    Extended hours: a resting bracket leg (stop/market order) is DORMANT —
    Alpaca can't execute it until the regular open — so deferring would leave
    the position unprotected. Here the monitor actively CANCELS the dormant
    bracket and replaces it with a marketable extended-hours limit sell
    (replace_pending=True). A per-symbol cooldown prevents cancel/replace spam.
    """
    if executor.is_pdt_blocked:
        return
    try:
        positions = data_fetcher.get_positions()
    except Exception as e:
        logger.debug("[STOP-MON] positions fetch failed: %s", e)
        return
    if not positions:
        return

    held = [p["symbol"] for p in positions]
    try:
        stops = store.get_latest_stops(held) if store else {}
    except Exception as e:
        logger.debug("[STOP-MON] stops fetch failed: %s", e)
        return

    _ext = is_extended_hours()
    for pos in positions:
        symbol = pos["symbol"]
        if symbol in locked_symbols:
            continue
        levels = stops.get(symbol)
        if not levels:
            continue
        stop_px = levels.get("stop_loss")
        tp_px = levels.get("take_profit")
        if stop_px is None and tp_px is None:
            continue
        try:
            price = data_fetcher.get_latest_price(symbol)
        except Exception:
            price = None
        if not price:
            continue

        is_stop = stop_px is not None and price <= stop_px
        reason = None
        if is_stop:
            reason = f"stop-loss (price ${price:.2f} <= ${stop_px:.2f})"
        elif tp_px is not None and price >= tp_px:
            reason = f"take-profit (price ${price:.2f} >= ${tp_px:.2f})"
        if not reason:
            continue

        # Per-symbol cooldown — avoids 5s log/cancel spam while an exit works.
        now = time.time()
        if now - _stop_attempts.get(symbol, 0) < STOP_MON_COOLDOWN:
            continue

        logger.info("[STOP-MON] %s exit triggered — %s%s", symbol, reason,
                    " [extended hours]" if _ext else "")
        _stop_attempts[symbol] = now  # stamp attempt for ALL paths (stops 5s spam)
        try:
            if _ext:
                # Extended hours: the broker bracket is dormant. Cancel it and
                # place a marketable extended-hours limit that can actually fill
                # (price a stop-out slightly through last trade to cross the spread).
                limit_px = round(price * 0.995, 2) if is_stop else round(price, 2)
                result = executor.sell(
                    symbol, close_all=True,
                    extended_hours=True, limit_price=limit_px,
                    replace_pending=True,
                )
            else:
                # Regular hours: defer to the live broker bracket (fills instantly).
                # executor.sell skips if the bracket leg is pending; that's fine.
                result = executor.sell(symbol, close_all=True)
        except Exception as e:
            logger.warning("[STOP-MON] %s sell error: %s", symbol, e)
            continue
        if result and not hasattr(result, "is_pdt"):
            if isinstance(result, dict) and result.get("skipped") == "already_pending":
                # Regular hours: a live broker bracket leg is working this exit.
                continue
            try:
                sold_value = float(pos.get("market_value") or 0)
                risk.record_sale(sold_value)
                store.log_execution(
                    order_id=result.get("order_id", "") if isinstance(result, dict) else "",
                    symbol=symbol, side="SELL", notional=sold_value,
                    extra={"source": "stop_monitor", "reason": reason},
                )
            except Exception as e:
                logger.warning("[STOP-MON] %s log error: %s", symbol, e)
            if is_stop:
                _recent_stopouts[symbol] = now  # anti-churn: block quick re-entry
            logger.info("[STOP-MON] %s exited: %s", symbol, result)


def main():
    validate_config()

    logger.info("Trading Agent starting up")
    logger.info("  Paper trading: %s", config.alpaca.paper)
    logger.info("  Loop interval: %ds", config.agent.loop_interval_seconds)
    logger.info("  Base watchlist: %s", config.watchlist.stocks)
    logger.info("  Scanner trade threshold: %.0f%%", SCANNER_TRADE_THRESHOLD * 100)
    from llm import resolve_backend
    _hot_cap = hot_queue_cap()
    logger.info("  Claude backend: %s | hot-queue decisions per tick: %d",
                resolve_backend("trading"), _hot_cap)

    data_fetcher    = AlpacaDataFetcher(config.alpaca)
    session_guard   = session_guard_enabled()
    if session_guard and check_session_window(data_fetcher) is False:
        logger.warning(
            "Session guard (TRADING_SESSION_ONLY): outside the trading window (opens %d min before the "
            "bell, closes at the bell) - not starting. Unset TRADING_SESSION_ONLY to run outside it.",
            SESSION_LEAD_MINUTES,
        )
        return
    massive_fetcher = MassiveIndicatorFetcher()
    earnings_cal    = EarningsCalendar()
    clinical_cal    = ClinicalCatalystCalendar()
    store           = TradeStore()
    ai_engine       = AIDecisionEngine(config.anthropic, trade_store=store)
    executor        = AlpacaExecutor(config.alpaca)
    risk            = RiskManager(config.risk)
    try:
        executor.cancel_protective_stops()   # yesterday's overnight stops: the stop-monitor takes over now
    except Exception as e:
        logger.warning("Could not cancel protective stops at start-up: %s", e)
    research_store  = ResearchStore()
    ai_engine.set_politician_provider(
        lambda sym: get_politician_activity_cached(research_store).get(sym)
    )
    ai_engine.set_daily_provider(
        lambda sym: (data_fetcher.get_daily_context(sym), data_fetcher.get_daily_context("SPY"))
    )
    seed_recent_sells(store, executor)
    global _tradable
    from common.us_symbols import TradableSymbols
    _tradable = TradableSymbols(executor.client)
    global _fractional_checker, _budget
    from common.token_budget import TokenBudget, trade_store_counter
    _budget = TokenBudget(trade_store_counter(store, "trading"))
    logger.info("Trading LLM budget: %s tokens/day (TRADING_DAILY_TOKEN_BUDGET); conserve from 70%%", f"{_budget.budget:,}")
    _fractional_checker = session_fractionable_checker(executor)
    _tracker.status_lookup = executor.get_order_status
    start_watchdog(_tracker)
    risk.set_fractionable_checker(_fractional_checker)
    if config.risk.allow_fractional:
        logger.info("Fractional buys: ON (regular hours, fractionable symbols only; software-monitored stops)")
    ai_engine.set_regime_provider(lambda: _regime_cache[:2])
    ai_engine.set_history_provider(lambda sym, held: store.get_symbol_history(sym, held=held))

    # Live bar stream (WebSocket) — pre-populates bar buffers so the trading
    # loop can read fresh data without REST calls, and fires hot-path evals.
    bar_stream: AlpacaBarStream | None = None
    try:
        bar_stream = AlpacaBarStream(
            api_key=config.alpaca.api_key,
            secret_key=config.alpaca.secret_key,
            symbols=config.watchlist.all_symbols,
        )
        # Pre-seed buffers with recent REST history so stream indicators are
        # accurate from the first tick instead of after ~200 minutes of warm-up.
        try:
            logger.info("[STREAM] Seeding buffers with REST history…")
            seed_bars = data_fetcher.get_bars(
                config.watchlist.all_symbols,
                lookback_bars=200,
                timeframe="1Min",
            )
            bar_stream.seed_buffers(seed_bars)
        except Exception as seed_err:
            logger.warning("[STREAM] Buffer seed failed (non-fatal): %s", seed_err)
        bar_stream.start()
    except Exception as e:
        logger.warning("Live bar stream unavailable — falling back to REST polling: %s", e)
        bar_stream = None

    try:
        account = data_fetcher.get_account()
        risk.reset_daily(account["equity"])
    except Exception as e:
        logger.warning("Could not fetch initial equity for risk reset: %s", e)

    if _NOTIFY:
        ok = notify_startup(
            paper=config.alpaca.paper,
            symbols=len(config.watchlist.stocks),
        )
        if ok:
            logger.info("Startup notification sent via ntfy.sh")
        else:
            logger.warning(
                "Startup notification failed -- check NTFY_TOPIC env var is set"
            )

    running = True

    def _shutdown(sig, frame):
        nonlocal running
        logger.warning("Shutdown signal received -- finishing current tick.")
        running = False

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    # Fast retry interval for blocked HIGH urgency signals (seconds)
    FAST_RETRY_INTERVAL = 60

    last_sweep = 0.0  # force immediate sweep on first iteration
    last_mini  = 0.0
    last_session_check = time.time()

    while running:
        now = time.time()

        if session_guard and now - last_session_check >= SESSION_CHECK_INTERVAL:
            last_session_check = now
            if check_session_window(data_fetcher) is False:
                logger.warning("Session guard: market closed for the day - shutting down until the next session.")
                try:
                    protect_unbracketed_positions(data_fetcher, executor, store)
                except Exception as e:
                    logger.warning("Protective stops failed: %s", e)
                break

        if is_trading_hours():
            # ── Full sweep (every SWEEP_INTERVAL seconds) ──────────────────────
            if now - last_sweep >= SWEEP_INTERVAL:
                try:
                    logger.info("--- [SWEEP] Full symbol sweep ---")
                    regime_mode, _ = check_market_regime(config.alpaca)
                    high_urgency_blocked = run_loop(
                        data_fetcher, None, ai_engine, executor, risk,
                        store, research_store, massive_fetcher, earnings_cal, clinical_cal,
                        bar_stream=bar_stream,
                        regime_mode=regime_mode,
                    )
                    last_sweep = time.time()
                    last_mini  = last_sweep  # sweep covers held positions too

                    if high_urgency_blocked and running and is_trading_hours():
                        logger.info(
                            "Fast retry in %ds for HIGH urgency blocked symbols: %s",
                            FAST_RETRY_INTERVAL, high_urgency_blocked,
                        )
                        time.sleep(FAST_RETRY_INTERVAL)
                        if running and is_trading_hours():
                            try:
                                logger.info("--- Fast retry tick for %s ---", high_urgency_blocked)
                                run_loop(
                                    data_fetcher, None, ai_engine, executor, risk,
                                    store, research_store, massive_fetcher,
                                    earnings_cal, clinical_cal,
                                    fast_retry_symbols=high_urgency_blocked,
                                    bar_stream=bar_stream,
                                    regime_mode=regime_mode,
                                )
                            except Exception as e:
                                logger.warning("Fast retry error: %s", e)

                except Exception as e:
                    logger.exception("Unhandled exception in agent loop: %s", e)

            # ── Mini loop (every MINI_INTERVAL seconds, between sweeps) ────────
            elif bar_stream and now - last_mini >= MINI_INTERVAL and is_market_open():
                try:
                    # Fast-track any newly discovered symbols to the stream
                    if research_store:
                        _sync_dynamic_stream(
                            bar_stream, research_store,
                            set(config.watchlist.all_symbols),
                        )
                    positions = data_fetcher.get_positions()
                    held = [p["symbol"] for p in positions]
                    _mini_locked: set = set()
                    try:
                        if store:
                            _mini_locked = store.get_locked_symbols()
                    except Exception:
                        pass
                    run_mini_loop(
                        held, bar_stream, data_fetcher, ai_engine,
                        executor, risk, store, research_store, earnings_cal,
                        locked_symbols=frozenset(_mini_locked),
                    )
                    last_mini = time.time()
                except Exception as e:
                    logger.warning("Mini loop error: %s", e)

            # ── Hot queue drain + news hot-path (every 5 seconds) ─────────────
            _hot_locked: set = set()
            try:
                if store:
                    _hot_locked = store.get_locked_symbols()
            except Exception:
                pass

            if bar_stream:
                _drain_hot_queue(
                    bar_stream, data_fetcher, ai_engine, executor, risk,
                    store, research_store, earnings_cal,
                    locked_symbols=frozenset(_hot_locked),
                    max_per_tick=_hot_cap,
                )

            # News hot-path: immediate eval for high-conviction news (≤5s latency)
            if research_store:
                _drain_news_signals(
                    research_store, data_fetcher, ai_engine, executor, risk,
                    store, earnings_cal,
                    locked_symbols=frozenset(_hot_locked),
                    bar_stream=bar_stream,
                )

            # Software stop-monitor: protects extended-hours entries (no broker
            # bracket possible) and backstops all positions. Runs every tick in
            # regular AND extended hours, bypassing the market-hours sell gate.
            _check_software_stops(
                data_fetcher, executor, risk, store,
                locked_symbols=frozenset(_hot_locked),
            )

        else:
            logger.info("Market closed -- agent paused (sessions in US/Eastern: pre-market 04:00-09:30, regular 09:30-16:00, post-market 16:00-20:00)")

        flush_order_journal(store)

        if running:
            time.sleep(5)

    if bar_stream:
        bar_stream.stop()
    store.close()
    research_store.close()
    logger.info("Trading agent shut down cleanly.")
    if _NOTIFY:
        ok = notify_shutdown(paper=config.alpaca.paper)
        if ok:
            logger.info("Shutdown notification sent via ntfy.sh")
        else:
            logger.warning("Shutdown notification failed")


if __name__ == "__main__":
    main()
