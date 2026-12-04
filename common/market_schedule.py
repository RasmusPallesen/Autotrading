"""
When the News and Research agents are active.

The trading agent only runs around the US session (09:00-16:00 ET). The other two agents used to run
around the clock, spending about 60% of the research tokens outside market hours. This module decides,
from the Alpaca market calendar (holidays and early closes included), what they should be doing now:

  News      active 04:00-20:00 ET on trading days (Alpaca's extended-hours session).
  Research  one PREP run before the open (07:30 ET) so signals are ready when trading starts, the
            normal cycles during the session, one POST run after the close (close + 30 min) that
            picks up earnings and filings, and nothing else.

Set SCHEDULE_ENABLED=0 to restore the old 24/7 behaviour. The processes stay up; outside their window
they simply do not spend LLM calls.
"""

import logging
import os
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")


def _env_time(name: str, default: str) -> time:
    raw = os.getenv(name, default).strip()
    try:
        h, m = raw.split(":")
        return time(int(h), int(m))
    except Exception:
        h, m = default.split(":")
        return time(int(h), int(m))


def schedule_enabled() -> bool:
    return os.getenv("SCHEDULE_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


@dataclass(frozen=True)
class DayInfo:
    is_trading_day: bool
    open_et: time = time(9, 30)
    close_et: time = time(16, 0)


def news_window_open(now_et: datetime, day: DayInfo) -> bool:
    """News agent: 04:00-20:00 ET on trading days."""
    if not day.is_trading_day:
        return False
    return _env_time("NEWS_WINDOW_START", "04:00") <= now_et.time() < _env_time("NEWS_WINDOW_END", "20:00")


def research_action(now_et: datetime, day: DayInfo, prep_done: bool, post_done: bool) -> str:
    """
    'prep'    run one full cycle now (before the open, once per day)
    'session' regular cycles (market open)
    'post'    run one full cycle now (after the close, once per day)
    'idle'    do nothing
    """
    if not day.is_trading_day:
        return "idle"
    t = now_et.time()
    prep = _env_time("RESEARCH_PREP_TIME", "07:30")
    post_delay = int(os.getenv("RESEARCH_POST_DELAY_MIN", "30") or 30)
    post_start = (datetime.combine(now_et.date(), day.close_et) + timedelta(minutes=post_delay)).time()
    post_end = _env_time("NEWS_WINDOW_END", "20:00")
    if day.open_et <= t < day.close_et:
        return "session"
    if prep <= t < day.open_et:
        return "idle" if prep_done else "prep"
    if post_start <= t < post_end:
        return "idle" if post_done else "post"
    return "idle"


class MarketCalendar:
    """Alpaca market calendar with a per-day cache. If the API fails it falls back to Mon-Fri 09:30-16:00
    (no holiday knowledge) and retries after 15 minutes."""

    def __init__(self, client=None):
        self._client = client
        self._cache: dict = {}
        self._failed_at: dict = {}

    def _get_client(self):
        if self._client is None:
            import config
            from alpaca.trading.client import TradingClient
            self._client = TradingClient(config.alpaca.api_key, config.alpaca.secret_key, paper=config.alpaca.paper)
        return self._client

    @staticmethod
    def _as_time(value, default: time) -> time:
        if value is None:
            return default
        return value.time() if isinstance(value, datetime) else value

    def day_info(self, d: date) -> DayInfo:
        if d in self._cache:
            return self._cache[d]
        failed = self._failed_at.get(d)
        if failed is None or _time.time() - failed > 900:
            try:
                from alpaca.trading.requests import GetCalendarRequest
                days = self._get_client().get_calendar(GetCalendarRequest(start=d, end=d))
                match = next((c for c in days if getattr(c, "date", None) == d), None)
                info = DayInfo(False) if match is None else DayInfo(
                    True, self._as_time(match.open, time(9, 30)), self._as_time(match.close, time(16, 0)))
                self._cache[d] = info
                return info
            except Exception as e:
                logger.warning("Market calendar unavailable (%s) - assuming Mon-Fri 09:30-16:00", e)
                self._failed_at[d] = _time.time()
        return DayInfo(d.weekday() < 5)

    def now_info(self, now: Optional[datetime] = None):
        now_et = (now or datetime.now(ET)).astimezone(ET)
        return now_et, self.day_info(now_et.date())
