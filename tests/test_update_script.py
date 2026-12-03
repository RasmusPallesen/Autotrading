"""deploy/update.sh --restart: restarts trading-live only when it is running; --no-live skips it."""
import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "update.sh"


def run(tmp_path, args, active):
    """Run update.sh with fake sudo/systemctl; return the list of `systemctl restart X` calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    (tmp_path / "proj" / ".venv" / "bin").mkdir(parents=True)
    pip = tmp_path / "proj" / ".venv" / "bin" / "pip"
    pip.write_text("#!/bin/bash\nexit 0\n")
    fake = {
        # `sudo -u trader <cmd...>` -> run the command (git pull / pip) as a no-op
        "sudo": "#!/bin/bash\nshift 2\nif [ \"$1\" = git ]; then exit 0; fi\nexec \"$@\"\n",
        "git": "#!/bin/bash\nif [ \"$1\" = log ]; then echo 'abc1234 test'; fi\nexit 0\n",
        "systemctl": (
            "#!/bin/bash\n"
            "case \"$1\" in\n"
            f"  is-active) shift; [ \"$1\" = --quiet ] && shift; case \" {' '.join(active)} \" in *\" $1 \"*) exit 0;; *) exit 1;; esac;;\n"
            f"  restart) echo \"restart $2\" >> {log};;\n"
            "esac\nexit 0\n"
        ),
    }
    for name, body in fake.items():
        f = bin_dir / name
        f.write_text(body)
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    pip.chmod(pip.stat().st_mode | stat.S_IEXEC)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", PROJECT_DIR=str(tmp_path / "proj"))
    out = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, cwd=tmp_path)
    calls = log.read_text().split("\n") if log.exists() else []
    return out, [c.split()[1] for c in calls if c]


def test_restart_includes_live_when_running(tmp_path):
    out, restarted = run(tmp_path, ["--restart"], active=["trading-live"])
    assert out.returncode == 0, out.stderr
    assert "trading-live" in restarted and "trading-research" in restarted and "trading-controller" in restarted


def test_restart_never_starts_a_stopped_live_agent(tmp_path):
    out, restarted = run(tmp_path, ["--restart"], active=[])
    assert "trading-live" not in restarted and "left stopped" in out.stdout


def test_no_live_flag_skips_live(tmp_path):
    out, restarted = run(tmp_path, ["--restart", "--no-live"], active=["trading-live"])
    assert "trading-live" not in restarted and "trading-research" in restarted


def test_without_restart_nothing_is_restarted(tmp_path):
    out, restarted = run(tmp_path, [], active=["trading-live"])
    assert out.returncode == 0 and restarted == []


def test_unknown_argument_is_rejected(tmp_path):
    out, _ = run(tmp_path, ["--bogus"], active=[])
    assert out.returncode != 0
