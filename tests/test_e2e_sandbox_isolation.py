"""The e2e sandbox keeps the app off the developer's session bus and keyring.

``tests/e2e/harness.py`` once linked the real session bus into the sandbox, so
an e2e run could read the developer's stored passwords and raise unlock
prompts on their desktop. These checks need no display: they build a sandbox,
look at the environment it hands the app, and ask its private bus for the
Secret Service.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux")
    or shutil.which("dbus-daemon") is None
    or shutil.which("gdbus") is None,
    reason="needs dbus-daemon and gdbus (Linux)",
)

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))
import harness  # noqa: E402


@pytest.fixture
def sandbox(monkeypatch):
    # Stay off the real session bus here too: no a11y address lookup.
    monkeypatch.setattr(harness, "real_accessibility_bus_address", lambda: None)
    monkeypatch.setenv("GNOME_KEYRING_CONTROL", "/run/user/0/keyring")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    box = harness.Sandbox.create("io.github.mfat.sshpilot.e2eisolation")
    yield box
    box.cleanup()


def _gdbus(env, *args):
    return subprocess.run(
        ["gdbus", "call", "--session", *args],
        env=env, capture_output=True, text=True, timeout=10,
    )


def test_app_gets_a_private_session_bus(sandbox):
    address = sandbox.env["DBUS_SESSION_BUS_ADDRESS"]
    assert str(sandbox.root) in address
    assert address != os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    # The bus socket in the sandbox runtime dir is the private one, not a link.
    bus = sandbox.root / "run" / "bus"
    assert bus.exists() and not bus.is_symlink()
    assert not (sandbox.root / "run" / "dconf").exists()
    assert sandbox.env["GSETTINGS_BACKEND"] == "memory"
    for name in ("GNOME_KEYRING_CONTROL", "SSH_AUTH_SOCK"):
        assert name not in sandbox.env


def test_secret_service_cannot_be_activated(sandbox):
    started = time.monotonic()
    result = _gdbus(
        sandbox.env,
        "--dest", "org.freedesktop.DBus",
        "--object-path", "/org/freedesktop/DBus",
        "--method", "org.freedesktop.DBus.StartServiceByName",
        "org.freedesktop.secrets", "0",
    )
    assert result.returncode != 0
    assert "ServiceUnknown" in result.stderr
    assert time.monotonic() - started < 5
    names = _gdbus(
        sandbox.env,
        "--dest", "org.freedesktop.DBus",
        "--object-path", "/org/freedesktop/DBus",
        "--method", "org.freedesktop.DBus.ListNames",
    ).stdout
    assert "org.freedesktop.secrets" not in names


def test_cleanup_stops_the_private_bus(monkeypatch):
    monkeypatch.setattr(harness, "real_accessibility_bus_address", lambda: None)
    box = harness.Sandbox.create("io.github.mfat.sshpilot.e2eisolation2")
    process = box.bus_process
    assert process is not None and process.poll() is None
    box.stop_bus()  # what AppSession.stop() does when a failed test keeps the sandbox
    assert process.poll() is not None
    box.cleanup()
    assert not box.root.exists()
