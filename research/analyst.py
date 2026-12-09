"""
Research analyst: sends collected data to Claude for sentiment scoring
and conviction rating per symbol.
Includes disk-backed analysis cache to avoid re-analysing unchanged filings.

Cache improvements:
- Each entry now stores a `cached_at` timestamp
- Entries older than ANALYSIS_CACHE_TTL_HOURS are treated as cache misses
  (forces re-analysis of stale signals even if article titles haven't changed)
- Cache max size raised to 500 entries
"""

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import List, Optional

from llm import LLMClient

logger = logging.getLogger(__name__)

# How long a cached analysis is considered fresh.
# After this, the symbol is re-analysed even if article titles haven't changed.
# Maximum age of a cached verdict. A symbol is re-analysed earlier only when NEW material items
# (news, filings, insider buys) have arrived since; it used to be re-analysed for every symbol at
# every 4-hour bucket boundary whether or not anything had changed.
ANALYSIS_CACHE_TTL_HOURS = int(os.getenv("ANALYSIS_CACHE_TTL_HOURS", "10"))
# When the model is unavailable (budget used up, CLI paused, call failed) a cached verdict up to this old is reused instead.
CACHE_FALLBACK_MAX_AGE_HOURS = int(os.getenv("CACHE_FALLBACK_MAX_AGE_HOURS", "24"))


# ── Simple disk cache ──────────────────────────────────────────────────────────

def _cache_path() -> str:
    cwd = os.getcwd()
    logs_dir = os.path.join(cwd, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    return os.path.join(logs_dir, "analysis_cache.json")


def _load_cache() -> dict:
    p = _cache_path()
    try:
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            logger.info("Analysis cache loaded: %d entries from %s", len(data), p)
            return data
    except Exception as e:
        logger.warning("Could not load analysis cache: %s", e)
    return {}


def _save_cache(cache: dict):
    p = _cache_path()
    try:
        with open(p, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=None)
        logger.debug("Analysis cache saved: %d entries", len(cache))
    except Exception as e:
        logger.error("Could not save analysis cache to %s: %s", p, e)


def _make_key(symbol: str, items) -> str:
    # One entry per symbol; its age (ANALYSIS_CACHE_TTL_HOURS) and new material items decide
    # whether it is reused. (Was symbol + 4-hour bucket: every symbol was redone at each boundary.)
    return symbol


def _is_cache_entry_fresh(entry: dict) -> bool:
    """
    Returns True if the cache entry is within the TTL window.
    Entries without a cached_at timestamp (legacy entries) are treated as stale.
    """
    cached_at_str = entry.get("cached_at")
    if not cached_at_str:
        return False
    try:
        cached_at = datetime.fromisoformat(cached_at_str)
        age = datetime.now(timezone.utc) - cached_at
        return age < timedelta(hours=ANALYSIS_CACHE_TTL_HOURS)
    except Exception:
        return False


# Global cache — loaded once when first analyse_all() is called
_CACHE: dict = {}
_CACHE_LOADED = False

# ── System prompt ──────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a short-term momentum trading research assistant. Your job is to assess the probability of a 3-10% price move within 1-3 trading days, based on the research items provided. You are NOT writing long-term research — you are identifying near-term catalysts and momentum setups.

Respond ONLY with valid JSON — no markdown, no preamble.

JSON format:
{
  "symbol": "AAPL",
  "overall_sentiment": "BULLISH" | "BEARISH" | "NEUTRAL",
  "conviction": 0.0-1.0,
  "summary": "2-3 sentence summary focused on the near-term catalyst or setup",
  "key_points": ["point 1", "point 2", "point 3"],
  "risk_factors": ["risk 1", "risk 2"],
  "recommended_action": "BUY" | "SELL" | "HOLD" | "WATCH",
  "sources_used": 0,
  "confidence_explanation": "One sentence explaining WHY a move is likely in 1-3 days"
}

Source quality ranking — weight sources in this order:
1. SEC 8-K filing (earnings release, guidance update, material event — highest weight)
2. Earnings surprise: strong beat or miss (immediate price catalyst)
3. Insider buy ≥ $500k (Form 4 open-market purchase — strong near-term bullish signal)
4. IV spike (unexplained options activity — smart money positioning for a move)
5. Institutional 13-D activist filing (catalyst incoming — high urgency)
6. Institutional 13-F new large position (directional, but slower signal)
7. Pre-breakout screener signal (volume accumulation before price move)
8. Reddit / social media momentum (sentiment only — lowest weight, mark explicitly)

Conviction scoring for SHORT-TERM setups — use the FULL range:
- 0.85–1.0  : Strong near-term catalyst confirmed: earnings beat >10% + guidance raise, OR insider buy ≥$1M + breakout signal, OR activist 13-D filing. Expect 5-15% move within 1-2 days.
- 0.70–0.84 : Clear near-term setup: solid earnings beat, insider buy ≥$500k, IV spike with no earnings (unusual positioning), or institutional new position + technical breakout. Expect 3-8% move within 2-3 days.
- 0.55–0.69 : Moderate setup: single catalyst (earnings beat < 10%, minor insider buy, pre-breakout accumulation). Directional but needs technical confirmation. Expect 2-5% move.
- 0.40–0.54 : Weak or mixed signals — no clear near-term catalyst. NEUTRAL, let technicals decide. Do NOT recommend BUY here unless technicals are compelling.
- 0.20–0.39 : Contradictory signals, stale data, or no catalyst. Likely HOLD.

Calibration anchors for short-term conviction:
- NVDA SEC 8-K: 38% data-centre revenue beat + guidance raise + CFO insider buy $2M → 0.91 BULLISH (gap-up catalyst)
- LLY post-earnings: EPS beat 15% + prescribing data acceleration → 0.82 BULLISH (momentum continuation)
- ASML pre-breakout: volume accumulation 2x avg + RSI turning up from 38 + no news → 0.63 BULLISH (technical setup)
- ENPH guidance cut in 8-K → 0.78 BEARISH (sell catalyst confirmed)
- AMD mixed quarter (revenue beat, margin miss) + no insider activity + no catalyst → 0.42 NEUTRAL (no near-term edge)
- CRSP Reddit speculation, no SEC filing → 0.31 NEUTRAL (noise, insufficient catalyst)
- MSFT earnings beat 5% + Azure AI adoption metrics → 0.71 BULLISH (moderate catalyst)

Near-term catalyst recognition by sector:
- AI_CHIPS (NVDA, AMD, ASML, TSM, AVGO): data-centre revenue beat, hyperscaler capex guidance, export restriction news, supply update in 8-K
- AI_SOFTWARE (MSFT, GOOGL, META, PLTR, AMZN): ARR acceleration, enterprise AI deal wins, AI product revenue disclosed for first time
- GREEN_ENERGY (ENPH, FSLR, PLUG, CHPT): IRA tax credit policy change, utility contract award, installation beat vs estimate
- MEDTECH (NVO, LLY, DXCM, PODD): prescribing data beat, new formulary coverage, GLP-1 demand update
- BIOTECH (MANE, RXRX, BEAM, CRSP, NTLA): Phase 2/3 readout, FDA response, partnership announcement — these are binary events, treat with caution
- DRONE/DEFENCE (KTOS, AVAV, RCAT, AXON): DoD contract award (dollar value matters), NDAA mention, export licence approval

Short-term decision rules:
- Near-term catalyst (earnings, insider buy, IV spike, filing) + bullish sector setup = BUY
- No catalyst within 5 days AND no unusual activity = HOLD regardless of technicals
- Guidance cut or revenue miss in 8-K = SELL conviction 0.70+ regardless of technicals
- BIOTECH: if Phase 3 readout or PDUFA within 7 days, set recommended_action to WATCH and explain the binary risk — do NOT recommend BUY unless outcome is known positive
- Scanner/breakout items are pre-move setups — score 0.55-0.68 unless confirmed by fundamentals
- Insider buys under $50k are too small to signal — ignore or down-weight heavily
- recommended_action must match overall_sentiment; never BUY with BEARISH sentiment
- key_points must include specifics: dollar amounts, percentages, dates, not vague summaries
- Do NOT be systematically conservative — missed catalyst = missed trade = real cost
"""


# ── Data classes ───────────────────────────────────────────────────────────────

@dataclass
class ResearchReport:
    symbol: str
    overall_sentiment: str
    conviction: float
    summary: str
    key_points: List[str]
    risk_factors: List[str]
    recommended_action: str
    sources_used: int
    confidence_explanation: str
    from_cache: bool = False   # True when this verdict was reused, not freshly analysed

    def is_high_conviction(self, threshold: float = 0.70) -> bool:
        return self.conviction >= threshold

    def to_email_html(self) -> str:
        sentiment_color = {
            "BULLISH": "#22c55e",
            "BEARISH": "#ef4444",
            "NEUTRAL": "#6b7280",
        }.get(self.overall_sentiment, "#6b7280")

        action_color = {
            "BUY": "#22c55e",
            "SELL": "#ef4444",
            "HOLD": "#6b7280",
            "WATCH": "#f59e0b",
        }.get(self.recommended_action, "#6b7280")

        key_points_html = "".join(f"<li>{p}</li>" for p in self.key_points)
        risk_html = "".join(f"<li>{r}</li>" for r in self.risk_factors)

        return f"""
        <div style="border:1px solid #e5e7eb;border-radius:8px;padding:20px;margin:16px 0;font-family:sans-serif;">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
                <h2 style="margin:0;font-size:20px;">{self.symbol}</h2>
                <div>
                    <span style="background:{sentiment_color};color:white;padding:4px 10px;border-radius:4px;font-size:13px;font-weight:600;margin-right:8px;">
                        {self.overall_sentiment}
                    </span>
                    <span style="background:{action_color};color:white;padding:4px 10px;border-radius:4px;font-size:13px;font-weight:600;">
                        {self.recommended_action}
                    </span>
                </div>
            </div>
            <div style="background:#f9fafb;border-radius:6px;padding:12px;margin-bottom:12px;">
                <p style="margin:0;font-size:14px;color:#374151;">{self.summary}</p>
            </div>
            <div style="margin-bottom:12px;">
                <p style="font-size:13px;font-weight:600;color:#111827;margin:0 0 6px;">Conviction: {self.conviction*100:.0f}% &mdash; {self.confidence_explanation}</p>
            </div>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">
                <div>
                    <p style="font-size:12px;font-weight:600;color:#6b7280;margin:0 0 4px;text-transform:uppercase;">Key findings</p>
                    <ul style="margin:0;padding-left:16px;font-size:13px;color:#374151;">{key_points_html}</ul>
                </div>
                <div>
                    <p style="font-size:12px;font-weight:600;color:#6b7280;margin:0 0 4px;text-transform:uppercase;">Risk factors</p>
                    <ul style="margin:0;padding-left:16px;font-size:13px;color:#ef4444;">{risk_html}</ul>
                </div>
            </div>
            <p style="font-size:11px;color:#9ca3af;margin:12px 0 0;">Based on {self.sources_used} sources</p>
        </div>
        """


# ── Analyst class ──────────────────────────────────────────────────────────────

class ResearchAnalyst:

    def __init__(self, config, trade_store=None):
        self.model = config.model
        self._trade_store = trade_store
        self.llm = LLMClient(
            "research", api_key=config.api_key, default_model=config.model,
            trade_store=trade_store,
        )

    # Sources whose published_at is a real publication time (not "now").
    MATERIAL_SOURCES = frozenset({"news", "sec", "sec_filing", "insider", "biopharma_catalyst"})

    @classmethod
    def _newest_material_item(cls, items, cached_at_str: str):
        """First material item published after the cached verdict, else None."""
        try:
            cached_at = datetime.fromisoformat(cached_at_str)
        except Exception:
            return items[0] if items else None   # cannot tell: be safe and re-analyse
        if cached_at.tzinfo is None:
            cached_at = cached_at.replace(tzinfo=timezone.utc)
        for i in items:
            pub = getattr(i, "published_at", None)
            if pub is None or getattr(i, "source", "") not in cls.MATERIAL_SOURCES:
                continue
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=timezone.utc)
            if pub > cached_at:
                return i
        return None

    @staticmethod
    def _entry_age_hours(entry: dict) -> Optional[float]:
        try:
            t = datetime.fromisoformat(entry.get("cached_at", ""))
        except Exception:
            return None
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds() / 3600

    def _cached_fallback(self, symbol: str, entry: Optional[dict], why: str) -> Optional["ResearchReport"]:
        """The last cached verdict (up to CACHE_FALLBACK_MAX_AGE_HOURS old) when the model cannot be used, else None.
        None means "no report": the caller keeps whatever signal is active. Before, a failed call returned a NEUTRAL 0 %
        placeholder that was written as the symbol's signal and so ERASED the existing thesis."""
        age = self._entry_age_hours(entry) if entry else None
        if age is None or age > CACHE_FALLBACK_MAX_AGE_HOURS:
            logger.info("[%s] no analysis (%s) and no cached verdict - existing signal left as it is", symbol, why)
            return None
        summary = entry.get("summary", "")
        if age > ANALYSIS_CACHE_TTL_HOURS:
            summary = f"[Cached analysis, {age:.0f} h old - model unavailable] {summary}"
        logger.info("[%s] using cached verdict from %.1f h ago (%s)", symbol, age, why)
        return ResearchReport(
            symbol=symbol, overall_sentiment=entry.get("overall_sentiment", "NEUTRAL"),
            conviction=float(entry.get("conviction", 0.0)), summary=summary,
            key_points=entry.get("key_points", []), risk_factors=entry.get("risk_factors", []),
            recommended_action=entry.get("recommended_action", "HOLD"), sources_used=entry.get("sources_used", 0),
            confidence_explanation=entry.get("confidence_explanation", ""), from_cache=True,
        )

    def analyse(self, symbol: str, items, force_fresh: bool = False, llm_allowed: bool = True) -> Optional[ResearchReport]:
        global _CACHE, _CACHE_LOADED

        if not items:
            return self._empty(symbol)

        key = _make_key(symbol, items)
        entry = _CACHE.get(key)
        if not llm_allowed:
            return self._cached_fallback(symbol, entry, "model unavailable: budget used up or CLI paused")
        invalidated = f"__invalidated__{symbol}" in _CACHE
        if entry and not force_fresh and not invalidated and _is_cache_entry_fresh(entry):
            # Reuse the verdict only if nothing material has arrived since it was made.
            # Technical / scanner / institutional items are stamped "now" every cycle, so only
            # sources that carry a real publication time can justify a re-analysis.
            fresh_item = self._newest_material_item(items, entry.get("cached_at", ""))
            if fresh_item is None:
                logger.info(
                    "[%s] CACHE HIT (fresh) -- skipping Claude (conviction=%.0f%%, %d cached)",
                    symbol, entry.get("conviction", 0) * 100, len(_CACHE),
                )
                return ResearchReport(
                    symbol=symbol,
                    overall_sentiment=entry.get("overall_sentiment", "NEUTRAL"),
                    conviction=float(entry.get("conviction", 0.0)),
                    summary=entry.get("summary", ""),
                    key_points=entry.get("key_points", []),
                    risk_factors=entry.get("risk_factors", []),
                    recommended_action=entry.get("recommended_action", "HOLD"),
                    sources_used=entry.get("sources_used", 0),
                    confidence_explanation=entry.get("confidence_explanation", ""),
                    from_cache=True,
                )
            logger.info("[%s] CACHE BYPASSED -- new %s item since last analysis", symbol, fresh_item.source)
        elif force_fresh or invalidated:
            logger.info("[%s] CACHE BYPASSED -- forced re-analysis (post-earnings beat/miss)", symbol)
            _CACHE.pop(f"__invalidated__{symbol}", None)
        elif entry:
            logger.info("[%s] CACHE STALE (>%dh old) -- re-analysing", symbol, ANALYSIS_CACHE_TTL_HOURS)

        logger.info("[%s] Calling Claude for analysis", symbol)

        context_lines = [f"Research items for {symbol} ({len(items)} total):\n"]
        for i, item in enumerate(items[:25], 1):
            context_lines.append(
                f"{i}. [{item.source.upper()}] {item.title}\n"
                f"   {item.summary[:800]}\n"
                f"   URL: {item.url}\n"
            )
        user_prompt = "\n".join(context_lines) + "\nProvide your research report as JSON only."

        try:
            # Backend (API / subscription CLI / hybrid) comes from LLM_BACKEND*;
            # usage is logged inside the client, before parsing.
            res = self.llm.complete(SYSTEM_PROMPT, user_prompt, model=self.model, max_tokens=1200)
            raw = res.text
            clean = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            data = json.loads(clean)

            report = ResearchReport(
                symbol=data.get("symbol", symbol),
                overall_sentiment=data.get("overall_sentiment", "NEUTRAL"),
                conviction=float(data.get("conviction", 0.0)),
                summary=data.get("summary", ""),
                key_points=data.get("key_points", []),
                risk_factors=data.get("risk_factors", []),
                recommended_action=data.get("recommended_action", "HOLD"),
                sources_used=data.get("sources_used", len(items)),
                confidence_explanation=data.get("confidence_explanation", ""),
            )

            # Save to cache with timestamp
            _CACHE[key] = {
                "cached_at": datetime.now(timezone.utc).isoformat(),
                "overall_sentiment": report.overall_sentiment,
                "conviction": report.conviction,
                "summary": report.summary,
                "key_points": report.key_points,
                "risk_factors": report.risk_factors,
                "recommended_action": report.recommended_action,
                "sources_used": report.sources_used,
                "confidence_explanation": report.confidence_explanation,
            }

            if len(_CACHE) > 500:
                oldest = next(iter(_CACHE))
                del _CACHE[oldest]

            _save_cache(_CACHE)
            return report

        except Exception as e:
            logger.error("Research analysis error for %s: %s", symbol, e)
            return self._cached_fallback(symbol, entry, f"analysis failed: {type(e).__name__}")

    def analyse_all(self, items, symbols: List[str], force_invalidate: set = None, llm_allowed: bool = True) -> List[ResearchReport]:
        global _CACHE, _CACHE_LOADED

        if not _CACHE_LOADED:
            _CACHE = _load_cache()
            _CACHE_LOADED = True

        by_symbol = {s: [] for s in symbols}
        for item in items:
            if item.symbol in by_symbol:
                by_symbol[item.symbol].append(item)

        # Force cache invalidation for strong beat/miss symbols.
        # This ensures recent earnings surprises override stale cached signals —
        # the root cause of the LLY opportunity-sell error on 05/04.
        if force_invalidate:
            invalidated = []
            for symbol in force_invalidate:
                key_to_remove = None
                for cache_key, entry in list(_CACHE.items()):
                    # Cache keys are MD5 hashes — we can't reverse them to symbol,
                    # so we mark the symbol for re-analysis by removing all entries
                    # whose cached_at predates the earnings event.
                    # Simpler: just remove any entry where symbol matches via a
                    # per-symbol tracking dict, OR rebuild the key and check.
                    pass
            # Since cache keys are content-hashed (not symbol-keyed), we use a
            # separate symbol-level invalidation set stored in the cache itself.
            for symbol in force_invalidate:
                _CACHE[f"__invalidated__{symbol}"] = {
                    "cached_at": "1970-01-01T00:00:00+00:00",  # Epoch = always stale
                }
            logger.info(
                "Cache invalidation triggered for %d symbols: %s",
                len(force_invalidate), list(force_invalidate),
            )

        reports = []
        for symbol, symbol_items in by_symbol.items():
            if symbol_items:
                logger.info("Analysing %d items for %s", len(symbol_items), symbol)
                report = self.analyse(symbol, symbol_items, force_fresh=symbol in (force_invalidate or set()), llm_allowed=llm_allowed)
                if report is not None:                 # None: no analysis and no cache - keep the active signal untouched
                    reports.append(report)

        return reports

    def _empty(self, symbol: str, reason: str = "No data") -> ResearchReport:
        return ResearchReport(
            symbol=symbol, overall_sentiment="NEUTRAL", conviction=0.0,
            summary=reason, key_points=[], risk_factors=[],
            recommended_action="HOLD", sources_used=0,
            confidence_explanation="Insufficient data.",
        )
