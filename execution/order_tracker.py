"""
Follows every risk-approved BUY until it is an order at the broker, so that no approval can end
without a trace.

Stages, each logged with the symbol (and the order id from order_submitted on):

    risk_approved    the risk manager approved the BUY
    order_submitted  the executor got an order id back from Alpaca
    order_confirmed  Alpaca reports the order as accepted / filled (polled by the watchdog)

An approval that does not become an order is resolved in one of two ways:

    not_executed     a known pre-trade check stopped it (cooldown, chase guard, qty=0, Alpaca error ...):
                     logged as WARNING with the reason
    watchdog         nothing happened within `timeout` seconds: the watchdog logs an ERROR naming the last
                     stage the BUY reached

Both are also queued for the trade journal (decisions table, approved=0, approval_reason
"not executed: ..."), so the daily evaluation can say why an approved BUY never became an order.
The journal is written by the main thread (drain_journal), never by the watchdog thread.

16 Dec 2026: CRSP, LLY, LMT, QCOM and RYTM were approved at 09:02 and 09:19 ET (pre-market,
~$17 positions) and no order followed. The executor's extended-hours path only bought whole
shares, computed qty=0 for every one of them, and returned None with a warning nobody linked to
the approval.
"""

import logging
import threading
import time
from typing import Callable, Dict, List, Optional

logger = logging.getLogger("execution.order_tracker")

WATCHDOG_INTERVAL = 30        # seconds between watchdog passes
APPROVAL_TIMEOUT = 60         # an approved BUY must have an order within this many seconds
CONFIRM_TIMEOUT = 300         # a submitted order must be confirmed by Alpaca within this many seconds
MAX_TRACK_AGE = 4 * 3600      # stop following an accepted-but-unfilled order after this long

_CONFIRMED = {"new", "accepted", "pending_new", "accepted_for_bidding", "partially_filled", "filled", "held"}
_FILLED = {"filled"}
_DEAD = {"canceled", "cancelled", "expired", "rejected", "suspended", "stopped", "done_for_day", "replaced"}


class ApprovalTracker:
    def __init__(self, timeout: float = APPROVAL_TIMEOUT, confirm_timeout: float = CONFIRM_TIMEOUT,
                 clock: Callable[[], float] = time.time,
                 status_lookup: Optional[Callable[[str], Optional[str]]] = None):
        self.timeout = timeout
        self.confirm_timeout = confirm_timeout
        self.clock = clock
        self.status_lookup = status_lookup     # order_id -> Alpaca status string (or None when unknown)
        self._pending: Dict[str, dict] = {}
        self._journal: List[dict] = []
        self._lock = threading.Lock()

    # ── stages ────────────────────────────────────────────────────────────────
    def approved(self, symbol: str, source: str, notional=None) -> None:
        now = self.clock()
        with self._lock:
            self._pending[symbol] = {"symbol": symbol, "source": source, "notional": notional,
                                     "stage": "risk_approved", "approved_at": now, "stage_at": now,
                                     "order_id": None}
        logger.info("[ORDER TRACK] risk_approved %s | source=%s | notional=%s", symbol, source,
                    f"${notional:.2f}" if isinstance(notional, (int, float)) else notional)

    def submitted(self, symbol: str, order_id: str) -> None:
        with self._lock:
            e = self._pending.get(symbol)
            if e is None:
                return
            e.update(stage="order_submitted", stage_at=self.clock(), order_id=order_id)
            src = e["source"]
        logger.info("[ORDER TRACK] order_submitted %s | order_id=%s | source=%s", symbol, order_id, src)

    def confirmed(self, symbol: str, status: str) -> None:
        with self._lock:
            e = self._pending.get(symbol)
            if e is None:
                return
            first = e["stage"] != "order_confirmed"
            e.update(stage="order_confirmed", stage_at=self.clock() if first else e["stage_at"])
            oid = e["order_id"]
            if status in _FILLED:
                self._pending.pop(symbol, None)
        if first:
            logger.info("[ORDER TRACK] order_confirmed %s | order_id=%s | status=%s", symbol, oid, status)
        if status in _FILLED and not first:
            logger.info("[ORDER TRACK] order_filled %s | order_id=%s", symbol, oid)

    def not_executed(self, symbol: str, reason: str, journal: bool = True) -> None:
        """A known check stopped an approved BUY before (or at) submission: WARNING + journal, tracking ends.
        journal=False when the caller has journalled the reason itself."""
        with self._lock:
            e = self._pending.pop(symbol, None)
        if e is None:
            return
        logger.warning("[ORDER TRACK] approved BUY %s not executed (%s, stage=%s): %s",
                       symbol, e["source"], e["stage"], reason)
        if journal:
            self._queue_journal(e, reason)

    # ── watchdog ──────────────────────────────────────────────────────────────
    def check(self) -> List[dict]:
        """One watchdog pass. Returns the entries that were reported as ERROR on this pass."""
        now = self.clock()
        with self._lock:
            entries = list(self._pending.values())
        reported = []
        for e in entries:
            sym, stage = e["symbol"], e["stage"]
            if stage == "risk_approved":
                waited = now - e["approved_at"]
                if waited > self.timeout:
                    self._report(e, f"watchdog: no order {waited:.0f}s after risk approval "
                                    f"(last stage: risk_approved, limit {self.timeout:.0f}s)")
                    reported.append(e)
                continue
            status = self._status(e["order_id"])
            if status in _DEAD:
                self._report(e, f"watchdog: order {e['order_id']} ended as '{status}' without a fill")
                reported.append(e)
            elif status in _CONFIRMED:
                self.confirmed(sym, status)
                if status not in _FILLED and now - e["approved_at"] > MAX_TRACK_AGE:
                    with self._lock:
                        self._pending.pop(sym, None)
                    logger.warning("[ORDER TRACK] %s order %s still '%s' after %.0f min — no longer followed",
                                   sym, e["order_id"], status, (now - e["approved_at"]) / 60)
            elif stage == "order_submitted" and now - e["stage_at"] > self.confirm_timeout:
                self._report(e, f"watchdog: order {e['order_id']} not confirmed by Alpaca "
                                f"{now - e['stage_at']:.0f}s after submission (status={status})")
                reported.append(e)
        return reported

    def drain_journal(self) -> List[dict]:
        with self._lock:
            out, self._journal = self._journal, []
        return out

    def pending(self) -> Dict[str, dict]:
        with self._lock:
            return {k: dict(v) for k, v in self._pending.items()}

    # ── internals ─────────────────────────────────────────────────────────────
    def _status(self, order_id) -> Optional[str]:
        if not order_id or self.status_lookup is None:
            return None
        try:
            s = self.status_lookup(order_id)
        except Exception as exc:
            logger.debug("[ORDER TRACK] status lookup for %s failed: %s", order_id, exc)
            return None
        if s is None:
            return None
        s = str(getattr(s, "value", s)).lower()
        return s.split(".")[-1]

    def _report(self, e: dict, reason: str) -> None:
        with self._lock:
            if self._pending.get(e["symbol"]) is not e:
                return       # resolved meanwhile
            self._pending.pop(e["symbol"], None)
        logger.error("[WATCHDOG] approved BUY %s (%s, notional=%s) did not become an order: %s",
                     e["symbol"], e["source"], e["notional"], reason)
        self._queue_journal(e, reason)

    def _queue_journal(self, e: dict, reason: str) -> None:
        with self._lock:
            self._journal.append({"symbol": e["symbol"], "source": e["source"], "reason": reason,
                                  "order_id": e.get("order_id")})


def start_watchdog(tracker: ApprovalTracker, interval: float = WATCHDOG_INTERVAL,
                   stop_event: Optional[threading.Event] = None) -> threading.Thread:
    """Run tracker.check() every `interval` seconds in a daemon thread (the trading loop blocks for
    minutes at a time on model calls and the 60 s fast retry, so it cannot keep a 30 s cadence itself)."""
    stop_event = stop_event or threading.Event()

    def _run():
        while not stop_event.wait(interval):
            try:
                tracker.check()
            except Exception as exc:
                logger.warning("[WATCHDOG] pass failed: %s", exc)

    t = threading.Thread(target=_run, name="order-watchdog", daemon=True)
    t.stop_event = stop_event
    t.start()
    logger.info("[WATCHDOG] approved-BUY watchdog running (every %ds, order deadline %ds)",
                interval, tracker.timeout)
    return t
