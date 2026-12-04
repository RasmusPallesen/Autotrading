"""
Tests for the unified Claude client (API / subscription CLI / hybrid).

The CLI is faked: no real `claude` process and no network is used. The output
shape used here (JSON with result / is_error / usage / api_error_status) was
verified against the real CLI.
"""

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from llm import client as llm_client
from llm.client import LLMClient, LLMError, resolve_backend


# ── fixtures / fakes ─────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith("LLM_BACKEND"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("LLM_CLI_CWD", str(tmp_path / "cwd"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-should-not-reach-cli")
    monkeypatch.setattr(llm_client, "_find_cli", lambda: "/fake/claude")
    llm_client._breaker.reset()
    yield
    llm_client._breaker.reset()


class FakeStore:
    def __init__(self):
        self.calls = []

    def log_api_usage(self, agent, model, usage):
        self.calls.append((agent, model, usage))


class FakeAPI:
    """Stands in for anthropic.Anthropic()."""

    def __init__(self, text=" api-text ", boom=None):
        self.calls = []
        self._text, self._boom = text, boom
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        if self._boom:
            raise self._boom
        return SimpleNamespace(
            content=[SimpleNamespace(text=self._text)],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5,
                                  cache_creation_input_tokens=1, cache_read_input_tokens=2),
        )


def cli_ok(result='{"x": 1}', **over):
    d = {
        "type": "result", "is_error": False, "result": result,
        "total_cost_usd": 0.0011, "api_error_status": None,
        "usage": {"input_tokens": 7, "output_tokens": 3,
                  "cache_creation_input_tokens": 100, "cache_read_input_tokens": 0},
    }
    d.update(over)
    return json.dumps(d)


def fake_run(monkeypatch, stdout="", returncode=0, stderr="", raises=None):
    seen = {"calls": 0, "cmd": None, "kwargs": None}

    def _run(cmd, **kwargs):
        seen["calls"] += 1
        seen["cmd"], seen["kwargs"] = cmd, kwargs
        if raises:
            raise raises
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    monkeypatch.setattr(llm_client.subprocess, "run", _run)
    return seen


def make(backend, store=None, api=None):
    c = LLMClient("trading", api_key="sk-test", default_model="claude-haiku-4-5-20251001",
                  trade_store=store, backend=backend)
    if api is not None:
        c._api_client = api
    return c


# ── backend resolution ───────────────────────────────────────────────────────

def test_default_backend_is_api():
    assert resolve_backend("trading") == "api"


def test_backend_precedence_and_aliases(monkeypatch):
    monkeypatch.setenv("LLM_BACKEND", "hybrid")
    assert resolve_backend("trading") == "hybrid"
    monkeypatch.setenv("LLM_BACKEND_TRADING", "cli")
    assert resolve_backend("trading") == "cli"
    assert resolve_backend("research") == "hybrid"
    monkeypatch.setenv("LLM_BACKEND_NEWS", "api")           # short alias for news_agent
    assert resolve_backend("news_agent") == "api"
    monkeypatch.setenv("LLM_BACKEND_NEWS_AGENT", "cli")     # exact name wins
    assert resolve_backend("news_agent") == "cli"


def test_invalid_backend_value_falls_back_to_api(monkeypatch):
    monkeypatch.setenv("LLM_BACKEND", "turbo")
    assert resolve_backend("trading") == "api"


# ── api backend ──────────────────────────────────────────────────────────────

def test_api_backend_behaves_like_before_and_logs_usage():
    store, api = FakeStore(), FakeAPI()
    res = make("api", store, api).complete("SYS", "USER", model="claude-x", max_tokens=256)
    assert res.text == "api-text" and res.backend == "api" and res.model == "claude-x"
    kw = api.calls[0]
    assert kw["model"] == "claude-x" and kw["max_tokens"] == 256
    assert kw["system"] == [{"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral"}}]
    assert kw["messages"] == [{"role": "user", "content": "USER"}]
    assert len(store.calls) == 1 and store.calls[0][:2] == ("trading", "claude-x")


def test_api_errors_become_llmerror():
    with pytest.raises(LLMError):
        make("api", None, FakeAPI(boom=RuntimeError("500"))).complete("s", "u")


def test_api_without_key_is_a_clear_error():
    c = LLMClient("trading", api_key="", default_model="m", backend="api")
    with pytest.raises(LLMError) as ei:
        c.complete("s", "u")
    assert ei.value.kind == "auth"


# ── cli backend: command line and environment ───────────────────────────────

def test_cli_never_uses_bare_and_strips_api_key(monkeypatch):
    seen = fake_run(monkeypatch, stdout=cli_ok())
    make("cli").complete("SYS PROMPT", "USER PROMPT", model="claude-haiku-4-5-20251001")
    cmd, kw = seen["cmd"], seen["kwargs"]
    assert "--bare" not in cmd, "--bare disables OAuth: it would bill the API instead of the subscription"
    assert cmd[:2] == ["/fake/claude", "-p"]
    assert cmd[cmd.index("--model") + 1] == "claude-haiku-4-5-20251001"   # full id, not the 'haiku' alias
    assert cmd[cmd.index("--system-prompt") + 1] == "SYS PROMPT"
    assert cmd[cmd.index("--tools") + 1] == ""                              # no tools
    assert "--no-session-persistence" in cmd and "--disable-slash-commands" in cmd
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert kw["input"] == "USER PROMPT"                                     # via stdin, not argv
    assert "ANTHROPIC_API_KEY" not in kw["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in kw["env"]
    assert kw["cwd"].endswith("cwd")


def test_cli_disables_extended_thinking_by_default(monkeypatch):
    """The API path never used thinking; on the CLI it cost ~600 hidden tokens and ~2x latency."""
    seen = fake_run(monkeypatch, stdout=cli_ok())
    make("cli").complete("s", "u")
    assert seen["kwargs"]["env"]["MAX_THINKING_TOKENS"] == "0"


def test_cli_thinking_budget_can_be_overridden(monkeypatch):
    monkeypatch.setenv("LLM_CLI_MAX_THINKING_TOKENS", "2000")
    seen = fake_run(monkeypatch, stdout=cli_ok())
    make("cli").complete("s", "u")
    assert seen["kwargs"]["env"]["MAX_THINKING_TOKENS"] == "2000"


def test_cli_success_logs_zero_cost_subscription_usage(monkeypatch):
    fake_run(monkeypatch, stdout=cli_ok(result="  hello  "))
    store = FakeStore()
    res = make("cli", store).complete("s", "u", model="claude-haiku-4-5-20251001")
    assert res.text == "hello" and res.backend == "cli"
    assert res.model == "sub:claude-haiku-4-5-20251001"
    assert res.usage["cache_creation_input_tokens"] == 100
    assert res.cost_usd == pytest.approx(0.0011)
    agent, model, usage = store.calls[0]
    assert (agent, model) == ("trading", "sub:claude-haiku-4-5-20251001")
    assert usage.input_tokens == 7 and usage.output_tokens == 3


def test_cli_tolerates_stray_output_lines(monkeypatch):
    fake_run(monkeypatch, stdout="hook said hi\n" + cli_ok(result="ok") + "\n")
    assert make("cli").complete("s", "u").text == "ok"


# ── cli failures ─────────────────────────────────────────────────────────────

def test_cli_mode_has_no_fallback_on_failure(monkeypatch):
    fake_run(monkeypatch, stdout=cli_ok(is_error=True, result="boom", api_error_status=500), returncode=1)
    api = FakeAPI()
    with pytest.raises(LLMError):
        make("cli", None, api).complete("s", "u")
    assert api.calls == []


def test_hybrid_falls_back_to_api_on_cli_failure(monkeypatch):
    fake_run(monkeypatch, stdout=cli_ok(is_error=True, result="weird", api_error_status=500), returncode=1)
    api, store = FakeAPI(), FakeStore()
    res = make("hybrid", store, api).complete("s", "u", model="claude-x")
    assert res.backend == "api" and res.text == "api-text"
    assert len(api.calls) == 1
    assert [c[1] for c in store.calls] == ["claude-x"]            # only the API call was billed/logged


def test_rate_limit_trips_cooldown_and_skips_cli_afterwards(monkeypatch):
    seen = fake_run(
        monkeypatch,
        stdout=cli_ok(is_error=True, result="Claude usage limit reached. Try again later.",
                      api_error_status=429),
        returncode=1,
    )
    api = FakeAPI()
    c = make("hybrid", None, api)
    assert c.complete("s", "u").backend == "api"
    assert seen["calls"] == 1
    assert llm_client._breaker.blocked()
    # Next calls go straight to the API: the CLI is not even started.
    assert c.complete("s", "u").backend == "api"
    assert c.complete("s", "u").backend == "api"
    assert seen["calls"] == 1 and len(api.calls) == 3


def test_rate_limit_detected_from_text_without_status(monkeypatch):
    fake_run(monkeypatch, stdout=cli_ok(is_error=True, result="You've hit your limit"), returncode=1)
    with pytest.raises(LLMError) as ei:
        make("cli").complete("s", "u")
    assert ei.value.kind == "rate_limit" and llm_client._breaker.blocked()


def test_auth_failure_trips_cooldown(monkeypatch):
    fake_run(monkeypatch, stdout=cli_ok(is_error=True, result="Not logged in · Please run /login",
                                        api_error_status=401), returncode=1)
    with pytest.raises(LLMError) as ei:
        make("cli").complete("s", "u")
    assert ei.value.kind == "auth" and llm_client._breaker.blocked()


def test_timeout_falls_back_and_pauses_cli(monkeypatch):
    seen = fake_run(monkeypatch, raises=subprocess.TimeoutExpired(cmd="claude", timeout=1))
    api = FakeAPI()
    c = make("hybrid", None, api)
    assert c.complete("s", "u").backend == "api"
    assert c.complete("s", "u").backend == "api"
    assert seen["calls"] == 1                                   # second call skipped the CLI


def test_custom_timeout_is_used_and_can_leave_the_shared_cooldown_alone(monkeypatch):
    seen = fake_run(monkeypatch, raises=subprocess.TimeoutExpired(cmd="claude", timeout=1))
    c = LLMClient("evaluator", default_model="m", backend="cli", cli_timeout=600, trip_on_timeout=False)
    with pytest.raises(LLMError) as ei:
        c.complete("s", "u")
    assert ei.value.kind == "timeout" and "600s" in str(ei.value)
    assert seen["kwargs"]["timeout"] == 600
    assert not llm_client._breaker.blocked()                    # the trading agents are not paused by this slow call


def test_default_timeout_still_trips_the_cooldown(monkeypatch):
    fake_run(monkeypatch, raises=subprocess.TimeoutExpired(cmd="claude", timeout=1))
    with pytest.raises(LLMError):
        make("cli").complete("s", "u")
    assert llm_client._breaker.blocked()


def test_cli_missing_binary_falls_back_in_hybrid(monkeypatch):
    monkeypatch.setattr(llm_client, "_find_cli", lambda: None)
    seen = fake_run(monkeypatch, stdout=cli_ok())
    assert make("hybrid", None, FakeAPI()).complete("s", "u").backend == "api"
    assert seen["calls"] == 0
    with pytest.raises(LLMError) as ei:
        make("cli").complete("s", "u")
    assert ei.value.kind in ("missing", "rate_limit")           # paused after the first miss


def test_unparseable_cli_output_is_an_error_and_hybrid_recovers(monkeypatch):
    fake_run(monkeypatch, stdout="not json at all", returncode=0)
    with pytest.raises(LLMError) as ei:
        make("cli").complete("s", "u")
    assert ei.value.kind == "bad_output"
    llm_client._breaker.reset()
    assert make("hybrid", None, FakeAPI()).complete("s", "u").backend == "api"


def test_empty_cli_result_is_an_error(monkeypatch):
    fake_run(monkeypatch, stdout=cli_ok(result="   "))
    with pytest.raises(LLMError) as ei:
        make("cli").complete("s", "u")
    assert ei.value.kind == "bad_output"


def test_cooldown_is_shared_through_the_file(monkeypatch):
    """A second process (fresh breaker state) must see the first one's cooldown."""
    fake_run(monkeypatch, stdout=cli_ok(is_error=True, result="usage limit reached", api_error_status=429),
             returncode=1)
    with pytest.raises(LLMError):
        make("cli").complete("s", "u")
    # Simulate another process: wipe in-memory state but keep the file.
    llm_client._breaker._until = 0.0
    llm_client._breaker._reason = ""
    llm_client._breaker._last_file_check = 0.0
    assert llm_client._breaker.blocked()


# ── integration with the decision engine ────────────────────────────────────

def _engine(llm):
    pytest.importorskip("anthropic")
    from agent.decision_engine import AIDecisionEngine
    import config as cfg
    eng = AIDecisionEngine(SimpleNamespace(api_key="x", model="claude-test", max_tokens=123),
                           risk_config=cfg.risk)
    eng.llm = llm
    eng._build_prompt = lambda *a, **k: "the prompt"
    return eng


def test_decision_engine_uses_the_client_and_parses_the_text():
    calls = {}

    class L:
        def complete(self, system, user, model=None, max_tokens=512):
            calls.update(system=system, user=user, model=model, max_tokens=max_tokens)
            return SimpleNamespace(text='{"action": "BUY", "confidence": 0.7, "rationale": "r"}')

    d = _engine(L()).decide(SimpleNamespace(symbol="AAA"), {}, None)
    assert d.action == "BUY" and d.symbol == "AAA"
    assert calls["user"] == "the prompt" and calls["model"] == "claude-test" and calls["max_tokens"] == 123
    assert "trading" in calls["system"].lower() or len(calls["system"]) > 50


def test_decision_engine_returns_hold_when_every_backend_fails():
    class L:
        def complete(self, *a, **k):
            raise LLMError("everything is down")

    d = _engine(L()).decide(SimpleNamespace(symbol="AAA"), {}, None)
    assert d.action == "HOLD" and "API error" in d.rationale


# ── cost logging ─────────────────────────────────────────────────────────────

def test_trade_store_logs_subscription_usage_at_zero_cost(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from storage import trade_store as ts
    monkeypatch.setattr(ts, "DB_PATH", tmp_path / "t.db")
    store = ts.TradeStore()
    usage = SimpleNamespace(input_tokens=1000, output_tokens=500,
                            cache_creation_input_tokens=0, cache_read_input_tokens=0)
    store.log_api_usage("research", "sub:claude-haiku-4-5-20251001", usage)
    store.log_api_usage("research", "claude-haiku-4-5-20251001", usage)
    rows = store._fetchall("SELECT model, input_tokens, cost_usd FROM api_usage ORDER BY id", ())
    assert rows[0]["model"].startswith("sub:") and rows[0]["input_tokens"] == 1000
    assert rows[0]["cost_usd"] == 0
    assert rows[1]["cost_usd"] == pytest.approx(1000 * 1e-6 + 500 * 5e-6)   # Haiku 4.5: $1 in / $5 out
    store.close()
