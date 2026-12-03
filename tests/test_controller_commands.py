import os
os.environ.setdefault("NTFY_CMD_TOPIC", "t")
import importlib, sys
import pytest

@pytest.fixture(scope="module")
def ctl(tmp_path_factory):
    d = tmp_path_factory.mktemp("c"); os.makedirs(d / "logs")
    cwd = os.getcwd(); os.chdir(d)
    sys.path.insert(0, cwd)
    try:
        yield importlib.import_module("agent_controller_linux")
    finally:
        os.chdir(cwd)

@pytest.mark.parametrize("raw,expected", [
    ("status", "status"), ("message=status", "status"), ("message=start+paper", "start paper"),
    ("message=restart%20research", "restart research"), ('{"topic":"t","message":"status"}', "status"),
    ("  Status  ", "Status"), ("stop all", "stop all"), ("cmd=help", "help"),
])
def test_extract_command(ctl, raw, expected):
    assert ctl._extract_command(raw) == expected
