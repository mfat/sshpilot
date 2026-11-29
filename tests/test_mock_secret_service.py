"""SSH Pilot's real keyring code against libsecret's mock Secret Service.

Each test gets a private session bus with no service directories and, where
wanted, the mock keyring on it (``tests/secret_service``). The backends run in
a child process: libsecret binds to the session bus once per process, and
``tests/conftest.py`` stubs ``gi.repository.Secret`` in this one. Nothing here
can reach the developer's keyring; no display is needed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent


def _have_runtime() -> bool:
    if not sys.platform.startswith("linux") or shutil.which("dbus-daemon") is None:
        return False
    probe = subprocess.run(
        [sys.executable, "-c",
         "import dbus, dbus.service, gi; gi.require_version('Secret', '1'); "
         "from gi.repository import Secret, GLib"],
        capture_output=True,
    )
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(
    not _have_runtime(), reason="needs dbus-daemon, dbus-python and libsecret GI"
)

sys.path.insert(0, str(TESTS / "e2e"))
sys.path.insert(0, str(TESTS))
import harness  # noqa: E402
from secret_service import (  # noqa: E402
    MockSecretServiceError,
    start_mock_secret_service,
)

HOST, USER = "example.org", "alice"

# What ``password_spec(HOST, USER)`` stores, plus the schema name libsecret
# adds to every item (``SCHEMA_NAME`` in sshpilot.secret_storage).
SEEDED = {
    "label": f"sshPilot: {USER}@{HOST}",
    "attributes": {
        "application": "sshPilot",
        "type": "ssh_password",
        "host": HOST,
        "username": USER,
        "xdg:schema": "io.github.mfat.sshpilot",
    },
    "secret": "seeded-pw",
}

_CHILD = r"""
import json, sys
from sshpilot.secret_storage import (
    KeyringBackend, LibSecretBackend, SecretManager, password_spec,
)
backend_name, ops = sys.argv[1], json.loads(sys.argv[2])
spec = password_spec(%r, %r)
if backend_name == "manager":
    backend = SecretManager()
else:
    backend = {"libsecret": LibSecretBackend, "keyring": KeyringBackend}[backend_name]()
out = []
for op, *args in ops:
    if op == "available":
        out.append(backend.is_available())
    elif op == "store":
        out.append(backend.store(spec, args[0]))
    elif op == "lookup":
        out.append(backend.lookup(spec))
    elif op == "delete":
        out.append(backend.delete(spec))
print(json.dumps(out))
""" % (HOST, USER)


@pytest.fixture
def make_sandbox(monkeypatch):
    monkeypatch.setattr(harness, "real_accessibility_bus_address", lambda: None)
    made = []

    def _make(**kwargs):
        box = harness.Sandbox.create("io.github.mfat.sshpilot.mockkeyring", **kwargs)
        made.append(box)
        return box

    yield _make
    for box in made:
        box.cleanup()


def _run(sandbox, backend, *ops, extra_env=None):
    env = dict(sandbox.env)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(REPO / "src"), env.get("PYTHONPATH", "")) if p
    )
    # keyring reads its own config from XDG_CONFIG_HOME, which is sandboxed,
    # but PYTHON_KEYRING_BACKEND would still override it: pin the Secret
    # Service backend so the private bus is what gets tested.
    env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.SecretService.Keyring"
    env.update(extra_env or {})
    result = subprocess.run(
        [sys.executable, "-c", _CHILD, backend, json.dumps(ops)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("backend", ["libsecret", "keyring"])
def test_store_lookup_delete_round_trip(make_sandbox, backend):
    box = make_sandbox(secret_service="normal")
    assert _run(
        box, backend,
        ["available"], ["lookup"], ["store", "s3cret"], ["lookup"], ["delete"], ["lookup"],
    ) == [True, None, True, "s3cret", True, None]


def test_auto_selection_stores_in_the_keyring(make_sandbox):
    box = make_sandbox(secret_service="normal")
    env = {"SSHPILOT_SECRET_BACKEND": "auto"}
    assert _run(box, "manager", ["store", "pw-auto"], extra_env=env) == [True]
    # A separate process reads it back: it really lives in the (mock) keyring.
    assert _run(box, "libsecret", ["lookup"]) == ["pw-auto"]


def test_store_replaces_the_existing_password(make_sandbox):
    box = make_sandbox(secret_service="normal")
    assert _run(box, "libsecret", ["store", "one"], ["store", "two"], ["lookup"]) == [
        True, True, "two",
    ]


def test_locked_keyring_is_unlocked_through_its_prompt(make_sandbox, monkeypatch):
    box = make_sandbox()
    service = start_mock_secret_service(box.env, state="locked", seed=[SEEDED])
    box.secret_service_process = service  # stopped with the sandbox
    assert _run(box, "libsecret", ["lookup"]) == ["seeded-pw"]


def test_no_keyring_fails_fast_and_cleanly(make_sandbox):
    box = make_sandbox()  # private bus, no Secret Service, nothing activatable
    started = time.monotonic()
    # Not asserted: is_available() is True here (measured 2026-11-29), because
    # Secret.Service.get_sync() connects without a Secret Service on the bus.
    # Only the operations fail; that is what this pins.
    assert _run(box, "libsecret", ["store", "x"], ["lookup"]) == [False, None]
    assert time.monotonic() - started < 20


def test_mock_refuses_the_desktop_bus():
    env = {"DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{os.getuid()}/bus"}
    with pytest.raises(MockSecretServiceError):
        start_mock_secret_service(env)


def test_mock_will_not_replace_a_running_keyring(make_sandbox):
    box = make_sandbox(secret_service="normal")
    with pytest.raises(MockSecretServiceError, match="already owned"):
        start_mock_secret_service(box.env)
