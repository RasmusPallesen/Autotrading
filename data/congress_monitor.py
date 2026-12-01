"""
Congressional (STOCK Act) trade monitor.

Fetches periodic transaction reports (PTRs) filed by US House members and
Senators from free community aggregator feeds, normalises them, and stores
them in the `politician_trades` table (via ResearchStore).

IMPORTANT — this is a SLOW signal. Members have up to 45 days to disclose a
trade, so by the time a trade appears here the move has often already
happened. The trader therefore uses this data only as a small, capped
conviction boost for the sweep and as context in the AI prompt. It never
triggers a trade on its own (no hot-path trigger, no effect on risk sizing).

No Claude call is made anywhere in this module.

Feeds (override with env vars if a feed moves or dies):
    CONGRESS_HOUSE_URL   JSON list of House transactions
    CONGRESS_SENATE_URL  JSON list of Senate transactions
The parsers are deliberately tolerant of field-name variants, and the fetch
layer is a thin adapter, so swapping in another source only means producing the
same CongressTrade objects.

Run `python -m data.congress_monitor --dry-run` to check what a feed returns.
"""

import argparse
import json
import logging
import os
import re
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).parent.parent
_POLITICIANS_PATH = _ROOT / "politicians.json"
_STATE_PATH = _ROOT / "logs" / "congress_state.json"

HOUSE_URL = os.getenv(
    "CONGRESS_HOUSE_URL",
    "https://house-stock-watcher-data.s3-us-west-2.amazonaws.com/data/all_transactions.json",
)
SENATE_URL = os.getenv(
    "CONGRESS_SENATE_URL",
    "https://senate-stock-watcher-data.s3-us-west-2.amazonaws.com/aggregate/all_transactions.json",
)

REFRESH_HOURS = float(os.getenv("CONGRESS_REFRESH_HOURS", "6"))
RETRY_MINUTES = 30                 # min gap between attempts after a failure
MIN_AMOUNT = int(os.getenv("CONGRESS_MIN_AMOUNT", "15000"))  # skip small trades
DISCLOSURE_WINDOW_DAYS = 30        # keep trades disclosed within this many days
MAX_TRADE_AGE_DAYS = 60            # 45-day filing deadline + slack
_HTTP_TIMEOUT = 60
_HEADERS = {"User-Agent": "Mozilla/5.0 (autotrading congress monitor)"}

_TICKER_RE = re.compile(r"^[A-Z]{1,5}([.\-][A-Z])?$")


@dataclass
class CongressTrade:
    politician: str
    chamber: str             # "house" | "senate"
    ticker: str
    side: str                # "buy" | "sell"
    amount_min: int
    amount_max: int
    trade_date: str          # ISO YYYY-MM-DD
    disclosure_date: str     # ISO YYYY-MM-DD
    disclosure_est: bool     # True if the feed gave no disclosure date (first-seen date used)
    weight: float = 1.0
    source: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# ── Parsing helpers (pure functions, unit-testable) ───────────────────────────

def parse_date(value) -> Optional[date]:
    """Parse 'YYYY-MM-DD' or 'MM/DD/YYYY' (feeds use both). None if unparseable."""
    if not value:
        return None
    s = str(value).strip()
    for fmt, n in (("%Y-%m-%d", 10), ("%m/%d/%Y", 10)):
        try:
            return datetime.strptime(s[:n], fmt).date()
        except ValueError:
            continue
    return None


def parse_amount(value) -> Optional[Tuple[int, int]]:
    """'$1,001 - $15,000' -> (1001, 15000); 'Over $50,000,000' -> (50000000, 50000000)."""
    if not value:
        return None
    nums = [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", str(value))]
    if not nums:
        return None
    if len(nums) == 1:
        return nums[0], nums[0]
    return min(nums[0], nums[1]), max(nums[0], nums[1])


def parse_side(value) -> Optional[str]:
    t = str(value or "").lower()
    if "purchase" in t or t == "buy":
        return "buy"
    if "sale" in t or t == "sell":
        return "sell"
    return None  # exchanges and anything else are ignored


def normalise_ticker(value) -> Optional[str]:
    t = str(value or "").strip().upper()
    if not t or t in ("--", "N/A", "NA"):
        return None
    return t if _TICKER_RE.match(t) else None


def clean_name(value) -> str:
    n = re.sub(r"\s+", " ", str(value or "")).strip()
    n = re.sub(r"^(hon\.?|sen\.?|rep\.?)\s+", "", n, flags=re.IGNORECASE)
    return n


def load_weights(path: Path = _POLITICIANS_PATH) -> Tuple[float, dict]:
    """Return (default_weight, {lowercased name: weight}) from politicians.json."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        default = float(data.get("default_weight", 1.0))
        weights = {k.strip().lower(): float(v) for k, v in (data.get("weights") or {}).items()}
        return default, weights
    except FileNotFoundError:
        return 1.0, {}
    except Exception as e:
        logger.warning("CongressMonitor: could not read %s: %s", path, e)
        return 1.0, {}


def weight_for(name: str, default: float, weights: dict) -> float:
    n = name.lower()
    if n in weights:
        return weights[n]
    for key, w in weights.items():
        if key and key in n:
            return w
    return default


def parse_records(
    records: Iterable[dict],
    chamber: str,
    today: Optional[date] = None,
    default_weight: float = 1.0,
    weights: Optional[dict] = None,
    source: str = "",
) -> List[CongressTrade]:
    """
    Convert raw feed records into filtered CongressTrade objects.

    Keeps only: stock tickers, purchases/sales, amount_min >= MIN_AMOUNT, trade
    not older than MAX_TRADE_AGE_DAYS, and disclosure within DISCLOSURE_WINDOW_DAYS
    (or, if the feed has no disclosure date, trade within the 45-day filing window).
    """
    today = today or datetime.now(timezone.utc).date()
    weights = weights or {}
    out: List[CongressTrade] = []

    for rec in records:
        if not isinstance(rec, dict):
            continue
        # Senate feed tags asset type; skip non-stock assets when it is present.
        asset_type = str(rec.get("asset_type") or "").lower()
        if asset_type and "stock" not in asset_type:
            continue

        ticker = normalise_ticker(rec.get("ticker"))
        side = parse_side(rec.get("type") or rec.get("transaction_type"))
        amount = parse_amount(rec.get("amount"))
        name = clean_name(
            rec.get("representative") or rec.get("senator") or rec.get("politician") or rec.get("name")
        )
        trade_dt = parse_date(rec.get("transaction_date") or rec.get("trade_date"))
        if not (ticker and side and amount and name and trade_dt):
            continue
        if amount[0] < MIN_AMOUNT:
            continue
        if (today - trade_dt).days > MAX_TRADE_AGE_DAYS or trade_dt > today:
            continue

        disc_dt = parse_date(rec.get("disclosure_date") or rec.get("filing_date"))
        est = disc_dt is None
        if est:
            # No disclosure date in the feed: only trust recent trades, and use
            # the first-seen date (today) as a lower bound on the disclosure date.
            if (today - trade_dt).days > 45:
                continue
            disc_dt = today
        elif (today - disc_dt).days > DISCLOSURE_WINDOW_DAYS:
            continue

        out.append(CongressTrade(
            politician=name,
            chamber=chamber,
            ticker=ticker,
            side=side,
            amount_min=amount[0],
            amount_max=amount[1],
            trade_date=trade_dt.isoformat(),
            disclosure_date=disc_dt.isoformat(),
            disclosure_est=est,
            weight=weight_for(name, default_weight, weights),
            source=source or chamber,
        ))
    return out


# ── Monitor ───────────────────────────────────────────────────────────────────

def _http_get_json(url: str):
    resp = requests.get(url, headers=_HEADERS, timeout=_HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


class CongressMonitor:
    """Fetches, filters and stores congressional trades. Throttled to REFRESH_HOURS."""

    def __init__(
        self,
        house_url: str = HOUSE_URL,
        senate_url: str = SENATE_URL,
        fetch_json: Callable[[str], object] = _http_get_json,
        state_path: Path = _STATE_PATH,
    ):
        self.house_url = house_url
        self.senate_url = senate_url
        self._fetch_json = fetch_json
        self._state_path = state_path

    # state ---------------------------------------------------------------

    def _load_state(self) -> dict:
        try:
            return json.loads(self._state_path.read_text())
        except Exception:
            return {}

    def _save_state(self, state: dict) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps(state))
        except Exception as e:
            logger.debug("CongressMonitor: state write failed: %s", e)

    def due(self, now: Optional[datetime] = None) -> bool:
        now = now or datetime.now(timezone.utc)
        st = self._load_state()
        try:
            last_ok = datetime.fromisoformat(st["last_success"]) if st.get("last_success") else None
            last_try = datetime.fromisoformat(st["last_attempt"]) if st.get("last_attempt") else None
        except Exception:
            last_ok = last_try = None
        if last_ok and now - last_ok < timedelta(hours=REFRESH_HOURS):
            return False
        if last_try and now - last_try < timedelta(minutes=RETRY_MINUTES):
            return False
        return True

    # fetching --------------------------------------------------------------

    def fetch(self, today: Optional[date] = None) -> Tuple[List[CongressTrade], int]:
        """Return (trades, number_of_feeds_that_worked)."""
        default_w, weights = load_weights()
        trades: List[CongressTrade] = []
        ok_feeds = 0
        for chamber, url in (("house", self.house_url), ("senate", self.senate_url)):
            if not url:
                continue
            try:
                data = self._fetch_json(url)
                if isinstance(data, dict):  # tolerate {"transactions": [...]} wrappers
                    data = data.get("transactions") or data.get("data") or data.get("results") or []
                parsed = parse_records(
                    data, chamber, today=today,
                    default_weight=default_w, weights=weights, source=url,
                )
                ok_feeds += 1
                logger.info("CongressMonitor: %s feed -> %d usable trades", chamber, len(parsed))
                trades.extend(parsed)
            except Exception as e:
                logger.warning("CongressMonitor: %s feed failed (%s): %s", chamber, url, e)
        return trades, ok_feeds

    def refresh(self, store, force: bool = False) -> int:
        """
        Fetch (if due) and store new trades. Returns the number of NEW rows
        written (0 if not due, feeds down, or nothing new). Never raises.
        """
        try:
            if not force and not self.due():
                return 0
            now = datetime.now(timezone.utc)
            state = self._load_state()
            state["last_attempt"] = now.isoformat()
            self._save_state(state)

            trades, ok_feeds = self.fetch()
            if ok_feeds == 0:
                logger.warning(
                    "CongressMonitor: no feed reachable — politician data unavailable "
                    "(set CONGRESS_HOUSE_URL / CONGRESS_SENATE_URL to a working source)"
                )
                return 0
            new = store.write_politician_trades([t.to_dict() for t in trades])
            state["last_success"] = now.isoformat()
            self._save_state(state)
            logger.info("CongressMonitor: %d trades seen, %d new stored", len(trades), new)
            return new
        except Exception as e:
            logger.warning("CongressMonitor: refresh error: %s", e)
            return 0


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Fetch congress trades and print what a feed returns. "
                    "Read-only: this CLI never writes to the database."
    )
    ap.add_argument("--dry-run", action="store_true",
                    help="accepted for clarity; the CLI is always read-only")
    ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    mon = CongressMonitor()
    trades, ok = mon.fetch()
    print(f"feeds reachable: {ok}/2, usable trades: {len(trades)}")
    for t in sorted(trades, key=lambda x: x.disclosure_date, reverse=True)[:25]:
        lag = (date.fromisoformat(t.disclosure_date) - date.fromisoformat(t.trade_date)).days
        print(
            f"{t.disclosure_date} {t.chamber:6} {t.politician[:24]:24} {t.side:4} "
            f"{t.ticker:6} ${t.amount_min:,}-${t.amount_max:,}  lag={lag}d"
            f"{' (est)' if t.disclosure_est else ''}"
        )
    if ok == 0:
        print("No feed reachable. Set CONGRESS_HOUSE_URL / CONGRESS_SENATE_URL to a working source.")


if __name__ == "__main__":
    main()
