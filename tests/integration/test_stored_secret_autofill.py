"""Saved passwords and key passphrases log in with nobody answering a prompt.

End to end on the client side, on Linux and Windows alike: the daemon's own
services composed over a sandboxed SSH config, its secret store, the askpass
broker (a real ``askpass.exe`` on Windows, never a ``.cmd``), ``SshLauncher``,
and the system's real OpenSSH client. The server is a paramiko SSH server in
this process, because Win32-OpenSSH's sshd cannot check another account's
password without running as SYSTEM, and the client is what is under test.

The secret store is the app's default backend, unmodified: Windows
Credential Manager on Windows, and on Linux libsecret against libsecret's
mock Secret Service on a private bus (``tests/secret_service``), so a
developer's login keyring is never reached. The app side runs in a child
process with that environment (``_autofill_client.py``); only the server runs
in this process.

Also pins the Windows command-injection fix: a server's keyboard-interactive
prompt carrying ``"&cmd&"`` must reach the broker verbatim and run nothing.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

from sshpilot.api.models.interactions import InteractionType
from tests.daemon.integration_environment import skip_or_fail

pytestmark = pytest.mark.integration

paramiko = pytest.importorskip("paramiko")

READY = b"AUTOFILL_OK"


# -- the server ---------------------------------------------------------------


class _Server(paramiko.ServerInterface):
    def __init__(self, *, username, password, public_key, challenge):
        self.username = username
        self.password = password
        self.public_key = public_key
        self.challenge = challenge
        self.commands = []

    def get_allowed_auths(self, username):
        return "password,publickey,keyboard-interactive"

    def check_auth_password(self, username, password):
        if username == self.username and password == self.password:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        if username == self.username and key.get_base64() == self.public_key:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_auth_interactive(self, username, submethods):
        return paramiko.InteractiveQuery("", "", (self.challenge, False))

    def check_auth_interactive_response(self, responses):
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_env_request(self, channel, name, value):
        return True

    def check_channel_pty_request(self, *args):
        return True

    def check_channel_exec_request(self, channel, command):
        self.commands.append(bytes(command))

        def reply():
            channel.sendall(READY + b"\n")
            channel.send_exit_status(0)
            channel.close()

        threading.Thread(target=reply, daemon=True).start()
        return True


class _SshServer:
    def __init__(self, server: _Server):
        self.server = server
        self.host_key = paramiko.ECDSAKey.generate()
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self._listener.settimeout(0.2)
        self.port = self._listener.getsockname()[1]
        self._stop = threading.Event()
        self._transports = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                connection, _address = self._listener.accept()
            except OSError:
                continue
            transport = paramiko.Transport(connection)
            transport.add_server_key(self.host_key)
            self._transports.append(transport)
            try:
                transport.start_server(server=self.server)
            except Exception:  # noqa: BLE001 - a client that gave up
                transport.close()

    def close(self):
        self._stop.set()
        self._thread.join(timeout=60)
        self._listener.close()
        for transport in self._transports:
            transport.close()


# -- the client side ----------------------------------------------------------


def _ssh_tools():
    tools = {name: shutil.which(name) for name in ("ssh", "ssh-keygen")}
    if not all(tools.values()):
        skip_or_fail("OpenSSH client tools are unavailable")
    return tools


def _quoted(path: Path) -> str:
    # Forward slashes and quotes: OpenSSH for Windows reads both, and a
    # backslash outside quotes is not a path separator to ssh_config.
    return '"' + path.as_posix() + '"'


REPO = Path(__file__).resolve().parents[2]
CLIENT = Path(__file__).with_name("_autofill_client.py")


def _client_environment(tmp_path, request):
    """Where the app side runs: a sandbox with a throwaway keyring."""

    if sys.platform == "win32":
        env = dict(os.environ)
        for name in ("config", "data", "state", "cache"):
            (tmp_path / name).mkdir()
        env.update(
            XDG_CONFIG_HOME=str(tmp_path / "config"),
            XDG_DATA_HOME=str(tmp_path / "data"),
            XDG_STATE_HOME=str(tmp_path / "state"),
            XDG_CACHE_HOME=str(tmp_path / "cache"),
            SSHPILOT_SSH_DIR=str(tmp_path / "ssh"),
            SSHPILOT_APP_ID="io.github.mfat.sshpilot.autofill",
        )
        (tmp_path / "ssh").mkdir()
        return env, tmp_path / "ssh"

    if shutil.which("dbus-daemon") is None:
        skip_or_fail("dbus-daemon is needed for the mock Secret Service")
    probe = subprocess.run(
        [sys.executable, "-c",
         "import dbus, dbus.service, gi; gi.require_version('Secret', '1'); "
         "from gi.repository import Secret, GLib"],
        capture_output=True,
    )
    if probe.returncode != 0:
        skip_or_fail("dbus-python and libsecret GI are needed for the mock keyring")
    tests = str(REPO / "tests")
    if tests not in sys.path:
        sys.path.insert(0, tests)
    if str(REPO / "tests" / "e2e") not in sys.path:
        sys.path.insert(0, str(REPO / "tests" / "e2e"))
    import harness

    box = harness.Sandbox.create(
        "io.github.mfat.sshpilot.autofill", secret_service="normal"
    )
    request.addfinalizer(box.cleanup)
    return dict(box.env), box.ssh_dir


@pytest.fixture
def autofill_rig(tmp_path, request):
    tools = _ssh_tools()
    env, ssh_dir = _client_environment(tmp_path, request)
    env["SSHPILOT_SECRET_BACKEND"] = "auto"
    env["PYTHONPATH"] = os.pathsep.join(
        path for path in (str(REPO / "src"), env.get("PYTHONPATH", "")) if path
    )

    username = "autofill-" + uuid.uuid4().hex[:8]
    password = "Pw-" + uuid.uuid4().hex
    passphrase = "Pp-" + uuid.uuid4().hex
    marker = tmp_path / "injected.txt"
    challenge = f'Code"&echo>"{marker}"&rem "x %USERNAME%: '

    # Deep on purpose: OpenSSH names the key as '%.100s' in its passphrase
    # prompt, so this path arrives cut and the broker must find it again.
    key_dir = ssh_dir / ("keys-" + "k" * 60) / ("nested-" + "n" * 30)
    key_dir.mkdir(parents=True)
    key = key_dir / "id_autofill"
    subprocess.run(
        (tools["ssh-keygen"], "-q", "-t", "ed25519", "-N", passphrase,
         "-C", "autofill", "-f", str(key)),
        check=True,
        stdin=subprocess.DEVNULL,
    )
    if sys.platform == "win32":
        # OpenSSH for Windows ignores a private key others can read.
        from sshpilot.platform.windows.acl import chmod_private

        chmod_private(key)
    public_key = key.with_suffix(".pub").read_text().split()[1]
    assert len(key.as_posix()) > 100

    server = _SshServer(
        _Server(
            username=username,
            password=password,
            public_key=public_key,
            challenge=challenge,
        )
    )
    request.addfinalizer(server.close)
    alias_key = "sshpilot-autofill-e2e"
    known_hosts = ssh_dir / "known_hosts_e2e"
    known_hosts.write_text(
        f"{alias_key} {server.host_key.get_name()} {server.host_key.get_base64()}\n"
    )
    null = "NUL" if sys.platform == "win32" else "/dev/null"
    common = (
        "    HostName 127.0.0.1\n"
        f"    Port {server.port}\n"
        f"    User {username}\n"
        f"    HostKeyAlias {alias_key}\n"
        f"    UserKnownHostsFile {_quoted(known_hosts)}\n"
        f"    GlobalKnownHostsFile {null}\n"
        "    StrictHostKeyChecking yes\n"
        "    IdentityAgent none\n"
        "    ControlMaster no\n"
        "    ControlPath none\n"
    )
    (ssh_dir / "config").write_text(
        "Host pw-autofill\n" + common
        + "    PubkeyAuthentication no\n"
        "    PreferredAuthentications password\n"
        "\nHost key-autofill\n" + common
        + f"    IdentityFile {_quoted(key)}\n"
        "    IdentitiesOnly yes\n"
        "    PreferredAuthentications publickey\n"
        "\nHost prompt-verbatim\n" + common
        + "    PubkeyAuthentication no\n"
        "    PreferredAuthentications keyboard-interactive\n"
        "    NumberOfPasswordPrompts 1\n",
        encoding="utf-8",
    )

    rig = type("Rig", (), {})()
    rig.env = env
    rig.server = server.server
    rig.key = key
    rig.password = password
    rig.passphrase = passphrase
    rig.challenge = challenge
    rig.marker = marker
    return rig


def _run(rig, nickname, *, password="", passphrase=""):
    """Run the app side for *nickname*; returns its JSON report."""

    completed = subprocess.run(
        [sys.executable, str(CLIENT)],
        input=json.dumps(
            {
                "nickname": nickname,
                "password": password,
                "passphrase": passphrase,
                "key": str(rig.key),
            }
        ),
        env=rig.env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _expected_backend():
    return "keyring" if sys.platform == "win32" else "libsecret"


def test_saved_password_logs_in_without_a_prompt(autofill_rig):
    rig = autofill_rig

    report = _run(rig, "pw-autofill", password=rig.password)

    assert report["backend"] == _expected_backend()
    assert report["stored"] == {"password": True}
    assert report["returncode"] == 0, json.dumps(report, indent=1)
    assert READY.decode() in report["stdout"]
    assert rig.password not in report["stdout"] + report["stderr"]
    assert report["created"] == []


def test_saved_passphrase_unlocks_the_key_without_a_prompt(autofill_rig):
    rig = autofill_rig

    report = _run(rig, "key-autofill", passphrase=rig.passphrase)

    assert report["backend"] == _expected_backend()
    assert report["stored"] == {"passphrase": True}
    assert report["returncode"] == 0, json.dumps(report, indent=1)
    assert READY.decode() in report["stdout"]
    assert rig.passphrase not in report["stdout"] + report["stderr"]
    assert report["created"] == []


def test_without_saved_secrets_the_user_is_asked(autofill_rig):
    """The two tests above would pass vacuously if login needed no secret."""
    rig = autofill_rig

    for nickname, kind in (
        ("pw-autofill", InteractionType.PASSWORD.value),
        ("key-autofill", InteractionType.PRIVATE_KEY_PASSPHRASE.value),
    ):
        report = _run(rig, nickname)
        assert report["returncode"] != 0
        assert [item["type"] for item in report["created"]][:1] == [kind]


def test_server_prompt_reaches_the_broker_verbatim_and_runs_nothing(autofill_rig):
    rig = autofill_rig

    report = _run(rig, "prompt-verbatim")

    assert report["returncode"] != 0  # nobody answered
    challenges = [
        item for item in report["created"]
        if item["type"] == InteractionType.KEYBOARD_INTERACTIVE.value
    ]
    assert challenges, report["created"]
    assert rig.challenge.strip() in challenges[0]["text"]
    assert not rig.marker.exists()
