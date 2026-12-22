"""GUI tests refuse to run in the developer's own session."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _collect(tmp_path, **extra):
    # A made-up session with nothing behind it: even a broken guard reaches
    # no real display, bus or keyring.
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "PYTHONPATH": os.pathsep.join(filter(None, sys.path)),
        "DISPLAY": ":no-such-display",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={tmp_path}/no-such-bus",
        **extra,
    }
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-o", "addopts=", "-p", "no:hypothesispytest",
         "-p", "no:cacheprovider", "--collect-only", "-q", "tests/test_gui_smoke.py"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300, check=False,
    )


@pytest.mark.parametrize("marker", [{}, {"SSHPILOT_GUI_ISOLATED": "0"}, {"CI": "true"}])
def test_a_direct_run_is_refused_before_collection(tmp_path, marker):
    result = _collect(tmp_path, SSHPILOT_GUI_TESTS="1", **marker)
    output = result.stdout + result.stderr
    assert result.returncode == 4, output
    assert "scripts/run-gui-tests.sh" in output
    assert "test_gui_smoke" not in output


@pytest.mark.parametrize("env", [
    {"SSHPILOT_GUI_TESTS": "1", "SSHPILOT_GUI_ISOLATED": "1"}, {},
], ids=["isolated", "headless suite"])
def test_an_isolated_or_headless_run_is_not(tmp_path, env):
    result = _collect(tmp_path, **env)
    assert result.returncode != 4, result.stdout + result.stderr
