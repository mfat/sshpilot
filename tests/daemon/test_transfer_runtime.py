"""Minimal lifecycle coverage for TransferRuntime with a mocked SFTP client."""

import os
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.models.common import ClientId, ConnectionId, TransferId
from sshpilot.api.models.operations import (
    OpenSftpRequest,
    ScpFailureCode,
    SftpFailureCode,
)
from sshpilot.api.models.transfers import (
    CancelTransferRequest,
    StartScpTransferRequest,
    StartTransferRequest,
    TransferBackend,
    TransferConflictPolicy,
    TransferDirection,
    TransferState,
)
from sshpilot.daemon.sftp_runtime import SftpServiceRuntime
from sshpilot.daemon import transfer_runtime as transfer_runtime_module
from sshpilot.daemon.transfer_runtime import (
    TransferRuntime,
    _scp_runtime_failure,
    _scp_start_failure,
)

_TERMINAL_STATES = frozenset(
    {TransferState.COMPLETED, TransferState.CANCELLED, TransferState.FAILED}
)


class _Connection:
    def __init__(self):
        self.id = ConnectionId("demo")
        self.protocol = "ssh"
        self.hostname = "example.test"
        self.username = "alice"
        self.port = 22


class _CoreClient:
    def __init__(self):
        self.connection = _Connection()

    def get_connection(self, _connection_id):
        return self.connection


class _FakeSftpClient:
    """Enough of the OpenSSH SFTP surface for an upload to run end to end."""

    def __init__(self):
        self.files = {}
        self.create_modes = {}
        self.fsetstat_calls = []

    def stat(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return SimpleNamespace(st_size=len(self.files[path]))

    def open_handle(self, path, _flags, attr=None):
        self.files.setdefault(path, b"")
        if attr is not None and attr.st_mode:
            self.create_modes[path] = attr.st_mode
        return path

    def write(self, handle, offset, chunk):
        data = self.files.get(handle, b"")
        if offset > len(data):
            data = data + b"\0" * (offset - len(data))
        self.files[handle] = data[:offset] + chunk

    def close_handle(self, _handle):
        return None

    def fsetstat(self, handle, attr):
        self.fsetstat_calls.append((handle, attr))

    # The runtime streams through the client's pipelined helpers; these
    # sequential stand-ins keep ``read``/``write`` overrides in effect.
    def iter_read(self, handle, offset=0, length=None):
        while True:
            chunk = self.read(handle, offset, 32768)
            if not chunk:
                return
            yield chunk
            offset += len(chunk)

    def pipelined_writer(self, handle, offset=0):
        return _SequentialWriter(self, handle, offset)

    def supports_posix_rename(self):
        return getattr(self, "_posix_rename_supported", True)

    def posix_rename(self, old, new):
        if not self.supports_posix_rename():
            from sshpilot.sftp import protocol as sftp_proto

            raise sftp_proto.SFTPError(
                sftp_proto.FX_OP_UNSUPPORTED, "posix-rename@openssh.com"
            )
        self.files[new] = self.files.pop(old, b"")

    def rename(self, old, new):
        if new in self.files:
            raise OSError("destination exists")
        self.files[new] = self.files.pop(old, b"")

    def atomic_rename(self, old, new):
        """Mirror :meth:`OpenSSHSFTPClient.atomic_rename` for transfer tests."""
        if self.supports_posix_rename():
            try:
                self.posix_rename(old, new)
                return
            except Exception:
                pass
        try:
            self.remove(new)
        except Exception:
            pass
        self.rename(old, new)

    def remove(self, path):
        self.files.pop(path, None)


class _SequentialWriter:
    def __init__(self, client, handle, offset):
        self._client = client
        self._handle = handle
        self.offset = offset

    def write(self, data):
        self._client.write(self._handle, self.offset, data)
        self.offset += len(data)

    def flush(self):
        return None


class _BlockingSftpClient(_FakeSftpClient):
    """Blocks the first write until released so concurrency can be observed."""

    def __init__(self):
        super().__init__()
        self.write_started = threading.Event()
        self.allow_write = threading.Event()
        self.active_writes = 0
        self._active_lock = threading.Lock()
        self.max_active_writes = 0

    def write(self, handle, offset, chunk):
        with self._active_lock:
            self.active_writes += 1
            self.max_active_writes = max(self.max_active_writes, self.active_writes)
        self.write_started.set()
        try:
            if not self.allow_write.wait(timeout=5.0):
                raise TimeoutError("blocking SFTP write was not released")
            super().write(handle, offset, chunk)
        finally:
            with self._active_lock:
                self.active_writes -= 1


class _FakeSftpHandle:
    def __init__(self, client, *, remote_software=None):
        self.client = client
        self.remote_software = remote_software

    def terminate(self):
        return None

    def wait(self, timeout):
        del timeout
        return True


class _RecursiveSftpClient(_FakeSftpClient):
    """SFTP surface with real directory semantics for recursive transfers."""

    def __init__(self):
        super().__init__()
        self.dirs = set()
        self.mkdirs = []
        self.links = {}
        self.listdir_paths = []

    def mkdir(self, path, _mode=None):
        self.dirs.add(path)
        self.mkdirs.append(path)

    def stat(self, path):
        import errno

        if path in self.files:
            return SimpleNamespace(
                st_size=len(self.files[path]),
                is_dir=lambda: False,
                is_symlink=lambda: False,
            )
        if path in self.dirs:
            return SimpleNamespace(
                st_size=0,
                is_dir=lambda: True,
                is_symlink=lambda: False,
            )
        raise OSError(errno.ENOENT, path)

    def lstat(self, path):
        if path in self.links:
            return SimpleNamespace(
                st_size=0,
                is_dir=lambda: True,
                is_symlink=lambda: True,
            )
        return self.stat(path)

    def listdir_attr(self, path):
        entries = []
        self.listdir_paths.append(path)
        prefix = path.rstrip("/") + "/" if path != "/" else "/"
        names = set(self.files) | self.dirs | set(self.links)
        for full in sorted(names):
            if not full.startswith(prefix):
                continue
            rest = full[len(prefix):]
            if "/" in rest or rest in (".", ".."):
                continue
            if full in self.files:
                entries.append(SimpleNamespace(
                    filename=rest,
                    st_size=len(self.files[full]),
                    is_dir=lambda: False,
                    is_symlink=lambda: False,
                ))
            elif full in self.links:
                entries.append(SimpleNamespace(
                    filename=rest,
                    st_size=0,
                    is_dir=lambda: True,
                    is_symlink=lambda: True,
                ))
            else:
                entries.append(SimpleNamespace(
                    filename=rest,
                    st_size=0,
                    is_dir=lambda: True,
                    is_symlink=lambda: False,
                ))
        if not entries and path not in self.dirs and path not in self.files:
            raise FileNotFoundError(path)
        return entries

    def open_handle(self, path, flags, attr=None):
        from sshpilot.sftp import protocol as sftp_proto

        if flags & sftp_proto.FXF_READ:
            if path not in self.files:
                raise FileNotFoundError(path)
            return ("r", path)
        self.files.setdefault(path, b"")
        return ("w", path)

    def read(self, handle, offset, length):
        _kind, path = handle
        return self.files.get(path, b"")[offset:offset + length]

    def write(self, handle, offset, chunk):
        _kind, path = handle
        data = self.files.get(path, b"")
        if offset > len(data):
            data = data + b"\0" * (offset - len(data))
        self.files[path] = data[:offset] + chunk

    def close_handle(self, _handle):
        return None

    def posix_rename(self, old, new):
        if not self.supports_posix_rename():
            from sshpilot.sftp import protocol as sftp_proto

            raise sftp_proto.SFTPError(
                sftp_proto.FX_OP_UNSUPPORTED, "posix-rename@openssh.com"
            )
        if old in self.files:
            self.files[new] = self.files.pop(old, b"")
        if old in self.dirs:
            self.dirs.discard(old)
            self.dirs.add(new)

    def rename(self, old, new):
        if new in self.files or new in self.dirs:
            raise OSError("destination exists")
        if old in self.files:
            self.files[new] = self.files.pop(old, b"")
        if old in self.dirs:
            self.dirs.discard(old)
            self.dirs.add(new)


class _FakeSftpRunner:
    def __init__(self, client, *, remote_software=None):
        self._client = client
        self._remote_software = remote_software

    def start(self, _spec, _on_exit=None):
        return _FakeSftpHandle(self._client, remote_software=self._remote_software)

    def close(self):
        return None


def _make_ready_sftp_service(owner, client=None, *, remote_software=None):
    client = client if client is not None else _FakeSftpClient()
    sftp_runtime = SftpServiceRuntime(
        _CoreClient(),
        runner=_FakeSftpRunner(client, remote_software=remote_software),
    )
    summary = sftp_runtime.prepare_open_service(
        OpenSftpRequest(connection_id=ConnectionId("demo")),
        client_id=owner,
    )
    sftp_runtime.start_service(summary.id)
    return sftp_runtime, summary.id, client


def _upload_request(service_id, local_path, remote_path="/remote/file.txt"):
    return StartTransferRequest(
        connection_id=ConnectionId("demo"),
        sftp_service_id=service_id,
        direction=TransferDirection.UPLOAD,
        remote_path=remote_path,
        local_path=local_path,
    )


def _temp_source(payload=b"hello world"):
    with tempfile.NamedTemporaryFile(delete=False) as source:
        source.write(payload)
        return source.name


def _wait_for_terminal_state(runtime, transfer_id, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        summary = runtime.get_transfer(transfer_id)
        if summary.state in _TERMINAL_STATES:
            return summary
        time.sleep(0.01)
    raise AssertionError("transfer did not reach a terminal state in time")


def _wait_until(predicate, timeout=2.0, message="condition not met in time"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


class _FakeScpBackend:
    supported = True

    def __init__(self):
        self.runs = []

    def target_for_connection(self, connection_id):
        assert connection_id == "demo"
        return "alice@example.test"

    def run(self, request, *, connection_target, connection_id, transfer_id, cancel_event):
        self.runs.append((request, connection_target, connection_id, transfer_id, cancel_event))
        return SimpleNamespace(returncode=0, stderr="")


class _BlockingScpBackend(_FakeScpBackend):
    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.stopped = threading.Event()

    def run(self, request, *, connection_target, connection_id, transfer_id, cancel_event):
        self.runs.append((request, connection_target, connection_id, transfer_id, cancel_event))
        self.started.set()
        while not cancel_event.is_set():
            self.stopped.wait(0.01)
        self.stopped.set()
        raise SshPilotError(ErrorCode.OPERATION_CANCELLED, "cancelled")


class _FailingScpBackend(_FakeScpBackend):
    def run(self, request, *, connection_target, connection_id, transfer_id, cancel_event):
        raise SshPilotError(
            ErrorCode.TRANSFER_IO_FAILED,
            ScpFailureCode.TRANSFER_FAILED.value,
            details={
                "scp_failure_code": ScpFailureCode.TRANSFER_FAILED.value,
                "diagnostic": "scp: vendor exit status 23",
            },
        )


def _scp_request():
    return StartScpTransferRequest(
        connection_id=ConnectionId("demo"),
        direction=TransferDirection.UPLOAD,
        sources=("/tmp/source file",),
        destination="/var/tmp/drop",
    )


@pytest.mark.parametrize(
    ("phase", "error_code", "expected"),
    (
        ("target", ErrorCode.CONNECTION_NOT_FOUND, ScpFailureCode.CONNECTION_NOT_FOUND),
        ("target", ErrorCode.VALIDATION_FAILED, ScpFailureCode.HOST_IDENTIFIER_MISSING),
        ("target", ErrorCode.SESSION_STARTUP_FAILED, ScpFailureCode.TARGET_PREPARATION_FAILED),
        ("transfer", ErrorCode.UNSUPPORTED_SESSION_PROTOCOL, ScpFailureCode.SSH_CONNECTION_REQUIRED),
        ("transfer", ErrorCode.SESSION_STARTUP_FAILED, ScpFailureCode.TRANSFER_PREPARATION_FAILED),
        ("transfer", ErrorCode.TRANSFER_IO_FAILED, ScpFailureCode.TRANSFER_FAILED),
    ),
)
def test_native_scp_error_codes_map_without_message_discrimination(
    phase, error_code, expected
):
    failure = _scp_runtime_failure(
        SshPilotError(error_code, "arbitrary diagnostic wording"),
        phase=phase,
    )

    assert failure.code is expected
    assert failure.error_code is error_code


def test_native_scp_internal_discriminant_and_diagnostic_are_separate():
    failure = _scp_runtime_failure(
        SshPilotError(
            ErrorCode.TRANSFER_IO_FAILED,
            "not a presentation contract",
            details={
                "scp_failure_code": ScpFailureCode.REMOTE_SFTP_UNAVAILABLE.value,
                "diagnostic": "subsystem request failed: vendor status 127",
            },
        ),
        phase="transfer",
    )

    assert failure.code is ScpFailureCode.REMOTE_SFTP_UNAVAILABLE
    assert failure.diagnostic == "subsystem request failed: vendor status 127"


def test_native_scp_start_failure_uses_error_code_not_message():
    failure = _scp_start_failure(
        SshPilotError(ErrorCode.SERVER_BUSY, "arbitrary queue wording")
    )

    assert failure.code is ScpFailureCode.COMMAND_QUEUE_FULL
    assert failure.error_code is ErrorCode.SERVER_BUSY


def test_shutdown_signals_running_scp_and_reaps_worker():
    owner = ClientId("client:owner")
    sftp_runtime, _service_id, _client = _make_ready_sftp_service(owner)
    backend = _BlockingScpBackend()
    transfer_runtime = TransferRuntime(
        sftp_runtime,
        scp_backend=backend,
        shutdown_timeout_seconds=1.0,
    )
    prepared = transfer_runtime.prepare_start_scp_transfer(
        _scp_request(), client_id=owner
    )
    transfer_runtime.run_transfer(prepared.id)
    assert backend.started.wait(2)

    transfer_runtime.shutdown()

    assert backend.runs[0][4].is_set()
    assert backend.stopped.is_set()
    assert prepared.id not in transfer_runtime._worker_threads
    assert transfer_runtime._records[prepared.id].state in _TERMINAL_STATES
    transfer_runtime.shutdown()


def test_finish_completed_resolves_cancelling_as_cancelled():
    owner = ClientId("client:owner")
    sftp_runtime, _service_id, _client = _make_ready_sftp_service(owner)
    backend = _FakeScpBackend()
    transfer_runtime = TransferRuntime(sftp_runtime, scp_backend=backend)
    prepared = transfer_runtime.prepare_start_scp_transfer(
        _scp_request(), client_id=owner
    )
    record = transfer_runtime._records[prepared.id]
    with transfer_runtime._lock:
        record.state = TransferState.CANCELLING
    transfer_runtime._finish_completed(record)
    assert transfer_runtime.get_transfer(prepared.id).state is TransferState.CANCELLED


def test_prepare_and_run_scp_transfer_uses_shared_lifecycle_without_sftp():
    owner = ClientId("client:owner")
    sftp_runtime, _service_id, _client = _make_ready_sftp_service(owner)
    backend = _FakeScpBackend()
    transfer_runtime = TransferRuntime(sftp_runtime, scp_backend=backend)

    prepared = transfer_runtime.prepare_start_scp_transfer(
        _scp_request(), client_id=owner
    )
    assert prepared.backend is TransferBackend.NATIVE_SCP
    assert prepared.sftp_service_id is None

    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.COMPLETED
    assert len(backend.runs) == 1
    assert backend.runs[0][1] == "alice@example.test"


def test_native_scp_failure_is_structured_with_separate_diagnostic():
    owner = ClientId("client:owner")
    sftp_runtime, _service_id, _client = _make_ready_sftp_service(owner)
    transfer_runtime = TransferRuntime(
        sftp_runtime,
        scp_backend=_FailingScpBackend(),
    )
    prepared = transfer_runtime.prepare_start_scp_transfer(
        _scp_request(), client_id=owner
    )

    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.FAILED
    assert summary.failure.code is ScpFailureCode.TRANSFER_FAILED
    assert summary.failure.error_code is ErrorCode.TRANSFER_IO_FAILED
    assert summary.failure.diagnostic == "scp: vendor exit status 23"
    assert not hasattr(summary.failure, "message")


def test_native_scp_pending_queue_failure_is_structured():
    owner = ClientId("client:owner")
    sftp_runtime, _service_id, _client = _make_ready_sftp_service(owner)
    transfer_runtime = TransferRuntime(sftp_runtime, scp_backend=_FakeScpBackend())
    prepared = transfer_runtime.prepare_start_scp_transfer(
        _scp_request(), client_id=owner
    )

    transfer_runtime.reject_pending_start(prepared.id)
    summary = transfer_runtime.get_transfer(prepared.id)

    assert summary.state is TransferState.FAILED
    assert summary.failure.code is ScpFailureCode.COMMAND_QUEUE_FULL
    assert summary.failure.error_code is ErrorCode.SERVER_BUSY


def test_cancel_scp_transfer_signals_backend_before_terminal_state():
    owner = ClientId("client:owner")
    sftp_runtime, _service_id, _client = _make_ready_sftp_service(owner)
    backend = _FakeScpBackend()
    transfer_runtime = TransferRuntime(sftp_runtime, scp_backend=backend)
    prepared = transfer_runtime.prepare_start_scp_transfer(
        _scp_request(), client_id=owner
    )

    assert transfer_runtime.prepare_cancel_transfer(
        CancelTransferRequest(transfer_id=prepared.id), client_id=owner
    )
    transfer_runtime.run_transfer(prepared.id)
    assert prepared.id not in transfer_runtime._worker_threads
    assert transfer_runtime.get_transfer(prepared.id).state is TransferState.CANCELLED


def test_prepare_start_transfer_returns_queued_summary():
    owner = ClientId("client:owner")
    sftp_runtime, service_id, _client = _make_ready_sftp_service(owner)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_path = _temp_source()
    summary = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, local_path), client_id=owner
    )
    assert summary.state is TransferState.QUEUED
    assert summary.started_at is None


def test_run_transfer_completes_upload():
    owner = ClientId("client:owner")
    sftp_runtime, service_id, client = _make_ready_sftp_service(owner)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_path = _temp_source()
    prepared = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, local_path), client_id=owner
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)
    assert summary.state is TransferState.COMPLETED
    assert client.files["/remote/file.txt"] == b"hello world"


def test_upload_falls_back_when_posix_rename_unsupported():
    """Non-OpenSSH SFTP rejects posix-rename; upload must still commit."""
    from dataclasses import replace

    owner = ClientId("client:owner")
    client = _FakeSftpClient()
    client._posix_rename_supported = False
    client.files["/remote/file.txt"] = b"stale"
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_path = _temp_source(b"fresh bytes")
    request = replace(
        _upload_request(service_id, local_path),
        conflict_policy=TransferConflictPolicy.OVERWRITE,
    )
    prepared = transfer_runtime.prepare_start_transfer(request, client_id=owner)
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)
    assert summary.state is TransferState.COMPLETED
    assert client.files["/remote/file.txt"] == b"fresh bytes"
    assert not any(
        name.startswith("/remote/.sshpilot-tmp-") for name in client.files
    )


def test_cancel_before_run_marks_transfer_cancelled():
    owner = ClientId("client:owner")
    sftp_runtime, service_id, _client = _make_ready_sftp_service(owner)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_path = _temp_source()
    prepared = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, local_path), client_id=owner
    )
    assert transfer_runtime.prepare_cancel_transfer(
        CancelTransferRequest(transfer_id=prepared.id), client_id=owner
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = transfer_runtime.get_transfer(prepared.id)
    assert summary.state is TransferState.CANCELLED


def test_cancel_requires_owner():
    owner = ClientId("client:owner")
    other = ClientId("client:other")
    sftp_runtime, service_id, _client = _make_ready_sftp_service(owner)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_path = _temp_source()
    prepared = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, local_path), client_id=owner
    )
    with pytest.raises(SshPilotError) as excinfo:
        transfer_runtime.prepare_cancel_transfer(
            CancelTransferRequest(transfer_id=prepared.id), client_id=other
        )
    assert excinfo.value.code is ErrorCode.SERVICE_OWNER_REQUIRED


def test_prepare_start_rejects_when_over_capacity():
    owner = ClientId("client:owner")
    sftp_runtime, service_id, _client = _make_ready_sftp_service(owner)
    transfer_runtime = TransferRuntime(
        sftp_runtime,
        max_concurrent_transfers=1,
        max_queued_transfers=1,
    )
    local_path = _temp_source()
    first = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, local_path, "/remote/a.txt"), client_id=owner
    )
    second = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, local_path, "/remote/b.txt"), client_id=owner
    )
    assert first.state is TransferState.QUEUED
    assert second.state is TransferState.QUEUED
    with pytest.raises(SshPilotError) as excinfo:
        transfer_runtime.prepare_start_transfer(
            _upload_request(service_id, local_path, "/remote/c.txt"), client_id=owner
        )
    assert excinfo.value.code is ErrorCode.SERVER_BUSY
    assert "transfer queue is full" in excinfo.value.message
    assert len(transfer_runtime.list_transfers()) == 2


def test_queued_transfer_stays_queued_until_worker_assigned():
    owner = ClientId("client:owner")
    client = _BlockingSftpClient()
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(
        sftp_runtime,
        max_concurrent_transfers=1,
        max_queued_transfers=2,
    )
    first = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source(b"one"), "/remote/first.txt"),
        client_id=owner,
    )
    second = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source(b"two"), "/remote/second.txt"),
        client_id=owner,
    )
    transfer_runtime.run_transfer(first.id)
    _wait_until(
        client.write_started.is_set,
        message="first transfer never reached write",
    )
    assert transfer_runtime.get_transfer(first.id).state is TransferState.RUNNING
    transfer_runtime.run_transfer(second.id)
    _wait_until(
        lambda: second.id in transfer_runtime._pending_run,
        message="second transfer was not queued behind the active worker",
    )
    assert transfer_runtime.get_transfer(second.id).state is TransferState.QUEUED
    assert transfer_runtime.get_transfer(second.id).started_at is None
    client.allow_write.set()
    _wait_for_terminal_state(transfer_runtime, first.id)
    _wait_for_terminal_state(transfer_runtime, second.id)


def test_cancel_queued_transfer_without_worker_thread():
    owner = ClientId("client:owner")
    client = _BlockingSftpClient()
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(
        sftp_runtime,
        max_concurrent_transfers=1,
        max_queued_transfers=2,
    )
    local_path = _temp_source()
    first = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, local_path, "/remote/first.txt"), client_id=owner
    )
    second = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, local_path, "/remote/second.txt"), client_id=owner
    )
    transfer_runtime.run_transfer(first.id)
    _wait_until(
        client.write_started.is_set,
        message="first transfer never reached write",
    )
    transfer_runtime.run_transfer(second.id)
    _wait_until(
        lambda: second.id in transfer_runtime._pending_run,
        message="second transfer was not queued",
    )
    assert transfer_runtime.prepare_cancel_transfer(
        CancelTransferRequest(transfer_id=second.id), client_id=owner
    )
    second_summary = transfer_runtime.get_transfer(second.id)
    assert second_summary.state is TransferState.CANCELLED
    assert second.id not in transfer_runtime._pending_run
    assert second.id not in transfer_runtime._worker_threads

    client.allow_write.set()
    first_summary = _wait_for_terminal_state(transfer_runtime, first.id)
    assert first_summary.state is TransferState.COMPLETED


def test_stress_more_starts_than_limit():
    owner = ClientId("client:owner")
    client = _BlockingSftpClient()
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    max_concurrent = 2
    max_queued = 3
    capacity = max_concurrent + max_queued
    transfer_runtime = TransferRuntime(
        sftp_runtime,
        max_concurrent_transfers=max_concurrent,
        max_queued_transfers=max_queued,
    )
    local_path = _temp_source(b"x" * 64)
    prepared = []
    for index in range(capacity):
        prepared.append(
            transfer_runtime.prepare_start_transfer(
                _upload_request(service_id, local_path, f"/remote/file-{index}.txt"),
                client_id=owner,
            )
        )
    with pytest.raises(SshPilotError) as excinfo:
        transfer_runtime.prepare_start_transfer(
            _upload_request(service_id, local_path, "/remote/overflow.txt"),
            client_id=owner,
        )
    assert excinfo.value.code is ErrorCode.SERVER_BUSY

    for summary in prepared:
        transfer_runtime.run_transfer(summary.id)

    _wait_until(
        lambda: len(transfer_runtime._worker_threads) == max_concurrent,
        message="worker pool did not fill to max concurrent",
    )
    assert len(transfer_runtime._pending_run) == max_queued
    assert client.max_active_writes <= max_concurrent

    client.allow_write.set()
    for summary in prepared:
        final = _wait_for_terminal_state(transfer_runtime, summary.id, timeout=5.0)
        assert final.state is TransferState.COMPLETED


def test_constructor_rejects_non_positive_limits():
    owner = ClientId("client:owner")
    sftp_runtime, _service_id, _client = _make_ready_sftp_service(owner)
    with pytest.raises(ValueError, match="max concurrent transfers"):
        TransferRuntime(sftp_runtime, max_concurrent_transfers=0)
    with pytest.raises(ValueError, match="max queued transfers"):
        TransferRuntime(sftp_runtime, max_queued_transfers=0)


def test_max_concurrent_provider_is_consulted_live():
    """Preferences can lower the pool without restarting the daemon."""
    owner = ClientId("client:owner")
    client = _BlockingSftpClient()
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    limit = {"value": 2}
    transfer_runtime = TransferRuntime(
        sftp_runtime,
        max_concurrent_transfers=4,
        max_concurrent_transfers_provider=lambda: limit["value"],
        max_queued_transfers=4,
    )
    first = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source(b"one"), "/remote/first.txt"),
        client_id=owner,
    )
    second = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source(b"two"), "/remote/second.txt"),
        client_id=owner,
    )
    third = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source(b"three"), "/remote/third.txt"),
        client_id=owner,
    )
    transfer_runtime.run_transfer(first.id)
    transfer_runtime.run_transfer(second.id)
    _wait_until(
        lambda: len(transfer_runtime._worker_threads) == 2,
        message="expected two concurrent workers before the live limit change",
    )
    limit["value"] = 1
    transfer_runtime.run_transfer(third.id)
    _wait_until(
        lambda: third.id in transfer_runtime._pending_run,
        message="third transfer should queue once the live cap is 1",
    )
    assert len(transfer_runtime._worker_threads) == 2
    client.allow_write.set()
    _wait_for_terminal_state(transfer_runtime, first.id)
    _wait_for_terminal_state(transfer_runtime, second.id)
    _wait_for_terminal_state(transfer_runtime, third.id)


def test_dropbear_serializes_transfers_despite_global_concurrency():
    """Dropbear SSH shares one SFTP channel — never run two copy loops on it."""
    owner = ClientId("client:owner")
    client = _BlockingSftpClient()
    sftp_runtime, service_id, _ = _make_ready_sftp_service(
        owner, client=client, remote_software="dropbear_2024.85"
    )
    transfer_runtime = TransferRuntime(
        sftp_runtime,
        max_concurrent_transfers=4,
        max_queued_transfers=4,
    )
    first = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source(b"one"), "/remote/first.txt"),
        client_id=owner,
    )
    second = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source(b"two"), "/remote/second.txt"),
        client_id=owner,
    )
    assert transfer_runtime._records[first.id].service_concurrency_limit == 1
    assert transfer_runtime._records[second.id].service_concurrency_limit == 1

    transfer_runtime.run_transfer(first.id)
    _wait_until(
        client.write_started.is_set,
        message="first transfer never reached write",
    )
    transfer_runtime.run_transfer(second.id)
    _wait_until(
        lambda: second.id in transfer_runtime._pending_run,
        message="second transfer was not queued behind Dropbear's single slot",
    )
    assert len(transfer_runtime._worker_threads) == 1
    assert transfer_runtime.get_transfer(second.id).state is TransferState.QUEUED

    client.allow_write.set()
    _wait_for_terminal_state(transfer_runtime, first.id)
    _wait_for_terminal_state(transfer_runtime, second.id)


def test_openssh_allows_parallel_transfers_up_to_global_limit():
    owner = ClientId("client:owner")
    client = _BlockingSftpClient()
    sftp_runtime, service_id, _ = _make_ready_sftp_service(
        owner, client=client, remote_software="OpenSSH_9.6"
    )
    transfer_runtime = TransferRuntime(
        sftp_runtime,
        max_concurrent_transfers=2,
        max_queued_transfers=2,
    )
    first = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source(b"one"), "/remote/first.txt"),
        client_id=owner,
    )
    second = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source(b"two"), "/remote/second.txt"),
        client_id=owner,
    )
    assert transfer_runtime._records[first.id].service_concurrency_limit == 2

    transfer_runtime.run_transfer(first.id)
    transfer_runtime.run_transfer(second.id)
    _wait_until(
        lambda: len(transfer_runtime._worker_threads) == 2,
        message="OpenSSH should run both transfers concurrently",
    )
    assert client.max_active_writes <= 2
    client.allow_write.set()
    _wait_for_terminal_state(transfer_runtime, first.id)
    _wait_for_terminal_state(transfer_runtime, second.id)


def test_shutdown_cancels_active_transfer_deterministically():
    """Race: shutdown while a transfer is mid-write must finish terminal."""

    owner = ClientId("client:owner")
    client = _BlockingSftpClient()
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(
        sftp_runtime,
        max_concurrent_transfers=1,
        max_queued_transfers=1,
        shutdown_timeout_seconds=2.0,
    )
    local_path = _temp_source(b"shutdown-race")
    prepared = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, local_path, "/remote/shutdown.txt"),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    _wait_until(
        client.write_started.is_set,
        message="transfer never reached write before shutdown",
    )
    # Release the write after shutdown is requested so the worker observes cancel.
    def _release_soon():
        time.sleep(0.05)
        client.allow_write.set()

    threading.Thread(target=_release_soon, daemon=True).start()
    transfer_runtime.shutdown()
    record = transfer_runtime._records[prepared.id]
    assert record.state in _TERMINAL_STATES
    assert record.state in {TransferState.CANCELLED, TransferState.FAILED}


# -- recursive transfers ------------------------------------------------------


def _tree_source(root, tree):
    """Create ``tree`` (relpath -> bytes) under ``root``; returns the root dir."""
    root = tempfile.mkdtemp(prefix="sshpilot-tree-")
    for rel, payload in tree.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path) or root, exist_ok=True)
        with open(path, "wb") as f:
            f.write(payload)
    return root


def _tree_request(service_id, local_path, remote_path, direction, policy):
    return StartTransferRequest(
        connection_id=ConnectionId("demo"),
        sftp_service_id=service_id,
        direction=direction,
        remote_path=remote_path,
        local_path=local_path,
        conflict_policy=policy,
        recursive=True,
    )


def test_recursive_upload_copies_directory_tree():
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_root = _tree_source(None, {
        "a.txt": b"aaa",
        "sub/b.txt": b"bbbb",
        "sub/deep/c.txt": b"ccccc",
    })

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, local_root, "/remote/dst", TransferDirection.UPLOAD,
                      TransferConflictPolicy.OVERWRITE),
        client_id=owner,
    )
    assert prepared.state is TransferState.QUEUED
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.COMPLETED
    assert summary.bytes_total == 12
    assert client.files["/remote/dst/a.txt"] == b"aaa"
    assert client.files["/remote/dst/sub/b.txt"] == b"bbbb"
    assert client.files["/remote/dst/sub/deep/c.txt"] == b"ccccc"
    assert "/remote/dst" in client.dirs
    assert "/remote/dst/sub/deep" in client.dirs


def test_recursive_upload_skips_existing_files_with_skip_policy():
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    client.files["/remote/dst/a.txt"] = b"existing"
    client.dirs.add("/remote/dst")
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_root = _tree_source(None, {"a.txt": b"aaa", "b.txt": b"bbb"})

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, local_root, "/remote/dst", TransferDirection.UPLOAD,
                      TransferConflictPolicy.SKIP),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.COMPLETED
    assert client.files["/remote/dst/a.txt"] == b"existing"
    assert client.files["/remote/dst/b.txt"] == b"bbb"


def test_recursive_upload_missing_source_fails():
    owner = ClientId("client:owner")
    sftp_runtime, service_id, _client = _make_ready_sftp_service(owner)
    transfer_runtime = TransferRuntime(sftp_runtime)

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, "/no/such/dir", "/remote/dst", TransferDirection.UPLOAD,
                      TransferConflictPolicy.OVERWRITE),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.FAILED
    assert summary.failure.code is SftpFailureCode.LOCAL_SOURCE_DIRECTORY_NOT_FOUND
    assert summary.failure.error_code is ErrorCode.TRANSFER_IO_FAILED


def test_recursive_download_copies_directory_tree(tmp_path):
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    client.files.update({
        "/home/user/docs/a.txt": b"aaa",
        "/home/user/docs/sub/b.txt": b"bbbb",
    })
    client.dirs.update({"/home/user/docs", "/home/user/docs/sub"})
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_dst = tmp_path / "docs-copy"

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, str(local_dst), "/home/user/docs", TransferDirection.DOWNLOAD,
                      TransferConflictPolicy.OVERWRITE),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.COMPLETED
    assert summary.bytes_total == 7
    assert (local_dst / "a.txt").read_bytes() == b"aaa"
    assert (local_dst / "sub" / "b.txt").read_bytes() == b"bbbb"


@pytest.mark.parametrize("is_dir", [False, True])
@pytest.mark.parametrize(
    "listed_name",
    ["../escaped", "sub/../../escaped", "{outside}/escaped", "", ".."]
    + (["..\escaped", "{outside}\escaped", "C:escaped", "f.txt:stream"]
       if sys.platform == "win32" else []),
)
def test_recursive_download_refuses_listed_names_that_leave_the_destination(
    tmp_path, listed_name, is_dir
):
    outside = tmp_path / "outside"
    outside.mkdir()
    listed_name = listed_name.format(outside=outside)

    class _HostileListing(_RecursiveSftpClient):
        def listdir_attr(self, path):
            return [SimpleNamespace(
                filename=listed_name,
                st_size=3,
                is_dir=lambda: is_dir,
                is_symlink=lambda: False,
            )]

        def open_handle(self, path, flags, attr=None):
            self.files[path] = b"bad"
            return super().open_handle(path, flags, attr)

    owner = ClientId("client:owner")
    client = _HostileListing()
    client.dirs.add("/home/user/docs")
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_dst = tmp_path / "chosen" / "docs-copy"

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, str(local_dst), "/home/user/docs", TransferDirection.DOWNLOAD,
                      TransferConflictPolicy.OVERWRITE),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.FAILED
    assert list(outside.iterdir()) == []
    assert [p.name for p in (tmp_path / "chosen").iterdir()] == [local_dst.name]
    assert list(local_dst.iterdir()) == []


def test_recursive_download_renames_existing_files(tmp_path):
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    client.files["/home/user/docs/a.txt"] = b"remote"
    client.dirs.add("/home/user/docs")
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_dst = tmp_path / "docs-copy"
    local_dst.mkdir()
    (local_dst / "a.txt").write_text("local")

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, str(local_dst), "/home/user/docs", TransferDirection.DOWNLOAD,
                      TransferConflictPolicy.RENAME),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.COMPLETED
    assert (local_dst / "a.txt").read_text() == "local"
    assert (local_dst / "a (1).txt").read_bytes() == b"remote"


def test_recursive_download_source_not_directory_fails(tmp_path):
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    client.files["/home/user/file.txt"] = b"x"
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, str(tmp_path / "dst"), "/home/user/file.txt",
                      TransferDirection.DOWNLOAD, TransferConflictPolicy.OVERWRITE),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.FAILED


def test_recursive_transfer_cancel_marks_cancelled(tmp_path):
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    client.files["/home/user/docs/a.txt"] = b"aaa"
    client.dirs.add("/home/user/docs")
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, str(tmp_path / "dst"), "/home/user/docs",
                      TransferDirection.DOWNLOAD, TransferConflictPolicy.OVERWRITE),
        client_id=owner,
    )
    assert transfer_runtime.prepare_cancel_transfer(
        CancelTransferRequest(transfer_id=prepared.id), client_id=owner
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = transfer_runtime.get_transfer(prepared.id)
    assert summary.state is TransferState.CANCELLED


def test_non_recursive_dir_upload_rejected():
    owner = ClientId("client:owner")
    sftp_runtime, service_id, _client = _make_ready_sftp_service(owner)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_root = _tree_source(None, {"a.txt": b"a"})

    prepared = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, local_root, "/remote/dst"),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.FAILED
    assert summary.failure.code is SftpFailureCode.LOCAL_SOURCE_FILE_NOT_FOUND
    assert summary.failure.error_code is ErrorCode.TRANSFER_IO_FAILED


def test_recursive_upload_skip_policy_reaches_full_progress():
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    client.files["/remote/dst/a.txt"] = b"existing"
    client.dirs.add("/remote/dst")
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_root = _tree_source(None, {"a.txt": b"aaa", "b.txt": b"bbb"})

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, local_root, "/remote/dst", TransferDirection.UPLOAD,
                      TransferConflictPolicy.SKIP),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.COMPLETED
    assert summary.bytes_total == 6
    assert summary.bytes_completed == summary.bytes_total


def test_recursive_download_skip_policy_reaches_full_progress(tmp_path):
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    client.files.update({
        "/home/user/docs/a.txt": b"remote-a",
        "/home/user/docs/b.txt": b"bbb",
    })
    client.dirs.add("/home/user/docs")
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_dst = tmp_path / "docs-copy"
    local_dst.mkdir()
    (local_dst / "a.txt").write_text("local-a")

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, str(local_dst), "/home/user/docs",
                      TransferDirection.DOWNLOAD, TransferConflictPolicy.SKIP),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.COMPLETED
    assert summary.bytes_total == 11
    assert summary.bytes_completed == summary.bytes_total
    assert (local_dst / "a.txt").read_text() == "local-a"


def test_recursive_download_never_descends_into_symlinked_dirs(tmp_path):
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    client.files.update({
        "/home/user/docs/a.txt": b"aaa",
        "/home/user/secret/s.txt": b"secret",
        "/home/user/docs/linkdir": b"dereferenced",
    })
    client.dirs.update({"/home/user/docs", "/home/user/secret"})
    client.links["/home/user/docs/linkdir"] = "/home/user/secret"
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_dst = tmp_path / "docs-copy"

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, str(local_dst), "/home/user/docs",
                      TransferDirection.DOWNLOAD, TransferConflictPolicy.OVERWRITE),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.COMPLETED
    assert (local_dst / "a.txt").read_bytes() == b"aaa"
    assert (local_dst / "linkdir").read_bytes() == b"dereferenced"
    assert not (local_dst / "secret").exists()
    assert not (local_dst / "s.txt").exists()
    assert client.listdir_paths == ["/home/user/docs"]


def test_recursive_upload_rejects_symlink_root(tmp_path):
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    target = _tree_source(None, {"secret.txt": b"secret"})
    link = tmp_path / "upload-link"
    link.symlink_to(target, target_is_directory=True)

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, str(link), "/remote/dst", TransferDirection.UPLOAD,
                      TransferConflictPolicy.OVERWRITE),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.FAILED
    assert summary.failure.code is SftpFailureCode.RECURSIVE_UPLOAD_SYMLINK_UNSUPPORTED
    assert summary.failure.error_code is ErrorCode.TRANSFER_IO_FAILED
    assert client.files == {}


def test_recursive_download_rejects_symlink_root(tmp_path):
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    client.files.update({
        "/home/user/secret/s.txt": b"secret",
    })
    client.dirs.update({"/home/user/secret", "/home/user"})
    client.links["/home/user/download-link"] = "/home/user/secret"
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_dst = tmp_path / "dst"

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, str(local_dst), "/home/user/download-link",
                      TransferDirection.DOWNLOAD, TransferConflictPolicy.OVERWRITE),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.FAILED
    assert summary.failure.code is SftpFailureCode.RECURSIVE_DOWNLOAD_SYMLINK_UNSUPPORTED
    assert summary.failure.error_code is ErrorCode.TRANSFER_IO_FAILED
    assert not local_dst.exists()


def test_ensure_remote_dir_handles_real_sftp_missing_code():
    from sshpilot.sftp import protocol as sftp_proto

    owner = ClientId("client:owner")

    class _RealStatClient(_RecursiveSftpClient):
        def stat(self, path):
            if path in self.files or path in self.dirs:
                return super().stat(path)
            raise sftp_proto.SFTPError(sftp_proto.FX_NO_SUCH_FILE, "No such file")

    client = _RealStatClient()
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_root = _tree_source(None, {"a.txt": b"aaa"})

    prepared = transfer_runtime.prepare_start_transfer(
        _tree_request(service_id, local_root, "/remote/newdir", TransferDirection.UPLOAD,
                      TransferConflictPolicy.OVERWRITE),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.COMPLETED
    assert "/remote/newdir" in client.dirs
    assert client.files["/remote/newdir/a.txt"] == b"aaa"


def test_finish_completed_reconciles_single_file_skip():
    owner = ClientId("client:owner")
    client = _RecursiveSftpClient()
    client.files["/remote/file.txt"] = b"existing"
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    local_source = _temp_source(b"new content")

    prepared = transfer_runtime.prepare_start_transfer(
        StartTransferRequest(
            connection_id=ConnectionId("demo"),
            sftp_service_id=service_id,
            direction=TransferDirection.UPLOAD,
            remote_path="/remote/file.txt",
            local_path=local_source,
            conflict_policy=TransferConflictPolicy.SKIP,
        ),
        client_id=owner,
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)

    assert summary.state is TransferState.COMPLETED
    assert summary.bytes_total == 11
    assert summary.bytes_completed == summary.bytes_total


def test_transfer_runtime_client_can_interact_owner_only():
    owner = ClientId("client:owner")
    other = ClientId("client:other")
    sftp_runtime, _service_id, _client = _make_ready_sftp_service(owner)
    backend = _FakeScpBackend()
    transfer_runtime = TransferRuntime(sftp_runtime, scp_backend=backend)
    try:
        prepared = transfer_runtime.prepare_start_scp_transfer(
            _scp_request(), client_id=owner
        )
        assert transfer_runtime.client_can_interact(prepared.id, owner)
        assert not transfer_runtime.client_can_interact(prepared.id, other)
        assert not transfer_runtime.client_can_interact(
            TransferId("transfer-999999"), owner
        )
    finally:
        transfer_runtime.shutdown()


def test_transfer_runtime_client_can_interact_denies_sftp_backed_transfers():
    """SFTP-backed transfers scope to the SFTP service id, never ``transfer-``."""
    owner = ClientId("client:owner")
    sftp_runtime, service_id, _client = _make_ready_sftp_service(owner)
    transfer_runtime = TransferRuntime(sftp_runtime)
    try:
        prepared = transfer_runtime.prepare_start_transfer(
            StartTransferRequest(
                connection_id=ConnectionId("demo"),
                sftp_service_id=service_id,
                direction=TransferDirection.UPLOAD,
                remote_path="/remote/a.txt",
                local_path=_temp_source(b"data"),
                conflict_policy=TransferConflictPolicy.OVERWRITE,
            ),
            client_id=owner,
        )
        # A ``transfer-`` scope was never created for this transfer; the owner
        # must not be able to claim interactions under it.
        assert not transfer_runtime.client_can_interact(prepared.id, owner)
    finally:
        transfer_runtime.shutdown()


# -- stalled and dropped connections (#1435) --------------------------------


class _StallingSftpClient(_FakeSftpClient):
    """Write blocks like a dead link until the connection is aborted."""

    def __init__(self, stalled_for=10.0):
        super().__init__()
        self.write_started = threading.Event()
        self.aborted = threading.Event()
        self._stalled_for = stalled_for

    def stalled_for(self):
        return self._stalled_for

    def abort_stalled(self, seconds=None):
        self.aborted.set()

    def write(self, handle, offset, chunk):
        from sshpilot.sftp import protocol as sftp_proto

        self.write_started.set()
        if not self.aborted.wait(timeout=5.0):
            raise TimeoutError("stalled write was never aborted")
        raise sftp_proto.SFTPConnectionTimeout(3.0)


def test_cancel_of_a_stalled_upload_closes_the_connection_and_ends_cancelled():
    owner = ClientId("client:owner")
    client = _StallingSftpClient()
    sftp_runtime, service_id, _client = _make_ready_sftp_service(owner, client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    prepared = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source()), client_id=owner
    )
    transfer_runtime.run_transfer(prepared.id)
    assert client.write_started.wait(2)

    transfer_runtime.prepare_cancel_transfer(
        CancelTransferRequest(transfer_id=prepared.id), client_id=owner
    )

    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)
    assert client.aborted.is_set()
    assert summary.state is TransferState.CANCELLED
    assert summary.failure is None


def test_cancel_does_not_close_a_connection_that_is_answering():
    owner = ClientId("client:owner")
    client = _StallingSftpClient(stalled_for=0.0)
    sftp_runtime, service_id, _client = _make_ready_sftp_service(owner, client)
    transfer_runtime = TransferRuntime(sftp_runtime)
    prepared = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source()), client_id=owner
    )
    transfer_runtime.run_transfer(prepared.id)
    assert client.write_started.wait(2)
    transfer_runtime.prepare_cancel_transfer(
        CancelTransferRequest(transfer_id=prepared.id), client_id=owner
    )
    time.sleep(0.2)
    assert not client.aborted.is_set()
    client.aborted.set()  # let the worker finish
    assert _wait_for_terminal_state(
        transfer_runtime, prepared.id
    ).state is TransferState.CANCELLED


@pytest.mark.parametrize(
    ("error", "code"),
    [
        ("timeout", SftpFailureCode.CONNECTION_TIMED_OUT),
        ("lost", SftpFailureCode.CONNECTION_LOST),
    ],
)
def test_dropped_connection_fails_with_its_own_reason(error, code):
    from sshpilot.sftp import protocol as sftp_proto

    class _Dropping(_FakeSftpClient):
        def write(self, handle, offset, chunk):
            if error == "timeout":
                raise sftp_proto.SFTPConnectionTimeout(30.0)
            raise sftp_proto.SFTPError(sftp_proto.FX_CONNECTION_LOST, "lost")

    owner = ClientId("client:owner")
    sftp_runtime, service_id, _client = _make_ready_sftp_service(owner, _Dropping())
    transfer_runtime = TransferRuntime(sftp_runtime)
    prepared = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source()), client_id=owner
    )
    transfer_runtime.run_transfer(prepared.id)
    summary = _wait_for_terminal_state(transfer_runtime, prepared.id)
    assert summary.state is TransferState.FAILED
    assert summary.failure.code is code


def test_upload_temp_names_are_unguessable():
    # ANT-2026-N5QEYD1R: counter names could be pre-planted as symlinks.
    from sshpilot.daemon.transfer_runtime import _TEMP_PREFIX, _remote_temp_name

    names = {_remote_temp_name() for _ in range(100)}
    assert len(names) == 100
    assert all(n.startswith(_TEMP_PREFIX) and len(n) == len(_TEMP_PREFIX) + 24 for n in names)


def test_worker_that_finds_its_transfer_cancelling_frees_its_slot():
    # ANT-2026-BR0GPYHP: a transfer closed while queued left its worker slot
    # taken; four such closes stalled every later transfer.
    owner = ClientId("client:owner")
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=_BlockingSftpClient())
    transfer_runtime = TransferRuntime(sftp_runtime, max_concurrent_transfers=1)
    summary = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source(), "/remote/a.txt"), client_id=owner
    )
    record = transfer_runtime._records[summary.id]
    with transfer_runtime._lock:
        transfer_runtime._register_worker_thread_locked(summary.id)
        record.state = TransferState.CANCELLING
    transfer_runtime._transfer_worker(summary.id)
    assert summary.id not in transfer_runtime._worker_threads
    assert transfer_runtime.get_transfer(summary.id).state is TransferState.CANCELLED


def test_worker_whose_service_is_gone_frees_its_slot(monkeypatch):
    owner = ClientId("client:owner")
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=_BlockingSftpClient())
    transfer_runtime = TransferRuntime(sftp_runtime, max_concurrent_transfers=1)
    summary = transfer_runtime.prepare_start_transfer(
        _upload_request(service_id, _temp_source(), "/remote/a.txt"), client_id=owner
    )

    def gone(*_args, **_kwargs):
        raise SshPilotError(ErrorCode.SFTP_SERVICE_NOT_FOUND, "gone")

    monkeypatch.setattr(sftp_runtime, "acquire_active_client", gone)
    with transfer_runtime._lock:
        transfer_runtime._register_worker_thread_locked(summary.id)
    transfer_runtime._transfer_worker(summary.id)
    assert summary.id not in transfer_runtime._worker_threads
    assert transfer_runtime.get_transfer(summary.id).state is TransferState.FAILED


# -- what a server may send ---------------------------------------------------


class _EndlessSftpClient(_RecursiveSftpClient):
    """Lists a tiny file, then sends *chunks* chunks of 1000 bytes for it."""

    chunks = 50

    def iter_read(self, handle, offset=0, length=None):
        for _ in range(self.chunks):
            yield b"x" * 1000


def _run_download(client, local_path, *, recursive=True, max_bytes=None):
    owner = ClientId("client:owner")
    sftp_runtime, service_id, _ = _make_ready_sftp_service(owner, client=client)
    runtime = TransferRuntime(sftp_runtime)
    prepared = runtime.prepare_start_transfer(
        StartTransferRequest(
            connection_id=ConnectionId("demo"),
            sftp_service_id=service_id,
            direction=TransferDirection.DOWNLOAD,
            remote_path="/r" if recursive else "/r/log",
            local_path=str(local_path),
            conflict_policy=TransferConflictPolicy.OVERWRITE,
            recursive=recursive,
        ),
        client_id=owner,
        max_bytes=max_bytes,
    )
    runtime.run_transfer(prepared.id)
    return _wait_for_terminal_state(runtime, prepared.id)


@pytest.mark.parametrize("allowed, state", [
    (100_000, TransferState.COMPLETED),  # a file that grew is still copied
    (10_000, TransferState.FAILED),
])
def test_folder_download_stops_a_file_that_never_ends(tmp_path, monkeypatch, allowed, state):
    monkeypatch.setattr(transfer_runtime_module, "MAX_TREE_EXCESS_BYTES", allowed)
    client = _EndlessSftpClient()
    client.dirs.add("/r")
    client.files["/r/log"] = b"12345"
    assert _run_download(client, tmp_path / "dst").state is state
    left = [p.name for p in (tmp_path / "dst").iterdir()]
    assert left == (["log"] if state is TransferState.COMPLETED else [])


def test_folder_download_stops_at_too_many_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer_runtime_module, "MAX_TREE_ENTRIES", 3)
    client = _RecursiveSftpClient()
    client.dirs.add("/r")
    for index in range(4):
        client.files[f"/r/{index}"] = b"x"
    assert _run_download(client, tmp_path / "dst").state is TransferState.FAILED


@pytest.mark.parametrize("limit, state", [
    (50_000, TransferState.COMPLETED),
    (49_999, TransferState.FAILED),
])
def test_download_limit_counts_received_bytes(tmp_path, limit, state):
    client = _EndlessSftpClient()
    client.files["/r/log"] = b"12345"
    target = tmp_path / "log"
    assert _run_download(client, target, recursive=False, max_bytes=limit).state is state
    assert target.exists() is (state is TransferState.COMPLETED)
