"""
Shared "may this agent spend an LLM call now?" check for the research and news agents (the trading agent has its own,
richer gate in main.py).

Two reasons to hold back:
  * the subscription CLI is paused. The client already keeps one circuit breaker for ALL agents on the host (a file in
    ~/.llm_cwd): the first usage-limit response pauses the CLI for 30 minutes for everybody, and a paused call fails at once
    without spending anything. What was missing was not calling at all, so no error line per article / per symbol;
  * the agent's daily token budget is used up (same mechanism and table as the trading agent).

Defaults add up to 2.0 M tokens a day (trading 1.2 M, research 0.5 M, news 0.3 M); change them per agent with
TRADING_DAILY_TOKEN_BUDGET, RESEARCH_DAILY_TOKEN_BUDGET and NEWS_DAILY_TOKEN_BUDGET.
"""

import logging
import time
from typing import Callable, Optional

from common.token_budget import TokenBudget, trade_store_counter

logger = logging.getLogger(__name__)

DEFAULTS = {"trading": 1_200_000, "research": 500_000, "news_agent": 300_000}
ENV = {"trading": "TRADING_DAILY_TOKEN_BUDGET", "research": "RESEARCH_DAILY_TOKEN_BUDGET", "news_agent": "NEWS_DAILY_TOKEN_BUDGET"}
LOG_EVERY = 600     # seconds between "paused" / "budget" lines per agent


def make_budget(agent: str, trade_store, soft: float = 1.0, hard: float = 1.0) -> TokenBudget:
    """Daily budget for an agent; background agents stop at 100 % (no priority tiers)."""
    import os
    budget = int(os.getenv(ENV[agent], str(DEFAULTS[agent])))
    return TokenBudget(trade_store_counter(trade_store, agent), budget=budget, soft=soft, hard=hard)


def cli_paused(agent: str) -> Optional[str]:
    """Reason the pure-subscription backend is paused for this agent; None when it can run (hybrid falls back to the API)."""
    from llm import cli_pause_reason, resolve_backend
    if resolve_backend(agent) != "cli":
        return None
    return cli_pause_reason()


def make_gate(agent: str, budget: Optional[TokenBudget] = None, clock: Callable[[], float] = time.time) -> Callable[[], bool]:
    """gate() -> True when a call may be made. Logs why not, at most every LOG_EVERY seconds."""
    last = {"t": -LOG_EVERY}

    def say(msg: str) -> None:
        if clock() - last["t"] >= LOG_EVERY:
            last["t"] = clock()
            logger.warning("[%s] %s", agent, msg)

    def gate() -> bool:
        reason = cli_paused(agent)
        if reason:
            say(f"LLM paused ({reason}) - skipping analyses until it resumes")
            return False
        if budget is not None and not budget.allows(False, agent):
            say(f"daily LLM budget used up ({budget.used():,} of {budget.budget:,} tokens) - skipping analyses until midnight ET")
            return False
        return True
    return gate
