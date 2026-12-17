"""Background host samples must not keep asking the password manager.

``pass`` decrypts with gpg on every lookup, so each one can raise a PIN window
or a smart-card touch nobody asked for. Real launch provider, daemon, OpenSSH
and sshd; only ``pass`` is a stand-in that records its calls.
"""

import os
import subprocess
import threading

import pytest

from sshpilot.api.daemon_client import DaemonClient
from sshpilot.api.events import EventType
from sshpilot.api.models.common import ConnectionId
from sshpilot.api.models.host_info import (
    HostInfoFailureCode,
    HostInfoProbe,
    HostInfoRequest,
)
from sshpilot.api.models.operations import OperationState
from sshpilot.core.connection_application_service import ConnectionApplicationService
from sshpilot.core.connections.repository import ConnectionRecord
from sshpilot.daemon import DaemonServer
from sshpilot.daemon.connection_launch_provider import DaemonConnectionLaunchProvider
from sshpilot.daemon.connection_secret_provider import DaemonConnectionSecretProvider
from sshpilot.secret_storage import PassBackend, SecretManager
from tests.daemon.conftest import TestConnectionManager as _ConnectionManager
from tests.integration.test_host_info_roundtrip import _connection, local_sshd  # noqa: F401

pytestmark = pytest.mark.integration

_TERMINAL = {OperationState.SUCCEEDED, OperationState.FAILED, OperationState.CANCELLED}


class _Rig:
    def __init__(self, client, connection_id, log):
        self.client = client
        self.connection_id = connection_id
        self._log = log
        self._changed = threading.Event()
        self._subscription = client.subscribe_events(self._on_event)

    def _on_event(self, event):
        if event.type is EventType.OPERATION_STATE_CHANGED:
            self._changed.set()

    def probe(self, probe, *, interactive=False):
        """Run one probe; ``(summary, how often pass was asked)``."""

        before = len(self.lookups())
        started = self.client.start_host_info(
            HostInfoRequest(self.connection_id, probe, interactive)
        )
        while True:
            self._changed.clear()
            summary = self.client.get_host_info(started.operation.operation_id)
            if summary.operation.state in _TERMINAL:
                return summary, len(self.lookups()) - before
            assert self._changed.wait(60), "the probe never finished"

    def lookups(self):
        return self._log.read_text().splitlines() if self._log.exists() else []

    def close(self):
        self._subscription.close()


class _QuietStore(PassBackend):
    """The same store, but one that can never ask the user anything."""

    def lookup_may_prompt(self):
        return False


@pytest.fixture
def make_rig(tmp_path, local_sshd, short_runtime_dir, monkeypatch):  # noqa: F811
    closers = []

    def make(*, passphrase="", backend=PassBackend):
        rig, close = _build_rig(
            tmp_path, local_sshd, monkeypatch, passphrase, backend
        )
        closers.append(close)
        return rig

    yield make
    for close in closers:
        close()


def _build_rig(tmp_path, local_sshd, monkeypatch, passphrase, backend):  # noqa: F811
    identity = local_sshd.identity
    if passphrase:
        identity = tmp_path / "locked_key"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", passphrase, "-f", str(identity)],
            check=True,
        )
        local_sshd.authorize(identity)
    log = tmp_path / "pass.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "pass"
    fake.write_text(
        f'#!/bin/sh\necho "$@" >> "{log}"\n'
        + (f"echo '{passphrase}'\n" if passphrase else "exit 1\n")
    )
    fake.chmod(0o755)
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setenv("PASSWORD_STORE_DIR", str(store))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)

    config = tmp_path / "ssh_config"
    config.write_text(
        "Host loopback\n"
        "  HostName 127.0.0.1\n"
        f"  Port {local_sshd.port}\n"
        f"  IdentityFile {identity}\n"
        "  IdentitiesOnly yes\n"
        "  StrictHostKeyChecking no\n"
        f"  UserKnownHostsFile {tmp_path / 'known_hosts'}\n"
    )
    user = os.environ.get("USER", "")
    record = ConnectionRecord(
        id="loopback", nickname="loopback", hostname="127.0.0.1", username=user,
        port=local_sshd.port, protocol="ssh", source=str(config),
        data={"keyfile": str(identity)},
    )
    secrets = SecretManager()
    secrets.register_backend("pass", backend())
    secrets.set_selected("pass")
    monkeypatch.setattr("sshpilot.secret_storage.get_secret_manager", lambda: secrets)

    def resolve(_cid):
        return record

    secret_provider = DaemonConnectionSecretProvider(resolve)
    launch = DaemonConnectionLaunchProvider(
        resolve, secret_provider=secret_provider, app_config=None,
        config_root=lambda: str(config),
    )
    manager = _ConnectionManager()
    manager.connections = [_connection(local_sshd.port, identity)]
    socket_path = tmp_path / "d" / "sshpilotd.sock"
    socket_path.parent.mkdir(mode=0o700)
    server = DaemonServer(
        lambda: ConnectionApplicationService(
            manager, launch_provider=launch, secret_provider=secret_provider,
            client_name="sshpilotd",
        ),
        socket_path=socket_path,
    )
    server.start_in_thread()
    client = DaemonClient(socket_path=server.socket_path, client_id="client:secrets")
    rig = _Rig(client, ConnectionId(client.list_connections()[0].id), log)

    def close():
        from sshpilot.ssh_multiplex import expire_all_masters

        rig.close()
        client.close()
        server.shutdown()
        server.wait_stopped()
        expire_all_masters(background=False, mode="exit")

    return rig, close


def test_samples_over_an_open_connection_never_ask_the_password_manager(make_rig):
    rig = make_rig()
    gathered, _asked = rig.probe(HostInfoProbe.FULL)
    assert gathered.failure is None, gathered.failure

    asked = []
    for _ in range(3):
        sample, count = rig.probe(HostInfoProbe.LIVE)
        assert sample.failure is None, sample.failure
        asked.append(count)
    assert asked == [0, 0, 0], rig.lookups()


def test_a_background_login_does_not_open_the_password_manager(make_rig):
    rig = make_rig(passphrase="opensesame")

    refused, asked = rig.probe(HostInfoProbe.FULL)
    assert refused.failure.code is HostInfoFailureCode.LOGIN_FAILED, refused.failure
    assert asked == 0, rig.lookups()

    # The Dashboard was asked for, so it may; the samples then ride its login.
    gathered, asked = rig.probe(HostInfoProbe.FULL, interactive=True)
    assert gathered.failure is None, gathered.failure
    assert asked > 0
    sample, asked = rig.probe(HostInfoProbe.LIVE)
    assert sample.failure is None, sample.failure
    assert asked == 0, rig.lookups()


def test_a_background_login_still_uses_a_store_that_never_prompts(make_rig):
    rig = make_rig(passphrase="opensesame", backend=_QuietStore)

    gathered, asked = rig.probe(HostInfoProbe.FULL)
    assert gathered.failure is None, gathered.failure
    assert asked > 0
