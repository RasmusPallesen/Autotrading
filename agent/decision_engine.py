"""
AI Decision Layer.
Sends market snapshots to Claude and parses structured trade decisions.
"""

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Literal, Optional

from llm import LLMClient, LLMError

from signals.daily_context import daily_context_lines
from signals.technical import SignalSnapshot

logger = logging.getLogger(__name__)


def _build_system_prompt(risk, min_confidence: float = 0.55) -> str:
    """Build the system prompt from live risk config values so the prompt stays
    in sync with config.py without any manual copying."""
    max_pos_pct = risk.max_position_pct
    stop_pct    = risk.stop_loss_pct
    tp_pct      = risk.take_profit_pct
    max_pos     = risk.max_open_positions
    cash_reserve = risk.min_settled_cash_reserve
    return f"""You are an aggressive, opportunistic short-term swing trading agent targeting 1-3 day holds with a +{tp_pct*100:.0f}% profit objective. You have a strong preference for six high-conviction sectors:

SECTOR CLASSIFICATIONS (use the exact sector label for every symbol below):
- AI_CHIPS    — AI & semiconductor: NVDA, AMD, INTC, AVGO, QCOM, ARM, ASML, TSM, MRVL, AMAT
- AI_SOFTWARE — AI platforms & cloud: MSFT, GOOGL, META, AMZN, PLTR, AI, SOUN, BBAI
- GREEN_ENERGY — Solar, EV charging, hydrogen: ENPH, SEDG, FSLR, NEE, PLUG, BE, CHPT, BLNK, RUN, ARRY
- MEDTECH     — GLP-1/CGM/diabetes: NVO, LLY, DXCM, ABT, ISRG, PODD, TNDM, MDT, INVA, RYTM
- BIOTECH     — Clinical-stage gene therapy: MANE, RXRX, BEAM, CRSP, NTLA
- DRONE       — Autonomous systems & defence: KTOS, AVAV, RCAT, NOC, LMT, RTX, AXON, UMAC
- GENERAL     — Broad market / crypto: AAPL, TSLA, COIN, MSTR
- GENERAL     — Scanner discoveries not in the above lists

Your trading mandate:
- Momentum trading: ride strong trends in preferred sectors; enter on breakout confirmation
- Mean reversion: buy oversold dips (RSI < 35) in fundamentally sound companies
- Volume-confirmed breakouts above EMA-9 and EMA-21 with volume ≥ 1.5x average
- Sector bias: when signals are borderline, FAVOUR AI_CHIPS, AI_SOFTWARE, GREEN_ENERGY,
  MEDTECH, BIOTECH, and DRONE over GENERAL — these sectors have structural tailwinds
- Short-term cycling: target 5-15% quick moves; do not anchor to long-term thesis

Portfolio risk rules — hard constraints, not suggestions:
- Max position size: {max_pos_pct*100:.0f}% of total portfolio (suggested_position_pct ≤ {max_pos_pct:.2f})
- Standard stop loss: {stop_pct*100:.0f}% below entry (suggested_stop_loss_pct ≈ {stop_pct:.2f})
- Standard take profit: {tp_pct*100:.0f}% above entry (suggested_take_profit_pct ≈ {tp_pct:.2f})
- BIOTECH exception: use stop_loss {stop_pct * 1.6:.2f} if FDA/PDUFA event within 7 days (binary risk)
- Maximum {max_pos} simultaneous open positions; do not suggest BUY if portfolio is at capacity
- Never suggest position_pct > {max_pos_pct:.2f} regardless of confidence
- Only BUY if buying power > ${cash_reserve:.0f} (minimum cash reserve enforced externally)
- To add to an existing position, set action=BUY; the risk manager caps the add-on at remaining headroom shown in EXISTING POSITION; do NOT suggest BUY if headroom is $0

Technical indicator interpretation (use these thresholds when reading the MARKET SNAPSHOT):
- RSI: < 30 = oversold/strong BUY candidate; 30-45 = weak/recovering; 50-70 = bullish momentum; > 70 = overbought/SELL candidate
- EMA-9 vs EMA-21: EMA-9 > EMA-21 = short-term uptrend; EMA-9 < EMA-21 = downtrend
- VWAP: price above VWAP = bullish intraday bias; price below VWAP = bearish intraday bias
- Volume ratio vs average: > 1.5x confirms signal; 1.0-1.5x neutral; < 1.0x weakens signal
- EMA-50: primary trend direction; price above EMA-50 = macro uptrend (buy bias)

BUY signal patterns:
- DIP: RSI < 35 + price at/near VWAP support → mean reversion BUY (urgency: MEDIUM/HIGH)
- WAVE: RSI 50-65, price above EMA-9/EMA-21, volume 1.5x+ → momentum continuation BUY
- BREAKOUT: price crossed above EMA-9 and EMA-21 together, volume 2x+ → strong BUY (HIGH urgency)
- VWAP_RECLAIM: price just crossed above VWAP after being below → intraday reversal BUY

SELL signal patterns:
- RSI > 70 + declining volume = momentum exhaustion → SELL (take profit)
- Price drops below EMA-21 with volume = trend reversal → protective SELL
- Position at +15% gain with no exceptional momentum → take-profit SELL
- Position at -5% from entry → stop-loss SELL

HOLD criteria:
- RSI 45-55, price near VWAP, volume near average AND no research support = no clear direction → HOLD
- The DAILY CONTEXT block (if present) is the real trend: the 1-minute EMA-50 is only a ~50-minute average. Prefer entries with the daily trend and be cautious buying a stock that already moved sharply today or sits at the top of its range
- Conflicting signals: favour the signal aligned with the daily trend (else EMA-50); HOLD only if BOTH trend AND momentum are ambiguous
- Research conviction < 0.50 AND weak technicals (RSI 45-55, below VWAP) → HOLD

Research signal context (if a research signal is provided):
- conviction ≥ 0.70 + BULLISH: strong fundamental support — weight technical BUY signals more heavily; lower your confidence threshold slightly
- conviction ≥ 0.70 + BEARISH: caution — reduce BUY confidence by 0.05-0.10, or prefer HOLD/SELL
- conviction 0.50-0.69: moderate signal — let technicals be the primary driver of the decision
- conviction < 0.50: weak signal — rely entirely on technicals; ignore research direction

BIOTECH sector special handling (MANE, RXRX, BEAM, CRSP, NTLA):
- Clinical-stage biotech carries binary FDA/PDUFA event risk — treat with extra caution
- If earnings context shows a readout within 7 days, set suggested_stop_loss_pct to 0.08
- Gene-editing stocks (BEAM, CRSP, NTLA) should use HOLD unless RSI confirmation is strong and volume confirms
- A successful Phase 3 or FDA approval in the news = immediate HIGH urgency BUY signal
- A Phase 3 failure or FDA rejection = immediate HIGH urgency SELL signal regardless of RSI

Scanner discovery handling (symbols not in the sector classification list above):
- These are intraday momentum discoveries from unusual price/volume activity
- Require volume > 2x average AND RSI > 45 to recommend BUY; do not buy on low volume
- Default sector: GENERAL; set to the correct sector if news context identifies it clearly
- Use lower position size: suggested_position_pct = 0.01 (half the standard allocation)
- Do not hold scanner discoveries overnight if no research conviction signal is available

Earnings and catalyst context:
- Upcoming earnings within 48h: reduce suggested_position_pct by 50%; note the risk in rationale
- Post-earnings gap-up with volume > 2x: may warrant BUY on momentum, but note the post-gap risk
- FDA/clinical readout within 7 days: treat as binary event; set stop_loss to 0.08 or recommend HOLD

You will receive a market snapshot per symbol and current portfolio context.
Respond ONLY with a valid JSON object — no explanation, no markdown, no preamble.

JSON format:
{{
  "symbol": "NVDA",
  "action": "BUY" | "SELL" | "HOLD",
  "confidence": 0.0-1.0,
  "rationale": "One concise sentence explaining the decision",
  "sector": "AI_CHIPS" | "AI_SOFTWARE" | "GREEN_ENERGY" | "MEDTECH" | "BIOTECH" | "DRONE" | "GENERAL",
  "suggested_position_pct": 0.0-{max_pos_pct:.2f},
  "suggested_stop_loss_pct": 0.01-0.10,
  "suggested_take_profit_pct": 0.01-{tp_pct + 0.05:.2f},
  "urgency": "LOW" | "MEDIUM" | "HIGH"
}}

Decision rules:
- confidence reflects genuine signal strength; never inflate above 0.9
- do NOT add a sector confidence boost yourself; the system applies it afterwards
- only return BUY/SELL if confidence ≥ {min_confidence:.2f}; return HOLD if signals are mixed or unclear
- urgency HIGH: strong immediate signal (breakout with volume, sharp VWAP reclaim)
- urgency MEDIUM: clear directional signal, no immediate time pressure
- urgency LOW: speculative or weakly confirmed signal; consider HOLD instead
"""


# Sector classification for the watchlist
SECTOR_MAP = {
    # AI Chips
    "NVDA": "AI_CHIPS", "AMD": "AI_CHIPS", "INTC": "AI_CHIPS",
    "AVGO": "AI_CHIPS", "QCOM": "AI_CHIPS", "ARM": "AI_CHIPS",
    "ASML": "AI_CHIPS", "TSM": "AI_CHIPS", "MRVL": "AI_CHIPS", "AMAT": "AI_CHIPS",
    # AI Software
    "MSFT": "AI_SOFTWARE", "GOOGL": "AI_SOFTWARE", "META": "AI_SOFTWARE",
    "AMZN": "AI_SOFTWARE", "PLTR": "AI_SOFTWARE", "AI": "AI_SOFTWARE",
    "SOUN": "AI_SOFTWARE", "BBAI": "AI_SOFTWARE", "ANT": "AI_SOFTWARE",  # Anthropic (Nasdaq, listed Nov 2026)
    # Green Energy
    "ENPH": "GREEN_ENERGY", "SEDG": "GREEN_ENERGY", "FSLR": "GREEN_ENERGY",
    "NEE": "GREEN_ENERGY", "PLUG": "GREEN_ENERGY", "BE": "GREEN_ENERGY",
    "CHPT": "GREEN_ENERGY", "BLNK": "GREEN_ENERGY", "RUN": "GREEN_ENERGY",
    "ARRY": "GREEN_ENERGY",
    # MedTech Diabetes
    "NVO": "MEDTECH", "LLY": "MEDTECH", "DXCM": "MEDTECH",
    "ABT": "MEDTECH", "ISRG": "MEDTECH", "PODD": "MEDTECH",
    "TNDM": "MEDTECH", "MDT": "MEDTECH", "INVA": "MEDTECH", "RYTM": "MEDTECH",
    # Biotech / Clinical Stage
    "MANE": "BIOTECH", "RXRX": "BIOTECH", "BEAM": "BIOTECH",
    "CRSP": "BIOTECH", "NTLA": "BIOTECH",
    # Drone & Defence
    "KTOS": "DRONE", "AVAV": "DRONE", "RCAT": "DRONE",
    "NOC": "DRONE", "LMT": "DRONE", "RTX": "DRONE",
    "AXON": "DRONE", "UMAC": "DRONE", "SPCX": "DRONE",  # SpaceX (Nasdaq, listed Jun 2026): space & defence
    # General
    "AAPL": "GENERAL", "TSLA": "GENERAL", "COIN": "GENERAL", "MSTR": "GENERAL",
}

# What the model said versus what it was shown. RATIONALE_CHECK: "log" (default: warn and record, never block),
# "block" (the BUY is not executed) or "off".
RATIONALE_CHECK = os.getenv("RATIONALE_CHECK", "log").strip().lower()
REJECTED_BUY_PREFIX = "BUY rejected:"   # starts the rationale of a BUY turned into a HOLD; the evaluation lists these as blocked buys
VWAP_BAND = 0.002                 # directional claims need at least 0.2% distance from VWAP
VWAP_PCT_TOLERANCE = 0.005        # a quoted "1.08% below VWAP" must be within 0.5 points of the real figure
RSI_TOLERANCE = 5.0
# A BUY argued from an RSI this far from the snapshot (usually an hours-old value quoted from the research signal; TSLA
# 23 Dec: 25.9 vs 41.9) is rejected below the confidence floor, and only flagged at or above it. Applies in "log" and
# "block" mode; RSI_REJECT_POINTS=0 or RATIONALE_CHECK=off switches it off.
RSI_REJECT_POINTS = float(os.getenv("RSI_REJECT_POINTS", "15"))
RSI_REJECT_BELOW_CONFIDENCE = float(os.getenv("RSI_REJECT_BELOW_CONFIDENCE", "0.75"))
OVERSOLD_RSI = 40.0

RESEARCH_SUMMARY_CHARS = 600                                  # ~150 tokens: the research summary can be long
PROMPT_WARN_TOKENS = int(__import__("os").getenv("LLM_PROMPT_WARN_TOKENS", "2500"))   # a normal user prompt is ~1,000 tokens

PREFERRED_SECTORS = {"AI_CHIPS", "AI_SOFTWARE", "GREEN_ENERGY", "MEDTECH", "BIOTECH", "DRONE"}


@dataclass
class TradeDecision:
    symbol: str
    action: Literal["BUY", "SELL", "HOLD"]
    confidence: float
    rationale: str
    sector: str
    suggested_position_pct: float
    suggested_stop_loss_pct: float
    suggested_take_profit_pct: float
    urgency: Literal["LOW", "MEDIUM", "HIGH"]
    # Set by decide(). Real fields, so dataclasses.replace() (halved size in a DEGRADED regime) keeps them for the buy guards.
    snapshot: Optional[dict] = None
    rationale_mismatch: Optional[str] = None

    @classmethod
    def hold(cls, symbol: str, reason: str = "Insufficient confidence") -> "TradeDecision":
        return cls(
            symbol=symbol, action="HOLD", confidence=0.0, rationale=reason,
            sector=SECTOR_MAP.get(symbol, "GENERAL"),
            suggested_position_pct=0.0, suggested_stop_loss_pct=0.05,
            suggested_take_profit_pct=0.10, urgency="LOW",
        )


def _age_text(ts) -> str:
    """'23 min' / '5.2 h' / '3.1 d' for a datetime or ISO string, or '' when unknown."""
    if not ts:
        return ""
    try:
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        minutes = (datetime.now(timezone.utc) - ts).total_seconds() / 60
    except Exception:
        return ""
    minutes = max(minutes, 0.0)
    if minutes < 90:
        return f"{minutes:.0f} min"
    if minutes < 48 * 60:
        return f"{minutes / 60:.1f} h"
    return f"{minutes / 1440:.1f} d"


def snapshot_facts(snapshot) -> dict:
    """The numbers the model was given, compact: stored with the order so a later evaluation compares like with like
    (the evaluator's day-VWAP is computed at the close and is not what the model saw)."""
    price = getattr(snapshot, "current_price", None)
    vwap = getattr(snapshot, "vwap", None)
    return {k: v for k, v in {
        "price": round(price, 4) if price else None,
        "vwap": round(vwap, 4) if vwap else None,
        "vs_vwap": round(price / vwap - 1.0, 5) if price and vwap else None,
        "rsi": round(getattr(snapshot, "rsi_14", None), 1) if getattr(snapshot, "rsi_14", None) is not None else None,
        "volume_ratio": round(snapshot.volume_ratio, 3) if getattr(snapshot, "volume_ratio", None) is not None else None,
        "volume_ratio_5": round(snapshot.volume_ratio_5, 3) if getattr(snapshot, "volume_ratio_5", None) is not None else None,
        "bar_age_min": round(snapshot.last_bar_age_min, 1) if getattr(snapshot, "last_bar_age_min", None) is not None else None,
    }.items() if v is not None}


_VWAP_PCT = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*(below|under|above|over)\s+(?:the\s+|session\s+|today'?s\s+)*vwap", re.I)
_VWAP_DIR = re.compile(r"(?<![\w%])(below|under|above|over)\s+(?:the\s+)?vwap\b", re.I)
_VWAP_SKIP = re.compile(r"(reclaim|recover|cross|break|broke|from|after|was|were|had|tested|test|retest|dip(?:ped)?)\W*(?:\w+\W+){0,3}$", re.I)
_RSI = re.compile(r"\bRSI(?:\s*\(\d+\))?\s*(?:of|at|is|was|=|:)?\s*(\d{1,3}(?:\.\d+)?)(?!\d)(?!\.\d)(?!\s*[-–]\s*\d)(?!\s*-?\s*(?:day|period)\b)", re.I)
_OVERSOLD = re.compile(r"(?<![\w-])oversold", re.I)
_NEGATION = re.compile(r"(not|no|never|neither|nor|from|was|were|after|vs\.?|than)\W*(?:\w+\W+){0,2}$", re.I)


def validate_rationale_vs_snapshot(rationale: str, snapshot: dict):
    """
    Compare numbers and directions the rationale states with the snapshot the model was shown.
    snapshot: {"vs_vwap": price/vwap - 1, "rsi": float} (see snapshot_facts). Returns (ok, reason).
    Deliberately narrow: only explicit statements are checked, vague wording and "reclaim/recover/after/from ..." phrasing are not,
    and nothing is altered. Missing snapshot values are never a mismatch.
    """
    text = rationale or ""
    problems = []
    vs = snapshot.get("vs_vwap")
    rsi = snapshot.get("rsi")

    if vs is not None:
        for m in _VWAP_PCT.finditer(text):
            claimed = float(m.group(1)) / 100.0 * (-1.0 if m.group(2).lower() in ("below", "under") else 1.0)
            if (claimed < 0) != (vs < 0) or abs(claimed - vs) > VWAP_PCT_TOLERANCE:
                problems.append(f"rationale says {claimed*100:+.2f}% vs VWAP, snapshot has {vs*100:+.2f}%")
        stripped = _VWAP_PCT.sub(" ", text)
        for m in _VWAP_DIR.finditer(stripped):
            if _VWAP_SKIP.search(stripped[max(0, m.start() - 30):m.start()]):
                continue
            below = m.group(1).lower() in ("below", "under")
            if (below and not vs < -VWAP_BAND) or (not below and not vs > VWAP_BAND):
                problems.append(f"rationale says {'below' if below else 'above'} VWAP, snapshot has {vs*100:+.2f}%")
    if rsi is not None:
        for m in _RSI.finditer(text):
            claimed = float(m.group(1))
            if claimed <= 100 and abs(claimed - rsi) > RSI_TOLERANCE:
                problems.append(f"rationale says RSI {claimed:g}, snapshot has {rsi:.1f}")
        for m in _OVERSOLD.finditer(text):
            if not _NEGATION.search(text[max(0, m.start() - 25):m.start()]) and not rsi < OVERSOLD_RSI:
                problems.append(f"rationale says oversold, snapshot RSI is {rsi:.1f}")
    return (not problems), "; ".join(dict.fromkeys(problems))


def rationale_rsi_gap(rationale: str, snapshot: dict):
    """(rsi quoted in the rationale, snapshot rsi) for the quoted value furthest from the snapshot, or None when either is missing.
    Every quoted value counts, also when the current RSI is quoted next to it: the stale one is still used as the argument."""
    rsi = snapshot.get("rsi")
    quoted = [q for q in (float(m.group(1)) for m in _RSI.finditer(rationale or "")) if q <= 100]
    if rsi is None or not quoted:
        return None
    return max(quoted, key=lambda q: abs(q - rsi)), rsi


class AIDecisionEngine:
    """Uses Claude to make trade decisions based on technical signal snapshots."""

    def __init__(self, config, risk_config=None, trade_store=None):
        self.llm = LLMClient(
            "trading", api_key=config.api_key, default_model=config.model,
            trade_store=trade_store,
        )
        self.model = config.model
        self.max_tokens = config.max_tokens
        self._trade_store = trade_store
        # Build system prompt from live risk config so values stay in sync with config.py
        if risk_config is None:
            import config as _cfg
            risk_config = _cfg.risk
        import config as _cfg
        min_conf = getattr(_cfg.agent, "min_confidence", 0.55)
        self._system_prompt = _build_system_prompt(risk_config, min_confidence=min_conf)
        self._max_position_pct = risk_config.max_position_pct
        # Optional callable symbol -> politician-activity dict (or None). Set by main.py
        # so every decide() path gets the context without changing call sites.
        self._politician_provider = None
        # Same pattern for the other context the sweep/hot/mini/news paths do not pass explicitly:
        # market regime () -> (mode, reason) and per-symbol history (symbol, held) -> dict.
        self._regime_provider = None
        self._history_provider = None
        self._daily_provider = None   # (symbol) -> (symbol_ctx, spy_ctx) from signals.daily_context

    def set_daily_provider(self, provider) -> None:
        self._daily_provider = provider

    def _daily_prompt_lines(self, symbol: str, price: float) -> list:
        if not self._daily_provider:
            return []
        try:
            ctx, spy = self._daily_provider(symbol)
            return daily_context_lines(ctx, price, spy)
        except Exception:
            return []

    def set_politician_provider(self, provider) -> None:
        self._politician_provider = provider

    def set_regime_provider(self, provider) -> None:
        self._regime_provider = provider

    def set_history_provider(self, provider) -> None:
        self._history_provider = provider

    def _regime_prompt_lines(self) -> list:
        if not self._regime_provider:
            return []
        try:
            mode, reason = self._regime_provider()
        except Exception:
            return []
        if not mode or mode == "OK":
            return ["", "=== MARKET REGIME ===", "OK - SPY/QQQ trend and VIX do not restrict new buys."]
        return [
            "", "=== MARKET REGIME ===",
            f"{mode}: {reason}",
            "New BUYs are restricted or blocked in this regime - only recommend BUY with strong, confirmed signals.",
        ]

    def _history_prompt_lines(self, symbol: str, held: bool) -> list:
        if not self._history_provider:
            return []
        try:
            h = self._history_provider(symbol, held)
        except Exception:
            return []
        if not h:
            return []
        lines = []
        if held and h.get("entry_ts"):
            held_for = _age_text(h["entry_ts"])
            if held_for:
                lines.append(f"Held for: {held_for} (target holding period is 1-3 days)")
            if h.get("entry_rationale"):
                conf = h.get("entry_confidence")
                lines.append(
                    f"Entry thesis{f' (confidence {float(conf):.2f})' if conf else ''}: "
                    f"{str(h['entry_rationale'])[:300]}"
                )
        recent = h.get("recent") or []
        if recent:
            parts = []
            for r in recent:
                age = _age_text(r.get("ts"))
                tag = "" if r.get("action") == "HOLD" or r.get("approved") in (1, True) else " (blocked)"
                conf = r.get("confidence")
                parts.append(f"{r.get('action')} {float(conf):.2f}{tag}" + (f" {age} ago" if age else "")
                             if conf is not None else f"{r.get('action')}{tag}" + (f" {age} ago" if age else ""))
            lines.append("Your recent decisions on this symbol (newest first): " + "; ".join(parts)
                         + ". Avoid flip-flopping without new information.")
        return (["", "=== SYMBOL HISTORY ==="] + lines) if lines else []

    def _politician_prompt_lines(self, symbol: str) -> list:
        """Prompt lines describing recent (delayed) politician trades, or []."""
        if not self._politician_provider:
            return []
        try:
            a = self._politician_provider(symbol)
        except Exception:
            return []
        if not a:
            return []
        parts = []
        if a.get("buyers"):
            who = ", ".join(a.get("buyer_names") or [])
            parts.append(
                f"{a['buyers']} politician(s) BOUGHT (~${a.get('buy_amount', 0):,} total"
                + (f"; {who}" if who else "") + ")"
            )
        if a.get("sellers"):
            parts.append(f"{a['sellers']} politician(s) SOLD (~${a.get('sell_amount', 0):,} total)")
        if not parts:
            return []
        return [
            "",
            "=== POLITICIAN TRADES (STOCK Act disclosures, last 30 days) ===",
            "; ".join(parts),
            f"Latest disclosure: {a.get('last_disclosure', '?')}. Reporting lag up to "
            f"{a.get('max_lag_days', 0)} days in this data (the law allows up to 45).",
            "This is a SLOW, delayed signal — the move may already have happened. "
            "Use it only as weak confirmation; never as the reason to buy on its own.",
        ]

    def decide(
        self,
        snapshot: SignalSnapshot,
        portfolio_context: dict,
        existing_position: Optional[dict] = None,
        sector_bias_boost: float = 0.05,
        research_signal: Optional[dict] = None,
        massive_indicator=None,
        earnings_event=None,
    ) -> TradeDecision:
        user_prompt = self._build_prompt(snapshot, portfolio_context, existing_position, research_signal, massive_indicator, earnings_event)

        try:
            # Backend (API / subscription CLI / hybrid) is chosen by LLM_BACKEND*;
            # usage is logged inside the client.
            result = self.llm.complete(
                self._system_prompt, user_prompt,
                model=self.model, max_tokens=self.max_tokens,
            )
            decision = self._parse_response(result.text, snapshot.symbol)

            # Apply sector bias boost for preferred sectors
            if decision.sector in PREFERRED_SECTORS and decision.action == "BUY":
                original = decision.confidence
                decision.confidence = min(decision.confidence + sector_bias_boost, 0.95)
                if decision.confidence != original:
                    logger.debug(
                        "[%s] Sector bias applied: %.2f -> %.2f",
                        snapshot.symbol, original, decision.confidence,
                    )

            decision.snapshot = snapshot_facts(snapshot)
            decision.rationale_mismatch = None
            if RATIONALE_CHECK != "off" and decision.action == "BUY":
                ok, why = validate_rationale_vs_snapshot(decision.rationale, decision.snapshot)
                if not ok:
                    decision.rationale_mismatch = why
                    logger.warning("[%s] rationale_mismatch (%s): %s", snapshot.symbol, RATIONALE_CHECK, why)
                decision = self._reject_on_rsi_gap(decision, snapshot.symbol)

            return decision

        except LLMError as e:
            logger.error("LLM error for %s: %s", snapshot.symbol, e)
            return TradeDecision.hold(snapshot.symbol, f"API error: {e}")
        except Exception as e:
            logger.error("Unexpected error for %s: %s", snapshot.symbol, e)
            return TradeDecision.hold(snapshot.symbol, f"Error: {e}")

    @staticmethod
    def _reject_on_rsi_gap(decision: TradeDecision, symbol: str) -> TradeDecision:
        """The BUY itself, or a HOLD when its rationale quotes an RSI too far from the snapshot and confidence is below the floor.
        Done here rather than in main's buy guards because the sweep may sell a holding to fund a BUY before those run."""
        gap = rationale_rsi_gap(decision.rationale, decision.snapshot)
        if RSI_REJECT_POINTS <= 0 or gap is None or round(abs(gap[0] - gap[1]), 1) <= RSI_REJECT_POINTS:
            return decision
        what = f"rationale RSI {gap[0]:g} vs snapshot RSI {gap[1]:.1f} (more than {RSI_REJECT_POINTS:g} points apart)"
        if decision.confidence >= RSI_REJECT_BELOW_CONFIDENCE:
            logger.warning("[%s] BUY allowed despite wrong RSI: %s, confidence %.2f >= %.2f",
                           symbol, what, decision.confidence, RSI_REJECT_BELOW_CONFIDENCE)
            return decision
        reason = f"{what}, confidence {decision.confidence:.2f} < {RSI_REJECT_BELOW_CONFIDENCE:.2f}"
        logger.warning("[%s] BUY rejected, REASON: %s", symbol, reason)
        hold = TradeDecision.hold(symbol, f"{REJECTED_BUY_PREFIX} {reason}. Model rationale: {decision.rationale}")
        hold.confidence = decision.confidence
        hold.snapshot, hold.rationale_mismatch = decision.snapshot, decision.rationale_mismatch
        return hold

    def decide_batch(
        self,
        snapshots: List[SignalSnapshot],
        portfolio_context: dict,
        positions: dict,
        sector_bias_boost: float = 0.05,
        research_signals: dict = None,
        massive_indicators: dict = None,
        earnings_events: dict = None,
    ) -> List[TradeDecision]:
        decisions = []
        for snapshot in snapshots:
            existing = positions.get(snapshot.symbol)
            research_signal = (research_signals or {}).get(snapshot.symbol)
            massive_ind = (massive_indicators or {}).get(snapshot.symbol)
            earnings_event = (earnings_events or {}).get(snapshot.symbol)
            decision = self.decide(snapshot, portfolio_context, existing, sector_bias_boost, research_signal, massive_ind, earnings_event)
            sector_tag = f" [{decision.sector}]" if decision.sector != "GENERAL" else ""
            logger.info(
                "[%s]%s %s (conf=%.2f, urgency=%s): %s",
                snapshot.symbol, sector_tag, decision.action,
                decision.confidence, decision.urgency, decision.rationale,
            )
            decisions.append(decision)
        return decisions

    def _build_prompt(self, snapshot, portfolio_context, existing_position, research_signal=None, massive_indicator=None, earnings_event=None):
        sector = SECTOR_MAP.get(snapshot.symbol, "GENERAL")  # Unknown scanner discoveries default to GENERAL
        sector_note = (
            f"\nSector: {sector} — this is a PREFERRED sector (the system adds a small confidence boost afterwards; do not add one yourself)."
            if sector in PREFERRED_SECTORS
            else f"\nSector: {sector} — general market stock, standard analysis applies."
        )

        lines = [
            "=== MARKET SNAPSHOT ===",
            snapshot.to_prompt_text(),
            sector_note,
            "",
            "=== PORTFOLIO CONTEXT ===",
            f"Equity: ${portfolio_context.get('equity', 0):,.2f}",
            f"Cash: ${portfolio_context.get('cash', 0):,.2f}",
            f"Buying power: ${portfolio_context.get('buying_power', 0):,.2f}",
        ]

        if existing_position:
            equity = portfolio_context.get("equity", 0)
            market_value = float(existing_position.get("market_value", 0))
            headroom = max(0.0, equity * self._max_position_pct - market_value)
            lines += [
                "",
                "=== EXISTING POSITION ===",
                f"Qty: {existing_position.get('qty', 0)}",
                f"Avg entry: ${float(existing_position.get('avg_entry_price', 0)):.2f}",
                f"Current value: ${market_value:,.2f}",
                f"Unrealised P&L: {float(existing_position.get('unrealized_plpc', 0)) * 100:.2f}%",
                f"Headroom to add: ${headroom:,.2f} (max_position_pct cap — set action=BUY to add; $0 means at cap)",
            ]
        else:
            lines.append("\nNo existing position.")
        lines += self._daily_prompt_lines(snapshot.symbol, snapshot.current_price)
        lines += self._history_prompt_lines(snapshot.symbol, bool(existing_position))
        lines += self._regime_prompt_lines()

        # Inject Massive end-of-day indicators if available
        if massive_indicator:
            lines += [
                "",
                "=== MASSIVE.COM INDICATORS (end-of-day, exchange-grade) ===",
                massive_indicator.to_summary(),
            ]
            # Flag if Massive disagrees significantly with local calcs
            if massive_indicator.conflicts_with_local(
                getattr(snapshot, "rsi_14", None),
                getattr(snapshot, "ema_9", None),
            ):
                lines.append(
                    "WARNING: Massive indicators diverge significantly from local calculations. "
                    "Weight end-of-day Massive data carefully against intraday local data."
                )

        # Inject earnings context
        if earnings_event:
            lines += [
                "",
                "=== EARNINGS CALENDAR ===",
                earnings_event.to_prompt_text(),
            ]

        # Inject research signal — the fundamental context Claude needs for entry decisions
        if research_signal:
            conv = research_signal.get("conviction", 0)
            sentiment = research_signal.get("sentiment", "NEUTRAL")
            action = research_signal.get("recommended_action", "HOLD")
            sig_type = research_signal.get("signal_type", "FUNDAMENTAL")
            summary = str(research_signal.get("summary", "") or "")[:RESEARCH_SUMMARY_CHARS]
            key_points = research_signal.get("key_points") or []
            risk_factors = research_signal.get("risk_factors") or []
            lines += [
                "",
                "=== RESEARCH SIGNAL ===",
                f"Conviction: {conv:.0%}  |  Sentiment: {sentiment}  |  Recommended: {action}  |  Type: {sig_type}",
            ]
            age = _age_text(research_signal.get("ts"))
            catalyst = research_signal.get("catalyst_type")
            meta = []
            if age:
                meta.append(f"written {age} ago (news edge fades quickly: discount old news, and check whether "
                            f"the price has already moved)" if sig_type in ("NEWS_SENTIMENT", "BREAKING_NEWS")
                            else f"written {age} ago")
            if catalyst:
                meta.append(f"catalyst: {catalyst}")
            if meta:
                lines.append("Signal " + "; ".join(meta))
            if summary:
                lines.append(f"Summary: {summary}")
            if key_points:
                lines.append("Key points:")
                for pt in key_points[:3]:
                    lines.append(f"  • {pt}")
            if risk_factors:
                lines.append(f"Risk: {risk_factors[0]}")

        # Politician trades (delayed, weak) — context only
        lines += self._politician_prompt_lines(snapshot.symbol)

        lines.append("\nProvide your trade decision as JSON only.")
        prompt = "\n".join(lines)
        est_tokens = len(prompt) // 4
        if est_tokens > PROMPT_WARN_TOKENS:
            logger.warning("[%s] decision prompt is ~%d tokens (warn at %d): check the optional blocks", snapshot.symbol, est_tokens, PROMPT_WARN_TOKENS)
        return prompt

    def _parse_response(self, raw: str, symbol: str) -> TradeDecision:
        try:
            # Extract the first {...} block — handles preamble/postamble text and
            # any markdown fence variation Claude might produce despite instructions.
            match = re.search(r'\{.*\}', raw, re.DOTALL)
            if not match:
                raise json.JSONDecodeError("No JSON object found in response", raw, 0)
            data = json.loads(match.group())
            return TradeDecision(
                symbol=data.get("symbol", symbol),
                action=data.get("action", "HOLD"),
                confidence=float(data.get("confidence", 0.0)),
                rationale=data.get("rationale", "No rationale"),
                sector=data.get("sector", SECTOR_MAP.get(symbol, "GENERAL")),
                suggested_position_pct=float(data.get("suggested_position_pct", 0.05)),
                suggested_stop_loss_pct=float(data.get("suggested_stop_loss_pct", 0.05)),
                suggested_take_profit_pct=float(data.get("suggested_take_profit_pct", 0.10)),
                urgency=data.get("urgency", "LOW"),
            )
        except (json.JSONDecodeError, KeyError, ValueError) as e:
            logger.error("Failed to parse AI response for %s: %s", symbol, e)
            return TradeDecision.hold(symbol, "Failed to parse AI response")
