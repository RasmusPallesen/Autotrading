"""Read-only log viewer: whitelist, redaction, filtering, SSE, safe static serving."""
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from logviewer import server as lv


def entry(level="INFO", msg="hello", ts="2026-12-03T10:00:00.000+00:00"):
    return {"ts": ts, "level": level, "msg": f"2026-12-03 10:00:00,000  {level:<8} main  {msg}"}


class FakeSource:
    def __init__(self, entries=None):
        self.entries = entries or []
        self.calls = []

    def tail(self, unit, count, since):
        self.calls.append((unit, count, since))
        return list(self.entries)[-count:]

    def follow(self, unit):
        yield entry(msg="first live line")
        yield None
        yield entry("ERROR", "second live line")

    def status(self, unit):
        return {"active": "active", "sub": "running", "since": "now"}

    def count_levels(self, unit, since):
        return {"WARNING": 3, "ERROR": 1}


@pytest.fixture
def api():
    src = FakeSource([entry(msg=f"line {i}") for i in range(10)])
    lv.Handler._counts_cache = {}
    server = lv.make_server("127.0.0.1", 0, source=src)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield base, src
    server.shutdown()


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


# ── redaction / parsing ──────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,must_not_contain", [
    ("key sk-ant-api03-ABCDEFGH12345678", "ABCDEFGH12345678"),
    ("token tk_abcdef1234567890", "abcdef1234567890"),
    ("Authorization: Bearer abc.def.ghi-123456", "abc.def.ghi-123456"),
    ("postgresql://user:SuperSecret99@host:5432/db", "SuperSecret99"),
    ("ALPACA key PKABCDEFGHIJKLMNOP1234", "PKABCDEFGHIJKLMNOP1234"),
    ("password=hunter2hunter2", "hunter2hunter2"),
    ("api_key: abcdef123456", "abcdef123456"),
])
def test_secrets_are_redacted(raw, must_not_contain):
    out = lv.redact(raw)
    assert must_not_contain not in out and "redacted" in out


def test_normal_text_is_untouched():
    msg = "[NEWS HOT] NVO - BULLISH conv=76% type=FUNDAMENTAL"
    assert lv.redact(msg) == msg


def test_make_entry_decodes_byte_arrays_and_levels():
    e = lv.make_entry(1_764_756_000_000_000, list("2026-12-03 10:00:00,000  ERROR  main  boom".encode()))
    assert e["level"] == "ERROR" and e["msg"].endswith("boom")
    assert e["ts"] == "2025-12-03T10:00:00.000+00:00"


def test_passes_level_and_or_query():
    e = entry("WARNING", "BUY skipped")
    assert lv.passes(e, "WARNING", "") and not lv.passes(entry("INFO"), "WARNING", "")
    assert lv.passes(e, "DEBUG", "sell|buy") and not lv.passes(e, "DEBUG", "sell|hold")


# ── API ──────────────────────────────────────────────────────────────────────

def test_units_endpoint_lists_the_whitelist(api):
    base, _ = api
    status, _, body = get(base + "/logs/api/units")
    data = json.loads(body)
    assert status == 200 and {u["key"] for u in data["units"]} == set(lv.UNITS)
    assert data["units"][0]["last24h"] == {"WARNING": 3, "ERROR": 1}


def test_unknown_unit_is_rejected_and_never_reaches_the_journal(api):
    base, src = api
    for bad in ("sshd", "../../etc", "live;id", ""):
        status, _, _ = get(base + f"/logs/api/lines?unit={urllib.request.quote(bad)}")
        assert status == 400
    assert src.calls == []


def test_lines_clamped_and_filtered(api):
    base, src = api
    status, _, body = get(base + "/logs/api/lines?unit=live&lines=999999&since=evil")
    assert status == 200 and src.calls[-1] == ("trading-live", lv.MAX_LINES, "")
    status, _, body = get(base + "/logs/api/lines?unit=live&lines=3&q=LINE%209")
    data = json.loads(body)
    assert [l["msg"].endswith("line 9") for l in data["lines"]] == [True]
    assert src.calls[-1][1] == lv.SCAN_LINES          # filtered queries look further back


def test_since_is_mapped_not_passed_through(api):
    base, src = api
    get(base + "/logs/api/lines?unit=news&since=1h")
    assert src.calls[-1] == ("trading-news", 500, "-1h")


def test_stream_sends_matching_events_and_keepalive(api):
    base, _ = api
    with urllib.request.urlopen(base + "/logs/api/stream?unit=live&level=ERROR", timeout=5) as r:
        assert r.headers["Content-Type"].startswith("text/event-stream")
        text = r.read().decode()
    assert "second live line" in text and "first live line" not in text and ": keepalive" in text


def test_journal_errors_become_502_without_details(api):
    base, src = api

    def boom(*a):
        raise RuntimeError("secret path /var/log/x")
    src.tail = boom
    status, _, body = get(base + "/logs/api/lines?unit=live")
    assert status == 502 and b"secret path" not in body


# ── static + headers ─────────────────────────────────────────────────────────

def test_static_files_served_with_security_headers(api):
    base, _ = api
    status, headers, body = get(base + "/logs/")
    assert status == 200 and b"<title>Agent logs" in body
    assert "default-src 'self'" in headers["Content-Security-Policy"] and headers["Cache-Control"] == "no-store"
    assert get(base + "/logs/app.js")[0] == 200 and get(base + "/logs/style.css")[0] == 200


@pytest.mark.parametrize("path", ["/logs/../server.py", "/logs/..%2fserver.py", "/logs/static/app.js", "/logs/server.py",
                                  "/server.py", "/"])
def test_only_allow_listed_files_are_served(api, path):
    base, _ = api
    status, _, body = get(base + path)
    assert status in (404, 400) and b"import json" not in body


def test_bare_logs_redirects_to_slash(api):
    base, _ = api

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    with pytest.raises(urllib.error.HTTPError) as e:
        opener.open(base + "/logs", timeout=5)
    assert e.value.code == 301 and e.value.headers["Location"] == "/logs/"


def test_page_never_injects_log_text_as_html():
    js = (Path(lv.STATIC_DIR) / "app.js").read_text()
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js and "document.write" not in js
    assert "<script>" not in (Path(lv.STATIC_DIR) / "index.html").read_text().split("</head>")[1].replace('<script src="app.js"></script>', "")
