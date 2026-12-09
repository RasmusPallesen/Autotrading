"""External performance page: return maths, privacy of data.json, installer."""
import json
import math
import os
import stat
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from trader_site import build_data as bd

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "install_trader_site.sh"
D = lambda n: date(2026, 1, n)


# ── maths ────────────────────────────────────────────────────────────────────

def test_et_date_is_right_for_midnight_utc_and_midnight_eastern():
    for ts in (datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc), datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc)):
        assert bd.et_date(ts.timestamp()) == date(2026, 12, 3)


def test_deposits_are_not_performance():
    dates = [D(1), D(2), D(3), D(4)]
    equity = [100.0, 110.0, 210.0, 231.0]          # +10%, then a 100 deposit and nothing, then +10%
    d, idx, rets = bd.twr_series(dates, equity, [0, 0, 100.0, 0])
    assert rets[1] == pytest.approx(0.10) and rets[2] == pytest.approx(0.0) and rets[3] == pytest.approx(0.10)
    assert idx[-1] == pytest.approx(121.0)


def test_withdrawal_is_not_a_loss():
    d, idx, rets = bd.twr_series([D(1), D(2)], [200.0, 110.0], [0, -100.0])
    assert rets[1] == pytest.approx(0.05)


def test_leading_zero_equity_days_are_dropped():
    d, idx, rets = bd.twr_series([D(1), D(2), D(3)], [0.0, 100.0, 105.0], [0, 100.0, 0])
    assert d == [D(2), D(3)] and idx == [100.0, pytest.approx(105.0)]


def test_empty_history():
    assert bd.twr_series([D(1)], [None], [0]) == ([], [], [])


def test_transfer_flows_ignore_dividends_and_fees():
    flows = bd.transfer_flows({"CSD": [0, 50.0], "DIV": [1.0, 1.0], "FEE": [-1, -1], "CSW": [0, -10.0]}, 2)
    assert flows == [0.0, 40.0]


def test_max_drawdown():
    assert bd.max_drawdown([100, 120, 90, 130]) == pytest.approx(-0.25)
    assert bd.max_drawdown([100, 101, 102]) == 0.0


def test_benchmark_rebased_and_forward_filled():
    out = bd.rebase([D(1), D(3)], [50.0, 55.0], [D(1), D(2), D(3)])
    assert out == [100.0, 100.0, 110.0]
    assert bd.rebase([], [], [D(1)]) == [None]


def test_monthly_returns_compound():
    dates = [date(2026, 1, 30), date(2026, 2, 2), date(2026, 2, 3), date(2026, 3, 2)]
    m = bd.monthly_returns(dates, [0, 0.10, 0.10, -0.05])
    assert m["2026"]["2"] == pytest.approx(1.1 * 1.1 - 1) and m["2026"]["3"] == pytest.approx(-0.05)
    assert m["2026"]["year"] == pytest.approx(1.21 * 0.95 - 1)


def test_stats_hide_volatility_on_short_history_and_compute_ytd():
    dates = [date(2025, 12, 30), date(2026, 1, 2), date(2026, 1, 5)]
    _, idx, rets = bd.twr_series(dates, [100.0, 110.0, 99.0], [0, 0, 0])
    s = bd.compute_stats(dates, idx, rets)
    assert "volatility_annualised" not in s
    assert s["ytd_return"] == pytest.approx(-0.01)           # vs the last close of the previous year
    assert s["days"] == 3 and s["worst_day"] == pytest.approx(-0.10)


def test_quality_notes():
    assert any("Short track record" in n for n in bd.quality_notes(30, True, True))
    assert bd.quality_notes(200, True, True) == []
    assert any("Cash-flow" in n for n in bd.quality_notes(200, False, True))


# ── payload privacy ──────────────────────────────────────────────────────────

def test_demo_payload_is_labelled_and_contains_only_aggregates(tmp_path):
    dates, eq, flows, spy, activity = bd.demo_inputs(60)
    p = bd.build_payload(dates, eq, flows, dates, spy, activity, {"max_open_positions": 5}, demo=True)
    assert p["demo"] is True
    assert set(p) <= {"generated_at", "demo", "series", "stats", "monthly", "activity", "risk", "quality", "benchmark_name"}
    assert "equity" not in p                                   # absolute account size is opt-in
    assert set(p["series"][0]) == {"d", "p", "b"}
    text = json.dumps(p).lower()
    for forbidden in ("symbol", "qty", "api_key", "secret", "token", "password", "account_number"):
        assert forbidden not in text


def test_equity_only_when_explicitly_enabled():
    dates, eq, flows, spy, activity = bd.demo_inputs(30)
    p = bd.build_payload(dates, eq, flows, dates, spy, activity, {}, show_equity=True)
    assert p["equity"] == round(eq[-1], 2)


def test_atomic_write(tmp_path):
    out = tmp_path / "sub" / "data.json"
    bd.write_atomic(out, {"a": 1})
    assert json.loads(out.read_text()) == {"a": 1} and not list(out.parent.glob("*.tmp"))


def test_demo_cli(tmp_path):
    out = tmp_path / "d.json"
    bd.main(["--demo", "--out", str(out)])
    assert json.loads(out.read_text())["demo"] is True


def test_static_page_has_no_inline_script_and_text_only_rendering():
    root = Path(__file__).resolve().parent.parent / "trader_site" / "static"
    html, js = (root / "index.html").read_text(), (root / "app.js").read_text()
    assert "innerHTML" not in js and "<script>" not in html and "onclick" not in html
    assert not (root / "data.json").exists()                    # never ship demo data


# ── installer ────────────────────────────────────────────────────────────────

def setup(tmp_path, caddy_valid=True):
    bins = tmp_path / "bin"; bins.mkdir(exist_ok=True)
    for sub in ("caddy_dir", "units", "site", "proj/trader_site/static"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    (tmp_path / "caddy_dir" / "Caddyfile").write_text("hookup.dk {\n    file_server\n}\n")
    (tmp_path / "proj" / "trader_site" / "static" / "index.html").write_text("<html></html>")
    (tmp_path / "env").write_text("export X=1\n")
    calls = tmp_path / "calls.log"
    stubs = {
        "systemctl": f"#!/bin/bash\necho \"$@\" >> {calls}\nexit 0\n",
        "caddy": ("#!/bin/bash\nif [ \"$1\" = hash-password ]; then echo '$2a$14$STUB'; exit 0; fi\n"
                  f"if [ \"$1\" = validate ]; then exit {0 if caddy_valid else 1}; fi\nexit 0\n"),
        "curl": "#!/bin/bash\nexit 0\n", "chown": "#!/bin/bash\nexit 0\n",
    }
    for n, body in stubs.items():
        f = bins / n; f.write_text(body); f.chmod(f.stat().st_mode | stat.S_IEXEC)
    env = dict(os.environ, PATH=f"{bins}:{os.environ['PATH']}", ALLOW_NON_ROOT="1", PROJECT_DIR=str(tmp_path / "proj"),
               ENV_FILE=str(tmp_path / "env"), UNIT_DIR=str(tmp_path / "units"), CADDY_DIR=str(tmp_path / "caddy_dir"),
               SITE_DIR=str(tmp_path / "site"), SYSTEMCTL=str(bins / "systemctl"), LOG_PASSWORD_HASH="$2a$14$PRESET", EVAL_PASSWORD_HASH="$2a$14$EVALHASH")
    return env, calls


def run(env, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)


def test_must_choose_private_or_public(tmp_path):
    env, _ = setup(tmp_path)
    out = run(env, "--domain", "trader.example.com")
    assert out.returncode != 0 and "--private" in out.stderr


def test_private_install(tmp_path):
    env, calls = setup(tmp_path)
    out = run(env, "--domain", "trader.example.com", "--private", "--user", "viewer")
    assert out.returncode == 0, out.stderr
    conf = (tmp_path / "caddy_dir" / "conf.d" / "trader.caddy").read_text()
    assert "trader.example.com {" in conf and "basicauth" in conf and "viewer $2a$14$PRESET" in conf
    assert "Cache-Control" in conf and "X-Robots-Tag" in conf and "file_server" in conf
    assert "import /etc/caddy/conf.d/*.caddy" in (tmp_path / "caddy_dir" / "Caddyfile").read_text()
    assert (tmp_path / "site" / "index.html").exists()
    svc = (tmp_path / "units" / "trader-site-data.service").read_text()
    assert "ALPACA_PAPER=false" in svc and "trader_site.build_data" in svc and "data.json" in svc
    assert "*:05,35:00" in (tmp_path / "units" / "trader-site-data.timer").read_text()
    assert "enable --now trader-site-data.timer" in calls.read_text()


def test_public_install_only_protects_the_evaluations(tmp_path):
    env, _ = setup(tmp_path)
    assert run(env, "--domain", "trader.example.com", "--public", "--eval-user", "rasmus").returncode == 0
    conf = (tmp_path / "caddy_dir" / "conf.d" / "trader.caddy").read_text()
    assert "basicauth {" not in conf                                   # the site itself is open
    assert "@evalpath path /evalueringer /evalueringer/*" in conf and "basicauth @evalpath" in conf
    assert "rasmus $2a$14$EVALHASH" in conf and "/evalueringer/data/*" in conf and "PRESET" not in conf


def test_private_install_does_not_need_a_second_login(tmp_path):
    env, _ = setup(tmp_path)
    run(env, "--domain", "trader.example.com", "--private")
    conf = (tmp_path / "caddy_dir" / "conf.d" / "trader.caddy").read_text()
    assert "@evalpath" not in conf and "EVALHASH" not in conf


def test_evaluation_pages_are_copied_and_data_dir_exists(tmp_path):
    env, _ = setup(tmp_path)
    (tmp_path / "proj" / "trader_site" / "static" / "evalueringer").mkdir()
    (tmp_path / "proj" / "trader_site" / "static" / "evalueringer" / "index.html").write_text("<html></html>")
    run(env, "--domain", "trader.example.com", "--public")
    assert (tmp_path / "site" / "evalueringer" / "index.html").exists() and (tmp_path / "site" / "evalueringer" / "data").is_dir()


def test_switching_from_private_to_public_and_idempotent(tmp_path):
    env, _ = setup(tmp_path)
    for mode in ("--private", "--private", "--public"):
        assert run(env, "--domain", "trader.example.com", mode).returncode == 0
    text = (tmp_path / "caddy_dir" / "Caddyfile").read_text()
    assert text.count("import /etc/caddy/conf.d/*.caddy") == 1


def test_rollback_when_caddy_rejects(tmp_path):
    env, _ = setup(tmp_path, caddy_valid=False)
    before = (tmp_path / "caddy_dir" / "Caddyfile").read_text()
    out = run(env, "--domain", "trader.example.com", "--public")
    assert out.returncode != 0 and "restored" in out.stderr
    assert (tmp_path / "caddy_dir" / "Caddyfile").read_text() == before
    assert not (tmp_path / "caddy_dir" / "conf.d" / "trader.caddy").exists()


def test_disable(tmp_path):
    env, _ = setup(tmp_path)
    run(env, "--domain", "trader.example.com", "--public")
    assert run(env, "--disable").returncode == 0
    assert not (tmp_path / "caddy_dir" / "conf.d" / "trader.caddy").exists()
    assert not (tmp_path / "units" / "trader-site-data.timer").exists()


def test_bad_domain_rejected(tmp_path):
    env, _ = setup(tmp_path)
    assert run(env, "--domain", "a;b", "--public").returncode != 0


def test_evaluation_page_renders_text_only_and_has_the_new_sections():
    root = Path(__file__).resolve().parent.parent / "trader_site" / "static" / "evalueringer"
    js, html = (root / "app.js").read_text(), (root / "index.html").read_text()
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js and "<script>" not in html
    for key in ('"overblik"', '"handler"', '"forslag"', '"uden"', '"system"'):
        assert key in js                                   # the five tabs
    assert "function positions(" in js                     # one row per position, not per order
    assert 'id="daySel"' in html                           # phone day picker
