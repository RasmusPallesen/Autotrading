import os
import stat
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "install_logviewer.sh"
MARK = "# managed-by: autotrading deploy/install_ntfy.sh"


def setup(tmp_path, caddy_valid=True, with_site=True):
    bins = tmp_path / "bin"
    bins.mkdir(exist_ok=True)
    (tmp_path / "caddy_dir" / "conf.d").mkdir(parents=True, exist_ok=True)
    (tmp_path / "proj" / "logviewer").mkdir(parents=True, exist_ok=True)
    (tmp_path / "proj" / "logviewer" / "server.py").write_text("# stub\n")
    (tmp_path / "units").mkdir(exist_ok=True)
    if with_site:
        (tmp_path / "caddy_dir" / "conf.d" / "ntfy.caddy").write_text(
            f"{MARK}\nntfy.example.com {{\n    reverse_proxy 127.0.0.1:2586\n}}\n")
    calls = tmp_path / "calls.log"
    stubs = {
        "systemctl": f"#!/bin/bash\necho \"$@\" >> {calls}\nexit 0\n",
        "caddy": ("#!/bin/bash\n"
                  "if [ \"$1\" = hash-password ]; then echo '$2a$14$STUBHASH'; exit 0; fi\n"
                  f"if [ \"$1\" = validate ]; then exit {0 if caddy_valid else 1}; fi\nexit 0\n"),
        "curl": "#!/bin/bash\nexit 0\n",
        "sleep": "#!/bin/bash\nexit 0\n",
    }
    for name, body in stubs.items():
        f = bins / name
        f.write_text(body)
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    env = dict(os.environ, PATH=f"{bins}:{os.environ['PATH']}", ALLOW_NON_ROOT="1",
               PROJECT_DIR=str(tmp_path / "proj"), UNIT_DIR=str(tmp_path / "units"),
               CADDY_DIR=str(tmp_path / "caddy_dir"), SYSTEMCTL=str(bins / "systemctl"),
               LOG_PASSWORD_HASH="$2a$14$PRESETHASH")
    return env, calls


def run(env, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)


def test_install_writes_service_and_caddy_config(tmp_path):
    env, calls = setup(tmp_path)
    out = run(env, "--domain", "ntfy.example.com", "--user", "rasmus")
    assert out.returncode == 0, out.stderr
    unit = (tmp_path / "units" / "trading-logviewer.service").read_text()
    assert "User=trader" in unit and "SupplementaryGroups=systemd-journal" in unit
    assert "LOGVIEWER_HOST=127.0.0.1" in unit and "-m logviewer.server" in unit
    extra = (tmp_path / "caddy_dir" / "ntfy-extra" / "logs.conf").read_text()
    assert "handle /logs*" in extra and "rasmus $2a$14$PRESETHASH" in extra and "flush_interval -1" in extra
    site = (tmp_path / "caddy_dir" / "conf.d" / "ntfy.caddy").read_text()
    assert "ntfy.example.com {" in site and "reverse_proxy 127.0.0.1:2586" in site and "ntfy-extra/*.conf" in site
    assert "enable --now trading-logviewer" in calls.read_text() and "reload caddy" in calls.read_text()


def test_only_the_hash_is_stored_and_only_in_the_auth_file(tmp_path):
    env, _ = setup(tmp_path)
    run(env, "--domain", "ntfy.example.com")
    holders = [f.name for f in tmp_path.rglob("*") if f.is_file() and "PRESETHASH" in f.read_text()]
    assert holders == ["logs.conf"]


def test_rolls_back_when_caddy_rejects_the_config(tmp_path):
    env, _ = setup(tmp_path, caddy_valid=False)
    before = (tmp_path / "caddy_dir" / "conf.d" / "ntfy.caddy").read_text()
    out = run(env, "--domain", "ntfy.example.com")
    assert out.returncode != 0 and "restored" in out.stderr
    assert (tmp_path / "caddy_dir" / "conf.d" / "ntfy.caddy").read_text() == before
    assert not (tmp_path / "caddy_dir" / "ntfy-extra" / "logs.conf").exists()


def test_requires_ntfy_installed_first(tmp_path):
    env, _ = setup(tmp_path, with_site=False)
    out = run(env, "--domain", "ntfy.example.com")
    assert out.returncode != 0 and "install_ntfy.sh" in out.stderr


def test_idempotent_and_disable(tmp_path):
    env, _ = setup(tmp_path)
    assert run(env, "--domain", "ntfy.example.com").returncode == 0
    assert run(env, "--domain", "ntfy.example.com").returncode == 0
    out = run(env, "--disable")
    assert out.returncode == 0
    assert not (tmp_path / "units" / "trading-logviewer.service").exists()
    assert not (tmp_path / "caddy_dir" / "ntfy-extra" / "logs.conf").exists()
    assert (tmp_path / "caddy_dir" / "conf.d" / "ntfy.caddy").exists()      # ntfy itself stays


def test_rejects_bad_domain_and_user(tmp_path):
    env, _ = setup(tmp_path)
    assert run(env, "--domain", "x; rm -rf /").returncode != 0
    assert run(env, "--domain", "ntfy.example.com", "--user", "a b").returncode != 0
