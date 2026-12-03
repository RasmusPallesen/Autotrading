"""
Read-only log viewer for the trading agents.

Serves a small web page (and a JSON / Server-Sent-Events API) under /logs/ that shows the
systemd journal of a FIXED set of units. It is meant to sit behind Caddy (HTTPS + basic auth) on
the same host name as ntfy:  https://ntfy.hookup.dk/logs/

Design rules
  - stdlib only (no new dependencies), binds to 127.0.0.1 only
  - read-only: the only subprocesses are `journalctl` and `systemctl show`, always with a list
    of arguments and a unit taken from the whitelist below (never from user input)
  - secrets are redacted from every line before it leaves the process
  - log lines are rendered by the page with textContent, never as HTML (logs contain news
    headlines written by third parties)
"""

import json
import os
import re
import select
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = "/logs"
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES = {"": "index.html", "index.html": "index.html", "app.js": "app.js", "style.css": "style.css"}
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8"}

# key -> (systemd unit, label). Anything not listed here can never be read.
UNITS = {
    "live":       ("trading-live",       "Live trading"),
    "research":   ("trading-research",   "Research"),
    "news":       ("trading-news",       "News"),
    "controller": ("trading-controller", "Controller"),
    "paper":      ("trading-paper",      "Paper"),
}
SINCE = {"15m": "-15min", "1h": "-1h", "6h": "-6h", "24h": "-24h", "3d": "-3d"}
MAX_LINES = 3000
SCAN_LINES = 6000          # how far back a filtered query looks
MAX_STREAMS = 4
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
LEVEL_RANK = {name: i for i, name in enumerate(LEVELS)}
LEVEL_RE = re.compile(r"\b(DEBUG|INFO|WARNING|ERROR|CRITICAL)\b")

# ── redaction ─────────────────────────────────────────────────────────────────
_REDACTIONS = [
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"), "sk-ant-[redacted]"),
    (re.compile(r"\btk_[A-Za-z0-9]{8,}"), "tk_[redacted]"),
    (re.compile(r"\b(?:PK|AK|CK)[A-Z0-9]{16,}\b"), "[redacted-key]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}"), "Bearer [redacted]"),
    (re.compile(r"(?i)(postgres(?:ql)?://[^:/\s]+:)[^@\s]+(@)"), r"\1[redacted]\2"),
    (re.compile(r"(?i)\b(api[_-]?key|secret[_-]?key|secret|token|password|passwd)(\s*[=:]\s*)[^\s,;'\"]{6,}"),
     r"\1\2[redacted]"),
]


def redact(text: str) -> str:
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return text


def line_level(msg: str) -> str:
    m = LEVEL_RE.search(msg[:120])
    return m.group(1) if m else "INFO"


def make_entry(ts_us, msg) -> dict:
    """One journal record -> {ts, level, msg} (msg redacted)."""
    if isinstance(msg, list):                      # journald encodes non-UTF-8 messages as byte arrays
        msg = bytes(msg).decode("utf-8", "replace")
    msg = redact(str(msg or "").rstrip("\n"))
    ts = datetime.fromtimestamp(int(ts_us) / 1_000_000, tz=timezone.utc).isoformat(timespec="milliseconds")
    return {"ts": ts, "level": line_level(msg), "msg": msg}


def parse_journal_json(line: str):
    try:
        rec = json.loads(line)
        return make_entry(rec["__REALTIME_TIMESTAMP"], rec.get("MESSAGE", ""))
    except Exception:
        return None


def passes(entry: dict, min_level: str, query: str) -> bool:
    if LEVEL_RANK.get(entry["level"], 1) < LEVEL_RANK.get(min_level, 0):
        return False
    if not query:
        return True
    text = entry["msg"].lower()
    return any(term in text for term in query.split("|") if term)     # "buy|sell" = either word


# ── journal access ────────────────────────────────────────────────────────────
class JournalSource:
    """Reads the systemd journal. Replaceable (tests, demo mode)."""

    def tail(self, unit: str, count: int, since: str):
        cmd = ["journalctl", "-u", unit, "-o", "json", "--no-pager", "-n", str(count)]
        if since:
            cmd += ["--since", since]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
        return [e for e in map(parse_journal_json, out.splitlines()) if e]

    def follow(self, unit: str):
        proc = subprocess.Popen(["journalctl", "-u", unit, "-o", "json", "--no-pager", "-f", "-n", "0"],
                                stdout=subprocess.PIPE, text=True, bufsize=1)
        try:
            while True:
                ready, _, _ = select.select([proc.stdout], [], [], 15)
                if not ready:
                    yield None                      # keep-alive tick
                    continue
                line = proc.stdout.readline()
                if not line:
                    return
                entry = parse_journal_json(line)
                if entry:
                    yield entry
        finally:
            proc.terminate()

    def status(self, unit: str) -> dict:
        try:
            out = subprocess.run(
                ["systemctl", "show", unit, "-p", "ActiveState", "-p", "SubState", "-p", "ActiveEnterTimestamp"],
                capture_output=True, text=True, timeout=10).stdout
        except Exception:
            return {"active": "unknown"}
        kv = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
        return {"active": kv.get("ActiveState", "unknown"), "sub": kv.get("SubState", ""),
                "since": kv.get("ActiveEnterTimestamp", "")}

    def count_levels(self, unit: str, since: str) -> dict:
        counts = {"WARNING": 0, "ERROR": 0}
        proc = subprocess.Popen(["journalctl", "-u", unit, "-o", "cat", "--no-pager", "--since", since],
                                stdout=subprocess.PIPE, text=True, errors="replace")
        try:
            for line in proc.stdout:
                lvl = line_level(line)
                if lvl in ("ERROR", "CRITICAL"):
                    counts["ERROR"] += 1
                elif lvl == "WARNING":
                    counts["WARNING"] += 1
        finally:
            proc.terminate()
        return counts


class DemoSource:
    """Fake data for `LOGVIEWER_DEMO=1` (design preview without a journal)."""

    SAMPLE = [
        ("INFO", "main", "--- [SWEEP] Full symbol sweep ---"),
        ("INFO", "main", "[NEWS HOT] NVO - BULLISH conv=76% type=FUNDAMENTAL - triggering immediate eval"),
        ("WARNING", "execution.alpaca_executor", "BUY NVO skipped - bracket qty=0 at price=$41.80 (notional=$17.14); account too small for one share."),
        ("INFO", "main", "[HOT PATH] PLUG triggered fast eval (close=1.31)"),
        ("INFO", "main", "[PLUG] DRONE BUY (conf=0.77, urgency=MEDIUM): price above VWAP, daily trend up"),
        ("INFO", "execution.alpaca_executor", "BUY PLUG | notional=$10.47 | order_id=5f2c | paper=False"),
        ("INFO", "main", "[UMAC] BUY skipped - already +10.8% on the day (chase guard, limit 8%)"),
        ("ERROR", "alpaca.data.live.websocket", "error: invalid syntax (400)"),
        ("INFO", "main", "Protective stops placed: [{'symbol': 'PLUG', 'stop': 1.13}]"),
    ]

    def __init__(self):
        self._n = 0

    def _make(self, i):
        lvl, mod, msg = self.SAMPLE[i % len(self.SAMPLE)]
        ts = time.time() - (400 - i) * 37
        stamp = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]
        return make_entry(int(ts * 1e6), f"{stamp}  {lvl:<8} {mod:<10} {msg}")

    def tail(self, unit, count, since):
        return [self._make(i) for i in range(max(0, 400 - count), 400)]

    def follow(self, unit):
        while True:
            time.sleep(2)
            self._n += 1
            yield make_entry(int(time.time() * 1e6),
                             f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S,000')}  INFO     main       live tick {self._n}")

    def status(self, unit):
        return {"active": "active" if unit != "trading-paper" else "inactive", "sub": "running",
                "since": "Thu 2026-12-03 09:00:02 EST"}

    def count_levels(self, unit, since):
        return {"WARNING": 14, "ERROR": 2}


# ── HTTP ──────────────────────────────────────────────────────────────────────
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
}


def clamp_int(value, default, low, high):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


class Handler(BaseHTTPRequestHandler):
    source = JournalSource()
    streams = 0
    streams_lock = threading.Lock()
    _counts_cache: dict = {}
    server_version = "logviewer"
    sys_version = ""

    def log_message(self, fmt, *args):      # keep the journal of this service quiet
        pass

    # helpers
    def _send(self, status, body: bytes, ctype: str, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in {**SECURITY_HEADERS, **(extra or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=200):
        self._send(status, json.dumps(obj).encode(), "application/json")

    def _unit(self, q):
        key = (q.get("unit") or [""])[0]
        if key not in UNITS:
            self._json({"error": "unknown unit"}, 400)
            return None
        return key, UNITS[key][0]

    def do_GET(self):
        url = urlparse(self.path)
        path, q = url.path, parse_qs(url.query)
        if path == BASE:
            self._send(301, b"", "text/plain", {"Location": BASE + "/"})
            return
        if not path.startswith(BASE + "/"):
            self._json({"error": "not found"}, 404)
            return
        rel = path[len(BASE) + 1:]
        if rel in STATIC_FILES:
            f = STATIC_DIR / STATIC_FILES[rel]
            self._send(200, f.read_bytes(), CONTENT_TYPES[f.suffix])
        elif rel == "healthz":
            self._json({"ok": True})
        elif rel == "api/units":
            self._api_units()
        elif rel == "api/lines":
            self._api_lines(q)
        elif rel == "api/stream":
            self._api_stream(q)
        else:
            self._json({"error": "not found"}, 404)

    # API
    def _api_units(self):
        out = []
        now = time.time()
        for key, (unit, label) in UNITS.items():
            st = self.source.status(unit)
            cached = self._counts_cache.get(key)
            if not cached or now - cached[0] > 60:
                try:
                    cached = (now, self.source.count_levels(unit, "-24h"))
                except Exception:
                    cached = (now, {"WARNING": 0, "ERROR": 0})
                self._counts_cache[key] = cached
            out.append({"key": key, "label": label, "unit": unit, **st, "last24h": cached[1]})
        self._json({"units": out, "now": datetime.now(timezone.utc).isoformat(timespec="seconds")})

    def _api_lines(self, q):
        sel = self._unit(q)
        if not sel:
            return
        _, unit = sel
        count = clamp_int((q.get("lines") or [None])[0], 500, 1, MAX_LINES)
        since = SINCE.get((q.get("since") or [""])[0], "")
        level = (q.get("level") or ["DEBUG"])[0].upper()
        level = level if level in LEVEL_RANK else "DEBUG"
        query = (q.get("q") or [""])[0].strip().lower()[:100]
        filtered = level != "DEBUG" or bool(query)
        fetch = SCAN_LINES if filtered else count
        try:
            entries = self.source.tail(unit, fetch, since)
        except Exception as e:
            self._json({"error": f"could not read the journal: {type(e).__name__}"}, 502)
            return
        entries = [e for e in entries if passes(e, level, query)][-count:]
        self._json({"unit": unit, "count": len(entries), "lines": entries})

    def _api_stream(self, q):
        sel = self._unit(q)
        if not sel:
            return
        _, unit = sel
        level = (q.get("level") or ["DEBUG"])[0].upper()
        level = level if level in LEVEL_RANK else "DEBUG"
        query = (q.get("q") or [""])[0].strip().lower()[:100]
        cls = type(self)
        with cls.streams_lock:
            if cls.streams >= MAX_STREAMS:
                self._json({"error": "too many live streams"}, 429)
                return
            cls.streams += 1
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            for k, v in {**SECURITY_HEADERS, "X-Accel-Buffering": "no"}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            for entry in self.source.follow(unit):
                if entry is None:
                    self.wfile.write(b": keepalive\n\n")
                elif passes(entry, level, query):
                    self.wfile.write(b"data: " + json.dumps(entry).encode() + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with cls.streams_lock:
                cls.streams -= 1


def make_server(host="127.0.0.1", port=8765, source=None) -> ThreadingHTTPServer:
    Handler.source = source or (DemoSource() if os.getenv("LOGVIEWER_DEMO") == "1" else JournalSource())
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def main():
    host = os.getenv("LOGVIEWER_HOST", "127.0.0.1")
    port = int(os.getenv("LOGVIEWER_PORT", "8765"))
    server = make_server(host, port)
    print(f"logviewer on http://{host}:{port}{BASE}/", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
