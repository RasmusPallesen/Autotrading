"""
Which ticker symbols can this account actually trade (US exchange, active, tradable at Alpaca)?

News articles are tagged with tickers from many exchanges ("LSE:OCDO", "EPA:SAF", "XETRA:AMV0", "BIT:MAIRE"). The news
agent used to strip the prefix and keep the bare ticker, so European companies became "US" symbols: signals were written for
them, the trading agent fetched bars that do not exist (No data returned for OCDO / SAF / MAIRE / RNO / ...; invalid symbol:
AMV0), subscribed them on the stream, and spent LLM calls on the articles. Worse, a foreign ticker can equal a different US
company's ticker. Now only US-exchange tags are kept, and symbols are checked against Alpaca's list of tradable US equities.
"""

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Iterable, List, Optional

logger = logging.getLogger(__name__)

US_EXCHANGES = {"NYSE", "NASDAQ", "NASDAQGS", "NASDAQGM", "NASDAQCM", "AMEX", "NYSEAMERICAN", "NYSEMKT", "ARCA", "NYSEARCA", "BATS", "CBOE", "US"}
SYMBOL_RE = re.compile(r"^[A-Z]{1,5}(?:\.[A-Z]{1,2})?$")      # BRK.B style allowed; digits and lower case are not US tickers
CACHE_TTL = 24 * 3600


def plausible(symbol: str) -> bool:
    return bool(symbol) and bool(SYMBOL_RE.match(symbol))


class TradableSymbols:
    """Alpaca's active, tradable US equities, cached for a day in a file. Without the list (API down, first start) only the
    syntax check applies, so nothing tradable is ever rejected because of an outage."""

    def __init__(self, client=None, cache_path: Optional[str] = None, clock=time.time):
        self._client, self._clock = client, clock
        self._path = Path(cache_path or os.getenv("US_ASSETS_CACHE", str(Path.home() / ".cache" / "autotrading" / "us_assets.json")))
        self._symbols: Optional[set] = None
        self._loaded_at = 0.0
        self._failed_at = -1e18

    def _get_client(self):
        if self._client is None:
            import config
            from alpaca.trading.client import TradingClient
            self._client = TradingClient(config.alpaca.api_key, config.alpaca.secret_key, paper=config.alpaca.paper)
        return self._client

    def _load(self) -> None:
        now = self._clock()
        if self._symbols is not None and now - self._loaded_at < CACHE_TTL:
            return
        try:
            data = json.loads(self._path.read_text())
            if now - float(data["at"]) < CACHE_TTL and data.get("symbols"):
                self._symbols, self._loaded_at = set(data["symbols"]), float(data["at"])
                return
        except Exception:
            pass
        if now - self._failed_at < 900:
            return
        try:
            from alpaca.trading.enums import AssetClass, AssetStatus
            from alpaca.trading.requests import GetAssetsRequest
            assets = self._get_client().get_all_assets(GetAssetsRequest(status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY))
            symbols = {a.symbol for a in assets if getattr(a, "tradable", False)}
            if not symbols:
                raise RuntimeError("empty asset list")
            self._symbols, self._loaded_at = symbols, now
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                self._path.write_text(json.dumps({"at": now, "symbols": sorted(symbols)}))
            except Exception:
                pass
            logger.info("Tradable US symbols loaded: %d", len(symbols))
        except Exception as e:
            self._failed_at = now
            logger.warning("Could not load the tradable US symbol list (%s) - checking ticker syntax only", e)

    def contains(self, symbol: str) -> bool:
        if not plausible(symbol):
            return False
        self._load()
        return True if self._symbols is None else symbol in self._symbols


def clean_news_symbols(raw: Iterable[str], tradable: Optional[TradableSymbols] = None) -> List[str]:
    """Tickers from a news article that refer to tradable US listings, in order, without duplicates. "EXCH:TICK" is kept
    only for US exchanges; foreign tags are dropped (not stripped, which turned them into the wrong symbol)."""
    out: List[str] = []
    for s in raw or []:
        s = str(s or "").strip()
        if ":" in s:
            exch, s = s.split(":", 1)
            if exch.strip().upper() not in US_EXCHANGES:
                continue
        s = s.strip().upper()
        if not plausible(s) or s in out:
            continue
        if tradable is not None and not tradable.contains(s):
            continue
        out.append(s)
    return out
