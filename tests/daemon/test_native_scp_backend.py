import shutil
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from sshpilot.api import ErrorCode
from sshpilot.api.errors import SshPilotError
from sshpilot.api.models import ConnectionId, SessionId, StartScpTransferRequest, TransferDirection, TransferId
from sshpilot.api.models.operations import ScpFailureCode
from sshpilot.daemon.native_scp_backend import NativeScpBackend

# These tests drive fake processes, so nothing here should ever wait on a real
# one. Production's 5s default is deliberately not inherited: a fake whose
# stderr never reaches EOF would silently cost 10s per process attempt instead
# of failing, which is exactly how a spinning drain thread went unnoticed.
_UNIT_WAIT_TIMEOUT = 0.01


class _Broker:
    def __init__(self):
        self.prepared = []
        self.cancelled = []
        self.authenticated = []

    def prepare_operation_launch(self, argv, env, **kwargs):
        self.prepared.append((tuple(argv), dict(env), kwargs))
        result = dict(env)
        result["SSH_ASKPASS"] = "/private/helper"
        result["SSHPILOT_DAEMON_ASKPASS_TOKEN"] = "secret-token"
        return tuple(argv), result

    def mark_authenticated(self, session_id):
        self.authenticated.append(session_id)

    def cancel_session(self, scope_id):
        self.cancelled.append(scope_id)


class _Provider:
    def __init__(self):
        self.calls = []

    def prepare_daemon_scp_target(self, connection_id):
        return "alice@[2001:db8::1]"

    def prepare_daemon_scp_launch(self, connection_id, **kwargs):
        self.calls.append((connection_id, kwargs))
        return (
            (
                "/usr/bin/scp",
                "-F",
                "/tmp/ssh config",
                *kwargs.get("extra_args", ()),
                kwargs["target_override"],
            ),
            {"PATH": "/usr/bin", "SENTINEL": "not-secret"},
        )


class _Process:
    def __init__(self, returncode=0, stderr=b""):
        self.pid = 1234
        self.returncode = returncode
        # Yield the payload once, then EOF -- a real pipe returns b"" when
        # the child closes it. Returning it forever spun the drain thread.
        _pending = [stderr] if stderr else []
        self.stderr = SimpleNamespace(
            read=lambda _limit: _pending.pop(0) if _pending else b"",
        )
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode if not self.terminated else -15

    def wait(self, timeout=None):
        if self.returncode is None and not self.terminated:
            raise __import__("subprocess").TimeoutExpired("scp", timeout)
        return self.returncode if not self.terminated else -15

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self.terminated = True


class _Popen:
    def __init__(self, processes):
        self.processes = list(processes)
        self.started = []
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((tuple(argv), kwargs))
        process = self.processes.pop(0)
        self.started.append(process)
        return process


def _request(**overrides):
    values = {
        "connection_id": ConnectionId("demo"),
        "direction": TransferDirection.UPLOAD,
        "sources": ("/tmp/a file", "/tmp/b;literal"),
        "destination": "/remote/drop",
    }
    values.update(overrides)
    return StartScpTransferRequest(**values)


def test_native_backend_builds_literal_multi_source_argv_without_shell():
    provider = _Provider()
    broker = _Broker()
    popen = _Popen([_Process()])
    backend = NativeScpBackend(provider, broker, popen=popen, wait_timeout=_UNIT_WAIT_TIMEOUT)

    backend.run(
        _request(),
        connection_target="alice@[2001:db8::1]",
        connection_id=ConnectionId("demo"),
        transfer_id=TransferId("transfer-1"),
        cancel_event=threading.Event(),
    )

    argv, kwargs = popen.calls[0]
    assert argv == (
        "/usr/bin/scp",
        "-F",
        "/tmp/ssh config",
        "/tmp/a file",
        "/tmp/b;literal",
        "alice@[2001:db8::1]:/remote/drop",
    )
    # Path operands are not builder extra_args: those would land before
    # preference ssh_overrides and be misparsed as more sources.
    assert provider.calls[0][1].get("extra_args") == []
    assert kwargs["shell"] is False
    assert kwargs["env"]["SENTINEL"] == "not-secret"
    assert "secret-token" in kwargs["env"]["SSHPILOT_DAEMON_ASKPASS_TOKEN"]
    assert broker.cancelled
    assert "secret-token" not in repr(_request())


def test_native_backend_places_sources_after_builder_options():
    """Preference overrides must stay options, not fake source paths."""

    class _OverrideProvider(_Provider):
        def prepare_daemon_scp_launch(self, connection_id, **kwargs):
            self.calls.append((connection_id, kwargs))
            return (
                (
                    "/usr/bin/scp",
                    "-o",
                    "NumberOfPasswordPrompts=1",
                    *kwargs.get("extra_args", ()),
                    "-o",
                    "ServerAliveInterval=25",
                    "-v",
                    kwargs["target_override"],
                ),
                {"PATH": "/usr/bin"},
            )

    provider = _OverrideProvider()
    popen = _Popen([_Process()])
    backend = NativeScpBackend(
        provider, _Broker(), popen=popen, wait_timeout=_UNIT_WAIT_TIMEOUT
    )
    backend.run(
        _request(sources=("/tmp/payload",), recursive=True),
        connection_target="alice@host",
        connection_id=ConnectionId("demo"),
        transfer_id=TransferId("transfer-2"),
        cancel_event=threading.Event(),
    )
    argv, _kwargs = popen.calls[0]
    assert argv == (
        "/usr/bin/scp",
        "-o",
        "NumberOfPasswordPrompts=1",
        "-r",
        "-o",
        "ServerAliveInterval=25",
        "-v",
        "/tmp/payload",
        "alice@host:/remote/drop",
    )
    assert provider.calls[0][1].get("extra_args") == ["-r"]


class _RealProcessProvider:
    """Launch an actual child instead of a fake, for the OS-level drain test."""

    def __init__(self, argv):
        self._argv = argv

    def prepare_daemon_scp_target(self, connection_id):
        return "alice@example.test"

    def prepare_daemon_scp_launch(self, connection_id, **kwargs):
        return tuple(self._argv), {"PATH": "/usr/bin:/bin"}


@pytest.mark.integration
def test_native_backend_survives_a_child_that_floods_stderr():
    """The deadlock the drain thread exists to prevent is an OS property.

    A child writing past the pipe buffer (~64KB) blocks in write() until
    someone reads, while the parent blocks in wait() for an exit that cannot
    come. No fake can reproduce that -- the buffer, not Python, is what
    deadlocks -- so this spawns a real process that writes far more than the
    pipe holds. It is also the only test here that exercises real EOF
    semantics, which is what a hand-written fake stream gets wrong.
    """
    flood = 1_000_000
    # The launch argv ends with the destination operand: build_argv inserts
    # the sources just before it, so the script must not be the last element.
    provider = _RealProcessProvider([
        sys.executable,
        "-c",
        f"import sys; sys.stderr.write('x' * {flood}); sys.stderr.flush()",
        "alice@example.test:/remote/path",
    ])
    backend = NativeScpBackend(provider, _Broker())

    # Run on a worker so a genuine deadlock fails this test instead of hanging
    # the session: with the drain broken, run() never returns at all, and an
    # unbounded call here would stall CI until the job timeout rather than
    # reporting anything useful.
    outcome: list = []

    def _run():
        outcome.append(backend.run(
            _request(sources=("/tmp/source",)),
            connection_target="alice@example.test",
            connection_id=ConnectionId("demo"),
            transfer_id=TransferId("transfer-flood"),
            cancel_event=threading.Event(),
        ))

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout=60)
    assert not worker.is_alive(), (
        "run() never returned: the child filled the stderr pipe and blocked in "
        "write() while the parent waited for an exit that cannot come"
    )

    result = outcome[0]
    assert result.returncode == 0
    assert len(result.stderr) <= 64 * 1024


def test_native_backend_bounds_the_stderr_tail():
    provider = _Provider()
    broker = _Broker()
    large = b"x" * (128 * 1024)
    popen = _Popen([_Process(returncode=0, stderr=large)])
    backend = NativeScpBackend(provider, broker, popen=popen, wait_timeout=_UNIT_WAIT_TIMEOUT)

    result = backend.run(
        _request(sources=("/tmp/source",)),
        connection_target="alice@example.test",
        connection_id=ConnectionId("demo"),
        transfer_id=TransferId("transfer-1"),
        cancel_event=threading.Event(),
    )

    assert result.returncode == 0
    assert len(result.stderr) <= 64 * 1024
    import subprocess
    assert popen.calls[0][1]["stdout"] is subprocess.DEVNULL


def test_native_backend_marks_modern_and_legacy_process_groups():
    provider = _Provider()
    broker = _Broker()
    popen = _Popen([
        _Process(returncode=1, stderr=b"subsystem request failed"),
        _Process(returncode=0),
    ])
    backend = NativeScpBackend(provider, broker, popen=popen, wait_timeout=_UNIT_WAIT_TIMEOUT)

    backend.run(
        _request(sources=("/tmp/source",)),
        connection_target="alice@example.test",
        connection_id=ConnectionId("demo"),
        transfer_id=TransferId("transfer-1"),
        cancel_event=threading.Event(),
    )

    assert all(getattr(process, "_sshpilot_process_group", False)
               for process in popen.started)
    assert popen.calls[0][1]["start_new_session"] is True
    assert popen.calls[1][1]["start_new_session"] is True


def test_download_sources_are_literal_paths_on_the_connection_target():
    backend = NativeScpBackend(_Provider(), _Broker(), wait_timeout=_UNIT_WAIT_TIMEOUT)

    sources, destination = backend.build_operands(
        _request(
            direction=TransferDirection.DOWNLOAD,
            sources=(
                "~/logs/app-1.log",
                # scp globs a remote source; these patterns match "..".
                "/srv/pub/.[backup.2024]",
                "~/.*",
                "/srv/a?b\\c",
                # The legacy -O retry hands it to the remote shell.
                "/srv/$(id) `id`;x",
                # Listed names, not ~user or another host's operand.
                "~root",
                "example.test:.*",
                "mallory@evil.test:x",
            ),
            destination="/home/alice/Downloads",
        ),
        "alice@example.test",
    )

    assert sources == (
        "alice@example.test:~/logs/app-1.log",
        "alice@example.test:/srv/pub/.\\[backup.2024\\]",
        "alice@example.test:~/.\\*",
        "alice@example.test:/srv/a\\?b\\\\c",
        "alice@example.test:/srv/\\$\\(id\\)\\ \\`id\\`\\;x",
        "alice@example.test:\\~root",
        "alice@example.test:example.test:.\\*",
        "alice@example.test:mallory@evil.test:x",
    )
    assert destination == "/home/alice/Downloads"


def test_native_backend_retries_once_with_legacy_protocol_for_sftp_failure():
    provider = _Provider()
    broker = _Broker()
    popen = _Popen([
        _Process(returncode=1, stderr=b"subsystem request failed"),
        _Process(returncode=0),
    ])
    backend = NativeScpBackend(provider, broker, popen=popen, wait_timeout=_UNIT_WAIT_TIMEOUT)

    result = backend.run(
        _request(sources=("/tmp/source",)),
        connection_target="alice@example.test",
        connection_id=ConnectionId("demo"),
        transfer_id=TransferId("transfer-1"),
        cancel_event=threading.Event(),
    )

    assert result.returncode == 0
    assert popen.calls[1][0][1] == "-O"


def test_legacy_download_retry_is_not_recursive():
    """ANT-2026-YHAVEG16: legacy scp -r writes whatever names the server
    announces; without -r OpenSSH checks them against the request."""
    calls = {}
    for direction in (TransferDirection.DOWNLOAD, TransferDirection.UPLOAD):
        popen = _Popen([
            _Process(returncode=1, stderr=b"Received message too long 1349281121"),
            _Process(returncode=0),
        ])
        backend = NativeScpBackend(_Provider(), _Broker(), popen=popen,
                                   wait_timeout=_UNIT_WAIT_TIMEOUT)
        backend.run(
            _request(direction=direction, recursive=True,
                     sources=("/remote/report.txt",), destination="/home/u"),
            connection_target="alice@example.test",
            connection_id=ConnectionId("demo"),
            transfer_id=TransferId("transfer-1"),
            cancel_event=threading.Event(),
        )
        calls[direction] = (list(popen.calls[0][0]), list(popen.calls[1][0]))
    first, legacy = calls[TransferDirection.DOWNLOAD]
    assert "-r" in first
    assert "-O" in legacy and "-r" not in legacy
    first, legacy = calls[TransferDirection.UPLOAD]
    assert "-O" in legacy and "-r" in legacy


def test_native_backend_does_not_retry_authentication_failure():
    provider = _Provider()
    broker = _Broker()
    popen = _Popen([_Process(returncode=1, stderr=b"Permission denied (publickey)")])
    backend = NativeScpBackend(provider, broker, popen=popen, wait_timeout=_UNIT_WAIT_TIMEOUT)

    with pytest.raises(Exception) as exc_info:
        backend.run(
            _request(sources=("/tmp/source",)),
            connection_target="alice@example.test",
            connection_id=ConnectionId("demo"),
            transfer_id=TransferId("transfer-1"),
            cancel_event=threading.Event(),
        )

    assert getattr(exc_info.value, "code", None) is ErrorCode.TRANSFER_IO_FAILED
    assert exc_info.value.details == {
        "scp_failure_code": ScpFailureCode.TRANSFER_FAILED.value,
        "diagnostic": "Permission denied (publickey)",
    }
    assert len(popen.calls) == 1


def test_native_backend_classifies_remote_sftp_failure_with_raw_diagnostic():
    error = NativeScpBackend._failure("subsystem request failed: vendor status 127")

    assert error.code is ErrorCode.TRANSFER_IO_FAILED
    assert error.details == {
        "scp_failure_code": ScpFailureCode.REMOTE_SFTP_UNAVAILABLE.value,
        "diagnostic": "subsystem request failed: vendor status 127",
    }


def test_native_backend_process_start_failure_has_separate_os_diagnostic():
    backend = NativeScpBackend(
        _Provider(),
        _Broker(),
        popen=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("exec format error")
        ),
        wait_timeout=_UNIT_WAIT_TIMEOUT,
    )

    with pytest.raises(Exception) as raised:
        backend.run(
            _request(sources=("/tmp/source",)),
            connection_target="alice@example.test",
            connection_id=ConnectionId("demo"),
            transfer_id=TransferId("transfer-1"),
            cancel_event=threading.Event(),
        )

    assert raised.value.details == {
        "scp_failure_code": ScpFailureCode.PROCESS_START_FAILED.value,
        "diagnostic": "exec format error",
    }


def test_typed_client_dispatches_to_native_scp_backend(tmp_path):
    from sshpilot.api import DaemonClient
    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.daemon import DaemonServer
    from sshpilot.daemon.server import CoreServices
    from tests.helpers.fake_connection_repository import make_test_repository
    from tests.daemon.test_transfer_runtime import (
        _FakeScpBackend as RuntimeScpBackend,
        _scp_request,
    )
    base_service = ConnectionApplicationService(make_test_repository())
    backend = RuntimeScpBackend()
    from sshpilot.daemon.operation_runtime import OperationRuntime
    services = CoreServices(
        connections=base_service,
        scp_backend=backend,
        operations=OperationRuntime(),
    )
    socket_path = tmp_path / "daemon" / "sshpilotd.sock"
    socket_path.parent.mkdir(mode=0o700, parents=True)
    server = DaemonServer(
        lambda: services,
        socket_path=socket_path,
    )
    server.start_in_thread()
    client = DaemonClient(socket_path=server.socket_path)
    try:
        request = _scp_request()
        summary = client.start_scp_transfer(request)
        assert summary.backend.value == "native_scp"
        assert summary.sftp_service_id is None
    finally:
        client.close()
        server.shutdown()
        server.wait_stopped()


def test_native_backend_cancellation_terminates_process():
    provider = _Provider()
    broker = _Broker()
    process = _Process(returncode=None)
    popen = _Popen([process])
    backend = NativeScpBackend(provider, broker, popen=popen, wait_timeout=_UNIT_WAIT_TIMEOUT)
    cancelled = threading.Event()
    cancelled.set()

    with pytest.raises(Exception) as exc_info:
        backend.run(
            _request(sources=("/tmp/source",)),
            connection_target="alice@example.test",
            connection_id=ConnectionId("demo"),
            transfer_id=TransferId("transfer-1"),
            cancel_event=cancelled,
        )

    assert getattr(exc_info.value, "code", None) is ErrorCode.OPERATION_CANCELLED
    assert process.terminated or process.killed


def test_native_backend_scopes_interactions_to_public_transfer_id():
    """SCP interactions use the public TransferId, never a private scope."""
    provider = _Provider()
    broker = _Broker()
    popen = _Popen([_Process()])
    backend = NativeScpBackend(provider, broker, popen=popen, wait_timeout=_UNIT_WAIT_TIMEOUT)

    backend.run(
        _request(),
        connection_target="alice@example.test",
        connection_id=ConnectionId("demo"),
        transfer_id=TransferId("transfer-7"),
        cancel_event=threading.Event(),
    )

    assert broker.prepared, "no interaction launch prepared"
    scope_id = broker.prepared[0][2]["scope_id"]
    # The interaction scope IS the public transfer id — the one value the
    # frontend learns from TransferSummary. No independent random scope is
    # generated (previously ``scp-<connection>-<id(cancel_event)>``).
    assert str(scope_id) == "transfer-7"
    assert str(scope_id).startswith("scp-") is False
    assert broker.cancelled == [SessionId("transfer-7")]


def test_native_backend_commits_remembered_secret_before_cleanup():
    """mark_authenticated runs before cancel_session on success only."""
    provider = _Provider()
    broker = _Broker()
    popen = _Popen([_Process(returncode=0)])
    backend = NativeScpBackend(provider, broker, popen=popen, wait_timeout=_UNIT_WAIT_TIMEOUT)

    result = backend.run(
        _request(sources=("/tmp/source",)),
        connection_target="alice@example.test",
        connection_id=ConnectionId("demo"),
        transfer_id=TransferId("transfer-9"),
        cancel_event=threading.Event(),
    )

    assert result.returncode == 0
    assert broker.authenticated == [SessionId("transfer-9")]
    assert broker.cancelled == [SessionId("transfer-9")]


def test_native_backend_failure_does_not_commit_remembered_secret():
    provider = _Provider()
    broker = _Broker()
    popen = _Popen([_Process(returncode=1, stderr=b"Permission denied (publickey)")])
    backend = NativeScpBackend(provider, broker, popen=popen, wait_timeout=_UNIT_WAIT_TIMEOUT)

    with pytest.raises(Exception):
        backend.run(
            _request(sources=("/tmp/source",)),
            connection_target="alice@example.test",
            connection_id=ConnectionId("demo"),
            transfer_id=TransferId("transfer-9"),
            cancel_event=threading.Event(),
        )

    assert broker.authenticated == []
    assert broker.cancelled == [SessionId("transfer-9")]


def test_full_server_scp_interaction_visible_to_owner_client(tmp_path):
    """End-to-end: the owning client can see/answer an SCP transfer prompt.

    The SCP backend scopes its interactions to the public TransferId. Before
    the transfer-eligibility branch in ``_client_can_interact``, the daemon hid
    the prompt from every client and the transfer stalled.
    """
    from sshpilot.api import DaemonClient
    from sshpilot.api.models import (
        InteractionDecisionRequest,
        InteractionType,
        PasswordPrompt,
        RememberPolicy,
        SecretDecision,
    )
    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.daemon import DaemonServer
    from sshpilot.daemon.interaction_broker import InteractionBroker
    from sshpilot.daemon.operation_runtime import OperationRuntime
    from sshpilot.daemon.server import CoreServices
    from tests.daemon.test_transfer_runtime import _scp_request
    from tests.helpers.fake_connection_repository import make_test_repository

    broker = InteractionBroker(
        password_lookup=lambda _connection_id: None,
        password_store=lambda _connection_id, _value: True,
    )
    release = threading.Event()
    received: list = []

    class _PromptingScpBackend:
        """Runs the real broker askpass prep, then creates a password
        interaction for the transfer scope and blocks until it is answered."""

        supported = True

        def target_for_connection(self, connection_id):
            return "alice@example.test"

        def run(self, request, *, connection_target, connection_id, transfer_id, cancel_event):
            from sshpilot.api.models.common import SessionId

            _argv, _env = broker.prepare_operation_launch(
                ("/usr/bin/scp", "-F", "/tmp/ssh config", "alice@example.test:/x"),
                {"PATH": "/usr/bin"},
                scope_id=SessionId(str(transfer_id)),
                connection_id=connection_id,
                hostname=connection_target,
            )
            interaction = broker.create(
                session_id=SessionId(str(transfer_id)),
                connection_id=connection_id,
                interaction_type=InteractionType.PASSWORD,
                prompt=PasswordPrompt(
                    username="alice",
                    hostname="example.test",
                    port=22,
                    attempt=1,
                    can_remember=True,
                    stored_secret_available=False,
                ),
                attempt=1,
            )
            result = broker.wait_for_result(interaction.id)
            if result is not None and result.secret is not None:
                received.append(bytes(result.secret))
                result.clear()
            release.set()
            return SimpleNamespace(returncode=0, stderr="")

    services = CoreServices(
        connections=ConnectionApplicationService(make_test_repository()),
        scp_backend=_PromptingScpBackend(),
        operations=OperationRuntime(),
    )
    socket_path = tmp_path / "daemon" / "sshpilotd.sock"
    socket_path.parent.mkdir(mode=0o700, parents=True)
    server = DaemonServer(
        lambda: services,
        socket_path=socket_path,
        interaction_broker_factory=lambda _session_runtime: broker,
    )
    server.start_in_thread()
    client = DaemonClient(socket_path=server.socket_path)
    try:
        summary = client.start_scp_transfer(_scp_request())

        interactions: list = []
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            interactions = client.list_interactions()
            if any(
                item.type is InteractionType.PASSWORD
                for item in interactions
            ):
                break
            time.sleep(0.05)
        else:
            pytest.fail(
                "no SCP password interaction visible to the owner client; "
                f"last list={[(str(i.type), str(i.session_id)) for i in interactions]}"
            )

        password = next(
            item
            for item in interactions
            if item.type is InteractionType.PASSWORD
        )
        # The core invariant: interaction.session_id == public transfer id.
        assert password.session_id == summary.id

        claim = client.claim_interaction(password.id)
        client.respond_to_interaction(
            InteractionDecisionRequest(
                interaction_id=password.id,
                secret_decision=SecretDecision.SUBMIT,
                remember_policy=RememberPolicy.DO_NOT_STORE,
            )
        )
        client.send_interaction_secret(
            password.id, claim.nonce, bytearray(b"hunter2")
        )
        assert release.wait(120)
        assert received == [b"hunter2"]
    finally:
        release.set()
        client.close()
        server.shutdown()
        server.wait_stopped()
        broker.close()


# The legacy folder download, with the real scp and a server without SFTP ----

_SCP = shutil.which("scp")
_FAKE_SSH = """#!{python}
import os, sys
words = sys.argv[1:]
if "-s" in words:                     # no SFTP subsystem
    sys.stderr.write("subsystem request failed on channel 0\\n"); sys.exit(1)
command = words[-1]
if os.environ.get("HOSTILE") and " -r" in command:
    out, ack = sys.stdout.buffer, lambda: sys.stdin.buffer.read(1)
    ack()
    for record in (b"D0755 0 folder\\n", b"C0644 3 ok\\n", b"yes\\0", b"E\\n",
                   b"C0644 4 .bashrc\\n", b"evil\\0"):
        out.write(record); out.flush()
        ack()
    sys.exit(0)
os.execvp("sh", ["sh", "-c", command])
"""


@pytest.mark.skipif(sys.platform == "win32" or _SCP is None, reason="needs a POSIX scp")
class TestLegacyFolderDownload:
    def _run(self, tmp_path, monkeypatch, sources, *, hostile=False):
        ssh = tmp_path / "ssh"
        ssh.write_text(_FAKE_SSH.format(python=sys.executable))
        ssh.chmod(0o755)
        environment = {"PATH": os.environ["PATH"], **({"HOSTILE": "1"} if hostile else {})}
        provider = _Provider()
        provider.prepare_daemon_scp_launch = lambda _id, **kwargs: (
            (_SCP, "-S", str(ssh), *kwargs.get("extra_args", ()), kwargs["target_override"]),
            environment,
        )
        downloads = tmp_path / "downloads"
        downloads.mkdir(exist_ok=True)
        NativeScpBackend(provider, _Broker()).run(
            _request(direction=TransferDirection.DOWNLOAD, recursive=True,
                     sources=tuple(map(str, sources)), destination=str(downloads)),
            connection_target="server",
            connection_id=ConnectionId("demo"),
            transfer_id=TransferId("transfer-1"),
            cancel_event=threading.Event(),
        )
        return downloads

    def _tree(self, tmp_path):
        remote = tmp_path / "remote" / "folder"
        (remote / "sub").mkdir(parents=True)
        (remote / "a").write_text("new a")
        (remote / "sub" / "b").write_text("b")
        return remote

    def test_a_folder_arrives_and_merges_into_the_one_there(self, tmp_path, monkeypatch):
        remote = self._tree(tmp_path)
        mine = tmp_path / "downloads" / "folder"
        mine.mkdir(parents=True)
        (mine / "a").write_text("old a")
        (mine / "kept").write_text("kept")
        downloads = self._run(tmp_path, monkeypatch, [remote])
        assert {p.relative_to(downloads).as_posix(): p.read_text()
                for p in downloads.rglob("*") if p.is_file()} == {
            "folder/a": "new a", "folder/sub/b": "b", "folder/kept": "kept"}
        assert os.listdir(downloads) == ["folder"]  # nothing temporary left

    def test_names_that_were_not_asked_for_are_not_kept(self, tmp_path, monkeypatch, caplog):
        """ANT-2026-YHAVEG16"""
        remote = self._tree(tmp_path)
        downloads = tmp_path / "downloads"
        downloads.mkdir()
        (downloads / ".bashrc").write_text("mine")
        self._run(tmp_path, monkeypatch, [remote], hostile=True)
        assert (downloads / "folder" / "ok").read_text() == "yes"
        assert (downloads / ".bashrc").read_text() == "mine"
        assert sorted(os.listdir(downloads)) == [".bashrc", "folder"]
        assert "'.bashrc', which was not asked for" in caplog.text  # scp did take it

    def test_it_never_writes_through_a_link(self, tmp_path, monkeypatch):
        remote = self._tree(tmp_path)
        outside = tmp_path / "outside"
        outside.mkdir()
        (tmp_path / "downloads").mkdir()
        (tmp_path / "downloads" / "folder").symlink_to(outside)
        with pytest.raises(SshPilotError):
            self._run(tmp_path, monkeypatch, [remote])
        assert os.listdir(outside) == []
