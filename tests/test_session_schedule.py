"""Session hours (DST-aware), the session guard and the schedule installer."""
import os
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")

import pytest

main = pytest.importorskip("main")
SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "install_live_schedule.sh"


def at(monkeypatch, iso):
    fixed = datetime.fromisoformat(iso).replace(tzinfo=ZoneInfo("America/New_York"))
    monkeypatch.setattr(main, "_now_et", lambda: fixed)


# ── sessions follow US/Eastern in winter and summer ──────────────────────────

@pytest.mark.parametrize("iso,pre,reg,post", [
    ("2026-12-03T03:59:00", False, False, False),
    ("2026-12-03T04:00:00", True,  False, False),
    ("2026-12-03T09:29:00", True,  False, False),
    ("2026-12-03T09:30:00", False, True,  False),
    ("2026-12-03T15:59:00", False, True,  False),   # was classed as post-market in winter before the fix
    ("2026-12-03T16:00:00", False, False, True),
    ("2026-12-03T19:59:00", False, False, True),
    ("2026-12-03T20:00:00", False, False, False),
    ("2026-07-01T09:30:00", False, True,  False),   # summer unchanged
    ("2026-12-05T11:00:00", False, False, False),   # Saturday
])
def test_sessions(monkeypatch, iso, pre, reg, post):
    at(monkeypatch, iso)
    assert (main.is_pre_market(), main.is_market_open(), main.is_post_market()) == (pre, reg, post)
    assert main.is_extended_hours() == (pre or post)
    assert main.is_trading_hours() == (pre or reg or post)


# ── session window (Alpaca clock) ────────────────────────────────────────────

NOW = datetime(2026, 12, 3, 14, 0, tzinfo=timezone.utc)


def clock(is_open, opens_in_minutes):
    return SimpleNamespace(is_open=is_open, timestamp=NOW, next_open=NOW + timedelta(minutes=opens_in_minutes))


def test_window_open_while_market_is_open():
    assert main.session_window_open(clock(True, 1400)) is True


@pytest.mark.parametrize("minutes,expected", [(30, True), (29, True), (31, False), (600, False), (3900, False)])
def test_window_opens_30_minutes_before_the_bell(minutes, expected):
    assert main.session_window_open(clock(False, minutes)) is expected


def test_unreadable_clock_never_stops_the_agent():
    class Fetcher:
        def get_clock(self):
            raise RuntimeError("api down")
    assert main.check_session_window(Fetcher()) is None


def test_guard_only_when_enabled(monkeypatch):
    monkeypatch.delenv("TRADING_SESSION_ONLY", raising=False)
    assert main.session_guard_enabled() is False
    monkeypatch.setenv("TRADING_SESSION_ONLY", "1")
    assert main.session_guard_enabled() is True
    monkeypatch.setenv("TRADING_SESSION_ONLY", "0")
    assert main.session_guard_enabled() is False


# ── installer ────────────────────────────────────────────────────────────────

def run(tmp_path, *args, analyze_ok=True):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "calls.log"
    sc = bin_dir / "systemctl"
    sc.write_text(f"#!/bin/bash\necho \"$@\" >> {calls}\nexit 0\n")
    an = bin_dir / "analyze"
    an.write_text(f"#!/bin/bash\nexit {0 if analyze_ok else 1}\n")
    for f in (sc, an):
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    units = tmp_path / "units"
    units.mkdir(exist_ok=True)
    (units / "trading-live.service").write_text("[Service]\n")
    env = dict(os.environ, UNIT_DIR=str(units), SYSTEMCTL=str(sc), SYSTEMD_ANALYZE=str(an), ALLOW_NON_ROOT="1")
    out = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)
    return out, units, (calls.read_text() if calls.exists() else "")


def test_enable_writes_units_dropin_and_enables_timers(tmp_path):
    out, units, calls = run(tmp_path, "--enable")
    assert out.returncode == 0, out.stderr
    assert "OnCalendar=Mon..Fri 09:00 America/New_York" in (units / "trading-live-start.timer").read_text()
    assert "OnCalendar=Mon..Fri 16:10 America/New_York" in (units / "trading-live-stop.timer").read_text()
    assert "TRADING_SESSION_ONLY=1" in (units / "trading-live.service.d" / "session.conf").read_text()
    assert "enable --now trading-live-start.timer trading-live-stop.timer" in calls
    # never starts or stops the agent itself
    assert "start trading-live\n" not in calls and "stop trading-live\n" not in calls


def test_enable_is_idempotent(tmp_path):
    run(tmp_path, "--enable")
    out, units, _ = run(tmp_path, "--enable")
    assert out.returncode == 0


def test_enable_refuses_when_systemd_lacks_timezone_support(tmp_path):
    out, units, _ = run(tmp_path, "--enable", analyze_ok=False)
    assert out.returncode != 0 and "time-zone" in out.stderr
    assert not (units / "trading-live-start.timer").exists()


def test_disable_removes_everything(tmp_path):
    run(tmp_path, "--enable")
    out, units, calls = run(tmp_path, "--disable")
    assert out.returncode == 0
    assert not (units / "trading-live-start.timer").exists()
    assert not (units / "trading-live.service.d").exists()
    assert (units / "trading-live.service").exists()


def test_requires_an_action(tmp_path):
    out, _, _ = run(tmp_path)
    assert out.returncode != 0
