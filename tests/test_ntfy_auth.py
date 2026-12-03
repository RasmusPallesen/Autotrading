import importlib
import os
import sys

import pytest


@pytest.fixture
def notifier(monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "t")
    import notifier as n
    return importlib.reload(n)


def _capture(monkeypatch, n):
    seen = {}

    class R:
        status_code = 200
        text = ""

    def post(url, data=None, headers=None, timeout=None):
        seen.update(url=url, headers=headers)
        return R()

    monkeypatch.setattr(n.requests, "post", post)
    return seen


def test_notifier_sends_bearer_token_when_configured(monkeypatch, notifier):
    monkeypatch.setenv("NTFY_TOKEN", "tk_abc")
    seen = _capture(monkeypatch, notifier)
    assert notifier._send("title", "msg") is True
    assert seen["headers"]["Authorization"] == "Bearer tk_abc"


def test_notifier_without_token_sends_no_auth_header(monkeypatch, notifier):
    monkeypatch.delenv("NTFY_TOKEN", raising=False)
    seen = _capture(monkeypatch, notifier)
    notifier._send("title", "msg")
    assert "Authorization" not in seen["headers"]


@pytest.mark.parametrize("mod", ["agent_controller", "agent_controller_linux"])
def test_controllers_build_auth_headers(monkeypatch, tmp_path, mod):
    monkeypatch.setenv("NTFY_CMD_TOPIC", "c")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    sys.modules.pop(mod, None)
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    m = importlib.import_module(mod)
    monkeypatch.setenv("NTFY_TOKEN", "tk_x")
    assert m._ntfy_headers({"Title": "t"}) == {"Title": "t", "Authorization": "Bearer tk_x"}
    monkeypatch.delenv("NTFY_TOKEN")
    assert m._ntfy_headers() == {}
