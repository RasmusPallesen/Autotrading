"""
Daily deactivation of "dead" symbols.

14 Dec log: EVD, EMSN, BRKH, RNO, EOAN, RMV and BZU each logged 'No data returned for ...' about 25 times in one day. Every
cycle re-requested bars that do not exist, wasted API calls and buried real warnings. A symbol that returns no data
DEAD_SYMBOL_THRESHOLD times in a row (default 5) is now skipped for the rest of the US/Eastern trading day, with one WARNING.
The list starts empty again at midnight ET, and nothing is removed from watchlist.json.

A missing response only counts when another symbol got bars of the same timeframe in the last few minutes. When the market
is closed, or the data API is down, every symbol comes back empty, so nothing is counted and no symbol is deactivated for
a temporary gap. Any successful fetch resets the symbol's counter.
"""

import logging
import os
import threading
import time
from datetime import date, datetime
from typing import Callable, Dict, Optional, Set
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
PEER_WINDOW_SECONDS = 15 * 60


def _threshold() -> int:
    try:
        return max(1, int(os.getenv("DEAD_SYMBOL_THRESHOLD", "5")))
    except ValueError:
        return 5


class DeadSymbolTracker:
    def __init__(self, threshold: Optional[int] = None, clock: Callable[[], float] = time.time):
        self.threshold = threshold or _threshold()
        self._clock = clock
        self._lock = threading.Lock()
        self._day: Optional[date] = None
        self._failures: Dict[str, int] = {}
        self._skipped: Set[str] = set()
        self._last_success: Dict[str, float] = {}     # timeframe -> time any symbol last returned bars

    def _today(self) -> date:
        return datetime.fromtimestamp(self._clock(), ET).date()

    def _roll(self) -> None:
        """Start a fresh day at midnight ET (caller holds the lock)."""
        today = self._today()
        if today != self._day:
            if self._skipped:
                logger.info("Dead-symbol list reset for %s (was: %s)", today, ", ".join(sorted(self._skipped)))
            self._day, self._failures, self._skipped = today, {}, set()

    def is_skipped(self, symbol: str) -> bool:
        with self._lock:
            self._roll()
            return symbol in self._skipped

    def skipped(self) -> Set[str]:
        with self._lock:
            self._roll()
            return set(self._skipped)

    def record_success(self, symbol: str, timeframe: str = "") -> None:
        with self._lock:
            self._roll()
            self._failures.pop(symbol, None)
            self._last_success[timeframe] = self._clock()

    def record_no_data(self, symbol: str, timeframe: str = "") -> bool:
        """Count one empty response. Returns True when this call deactivated the symbol for today. Without a recent
        success for another symbol on the same timeframe (market closed, outage) the miss is not counted."""
        with self._lock:
            self._roll()
            if symbol in self._skipped:
                return False
            last = self._last_success.get(timeframe)
            if last is None or self._clock() - last > PEER_WINDOW_SECONDS:
                return False
            n = self._failures.get(symbol, 0) + 1
            self._failures[symbol] = n
            if n < self.threshold:
                return False
            self._skipped.add(symbol)
            self._failures.pop(symbol, None)
        logger.warning("Symbol %s deactivated for today after %d consecutive no-data responses", symbol, n)
        return True


# One tracker per process, shared by every AlpacaDataFetcher instance.
tracker = DeadSymbolTracker()
