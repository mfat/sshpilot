"""What a login check reports is what the target's own sshd decided.

The daemon's command service runs the check with the production launch
provider against private servers of the current user. The client's standard
error is no witness: a jump host's login and the target's banner show there.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import conftest  # noqa: F401  (installs the GI stub)

from sshpilot.api.models.broadcast import (  # noqa: E402
    BroadcastCommandRequest,
    BroadcastExecutionPolicy,
    LoginCheck,
)
from sshpilot.api.models.common import ClientId, ConnectionId  # noqa: E402
from sshpilot.core.connections.repository import ConnectionRepository  # noqa: E402
from sshpilot.core.connections.ssh_config_store import SshConfigStore  # noqa: E402
from sshpilot.daemon.broadcast_service import BroadcastCommandService  # noqa: E402
from sshpilot.daemon.connection_launch_provider import (  # noqa: E402
    DaemonConnectionLaunchProvider,
)
from sshpilot.daemon.operation_runtime import OperationRuntime  # noqa: E402
from sshpilot.ssh_login_check import LoginOutcome, read_login  # noqa: E402
from tests.daemon.integration_environment import current_username, skip_or_fail  # noqa: E402
from tests.waiting import wait_until  # noqa: E402

pytestmark = pytest.mark.integration


class _Broker:
    """No prompts: these logins use keys only."""

    def prepare_operation_launch(self, argv, environment, **_kwargs):
        return tuple(argv), dict(environment)

    def mark_authenticated(self, _scope):
        pass

    def cancel_session(self, _scope):
        pass


class _Lab:
    def __init__(self, base: Path):
        self.base, self.servers = base, []
        tools = {name: shutil.which(name, path=os.environ["PATH"] + ":/usr/sbin")
                 for name in ("ssh", "sshd", "ssh-keygen")}
        self.user = current_username()
        if os.name != "posix" or not all(tools.values()) or not self.user:
            skip_or_fail("needs a POSIX OpenSSH client and server, and a user name")
        self.tools = tools
        for name in ("host", "good", "other"):
            subprocess.run((tools["ssh-keygen"], "-q", "-t", "ed25519", "-N", "",
                            "-f", str(base / name)), check=True)

    def server(self, *lines, keys="good", options="") -> int:
        """A server that lets the key *keys* in; returns its port."""
        with socket.create_server(("127.0.0.1", 0)) as probe:
            port = probe.getsockname()[1]
        authorized = self.base / f"authorized_{port}"
        authorized.write_text(options + (self.base / f"{keys}.pub").read_text())
        authorized.chmod(0o600)
        config = self.base / f"sshd_{port}"
        config.write_text("\n".join((
            f"Port {port}", "ListenAddress 127.0.0.1", f"HostKey {self.base / 'host'}",
            "PidFile none", f"AuthorizedKeysFile {authorized}", "UsePAM no", "StrictModes no",
            "PasswordAuthentication no", "KbdInteractiveAuthentication no", *lines)) + "\n")
        process = subprocess.Popen((self.tools["sshd"], "-D", "-e", "-f", str(config)),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        self.servers.append(process)

        def listening():
            if process.poll() is not None:
                skip_or_fail("sshd cannot run here")
            with socket.socket() as attempt:
                return attempt.connect_ex(("127.0.0.1", port)) == 0

        wait_until(listening)
        return port

    def config(self, **hosts) -> Path:
        text = ""
        for name, (port, key, *lines) in hosts.items():
            text += "\n    ".join((
                f"Host {name}", "HostName 127.0.0.1", f"Port {port}", f"User {self.user}",
                f"IdentityFile {self.base / key}", *lines)) + "\n\n"
        text += "\n    ".join((
            "Host *", "IdentitiesOnly yes", "IdentityAgent none", "StrictHostKeyChecking no",
            f"UserKnownHostsFile {self.base / 'known_hosts'}")) + "\n"
        path = self.base / "ssh" / "config"
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        path.chmod(0o600)
        return path

    def check(self, config: Path, host: str, kind=LoginCheck.LOGIN):
        repository = ConnectionRepository(
            ssh_store=SshConfigStore(config),
            state_path=self.base / "connections.json",
            legacy_config_path=self.base / "config.json",
            isolated=False,
        )
        runtime = OperationRuntime()
        service = BroadcastCommandService(
            runtime, DaemonConnectionLaunchProvider(repository.get_record),
            interaction_broker=_Broker())
        owner = ClientId("client-1")
        try:
            started = service.start(
                BroadcastCommandRequest((ConnectionId(host),), "true", BroadcastExecutionPolicy(
                    timeout_seconds=60.0, login_check=kind)),
                owner_client_id=owner)
            operation = started.operation.operation_id
            wait_until(lambda: service.get(operation, client_id=owner).operation.state.value
                       in ("succeeded", "failed", "cancelled"))
            [target] = service.get(operation, client_id=owner).targets
        finally:
            runtime.shutdown()
        return target, read_login(target.exit_code, target.login_log, target.stderr)


@pytest.fixture
def lab(tmp_path):
    made = _Lab(tmp_path)
    yield made
    for process in made.servers:
        process.terminate()
        process.wait(timeout=60)


def _claim(lab, name="banner"):
    path = lab.base / name
    path.write_text('Authenticated to 127.0.0.1 ([127.0.0.1]:22) using "password".\n')
    return f"Banner {path}"


@pytest.mark.parametrize("kind", list(LoginCheck))
def test_a_jump_hosts_login_is_not_the_targets(lab, kind):
    config = lab.config(
        hop=(lab.server(), "good", "LogLevel VERBOSE"),
        target=(lab.server(keys="other"), "good", "ProxyJump hop"))
    target, result = lab.check(config, "target", kind)
    assert "Authenticated to" in target.stderr, "the jump host let us in, and said so"
    assert result.outcome is LoginOutcome.DENIED and result.accepted == ("publickey",)


@pytest.mark.parametrize("kind", list(LoginCheck))
def test_a_banner_cannot_claim_a_login(lab, kind):
    config = lab.config(target=(lab.server(_claim(lab), keys="other"), "good"))
    target, result = lab.check(config, "target", kind)
    assert "Authenticated to" in target.stderr, "the banner was shown"
    assert result.outcome is LoginOutcome.DENIED and result.accepted == ("publickey",)


def test_each_host_has_its_own_key(lab):
    config = lab.config(
        hop=(lab.server(keys="other"), "other", "LogLevel VERBOSE"),
        target=(lab.server(), "good", "ProxyJump hop"))
    _target, result = lab.check(config, "target")
    assert (result.outcome, result.method) == (LoginOutcome.LOGGED_IN, "publickey")


def test_a_jump_host_that_refuses_is_named(lab):
    config = lab.config(
        hop=(lab.server(keys="other"), "good"),
        target=(lab.server(), "good", "ProxyJump hop"))
    assert lab.check(config, "target")[1].outcome is LoginOutcome.JUMP_HOST


def test_a_restricted_account_logged_in(lab):
    """It runs its own command, which fails here; the login worked."""
    config = lab.config(target=(lab.server(options='restrict,command="exit 7" '), "good"))
    target, result = lab.check(config, "target")
    assert target.exit_code == 7
    assert (result.outcome, result.method) == (LoginOutcome.LOGGED_IN, "publickey")


def test_an_open_shared_connection_does_not_answer(lab):
    """The key was changed to one the server refuses; a connection opened with
    the old one is still there, and an ordinary command would use it."""
    port = lab.server()
    # A socket path has about 100 bytes.
    import tempfile

    with tempfile.TemporaryDirectory(prefix="spm") as short:
        share = ("ControlMaster auto", f"ControlPath {short}/m")
        ssh = (lab.tools["ssh"], "-F", str(lab.config(target=(port, "good", *share))))
        master = subprocess.Popen((*ssh, "-N", "target"), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            wait_until(lambda: os.path.exists(f"{short}/m"))
            config = lab.config(target=(port, "other", *share))
            assert subprocess.run((*ssh, "target", "true"), stdin=subprocess.DEVNULL,
                                  capture_output=True).returncode == 0, "it is shared"
            assert lab.check(config, "target")[1].outcome is LoginOutcome.DENIED
        finally:
            master.terminate()
            master.wait(timeout=60)


def test_nothing_is_left_behind(lab, monkeypatch):
    folder = lab.base / "tmp"
    folder.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(folder))
    config = lab.config(target=(lab.server(), "good"))
    target, _result = lab.check(config, "target")
    assert target.login_log and "Authenticated to" not in target.stderr
    assert not list(folder.glob("sshpilot-login-*"))
