"""
One place for every Claude call in the app.

Backends
--------
api     The Anthropic API (pay per token). Exactly the previous behaviour,
        including prompt caching on the system block.
cli     The `claude` command-line tool in print mode (`claude -p`), which uses
        the Claude subscription the CLI is logged in with — no per-token charge.
hybrid  Try the CLI first; on any failure fall back to the API so a trading
        decision is never lost because the subscription hit a limit.

Choose per agent with env vars (default is `api`, so nothing changes until you
opt in):
    LLM_BACKEND=api|hybrid|cli                 (global default)
    LLM_BACKEND_TRADING / _RESEARCH / _NEWS_AGENT   (per-agent override)

Things this module deliberately gets right (verified against the real CLI):
  * `--bare` is NEVER passed. In bare mode the CLI reads only ANTHROPIC_API_KEY
    and never OAuth/keychain, i.e. it would silently bill the API instead of
    using the subscription.
  * ANTHROPIC_API_KEY is removed from the CLI subprocess environment. If it is
    set, the CLI authenticates with the key and you pay per token anyway.
  * The full model id (e.g. claude-haiku-4-5-20251001) is passed through; the
    alias `haiku` resolves to a newer, different model.
  * The CLI runs in an empty working directory with no tools, so it cannot pick
    up project files, CLAUDE.md or act on anything.

Limits worth knowing: a subscription has usage windows. A rate-limit/auth/
timeout failure trips a cooldown (shared between this app's processes through a
small file) during which hybrid mode goes straight to the API instead of
paying a failed CLI attempt on every call.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

logger = logging.getLogger(__name__)

BACKENDS = ("api", "hybrid", "cli")

CLI_TIMEOUT_SECONDS = int(os.getenv("LLM_CLI_TIMEOUT", "90"))
CLI_MAX_CONCURRENCY = max(1, int(os.getenv("LLM_CLI_CONCURRENCY", "2")))   # ~230 MB per process
CLI_COOLDOWN_SECONDS = int(os.getenv("LLM_CLI_COOLDOWN", "1800"))          # after a rate limit / auth failure
CLI_TIMEOUT_COOLDOWN_SECONDS = 300                                         # after a timeout
_MAX_SYSTEM_BYTES = 100_000                                                # stay far below the arg-length limit

_RATE_LIMIT_RE = re.compile(
    r"(usage|rate)[ _-]?limit|limit reached|hit your limit|too many requests|"
    r"quota|overloaded|capacity|try again (later|in)",
    re.IGNORECASE,
)
_AUTH_RE = re.compile(
    r"not logged in|please (log ?in|run /login)|invalid api key|unauthori[sz]ed|"
    r"authentication|oauth|credential|expired",
    re.IGNORECASE,
)


class LLMError(Exception):
    """Raised when a call fails on every backend that was tried."""

    def __init__(self, message: str, *, kind: str = "error"):
        super().__init__(message)
        self.kind = kind          # "rate_limit" | "auth" | "timeout" | "missing" | "bad_output" | "error"


@dataclass
class LLMResult:
    text: str
    backend: str                  # "api" | "cli"
    model: str                    # model id; prefixed "sub:" for subscription calls
    usage: dict = field(default_factory=dict)
    cost_usd: Optional[float] = None   # CLI-reported notional cost; None for API


def resolve_backend(agent: str) -> str:
    """Backend for an agent from env, defaulting to the safe, unchanged `api`."""
    a = agent.upper()
    candidates = [f"LLM_BACKEND_{a}", f"LLM_BACKEND_{a.removesuffix('_AGENT')}", "LLM_BACKEND"]
    for name in candidates:
        v = (os.getenv(name) or "").strip().lower()
        if not v:
            continue
        if v in BACKENDS:
            return v
        logger.warning("LLM: ignoring invalid %s=%r (use one of %s)", name, v, "|".join(BACKENDS))
    return "api"


# ── CLI cooldown (circuit breaker) ───────────────────────────────────────────

def _cwd() -> Path:
    return Path(os.getenv("LLM_CLI_CWD", str(Path.home() / ".llm_cwd")))


class _Breaker:
    """Process-wide cooldown, mirrored to a tiny file so all agents share it."""

    def __init__(self):
        self._lock = threading.Lock()
        self._until = 0.0
        self._reason = ""
        self._last_file_check = 0.0

    def _file(self) -> Path:
        return _cwd() / "cli_cooldown.json"

    def blocked(self) -> Optional[str]:
        now = time.time()
        with self._lock:
            if now - self._last_file_check >= 5:
                self._last_file_check = now
                try:
                    data = json.loads(self._file().read_text())
                    if float(data.get("until", 0)) > self._until:
                        self._until = float(data["until"])
                        self._reason = str(data.get("reason", ""))
                except Exception:
                    pass
            if now < self._until:
                return self._reason or "cooldown"
            return None

    def trip(self, reason: str, seconds: int) -> None:
        until = time.time() + seconds
        with self._lock:
            self._until = max(self._until, until)
            self._reason = reason
        try:
            f = self._file()
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({"until": until, "reason": reason}))
        except Exception:
            pass
        resumes = time.strftime("%H:%M:%S", time.localtime(until))
        logger.error("LLM CLI PAUSED until %s (%ds): %s - every agent on this host stops calling it; with `hybrid` the API is used meanwhile",
                     resumes, seconds, reason)

    def reset(self) -> None:
        with self._lock:
            self._until = 0.0
            self._reason = ""
            self._last_file_check = 0.0
        try:
            self._file().unlink()
        except Exception:
            pass


_breaker = _Breaker()
_cli_slots = threading.BoundedSemaphore(CLI_MAX_CONCURRENCY)


def _find_cli() -> Optional[str]:
    """Locate `claude`. systemd services get a minimal PATH, so also check usual install dirs."""
    explicit = os.getenv("LLM_CLI_PATH")
    if explicit:
        return explicit if os.access(explicit, os.X_OK) else None
    found = shutil.which("claude")
    if found:
        return found
    home = Path.home()
    for p in (home / ".local/bin/claude", home / ".claude/local/claude",
              Path("/usr/local/bin/claude"), Path("/usr/bin/claude")):
        if p.exists() and os.access(p, os.X_OK):
            return str(p)
    return None


# ── Client ───────────────────────────────────────────────────────────────────

def cli_pause_reason() -> Optional[str]:
    """Why the subscription CLI is currently paused (rate/usage limit, timeout, auth), or None. Shared between the app's processes."""
    return _breaker.blocked()


class LLMClient:
    """
    complete(system, user, model, max_tokens) -> LLMResult   (raises LLMError)

    Usage is logged here, once per successful call and before any parsing, so
    callers no longer call log_api_usage themselves.
    """

    def __init__(self, agent: str, api_key: str = "", default_model: str = "",
                 trade_store=None, backend: Optional[str] = None,
                 cli_timeout: Optional[int] = None, trip_on_timeout: bool = True):
        """cli_timeout: seconds one CLI call may take (default LLM_CLI_TIMEOUT, 90). trip_on_timeout=False
        keeps a slow, deliberately long call (the daily evaluation) from pausing the CLI for the trading
        agents, which share the cooldown."""
        self.agent = agent
        self.cli_timeout = int(cli_timeout or CLI_TIMEOUT_SECONDS)
        self.trip_on_timeout = trip_on_timeout
        self.api_key = api_key or ""
        self.default_model = default_model
        self._trade_store = trade_store
        self.backend = backend if backend in BACKENDS else resolve_backend(agent)
        self._api_client = None
        logger.info("LLM[%s]: backend=%s", agent, self.backend)

    # public ----------------------------------------------------------------

    def complete(self, system: str, user: str, model: Optional[str] = None,
                 max_tokens: int = 512) -> LLMResult:
        model = model or self.default_model
        if self.backend == "api":
            return self._complete_api(system, user, model, max_tokens)

        blocked = _breaker.blocked()
        if blocked:
            if self.backend == "hybrid":
                logger.debug("LLM[%s]: CLI paused (%s) — API", self.agent, blocked)
                return self._complete_api(system, user, model, max_tokens)
            # cli-only: no fallback exists, so fail fast instead of waiting on a CLI we know is blocked
            raise LLMError(f"CLI paused ({blocked})", kind="rate_limit")

        try:
            return self._complete_cli(system, user, model)
        except LLMError as e:
            if self.backend == "cli":
                raise
            logger.warning("LLM[%s]: CLI failed (%s: %s) — falling back to API", self.agent, e.kind, e)
            return self._complete_api(system, user, model, max_tokens)

    # api -------------------------------------------------------------------

    def _api(self):
        if self._api_client is None:
            if not self.api_key:
                raise LLMError("no ANTHROPIC_API_KEY configured for the API backend", kind="auth")
            import anthropic
            self._api_client = anthropic.Anthropic(api_key=self.api_key)
        return self._api_client

    def _complete_api(self, system: str, user: str, model: str, max_tokens: int) -> LLMResult:
        try:
            response = self._api().messages.create(
                model=model,
                max_tokens=max_tokens,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user}],
            )
            text = response.content[0].text.strip()
        except LLMError:
            raise
        except Exception as e:
            raise LLMError(f"API error: {e}", kind="error") from e

        self._log_usage(model, response.usage)
        u = response.usage
        return LLMResult(
            text=text, backend="api", model=model,
            usage={
                "input_tokens": getattr(u, "input_tokens", 0) or 0,
                "output_tokens": getattr(u, "output_tokens", 0) or 0,
                "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
                "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
            },
        )

    # cli -------------------------------------------------------------------

    def _complete_cli(self, system: str, user: str, model: str) -> LLMResult:
        binary = _find_cli()
        if not binary:
            _breaker.trip("claude CLI not found", CLI_COOLDOWN_SECONDS)
            raise LLMError("claude CLI not found (set LLM_CLI_PATH)", kind="missing")
        if len(system.encode("utf-8")) > _MAX_SYSTEM_BYTES:
            raise LLMError("system prompt too large for the CLI", kind="error")

        cwd = _cwd()
        try:
            cwd.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            raise LLMError(f"cannot create CLI working dir {cwd}: {e}", kind="error") from e

        # NOTE: never add --bare here (it disables OAuth, i.e. the subscription).
        cmd = [
            binary, "-p",
            "--output-format", "json",
            "--model", model,
            "--system-prompt", system,
            "--tools", "",
            "--no-session-persistence",
            "--disable-slash-commands",
        ]
        env = {k: v for k, v in os.environ.items()
               if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        # The CLI turns extended thinking on by default; the API path never used it.
        # Measured on a research-sized prompt: ~600 hidden output tokens and ~2x the
        # latency, all of it counting against the subscription limit. Off by default
        # for parity with the API path; override with LLM_CLI_MAX_THINKING_TOKENS.
        env["MAX_THINKING_TOKENS"] = os.getenv("LLM_CLI_MAX_THINKING_TOKENS", "0")

        if not _cli_slots.acquire(timeout=self.cli_timeout):
            raise LLMError("all CLI slots busy", kind="timeout")
        try:
            try:
                proc = subprocess.run(
                    cmd, input=user, capture_output=True, text=True,
                    timeout=self.cli_timeout, cwd=str(cwd), env=env,
                )
            except subprocess.TimeoutExpired as e:
                if self.trip_on_timeout:
                    _breaker.trip("CLI timeout", CLI_TIMEOUT_COOLDOWN_SECONDS)
                raise LLMError(f"CLI timed out after {self.cli_timeout}s", kind="timeout") from e
            except OSError as e:
                _breaker.trip("CLI could not start", CLI_COOLDOWN_SECONDS)
                raise LLMError(f"CLI could not start: {e}", kind="missing") from e
        finally:
            _cli_slots.release()

        data = self._parse_cli_output(proc.stdout)
        text_blob = " ".join(
            s for s in (str((data or {}).get("result", "")), proc.stderr or "") if s
        )

        failed = proc.returncode != 0 or data is None or bool(data.get("is_error"))
        if failed:
            status = (data or {}).get("api_error_status")
            if status in (429, 529) or _RATE_LIMIT_RE.search(text_blob):
                _breaker.trip("rate limit / usage limit", CLI_COOLDOWN_SECONDS)
                raise LLMError(f"CLI rate limited: {text_blob[:200]}", kind="rate_limit")
            if status in (401, 403) or _AUTH_RE.search(text_blob):
                _breaker.trip("CLI not authenticated", CLI_COOLDOWN_SECONDS)
                raise LLMError(f"CLI auth problem: {text_blob[:200]}", kind="auth")
            if data is None:
                raise LLMError(f"CLI output not parseable (rc={proc.returncode}): {(proc.stdout or '')[:160]}",
                               kind="bad_output")
            raise LLMError(f"CLI error (rc={proc.returncode}, status={status}): {text_blob[:200]}", kind="error")

        text = str(data.get("result", "")).strip()
        if not text:
            raise LLMError("CLI returned empty result", kind="bad_output")

        usage = data.get("usage") or {}
        norm = {
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "cache_creation_input_tokens": int(usage.get("cache_creation_input_tokens") or 0),
            "cache_read_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
        }
        logged_model = f"sub:{model}"
        self._log_usage(logged_model, SimpleNamespace(**norm))
        return LLMResult(
            text=text, backend="cli", model=logged_model, usage=norm,
            cost_usd=data.get("total_cost_usd"),
        )

    @staticmethod
    def _parse_cli_output(stdout: str) -> Optional[dict]:
        """The CLI prints one JSON object; tolerate stray lines (e.g. from hooks)."""
        s = (stdout or "").strip()
        if not s:
            return None
        try:
            d = json.loads(s)
            return d if isinstance(d, dict) else None
        except json.JSONDecodeError:
            pass
        for line in reversed(s.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    d = json.loads(line)
                    if isinstance(d, dict):
                        return d
                except json.JSONDecodeError:
                    continue
        return None

    # usage -----------------------------------------------------------------

    def _log_usage(self, model: str, usage) -> None:
        if not self._trade_store:
            return
        try:
            self._trade_store.log_api_usage(self.agent, model, usage)
        except Exception as e:
            logger.debug("LLM[%s]: usage logging failed: %s", self.agent, e)
