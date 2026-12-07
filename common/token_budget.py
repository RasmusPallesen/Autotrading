"""
Daily LLM budget for the trading agent.

On 2026-12-04 the trading agent used 4.56 M tokens in 1,202 calls (9:00-13:00 ET) and the subscription's usage
limit stopped the CLI around 13:00 ET: 396 calls failed with "CLI paused (rate limit / usage limit)" for the rest
of the session. Retrying cannot help against a usage limit, so the agent spends its budget in priority order
instead of burning it on the lowest-value calls first.

The count comes from the api_usage table (written for every call, shared by all processes, survives restarts, and
resets by itself at midnight US/Eastern), so no in-memory counter can drift.

  normal      below SOFT share of the budget: everything
  conserve    SOFT..100 %: only held positions and news-triggered evaluations (no hot-bar scans of unheld symbols)
  held_only   100..HARD %: only evaluations of held positions
  stop        above HARD %: no LLM calls (stops, targets and broker orders do not need them)
"""

import logging
import os
import time
from datetime import datetime, time as dtime
from typing import Callable, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")


def et_midnight_utc(now: Optional[datetime] = None) -> datetime:
    now = (now or datetime.now(ET)).astimezone(ET)
    return datetime.combine(now.date(), dtime(0, 0), tzinfo=ET).astimezone(ZoneInfo("UTC"))


class TokenBudget:
    def __init__(self, used_tokens: Callable[[datetime], Optional[int]], budget: Optional[int] = None,
                 soft: float = 0.70, hard: float = 1.20, ttl: float = 60.0, clock=time.time):
        self._used_tokens, self._clock, self._ttl = used_tokens, clock, ttl
        self.budget = int(budget if budget is not None else int(os.getenv("TRADING_DAILY_TOKEN_BUDGET", "1200000")))
        self.soft, self.hard = soft, hard
        self._cache = (0.0, 0, None)       # (when, used, day)
        self._last_mode = "normal"

    def used(self) -> int:
        now = self._clock()
        day = datetime.now(ET).date()
        when, used, cached_day = self._cache
        if cached_day == day and now - when < self._ttl:
            return used
        try:
            used = int(self._used_tokens(et_midnight_utc()) or 0)
        except Exception as e:
            logger.warning("Token budget: could not read today's usage (%s) - not limiting", e)
            used = 0
        self._cache = (now, used, day)
        return used

    def mode(self) -> str:
        if self.budget <= 0:
            return "normal"
        share = self.used() / self.budget
        mode = "normal" if share < self.soft else "conserve" if share < 1.0 else "held_only" if share < self.hard else "stop"
        if mode != self._last_mode:
            logger.warning("LLM budget: %s (%.0f%% of %s tokens used today)", mode.upper(), share * 100, f"{self.budget:,}")
            self._last_mode = mode
        return mode

    def allows(self, held: bool, source: str = "hot") -> bool:
        mode = self.mode()
        if mode == "normal":
            return True
        if mode == "conserve":
            return held or source == "news_hot"
        if mode == "held_only":
            return held
        return False


def trade_store_counter(store, agent: str) -> Callable[[datetime], Optional[int]]:
    """used_tokens callable reading api_usage for one agent since a UTC timestamp."""
    def used(since: datetime) -> Optional[int]:
        rows = store._fetchall(
            "SELECT COALESCE(SUM(input_tokens + output_tokens + cache_creation_tokens + cache_read_tokens), 0) AS t "
            "FROM api_usage WHERE agent = %s AND ts >= %s", (agent, since.isoformat()))
        return int(rows[0]["t"]) if rows else 0
    return used
