import os
import stat
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "install_evaluator.sh"


def setup(tmp_path, analyze_ok=True, env_text="export RESEND_API_KEY=\"re_x\"\n"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    bins = tmp_path / "bin"; bins.mkdir(exist_ok=True)
    (tmp_path / "units").mkdir(exist_ok=True)
    (tmp_path / "proj" / "evaluator").mkdir(parents=True, exist_ok=True)
    (tmp_path / "env").write_text(env_text)
    calls = tmp_path / "calls.log"
    for name, body in {"systemctl": f"#!/bin/bash\necho \"$@\" >> {calls}\nexit 0\n",
                       "analyze": f"#!/bin/bash\nexit {0 if analyze_ok else 1}\n"}.items():
        f = bins / name; f.write_text(body); f.chmod(f.stat().st_mode | stat.S_IEXEC)
    env = dict(os.environ, ALLOW_NON_ROOT="1", PROJECT_DIR=str(tmp_path / "proj"), ENV_FILE=str(tmp_path / "env"),
               UNIT_DIR=str(tmp_path / "units"), SYSTEMCTL=str(bins / "systemctl"), SYSTEMD_ANALYZE=str(bins / "analyze"))
    return env, calls


def run(env, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)


def test_install_writes_service_timer_and_enables_it(tmp_path):
    env, calls = setup(tmp_path)
    out = run(env, "--email", "me@example.com")
    assert out.returncode == 0, out.stderr
    svc = (tmp_path / "units" / "trading-evaluator.service").read_text()
    assert "Type=oneshot" in svc and "User=trader" in svc and "SupplementaryGroups=systemd-journal" in svc
    assert "ALPACA_PAPER=false" in svc and "-m evaluator.run" in svc
    assert "OnCalendar=Mon..Fri 16:45 America/New_York" in (tmp_path / "units" / "trading-evaluator.timer").read_text()
    assert "Persistent=true" in (tmp_path / "units" / "trading-evaluator.timer").read_text()
    env_text = (tmp_path / "env").read_text()
    assert 'EVALUATOR_EMAIL_TO="me@example.com"' in env_text and 'LLM_BACKEND_EVALUATOR="cli"' in env_text
    assert "enable --now trading-evaluator.timer" in calls.read_text()


def test_cli_is_set_even_when_a_global_backend_exists_and_own_choice_is_respected(tmp_path):
    env, _ = setup(tmp_path, env_text='export LLM_BACKEND="api"\nexport RESEND_API_KEY="k"\n')
    assert run(env).returncode == 0 and run(env).returncode == 0
    assert (tmp_path / "env").read_text().count('LLM_BACKEND_EVALUATOR="cli"') == 1          # added once, idempotent
    env, _ = setup(tmp_path / "own", env_text='export LLM_BACKEND_EVALUATOR="hybrid"\nexport RESEND_API_KEY="k"\n')
    run(env)
    assert 'LLM_BACKEND_EVALUATOR="cli"' not in (tmp_path / "own" / "env").read_text()


def test_warns_when_email_cannot_be_sent(tmp_path):
    env, _ = setup(tmp_path, env_text="export X=1\n")
    out = run(env)
    assert out.returncode == 0 and "RESEND_API_KEY" in out.stdout


def test_refuses_old_systemd_bad_email_and_missing_code(tmp_path):
    env, _ = setup(tmp_path, analyze_ok=False)
    assert run(env).returncode != 0
    env, _ = setup(tmp_path / "b")
    assert run(env, "--email", "not-an-address").returncode != 0


def test_disable_removes_units_only(tmp_path):
    env, _ = setup(tmp_path)
    run(env)
    assert run(env, "--disable").returncode == 0
    assert not (tmp_path / "units" / "trading-evaluator.timer").exists() and (tmp_path / "env").exists()
