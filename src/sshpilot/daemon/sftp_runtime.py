"""Daemon-owned SFTP service lifecycle (``ssh … -s sftp``) and remote FS ops.

Mirrors the shape of :mod:`sshpilot.daemon.session_runtime`: a
``prepare_open``/``start`` pair for non-blocking startup, an explicit state
machine with public events, and a pluggable process runner so this module can
be unit-tested without spawning real ``ssh`` subprocesses. All remote
filesystem operations are blocking network calls and must be invoked from a
daemon command worker (see ``dispatch.py``); they are serialized per service
by :class:`~sshpilot.daemon.command_executor.BoundedCommandExecutor` using the
service id as the command key. File *replacements* are additionally serialized
per target inside the runtime: the complete compare-and-replace sequence (read,
revision compare, backup, temporary write, atomic replace, publish) runs under
a per-target lock keyed by target kind, service id, and canonical/validated
path, so concurrent same-revision replacements yield one success and one
``FILE_REVISION_CONFLICT`` without blocking unrelated services or paths.

Interaction/host-key trust reuses :class:`~sshpilot.daemon.session_runtime.SessionLaunchSpec`
and the existing :class:`~sshpilot.daemon.interaction_broker.InteractionBroker`
unchanged — an SFTP service's public id is passed as the spec's
``session_id`` so the broker (and this module's own ``CoreEvent``s) can key
interaction eligibility exactly like a terminal session. No new askpass or
trust path is introduced.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import posixpath
import secrets
import stat as stat_module
import subprocess
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Protocol, Sequence, Set, Tuple

from sshpilot.core.connection_sharing import ConnectionSharingTracker
from sshpilot.sftp.server_limits import parse_remote_software_version
from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.events import (
    CoreEvent,
    CoreEventCallback,
    EventPublisher,
    EventType,
    Subscription,
)
from sshpilot.api.models.common import (
    ClientId,
    ConnectionId,
    SessionId,
    SftpServiceId,
    utc_now,
)
from sshpilot.api.models.operations import (
    SFTP_FAILURE_CODE_DETAIL,
    AttachSftpRequest,
    CloseSftpRequest,
    ListDirectoryRequest,
    ListDirectoryResult,
    OpenSftpRequest,
    OperationKind,
    OperationSummary,
    RemoteFileEntry,
    RemoteFileType,
    SftpFailure,
    SftpFailureCode,
    SftpChmodRequest,
    SftpCopyRequest,
    SftpCreateFileRequest,
    SftpCreateFileResult,
    SftpDirectorySizeRequest,
    SftpDirectorySizeResult,
    SftpFileAccess,
    SftpFileTarget,
    SftpFilesystemUsage,
    SftpIdNames,
    SftpPathRequest,
    SftpResolveIdsRequest,
    SftpRemoveFailure,
    SftpRemoveResult,
    SFTP_REMOVE_CHUNK_SIZE,
    SftpReadFileRequest,
    SftpReadFileResult,
    SftpRenameRequest,
    SftpReplaceFileRequest,
    SftpReplaceFileResult,
    SftpServiceState,
    SftpServiceSummary,
    SftpSymlinkRequest,
)
from sshpilot.api.remote_path import (
    RemotePathError,
    remote_path_basename,
    remote_path_join,
    validate_remote_path,
)
from sshpilot.api.sftp_identity import new_sftp_id
from sshpilot.sftp import protocol as sftp_proto
from sshpilot.sftp.client import OpenSSHSFTPClient
from sshpilot.logging_support import log_context
from sshpilot.platform.fs import makedirs_private
from sshpilot.platform.windows.acl import chmod_private

from .operation_runtime import OperationCancelled
from .session_runtime import SessionLaunchSpec

from .process_registry import KIND_SFTP, forget_owned_process, record_owned_process_or_abandon


if TYPE_CHECKING:  # annotations only; the client API imports every model
    from sshpilot.api.client import SshPilotClient

logger = logging.getLogger(__name__)

# Past everything that may precede SFTP's first reply: a host key question
# (180 s) and a security key touch (600 s) wait for the user.
_HANDSHAKE_TIMEOUT_SECONDS = 900.0

DEFAULT_MAX_RETAINED_CLOSED_SERVICES = 50
DEFAULT_LIST_LIMIT = 2000
DEFAULT_MAX_FILE_BYTES = 1024 * 1024
DEFAULT_CONNECT_TIMEOUT_SECONDS = 30.0
DEFAULT_TERMINATE_GRACE_SECONDS = 2.0
DEFAULT_PROCESS_POLL_INTERVAL = 0.02
# A server that sends nothing for this long while requests wait is treated as
# gone and its connection closed (FileZilla's "Timeout", 20 s by default;
# a little longer here for slow servers). ssh's keepalive alone took ~60 s,
# or never with ServerAliveInterval 0 (#1435).
DEFAULT_INACTIVITY_TIMEOUT_SECONDS = 30.0
_LOCAL_AUTHORIZED_KEYS_MARKER = "~/.ssh/authorized_keys"

SftpExitCallback = Callable[[Optional[int]], None]


def _file_revision(content: bytes, exists: bool) -> str:
    if not exists:
        return "absent"
    return hashlib.sha256(content).hexdigest()


def _coarse_progress(processed: int, pending: int) -> float:
    """Monotonic bounded walk progress from completed/pending entry counts."""
    if pending <= 0:
        return 1.0
    return min(0.99, processed / (processed + pending))


def _read_local_authorized_keys() -> tuple[str, bytes, int | None]:
    path = os.path.expanduser(_LOCAL_AUTHORIZED_KEYS_MARKER)
    try:
        with open(path, "rb") as handle:
            content = handle.read(DEFAULT_MAX_FILE_BYTES + 1)
        mode = os.stat(path).st_mode & 0o7777
    except FileNotFoundError:
        return path, b"", None
    except OSError as exc:
        raise SshPilotError(
            ErrorCode.REMOTE_PERMISSION_DENIED,
            "The local authorized_keys file could not be read",
        ) from exc
    if len(content) > DEFAULT_MAX_FILE_BYTES:
        raise SshPilotError(
            ErrorCode.FILE_CONTENT_TOO_LARGE,
            "The authorized_keys file is too large",
        )
    return path, content, mode


def _argv_with_remote_banner_logging(argv: Tuple[str, ...]) -> Tuple[str, ...]:
    """Ensure OpenSSH logs the remote software banner on stderr (DEBUG1).

    Dropbear vs OpenSSH must be read from the SSH handshake — SFTP extensions
    alone are insufficient because OpenWrt often runs Dropbear SSH with an
    OpenSSH ``sftp-server`` subsystem.
    """
    if not argv:
        return argv
    # Already verbose enough (``-v`` / ``-vv`` / explicit LogLevel).
    for item in argv[1:]:
        if item in {"-v", "-vv", "-vvv"} or item.startswith("LogLevel="):
            return argv
        if item.startswith("-o") and "LogLevel=" in item:
            return argv
    # Scan paired ``-o LogLevel=…`` forms.
    for index, item in enumerate(argv[1:], start=1):
        if item == "-o" and index + 1 < len(argv) and argv[index + 1].startswith(
            "LogLevel="
        ):
            return argv
    return (argv[0], "-o", "LogLevel=DEBUG1", *argv[1:])


def _drain_ssh_stderr_for_banner(
    stream,
    holder: Dict[str, Optional[str]],
    on_sharing: Optional[Callable[[Any], None]] = None,
) -> None:
    """Read ssh stderr until EOF; keep the first remote-software banner token.

    The same DEBUG1 stream says what the launch did with the host's shared
    connection; *on_sharing* receives that once, when it is settled.
    """
    tracker = ConnectionSharingTracker() if on_sharing is not None else None
    try:
        while True:
            line = stream.readline()
            if not line:
                break
            if holder.get("software") and (
                tracker is None or tracker.decided is not None
            ):
                continue
            try:
                text = line.decode("utf-8", errors="replace")
            except AttributeError:
                text = str(line)
            if tracker is not None and tracker.feed_line(text) is not None:
                try:
                    on_sharing(tracker.take())
                except Exception:  # pragma: no cover - best effort
                    logger.debug("SFTP sharing report failed", exc_info=True)
            if holder.get("software"):
                continue
            software = parse_remote_software_version(text)
            if software:
                holder["software"] = software
    except Exception:  # pragma: no cover - best-effort drain
        pass
    finally:
        try:
            stream.close()
        except Exception:  # pragma: no cover - best effort
            pass


class SftpProcessHandle(Protocol):
    """Owned SFTP transport: a live client plus its underlying process."""

    client: OpenSSHSFTPClient

    def terminate(self) -> None: ...

    def wait(self, timeout: float) -> bool:
        """Return True once the underlying process has exited."""
        ...


class SftpProcessRunner(Protocol):
    """Narrow launch boundary, mirroring ``SessionProcessRunner``."""

    def start(
        self, spec: SessionLaunchSpec, on_exit: SftpExitCallback
    ) -> SftpProcessHandle: ...

    def close(self) -> None: ...


class UnsupportedSftpProcessRunner:
    """Default runner until a daemon launch builder is wired in."""

    def start(
        self, spec: SessionLaunchSpec, on_exit: SftpExitCallback
    ) -> SftpProcessHandle:
        del on_exit
        raise SshPilotError(
            ErrorCode.SFTP_SERVICE_NOT_READY,
            "SFTP service startup requires daemon runtime support",
            connection_id=spec.connection_id,
        )

    def close(self) -> None:
        return


class _SubprocessSftpHandle:
    def __init__(
        self,
        process: "subprocess.Popen",
        client: OpenSSHSFTPClient,
        on_exit: SftpExitCallback,
        unregister: Callable[["_SubprocessSftpHandle"], None],
        *,
        remote_software: Optional[str] = None,
        stderr_thread: Optional[threading.Thread] = None,
    ) -> None:
        self._process = process
        self.client = client
        self._on_exit = on_exit
        self._unregister = unregister
        self.remote_software = remote_software
        self._stderr_thread = stderr_thread
        self._lock = threading.Lock()
        self._terminated = False
        self._notified = False

    def terminate(self) -> None:
        with self._lock:
            if self._terminated:
                return
            self._terminated = True
        try:
            self.client.close()
        except Exception:  # pragma: no cover - best effort
            pass
        if self._process.poll() is None:
            try:
                self._process.terminate()
            except Exception:  # pragma: no cover - best effort
                pass
        # Unblock a stuck stderr reader so terminate/wait cannot deadlock.
        # Off this thread: close() waits for the drain thread's readline, so
        # while a server kept ssh alive after SIGTERM it never returned, the
        # grace period before SIGKILL never started, and the command worker
        # that closed the tab stayed busy for good.
        stderr = self._process.stderr
        if stderr is not None:
            def _close_stderr() -> None:
                try:
                    stderr.close()
                except Exception:  # pragma: no cover - best effort
                    pass

            threading.Thread(
                target=_close_stderr, name="sshpilot-sftp-stderr-close", daemon=True
            ).start()

    def wait(self, timeout: float) -> bool:
        try:
            return_code = self._process.wait(timeout=max(0.0, timeout))
        except subprocess.TimeoutExpired:
            return False
        self._notify(return_code)
        return True

    def poll_and_notify(self) -> bool:
        return_code = self._process.poll()
        if return_code is None:
            return False
        self._notify(return_code)
        return True

    def _notify(self, return_code: int) -> None:
        with self._lock:
            if self._notified:
                return
            self._notified = True
        forget_owned_process(self._process.pid)
        self._unregister(self)
        if self._stderr_thread is not None and self._stderr_thread.is_alive():
            self._stderr_thread.join(timeout=0.5)
        self._on_exit(return_code)


class SubprocessSftpProcessRunner:
    """Spawn ``ssh … -s sftp`` and perform the blocking SFTP handshake.

    ``command_builder`` is the daemon-internal injection point (never reached
    through the wire protocol) that returns the canonical argv/env for one
    SFTP launch — production wiring goes through the same
    ``InteractionBroker``/askpass path as terminal sessions (see
    ``DaemonServer._prepare_sftp_launch``).

    A shared reaper thread polls live handles the same way
    ``SubprocessSessionProcessRunner`` does, so an unexpected ``ssh`` exit
    (network drop, remote reboot) fails the SFTP service immediately instead
    of leaving the file-manager tab READY until the next operation.
    """

    def __init__(
        self,
        command_builder: Callable[[SessionLaunchSpec], Tuple[Sequence[str], Dict[str, str]]],
        *,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        poll_interval: float = DEFAULT_PROCESS_POLL_INTERVAL,
        sharing_reporter: Optional[Any] = None,
        inactivity_timeout: Optional[float] = DEFAULT_INACTIVITY_TIMEOUT_SECONDS,
    ) -> None:
        if not callable(command_builder):
            raise TypeError("SFTP command builder must be callable")
        self._inactivity_timeout = inactivity_timeout
        #: Logs and publishes each launch's connection-sharing outcome
        #: (``daemon.connection_sharing.ConnectionSharingReporter``).
        self._sharing_reporter = sharing_reporter
        if poll_interval <= 0:
            raise ValueError("SFTP process poll interval must be positive")
        self._command_builder = command_builder
        self._connect_timeout = float(connect_timeout)
        self._poll_interval = float(poll_interval)
        self._condition = threading.Condition()
        self._handles: Set[_SubprocessSftpHandle] = set()
        self._closed = False
        self._thread = threading.Thread(
            target=self._reaper_main,
            name="sshpilot-sftp-reaper",
            daemon=True,
        )
        self._thread.start()

    def start(
        self, spec: SessionLaunchSpec, on_exit: SftpExitCallback
    ) -> SftpProcessHandle:
        argv, environment = self._command_builder(spec)
        argv = tuple(argv)
        if not argv or any(type(item) is not str or not item for item in argv):
            raise SshPilotError(
                ErrorCode.SFTP_SERVICE_NOT_READY,
                "The SFTP launch command is invalid",
                connection_id=spec.connection_id,
            )
        argv = _argv_with_remote_banner_logging(argv)
        with self._condition:
            if self._closed:
                raise RuntimeError("SFTP process runner is closed")
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(environment),
            close_fds=True,
        )
        # Drain stderr continuously so a DEBUG LogLevel pipe cannot block ssh,
        # and capture the remote software banner for transfer concurrency.
        banner_holder: Dict[str, Optional[str]] = {"software": None}
        on_sharing = None
        reporter = self._sharing_reporter
        if reporter is not None:
            from sshpilot.api.models.connection_sharing import ConnectionSharingScope

            def on_sharing(observation, _spec=spec):
                reporter.report(
                    _spec.connection_id,
                    str(_spec.session_id),
                    ConnectionSharingScope.SFTP,
                    observation,
                )

        stderr_thread = threading.Thread(
            target=_drain_ssh_stderr_for_banner,
            args=(process.stderr, banner_holder, on_sharing),
            name="sshpilot-sftp-stderr",
            daemon=True,
        )
        stderr_thread.start()
        client = OpenSSHSFTPClient(
            process.stdin,
            process.stdout,
            on_close=lambda: self._terminate_process(process),
            inactivity_timeout=self._inactivity_timeout,
        )
        # The VERSION read has no timeout of its own: a server that never
        # answers held this command worker for good. Login
        # prompts come before it and expire on their own, so the bound is
        # well past them; ending ssh makes the read fail.
        handshake_guard = threading.Timer(
            _HANDSHAKE_TIMEOUT_SECONDS, self._terminate_process, args=(process,)
        )
        handshake_guard.daemon = True
        handshake_guard.start()
        try:
            client.start()
        except Exception as exc:
            handshake_guard.cancel()
            self._terminate_process(process)
            try:
                process.wait(timeout=self._connect_timeout)
            except Exception:  # pragma: no cover - defensive
                process.kill()
            if process.stderr is not None:
                try:
                    process.stderr.close()
                except Exception:  # pragma: no cover - best effort
                    pass
            stderr_thread.join(timeout=0.5)
            raise SshPilotError(
                ErrorCode.SFTP_SERVICE_NOT_READY,
                "The SFTP session could not be established",
                connection_id=spec.connection_id,
            ) from exc
        handshake_guard.cancel()
        # Banner is logged during SSH handshake, before SFTP VERSION returns.
        stderr_thread.join(timeout=0.2)
        remote_software = banner_holder.get("software")
        if remote_software:
            logger.debug(
                "SFTP remote SSH software=%s [connection=%s]",
                remote_software,
                spec.connection_id,
            )
        record_owned_process_or_abandon(process, kind=KIND_SFTP)
        handle = _SubprocessSftpHandle(
            process,
            client,
            on_exit,
            self._unregister,
            remote_software=remote_software,
            stderr_thread=stderr_thread,
        )
        with self._condition:
            if self._closed:
                handle.terminate()
                handle.wait(DEFAULT_TERMINATE_GRACE_SECONDS)
                raise RuntimeError("SFTP process runner is closed")
            self._handles.add(handle)
            self._condition.notify()
        return handle

    @staticmethod
    def _terminate_process(process: "subprocess.Popen") -> None:
        forget_owned_process(process.pid)
        if process.poll() is None:
            try:
                process.terminate()
            except Exception:  # pragma: no cover - best effort
                pass

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            handles = tuple(self._handles)
            self._condition.notify_all()
        for handle in handles:
            try:
                handle.terminate()
                handle.wait(DEFAULT_TERMINATE_GRACE_SECONDS)
            except Exception:  # pragma: no cover - best effort
                continue
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)

    def _unregister(self, handle: _SubprocessSftpHandle) -> None:
        with self._condition:
            self._handles.discard(handle)
            self._condition.notify_all()

    def _reaper_main(self) -> None:
        while True:
            with self._condition:
                if self._closed and not self._handles:
                    return
                handles = tuple(self._handles)
                if not handles:
                    self._condition.wait()
                    continue
            for handle in handles:
                handle.poll_and_notify()
            with self._condition:
                if self._handles and not self._closed:
                    self._condition.wait(self._poll_interval)


@dataclass
class _SftpRecord:
    service_id: SftpServiceId
    connection_id: ConnectionId
    state: SftpServiceState
    created_at: datetime
    started_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    owner_client_id: Optional[ClientId] = None
    attached_clients: Set[ClientId] = field(default_factory=set)
    failure: Optional[SftpFailure] = None
    handle: Optional[SftpProcessHandle] = None
    launch_spec: Optional[SessionLaunchSpec] = None
    close_scheduled: bool = False
    # Resolved home directory (REALPATH(".")), used to expand ``~`` paths.
    home: Optional[str] = None


@dataclass
class _TargetLockEntry:
    """One per-target replacement mutex plus its reference count."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0


_ALLOWED_TRANSITIONS = {
    SftpServiceState.CREATED: frozenset(
        {SftpServiceState.STARTING, SftpServiceState.FAILED, SftpServiceState.CLOSED}
    ),
    SftpServiceState.STARTING: frozenset(
        {SftpServiceState.READY, SftpServiceState.CLOSING, SftpServiceState.FAILED}
    ),
    SftpServiceState.READY: frozenset(
        {SftpServiceState.CLOSING, SftpServiceState.FAILED}
    ),
    SftpServiceState.CLOSING: frozenset(
        {SftpServiceState.CLOSED, SftpServiceState.FAILED}
    ),
    SftpServiceState.FAILED: frozenset({SftpServiceState.CLOSED}),
    SftpServiceState.CLOSED: frozenset(),
}


def is_valid_sftp_transition(current: SftpServiceState, target: SftpServiceState) -> bool:
    if not isinstance(current, SftpServiceState) or not isinstance(target, SftpServiceState):
        raise TypeError("SFTP transitions require SftpServiceState values")
    return target in _ALLOWED_TRANSITIONS[current]


_ERRNO_TO_ERROR_CODE = {
    errno.ENOENT: ErrorCode.REMOTE_PATH_NOT_FOUND,
    errno.EACCES: ErrorCode.REMOTE_PERMISSION_DENIED,
    errno.EPIPE: ErrorCode.SFTP_PROTOCOL_LOST,
}

_SFTP_STATUS_TO_ERROR_CODE = {
    sftp_proto.FX_NO_SUCH_FILE: ErrorCode.REMOTE_PATH_NOT_FOUND,
    sftp_proto.FX_PERMISSION_DENIED: ErrorCode.REMOTE_PERMISSION_DENIED,
    sftp_proto.FX_NO_CONNECTION: ErrorCode.SFTP_PROTOCOL_LOST,
    sftp_proto.FX_CONNECTION_LOST: ErrorCode.SFTP_PROTOCOL_LOST,
    sftp_proto.FX_OP_UNSUPPORTED: ErrorCode.REMOTE_UNSUPPORTED_OPERATION,
}

_GENERIC_SFTP_STATUS_TEXT = frozenset(
    {
        "",
        "Failure",
        "OK",
        "EOF",
        "No such file",
        "Permission denied",
        "Bad message",
        "No connection",
        "Connection lost",
        "Operation unsupported",
    }
)


class _SftpSummaryError(SshPilotError):
    """A direct-compatible error with structured summary presentation data."""

    def __init__(
        self,
        error_code: ErrorCode,
        message: str,
        failure_code: SftpFailureCode,
        *,
        parameters: Optional[Dict[str, str]] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(error_code, message, details=details)
        self.summary_failure = SftpFailure(
            code=failure_code,
            error_code=error_code,
            parameters=parameters or {},
        )


def _specific_server_diagnostic(error: SshPilotError) -> str:
    details = error.details
    if details.get("server_message_is_specific") is not True:
        return ""
    diagnostic = details.get("server_message")
    return diagnostic if type(diagnostic) is str else ""


def _lifecycle_failure(error: SshPilotError) -> SftpFailure:
    code = {
        ErrorCode.SERVER_BUSY: SftpFailureCode.COMMAND_QUEUE_FULL,
        ErrorCode.SFTP_PROTOCOL_LOST: SftpFailureCode.CONNECTION_LOST,
        ErrorCode.SFTP_SERVICE_NOT_FOUND: SftpFailureCode.SERVICE_NOT_FOUND,
    }.get(error.code, SftpFailureCode.SESSION_ESTABLISHMENT_FAILED)
    return SftpFailure(
        code=code,
        error_code=error.code,
        diagnostic=_specific_server_diagnostic(error),
    )


def _operation_failure(error: BaseException) -> SftpFailure:
    structured = getattr(error, "summary_failure", None)
    if type(structured) is SftpFailure:
        return structured
    if isinstance(error, SshPilotError):
        code = {
            ErrorCode.SFTP_PROTOCOL_LOST: SftpFailureCode.CONNECTION_LOST,
            ErrorCode.SFTP_SERVICE_NOT_FOUND: SftpFailureCode.SERVICE_NOT_FOUND,
            ErrorCode.SFTP_SERVICE_NOT_READY: SftpFailureCode.SERVICE_NOT_READY,
            ErrorCode.SERVICE_OWNER_REQUIRED: SftpFailureCode.SERVICE_OWNER_REQUIRED,
            ErrorCode.REMOTE_PATH_NOT_FOUND: SftpFailureCode.PATH_NOT_FOUND,
            ErrorCode.REMOTE_PERMISSION_DENIED: SftpFailureCode.PERMISSION_DENIED,
            ErrorCode.PERMISSION_DENIED: SftpFailureCode.PERMISSION_DENIED,
            ErrorCode.REMOTE_UNSUPPORTED_OPERATION: (
                SftpFailureCode.UNSUPPORTED_OPERATION
            ),
        }.get(error.code, SftpFailureCode.COMMAND_FAILED)
        return SftpFailure(
            code=code,
            error_code=error.code,
            diagnostic=_specific_server_diagnostic(error),
        )
    return SftpFailure(
        code=SftpFailureCode.OPERATION_FAILED_UNEXPECTEDLY,
        error_code=ErrorCode.INTERNAL_ERROR,
    )


def _validate_path(value: Any, field_name: str = "remote path") -> str:
    """Validate a remote path, converting failures into a stable error code.

    Blocking filesystem ops run on a command worker (see module docstring),
    so a bare ``ValueError`` here would otherwise surface to the client as an
    opaque ``INTERNAL_ERROR`` (see ``DaemonServer._submit_deferred``).
    """

    try:
        return validate_remote_path(value, field_name=field_name)
    except RemotePathError as exc:
        raise SshPilotError(ErrorCode.INVALID_REQUEST, str(exc)) from exc


# Bytes a remote-to-remote copy holds at once when the server cannot copy for it.
_COPY_BLOCK = 1024 * 1024


def _staging_path(destination: str) -> str:
    """A hidden sibling of *destination*, unique to one copy, that the copy
    writes before publishing it under the real name.

    The name has a fixed length (47 bytes) and never includes the
    destination's own: a valid 255-byte name must still copy on a
    filesystem that limits a name to 255 bytes.
    """
    directory = posixpath.dirname(destination)
    return posixpath.join(directory, f".sshpilot-{secrets.token_hex(16)}.part")


def _server_side_copy(client: Any, source_file: Any, destination_file: Any) -> bool:
    """Copy through the ``copy-data`` extension when the server offers it.

    Returns False, having written nothing, when the caller must stream the
    bytes itself.
    """
    supports_copy_data = getattr(client, "supports_copy_data", None)
    if not (callable(supports_copy_data) and supports_copy_data()):
        return False
    try:
        client.copy_data(source_file.handle, destination_file.handle)
    except sftp_proto.SFTPError as exc:
        if exc.code == sftp_proto.FX_CONNECTION_LOST:
            raise
        logger.debug("Server-side copy failed; streaming instead: %s", exc)
        return False
    return True


class _DestinationSideError(Exception):
    """A failure on the receiving service of a copy between two services.

    Carries the record it happened on, so the error is mapped (and a dead
    connection failed) on the destination, not the source.
    """

    def __init__(self, error: BaseException, record: Any) -> None:
        super().__init__(str(error))
        self.error = error
        self.record = record


def _unwrap_destination_error(exc: BaseException) -> BaseException:
    return exc.error if isinstance(exc, _DestinationSideError) else exc


_DESTINATION_OBJECT_FACTORIES = frozenset({"open", "stream_writer"})


class _DestinationSide:
    """Proxy for the destination client (and the files it opens) of a copy
    between services: every failure is re-raised tagged with its record."""

    def __init__(self, target: Any, record: Any) -> None:
        self._target = target
        self._record = record

    def _call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except (_DestinationSideError, OperationCancelled):
            raise
        except Exception as exc:
            raise _DestinationSideError(exc, self._record) from exc

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._target, name)
        if not callable(attr):
            return attr
        if name in _DESTINATION_OBJECT_FACTORIES:
            # What these return writes to the destination too: its failures
            # must stay tagged with the destination's record.
            return lambda *a, **k: _DestinationSide(self._call(attr, *a, **k), self._record)
        return lambda *a, **k: self._call(attr, *a, **k)

    def __enter__(self) -> "_DestinationSide":
        self._call(self._target.__enter__)
        return self

    def __exit__(self, exc_type, exc, tb) -> Any:
        return self._call(self._target.__exit__, exc_type, exc, tb)


def _remote_path_is_descendant(source: str, destination: str) -> bool:
    source = posixpath.normpath(source)
    destination = posixpath.normpath(destination)
    if source in ("", ".", "/"):
        return False
    return destination == source or destination.startswith(source.rstrip("/") + "/")


def _is_missing_path_error(exc: BaseException) -> bool:
    if isinstance(exc, sftp_proto.SFTPError):
        return exc.code == sftp_proto.FX_NO_SUCH_FILE
    return isinstance(exc, FileNotFoundError)


def _reject_protected_recursive_delete(path: str, *, home: Optional[str]) -> None:
    """Refuse a recursive delete of the filesystem root or the login directory.

    Relative paths resolve against the login directory on the server, so
    ``.``, ``~`` and ``..`` chains are as dangerous as the absolute root.
    """
    normalized = posixpath.normpath(path)
    parts = [part for part in normalized.split("/") if part]
    protected = (
        not parts  # "/" or "//"
        or normalized in (".", "~")
        or (not normalized.startswith("/") and all(part == ".." for part in parts))
        or (bool(home) and normalized == posixpath.normpath(home))
    )
    if protected:
        failure_code = SftpFailureCode.RECURSIVE_DELETE_PROTECTED_PATH
        raise _SftpSummaryError(
            ErrorCode.VALIDATION_FAILED,
            "Refusing to recursively delete the root or home directory",
            failure_code,
            # The operation path carries the structured failure itself; a
            # direct RPC only has error details, so name the reason there
            # too for the frontend to translate.
            details={SFTP_FAILURE_CODE_DETAIL: failure_code.value},
        )


def _file_type(mode: int) -> RemoteFileType:
    if stat_module.S_ISDIR(mode):
        return RemoteFileType.DIRECTORY
    if stat_module.S_ISLNK(mode):
        return RemoteFileType.SYMLINK
    if stat_module.S_ISSOCK(mode):
        return RemoteFileType.SOCKET
    if stat_module.S_ISFIFO(mode):
        return RemoteFileType.FIFO
    if stat_module.S_ISBLK(mode):
        return RemoteFileType.BLOCK
    if stat_module.S_ISCHR(mode):
        return RemoteFileType.CHARACTER
    if stat_module.S_ISREG(mode):
        return RemoteFileType.REGULAR
    return RemoteFileType.UNKNOWN


class SftpServiceRuntime:
    """Serialize daemon-lifetime SFTP service state and owned SSH processes."""

    def __init__(
        self,
        core_client: SshPilotClient,
        *,
        runner: Optional[Any] = None,
        privileged_file_runner: Optional[Any] = None,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        id_factory: Callable[[], SftpServiceId] = new_sftp_id,
        shutdown_timeout_seconds: float = 3.0,
        max_retained_closed_services: int = DEFAULT_MAX_RETAINED_CLOSED_SERVICES,
        list_limit: int = DEFAULT_LIST_LIMIT,
        operation_lifecycle: Optional[Any] = None,
    ) -> None:
        if shutdown_timeout_seconds < 0:
            raise ValueError("SFTP shutdown timeout must not be negative")
        if type(max_retained_closed_services) is not int or max_retained_closed_services < 0:
            raise ValueError("closed-service retention limit must not be negative")
        if type(list_limit) is not int or list_limit < 1:
            raise ValueError("SFTP list limit must be positive")
        self._core_client = core_client
        self._runner: Any = runner or UnsupportedSftpProcessRunner()
        self._privileged_file_runner: Any = privileged_file_runner
        self._clock = clock
        self._monotonic = monotonic
        self._id_factory = id_factory
        self._shutdown_timeout_seconds = float(shutdown_timeout_seconds)
        self._max_retained_closed_services = max_retained_closed_services
        self._list_limit = list_limit
        self._operation_lifecycle: Any = operation_lifecycle
        self._lock = threading.RLock()
        self._publisher = EventPublisher()
        self._records: Dict[SftpServiceId, _SftpRecord] = {}
        self._creation_order: List[SftpServiceId] = []
        self._target_locks: Dict[Tuple[Any, ...], _TargetLockEntry] = {}
        self._accepting_commands = True
        self._closed = False
        self._authenticated_callback: Optional[Callable[[SessionId], None]] = None

    def set_authenticated_callback(
        self, callback: Optional[Callable[[SessionId], None]]
    ) -> None:
        """Notify the owner once an SFTP handshake confirms authentication.

        Mirrors ``SessionRuntime.set_authenticated_callback`` — without this,
        a "Remember password" checked on the SFTP askpass prompt (file
        manager) is captured into the broker's pending-remember state but
        never flushed to the password store, because only terminal sessions
        called ``InteractionBroker.mark_authenticated``.
        """

        self._authenticated_callback = callback

    def subscribe_events(self, callback: CoreEventCallback) -> Subscription:
        with self._lock:
            if self._closed:
                raise SshPilotError(
                    ErrorCode.INVALID_REQUEST,
                    "The SFTP runtime is closed",
                )
        return self._publisher.subscribe(callback)

    # -- reads --------------------------------------------------------
    def list_services(self) -> List[SftpServiceSummary]:
        with self._lock:
            self._require_accepting_reads_locked()
            return [
                self._summary_locked(self._records[service_id])
                for service_id in self._creation_order
                if service_id in self._records
            ]

    def get_service(self, service_id: SftpServiceId) -> SftpServiceSummary:
        with self._lock:
            self._require_accepting_reads_locked()
            return self._summary_locked(self._record_locked(service_id))

    # -- lifecycle ------------------------------------------------------
    def prepare_open_service(
        self,
        request: OpenSftpRequest,
        *,
        client_id: ClientId,
    ) -> SftpServiceSummary:
        """Create one starting record without calling the process runner."""

        if type(request) is not OpenSftpRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "An open SFTP request is required",
            )
        connection = self._core_client.get_connection(request.connection_id)
        if connection.protocol != "ssh":
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_SESSION_PROTOCOL,
                "The connection protocol cannot start an SFTP service",
                connection_id=request.connection_id,
            )
        service_id = self._id_factory()
        now = self._clock()
        record = _SftpRecord(
            service_id=service_id,
            connection_id=connection.id,
            state=SftpServiceState.CREATED,
            created_at=now,
            owner_client_id=client_id,
            attached_clients={client_id},
            # The SFTP id doubles as the interaction/eligibility key (see
            # module docstring) — no new broker trust path is introduced.
            launch_spec=SessionLaunchSpec(
                session_id=SessionId(str(service_id)),
                connection_id=connection.id,
                protocol=connection.protocol,
                hostname=connection.hostname,
                username=connection.username,
                port=connection.port,
            ),
        )
        with self._lock:
            self._require_accepting_commands_locked()
            if service_id in self._records:
                raise RuntimeError("SFTP id factory reused an active identifier")
            self._records[service_id] = record
            self._creation_order.append(service_id)
            created_event = self._event_locked(record, EventType.SFTP_CREATED)
            starting_event = self._transition_locked(record, SftpServiceState.STARTING)
        self._publish((created_event, starting_event))
        with self._lock:
            return self._summary_locked(record)

    def start_service(self, service_id: SftpServiceId) -> None:
        """Run the blocking connect/handshake step on a command worker."""

        with self._lock:
            record = self._record_locked(service_id)
            if record.state not in {SftpServiceState.STARTING, SftpServiceState.CLOSING}:
                return
            spec = record.launch_spec
            if spec is None:
                raise RuntimeError("starting SFTP service has no launch specification")
        try:
            handle = self._runner.start(
                spec,
                lambda return_code, sid=service_id: self._on_process_exit(
                    sid, return_code
                ),
            )
            if handle is None:
                raise TypeError("SFTP runner returned no process handle")
        except SshPilotError as error:
            self._startup_failed(record, _lifecycle_failure(error))
            return
        except Exception:
            self._startup_failed(
                record,
                SftpFailure(
                    code=SftpFailureCode.SESSION_ESTABLISHMENT_FAILED,
                    error_code=ErrorCode.SFTP_SERVICE_NOT_READY,
                ),
            )
            return
        terminate_after_start = True
        became_ready = False
        events: List[CoreEvent] = []
        with self._lock:
            if record.state is SftpServiceState.STARTING:
                record.handle = handle
                record.started_at = self._clock()
                events.append(self._transition_locked(record, SftpServiceState.READY))
                terminate_after_start = False
                became_ready = True
            elif record.state is SftpServiceState.CLOSING:
                record.handle = handle
                terminate_after_start = False
        self._publish(events)
        if became_ready and self._authenticated_callback is not None:
            self._authenticated_callback(spec.session_id)
        if terminate_after_start:
            try:
                handle.terminate()
                handle.wait(DEFAULT_TERMINATE_GRACE_SECONDS)
            except Exception:  # pragma: no cover - best effort
                pass

    def reject_pending_start(self, service_id: SftpServiceId) -> None:
        self.fail_pending_start(
            service_id,
            SshPilotError(
                ErrorCode.SERVER_BUSY,
                "The daemon SFTP command queue is full",
                retryable=True,
            ),
        )

    def fail_pending_start(self, service_id: SftpServiceId, error: BaseException) -> None:
        if isinstance(error, SshPilotError):
            failure = _lifecycle_failure(error)
        else:
            failure = SftpFailure(
                code=SftpFailureCode.SESSION_ESTABLISHMENT_FAILED,
                error_code=ErrorCode.SFTP_SERVICE_NOT_READY,
            )
        self._startup_failed(self._records.get(service_id), failure, guarded=True)

    def _on_process_exit(
        self, service_id: SftpServiceId, return_code: Optional[int]
    ) -> None:
        """Fail a live SFTP service as soon as its ``ssh`` child exits.

        Terminals discover a dead session the same way (process reaper →
        SESSION_EXITED). Without this, a file-manager tab stayed READY until
        the next listdir hit a broken pipe.
        """
        del return_code
        with self._lock:
            record = self._records.get(service_id)
            if record is None:
                return
            state = record.state
        if state is SftpServiceState.STARTING:
            self._startup_failed(
                record,
                SftpFailure(
                    code=SftpFailureCode.SESSION_ESTABLISHMENT_FAILED,
                    error_code=ErrorCode.SFTP_SERVICE_NOT_READY,
                ),
            )
            return
        if state is not SftpServiceState.READY:
            return
        self._fail_dead_connection(
            record,
            SshPilotError(
                ErrorCode.SFTP_PROTOCOL_LOST,
                "The SFTP connection was lost",
                connection_id=record.connection_id,
            ),
        )

    def _startup_failed(
        self,
        record: Optional[_SftpRecord],
        failure: SftpFailure,
        *,
        guarded: bool = False,
    ) -> None:
        del guarded
        with self._lock:
            if record is None or record.state is not SftpServiceState.STARTING:
                return
            record.failure = failure
            event = self._transition_locked(record, SftpServiceState.FAILED)
        self._publish((event,))

    # -- attach/detach ----------------------------------------------------
    def attach_service(
        self,
        request: AttachSftpRequest,
        *,
        client_id: ClientId,
    ) -> SftpServiceSummary:
        if type(request) is not AttachSftpRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "An attach SFTP request is required",
            )
        with self._lock:
            self._require_accepting_commands_locked()
            record = self._record_locked(request.service_id)
            if record.state is SftpServiceState.CLOSED:
                raise SshPilotError(
                    ErrorCode.SFTP_SERVICE_NOT_FOUND,
                    "The SFTP service is closed",
                    connection_id=record.connection_id,
                )
            record.attached_clients.add(client_id)
            if record.owner_client_id is None:
                # The owner disconnected (``detach_client`` orphans rather
                # than closes). The app re-attaches its open file managers on
                # the replacement transport, and must be able to save and
                # manage the service again, so the first client to re-attach
                # an orphan becomes its owner.
                record.owner_client_id = client_id
            return self._summary_locked(record)

    def detach_service(self, service_id: SftpServiceId, *, client_id: ClientId) -> None:
        with self._lock:
            record = self._records.get(service_id)
            if record is None:
                return
            record.attached_clients.discard(client_id)

    def detach_client(self, client_id: Optional[ClientId]) -> None:
        """Remove a disconnected client's attachments and orphan its services.

        The SFTP service keeps running; ownership is cleared so any
        reconnecting client can claim and manage the resource.
        """

        if client_id is None:
            return
        with self._lock:
            for record in self._records.values():
                record.attached_clients.discard(client_id)
                if record.owner_client_id == client_id:
                    record.owner_client_id = None

    def client_can_interact(self, service_id: SftpServiceId, client_id: ClientId) -> bool:
        with self._lock:
            record = self._records.get(service_id)
            return bool(
                record is not None
                and (
                    client_id == record.owner_client_id
                    or client_id in record.attached_clients
                )
            )

    def acquire_active_client(
        self,
        service_id: SftpServiceId,
        client_id: ClientId,
    ) -> Tuple[OpenSSHSFTPClient, ConnectionId]:
        """Return the live SFTP client for a READY service the caller may use.

        Used by :class:`~sshpilot.daemon.transfer_runtime.TransferRuntime` to
        stream bytes through an existing SFTP session without duplicating
        this runtime's readiness/ownership checks or opening a second
        connection.
        """

        record = self._ready_record_for_read(service_id, client_id)
        return record.handle.client, record.connection_id

    def remote_ssh_software(
        self,
        service_id: SftpServiceId,
        client_id: ClientId,
    ) -> Optional[str]:
        """SSH software banner for a READY service the caller may use, if known.

        Populated from OpenSSH client stderr during SFTP launch (``remote
        software version …``). Used to tighten transfer concurrency for
        Dropbear without treating OpenSSH ``sftp-server`` extensions as proof
        of a capable SSH channel.
        """
        record = self._ready_record_for_read(service_id, client_id)
        handle = record.handle
        if handle is None:
            return None
        return getattr(handle, "remote_software", None)

    # -- close --------------------------------------------------------
    def prepare_close_service(
        self,
        request: CloseSftpRequest,
        *,
        client_id: ClientId,
    ) -> bool:
        if type(request) is not CloseSftpRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "A close SFTP request is required",
            )
        events: List[CoreEvent] = []
        with self._lock:
            self._require_accepting_commands_locked()
            record = self._record_locked(request.service_id)
            self._require_owner(record, client_id)
            if record.state is SftpServiceState.CLOSED or record.close_scheduled:
                return False
            if record.state is SftpServiceState.CREATED:
                events.append(self._transition_locked(record, SftpServiceState.CLOSED))
            elif record.state is SftpServiceState.FAILED and record.handle is None:
                events.append(self._transition_locked(record, SftpServiceState.CLOSED))
            else:
                if record.state in {SftpServiceState.STARTING, SftpServiceState.READY}:
                    events.append(
                        self._transition_locked(record, SftpServiceState.CLOSING)
                    )
                record.close_scheduled = True
        self._publish(events)
        return record.close_scheduled

    def finish_close_service(self, service_id: SftpServiceId) -> None:
        self._close_service_id(service_id, raise_on_failure=True, allow_shutdown=True)

    def reject_pending_close(self, service_id: SftpServiceId) -> None:
        with self._lock:
            record = self._record_locked(service_id)
            if not record.close_scheduled:
                return
            record.close_scheduled = False
            if record.state is SftpServiceState.CLOSING:
                record.failure = SftpFailure(
                    code=SftpFailureCode.COMMAND_QUEUE_FULL,
                    error_code=ErrorCode.SERVER_BUSY,
                )
                event = self._transition_locked(record, SftpServiceState.FAILED)
            else:
                event = None
        if event is not None:
            self._publish((event,))

    def _close_service_id(
        self,
        service_id: SftpServiceId,
        *,
        raise_on_failure: bool,
        allow_shutdown: bool = False,
    ) -> None:
        events: List[CoreEvent] = []
        handle: Optional[SftpProcessHandle] = None
        with self._lock:
            if not allow_shutdown:
                self._require_accepting_commands_locked()
            record = self._record_locked(service_id)
            if record.state is SftpServiceState.CLOSED:
                return
            if record.state is SftpServiceState.CREATED:
                events.append(self._transition_locked(record, SftpServiceState.CLOSED))
            elif record.state is SftpServiceState.FAILED:
                handle = record.handle
                if handle is None:
                    events.append(self._transition_locked(record, SftpServiceState.CLOSED))
            elif record.state in {SftpServiceState.STARTING, SftpServiceState.READY}:
                events.append(self._transition_locked(record, SftpServiceState.CLOSING))
                handle = record.handle
            elif record.state is SftpServiceState.CLOSING:
                handle = record.handle
        self._publish(events)
        if handle is None:
            with self._lock:
                if record.state is SftpServiceState.CLOSING:
                    events = [self._transition_locked(record, SftpServiceState.CLOSED)]
                else:
                    events = []
            self._publish(events)
            return
        try:
            handle.terminate()
            if not handle.wait(DEFAULT_TERMINATE_GRACE_SECONDS):
                raise RuntimeError("owned SFTP process did not exit")
        except Exception:
            with self._lock:
                record.close_scheduled = False
                if record.state not in {SftpServiceState.FAILED, SftpServiceState.CLOSED}:
                    record.failure = SftpFailure(
                        code=SftpFailureCode.PROCESS_TERMINATION_FAILED,
                        error_code=ErrorCode.SFTP_SERVICE_NOT_READY,
                    )
                    events = [self._transition_locked(record, SftpServiceState.FAILED)]
                else:
                    events = []
            self._publish(events)
            if raise_on_failure:
                raise SshPilotError(
                    ErrorCode.SFTP_SERVICE_NOT_READY,
                    "The SFTP process could not be terminated",
                    connection_id=record.connection_id,
                ) from None
            return
        with self._lock:
            record.handle = None
            events = [self._transition_locked(record, SftpServiceState.CLOSED)]
        self._publish(events)

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._accepting_commands = False
            service_ids = tuple(self._creation_order)
        for service_id in service_ids:
            self._close_service_id(service_id, raise_on_failure=False, allow_shutdown=True)
        with self._lock:
            for record in self._records.values():
                record.attached_clients.clear()
            self._closed = True
        try:
            self._runner.close()
        finally:
            self._publisher.close()

    # -- bounded file content operations ----------------------------------
    def read_file(
        self,
        request: SftpReadFileRequest,
        *,
        client_id: ClientId,
    ) -> SftpReadFileResult:
        if type(request) is not SftpReadFileRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP read file request is required")
        if request.target is SftpFileTarget.LOCAL_AUTHORIZED_KEYS:
            if request.path != _LOCAL_AUTHORIZED_KEYS_MARKER:
                raise SshPilotError(ErrorCode.INVALID_REQUEST, "Only the local authorized_keys target is supported")
            path, content, mode = _read_local_authorized_keys()
            return SftpReadFileResult(
                target=request.target,
                path=path,
                content=content.decode("utf-8", errors="replace"),
                exists=mode is not None,
                revision=_file_revision(content, mode is not None),
                size=len(content),
                mode=mode,
            )
        path = _validate_path(request.path)
        if request.access is SftpFileAccess.SUDO:
            key = (SftpFileTarget.REMOTE, request.service_id, path)
            with self._serialized_target(key):
                self._require_accepting_commands()
                record = self._ready_record_for_read(request.service_id, client_id)
                return self._read_privileged(request, path, record)
        record = self._ready_record_for_read(request.service_id, client_id)
        client = record.handle.client
        try:
            attr = client.stat(path)
            if not stat_module.S_ISREG(attr.st_mode or 0):
                raise SshPilotError(
                    ErrorCode.REMOTE_IS_DIRECTORY,
                    "The requested remote path is not a regular file",
                    connection_id=record.connection_id,
                )
            if attr.st_size is not None and attr.st_size > DEFAULT_MAX_FILE_BYTES:
                raise SshPilotError(
                    ErrorCode.FILE_CONTENT_TOO_LARGE,
                    "The remote file is too large",
                    connection_id=record.connection_id,
                )
            with client.file(path, "rb") as handle:
                content = handle.read(DEFAULT_MAX_FILE_BYTES + 1)
        except SshPilotError:
            raise
        except Exception as exc:
            if getattr(exc, "errno", None) == errno.ENOENT:
                content = b""
                return SftpReadFileResult(
                    target=request.target,
                    path=path,
                    content="",
                    exists=False,
                    revision=_file_revision(content, False),
                    size=0,
                    mode=None,
                )
            raise self._map_error(exc, record) from exc
        if len(content) > DEFAULT_MAX_FILE_BYTES:
            raise SshPilotError(
                ErrorCode.FILE_CONTENT_TOO_LARGE,
                "The remote file is too large",
                connection_id=record.connection_id,
            )
        mode = (attr.st_mode & 0o7777) if attr.st_mode else None
        return SftpReadFileResult(
            target=request.target,
            path=path,
            content=content.decode("utf-8", errors="replace"),
            exists=True,
            revision=_file_revision(content, True),
            size=len(content),
            mode=mode,
        )

    def _read_privileged(
        self,
        request: SftpReadFileRequest,
        path: str,
        record: _SftpRecord,
    ) -> SftpReadFileResult:
        runner = self._require_privileged_runner(record)
        spec = record.launch_spec
        content = runner.read(
            connection_id=record.connection_id,
            scope_id=SessionId(str(record.service_id)),
            hostname=spec.hostname if spec is not None else "",
            username=spec.username if spec is not None else "",
            port=spec.port if spec is not None else 22,
            path=path,
        )
        payload = content.content
        return SftpReadFileResult(
            target=request.target,
            path=path,
            content=payload.decode("utf-8", errors="replace"),
            exists=content.exists,
            revision=_file_revision(payload, content.exists),
            size=len(payload),
            mode=content.mode,
        )

    def replace_file(
        self,
        request: SftpReplaceFileRequest,
        *,
        client_id: ClientId,
    ) -> SftpReplaceFileResult:
        if type(request) is not SftpReplaceFileRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP replace file request is required")
        payload = request.content.encode("utf-8")
        if len(payload) > DEFAULT_MAX_FILE_BYTES:
            raise SshPilotError(ErrorCode.FILE_CONTENT_TOO_LARGE, "The replacement file is too large")
        if request.target is SftpFileTarget.LOCAL_AUTHORIZED_KEYS:
            if request.path != _LOCAL_AUTHORIZED_KEYS_MARKER:
                raise SshPilotError(ErrorCode.INVALID_REQUEST, "Only the local authorized_keys target is supported")
            key = (
                SftpFileTarget.LOCAL_AUTHORIZED_KEYS,
                os.path.abspath(os.path.expanduser(_LOCAL_AUTHORIZED_KEYS_MARKER)),
            )
            with self._serialized_target(key):
                self._require_accepting_commands()
                return self._replace_local_authorized_keys(request, payload)
        path = _validate_path(request.path)
        key = (SftpFileTarget.REMOTE, request.service_id, path)
        with self._serialized_target(key):
            record = self._ready_record_for_mutation(request.service_id, client_id)
            if request.access is SftpFileAccess.SUDO:
                return self._replace_privileged(request, payload, path, record)
            return self._replace_remote_file(request, payload, path, record)

    def _replace_privileged(
        self,
        request: SftpReplaceFileRequest,
        payload: bytes,
        path: str,
        record: _SftpRecord,
    ) -> SftpReplaceFileResult:
        runner = self._require_privileged_runner(record)
        spec = record.launch_spec
        result = runner.replace(
            connection_id=record.connection_id,
            scope_id=SessionId(str(record.service_id)),
            hostname=spec.hostname if spec is not None else "",
            username=spec.username if spec is not None else "",
            port=spec.port if spec is not None else 22,
            path=path,
            payload=payload,
            expected_revision=request.expected_revision,
            backup=request.backup,
        )
        return SftpReplaceFileResult(
            target=request.target,
            path=path,
            revision=result.revision,
            size=result.size,
            backup_path=result.backup_path,
        )

    def create_file(
        self,
        request: SftpCreateFileRequest,
        *,
        client_id: ClientId,
    ) -> SftpCreateFileResult:
        """Create an empty remote file through the daemon-owned SFTP session."""
        if type(request) is not SftpCreateFileRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP create file request is required")
        record = self._ready_record_for_mutation(request.service_id, client_id)
        path = _validate_path(request.path)
        client = record.handle.client
        try:
            handle = client.open_handle(
                path,
                sftp_proto.FXF_WRITE | sftp_proto.FXF_CREAT | sftp_proto.FXF_EXCL,
            )
            try:
                client.close_handle(handle)
            except Exception:
                pass
        except (sftp_proto.SFTPError, FileNotFoundError) as exc:
            # An exclusive-create open atomically fails when the path already
            # exists (or the parent cannot be written); report the canonical
            # structured error instead of truncating a racing file.
            exists = False
            try:
                attr = client.stat(path)
                exists = True
            except Exception:
                exists = False
            if exists:
                raise SshPilotError(
                    ErrorCode.REMOTE_PATH_EXISTS,
                    "The remote file already exists",
                    connection_id=record.connection_id,
                    details={"path": path},
                ) from exc
            raise self._map_error(exc, record) from exc
        except SshPilotError:
            raise
        except Exception as exc:
            raise self._map_error(exc, record) from exc
        mode = 0o644
        try:
            attr = client.stat(path)
            mode = stat_module.S_IMODE(attr.st_mode)
        except Exception:
            pass
        return SftpCreateFileResult(path=path, mode=mode)

    def _require_privileged_runner(self, record: _SftpRecord):
        runner = self._privileged_file_runner
        if runner is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Privileged file operations are unavailable",
                connection_id=record.connection_id,
                details={"service_id": record.service_id},
            )
        return runner

    @property
    def privileged_file_supported(self) -> bool:
        return self._privileged_file_runner is not None

    def _replace_remote_file(
        self,
        request: SftpReplaceFileRequest,
        payload: bytes,
        path: str,
        record: _SftpRecord,
    ) -> SftpReplaceFileResult:
        client = record.handle.client
        try:
            current = self._read_remote_bytes(client, path)
            current_content, current_mode = current
            current_revision = _file_revision(current_content, current_mode is not None)
            if current_revision != request.expected_revision:
                raise SshPilotError(
                    ErrorCode.FILE_REVISION_CONFLICT,
                    "The remote file changed since it was read",
                    connection_id=record.connection_id,
                )
            # Every step below is a sequential SFTP round trip, and the GTK
            # client waits on the whole save. Over a high-latency link the
            # old sequence (18 round trips) outran the client's timeout, so
            # skip what an existing file makes unnecessary.
            if current_mode is None:
                self._ensure_remote_parent(client, path, record)
            # Keep the file's own permissions; a new file stays private.
            target_mode = current_mode if current_mode is not None else 0o600
            backup_path = None
            if request.backup and current_mode is not None:
                backup_path = f"{path}.bak-{time.time_ns()}"
                try:
                    self._backup_remote_file(client, path, backup_path, current_content)
                except Exception as exc:
                    raise SshPilotError(
                        ErrorCode.FILE_BACKUP_FAILED,
                        "The remote file backup could not be created",
                        connection_id=record.connection_id,
                    ) from exc
            temporary = f"{path}.sshpilot.tmp-{time.time_ns()}"
            try:
                self._write_remote_bytes(client, temporary, payload, 0o600)
                if target_mode != 0o600:
                    # Set the final mode before the rename so the file is
                    # never visible with the wrong permissions. The create
                    # mode alone is subject to the server's umask.
                    try:
                        client.chmod(temporary, target_mode)
                    except Exception:
                        logger.debug("Could not preserve remote file mode", exc_info=True)
                try:
                    client.posix_rename(temporary, path)
                except Exception:
                    try:
                        client.remove(path)
                    except Exception:
                        pass
                    client.rename(temporary, path)
            except SshPilotError:
                raise
            except Exception as exc:
                try:
                    client.remove(temporary)
                except Exception:
                    pass
                raise SshPilotError(
                    ErrorCode.FILE_REPLACEMENT_FAILED,
                    "The remote file could not be replaced",
                    connection_id=record.connection_id,
                ) from exc
            return SftpReplaceFileResult(
                target=request.target,
                path=path,
                revision=_file_revision(payload, True),
                size=len(payload),
                backup_path=backup_path,
            )
        except SshPilotError:
            raise
        except Exception as exc:
            raise self._map_error(exc, record) from exc

    @staticmethod
    def _read_remote_bytes(client: OpenSSHSFTPClient, path: str) -> tuple[bytes, int | None]:
        try:
            attr = client.stat(path)
        except Exception as exc:
            if getattr(exc, "errno", None) == errno.ENOENT:
                return b"", None
            raise
        if not stat_module.S_ISREG(attr.st_mode or 0):
            raise SshPilotError(ErrorCode.REMOTE_IS_DIRECTORY, "The remote path is not a regular file")
        if attr.st_size is not None and attr.st_size > DEFAULT_MAX_FILE_BYTES:
            raise SshPilotError(ErrorCode.FILE_CONTENT_TOO_LARGE, "The remote file is too large")
        with client.file(path, "rb") as handle:
            content = handle.read(DEFAULT_MAX_FILE_BYTES + 1)
        if len(content) > DEFAULT_MAX_FILE_BYTES:
            raise SshPilotError(ErrorCode.FILE_CONTENT_TOO_LARGE, "The remote file is too large")
        return content, ((attr.st_mode or 0) & 0o7777)

    def _ensure_remote_parent(
        self, client: OpenSSHSFTPClient, path: str, record: _SftpRecord
    ) -> None:
        parent = posixpath.dirname(path)
        if not parent:
            return
        try:
            client.mkdir(parent, 0o700)
        except Exception as exc:
            # SFTP v3 has no EEXIST status: servers answer a bare
            # FX_FAILURE when the directory already exists, which
            # SFTPError maps to EIO — never EEXIST/EISDIR, so an errno
            # check here can never pass. Confirm the parent is a
            # usable directory instead; only a genuinely missing or
            # non-directory parent is an error.
            try:
                parent_attr = client.stat(parent)
            except Exception:
                raise self._map_error(exc, record) from exc
            if not stat_module.S_ISDIR(parent_attr.st_mode or 0):
                raise self._map_error(exc, record) from exc

    @classmethod
    def _backup_remote_file(
        cls,
        client: OpenSSHSFTPClient,
        path: str,
        backup_path: str,
        content: bytes,
    ) -> None:
        """Preserve the current file at *backup_path* before it is replaced.

        A hard link is one round trip and keeps the old inode intact once the
        new content is renamed over *path*; a copy needs a full upload and is
        only the fallback for servers without the OpenSSH extension or
        filesystems that refuse links.
        """
        supports_hardlink = getattr(client, "supports_hardlink", None)
        if callable(supports_hardlink) and supports_hardlink():
            try:
                client.hardlink(path, backup_path)
                return
            except Exception:
                logger.debug("Hard-link backup failed; copying instead", exc_info=True)
        cls._write_remote_bytes(client, backup_path, content, 0o600)

    @staticmethod
    def _write_remote_bytes(client: OpenSSHSFTPClient, path: str, content: bytes, mode: int) -> None:
        # The mode travels with the OPEN, so the content is never readable
        # under a wider mode and no separate SETSTAT is needed. A server umask
        # can only narrow it.
        with client.file(path, "wb", create_mode=mode) as handle:
            handle.write(content)

    @staticmethod
    def _replace_local_authorized_keys(
        request: SftpReplaceFileRequest,
        payload: bytes,
    ) -> SftpReplaceFileResult:
        path, current, mode = _read_local_authorized_keys()
        current_revision = _file_revision(current, mode is not None)
        if current_revision != request.expected_revision:
            raise SshPilotError(
                ErrorCode.FILE_REVISION_CONFLICT,
                "The local authorized_keys file changed since it was read",
            )
        directory = os.path.dirname(path)
        makedirs_private(directory)
        os.chmod(directory, 0o700)
        backup_path = None
        if request.backup and mode is not None:
            backup_path = f"{path}.bak-{time.time_ns()}"
            try:
                with open(backup_path, "wb") as handle:
                    handle.write(current)
                os.chmod(backup_path, 0o600)
            except OSError as exc:
                raise SshPilotError(
                    ErrorCode.FILE_BACKUP_FAILED,
                    "The local authorized_keys backup could not be created",
                ) from exc
        temporary = f"{path}.sshpilot.tmp-{time.time_ns()}"
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            os.replace(temporary, path)
            # sshd for Windows checks the ACL, not mode bits.
            chmod_private(path)
        except OSError as exc:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise SshPilotError(
                ErrorCode.FILE_REPLACEMENT_FAILED,
                "The local authorized_keys file could not be replaced",
            ) from exc
        return SftpReplaceFileResult(
            target=request.target,
            path=path,
            revision=_file_revision(payload, True),
            size=len(payload),
            backup_path=backup_path,
        )

    # -- remote filesystem operations -------------------------------------
    def _resolve_home(self, record: _SftpRecord) -> Optional[str]:
        """Return the service's home directory, resolving it once via REALPATH(".")."""
        home = record.home
        if home is None:
            try:
                home = record.handle.client.realpath(".")
            except Exception:
                home = None
            if home:
                with self._lock:
                    if record.home is None:
                        record.home = home
        return home

    def _expand_tilde_path(self, record: _SftpRecord, path: str) -> str:
        """Expand a leading ``~``/``~/`` using the service's home directory.

        OpenSSH's sftp-server performs no tilde expansion in OPENDIR (the
        ``expand-path@openssh.com`` extension is opt-in and the app's client
        does not use it), so a literal ``~`` sent to ``FXP_OPENDIR`` fails
        with FX_NO_SUCH_FILE. Resolve the home once per service via
        REALPATH(".") -- the sftp-server's cwd is the user's home -- and
        expand here, mirroring ``DaemonSftpManager._resolve_home()``.

        Only ``list_directory`` expands today; the other path-accepting
        operations (stat/read/write/remove/...) still pass ``~`` through raw.
        """
        if not (path == "~" or path.startswith("~/")):
            return path
        home = self._resolve_home(record)
        if not home:
            return path
        if path == "~":
            return home
        expanded = home.rstrip("/") + "/" + path[2:]
        return expanded.rstrip("/") or home

    def list_directory(
        self,
        request: ListDirectoryRequest,
        *,
        client_id: ClientId,
    ) -> ListDirectoryResult:
        if type(request) is not ListDirectoryRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "A list directory request is required",
            )
        if request.service_id is None:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "A SFTP service id is required to list a directory",
            )
        record = self._ready_record_for_read(request.service_id, client_id)
        path = self._expand_tilde_path(record, _validate_path(request.path))
        limit = min(request.limit or self._list_limit, self._list_limit)
        client = record.handle.client
        try:
            attrs = client.listdir_attr(path)
        except Exception as exc:
            raise self._map_error(exc, record) from exc
        truncated = len(attrs) > limit
        attrs = attrs[:limit]
        # A listing describes the links themselves; ask what they lead to, so
        # a frontend can open a link to a folder as a folder.
        links = [
            remote_path_join(path, attr.filename or "")
            for attr in attrs
            if _file_type(attr.st_mode or 0) is RemoteFileType.SYMLINK
        ]
        targets = {}
        if links:
            try:
                targets = dict(zip(links, client.stat_many(links, missing_on_error=True)))
            except Exception as exc:
                raise self._map_error(exc, record) from exc
        entries = []
        for attr in attrs:
            name = attr.filename or ""
            target = targets.get(remote_path_join(path, name))
            entries.append(
                RemoteFileEntry(
                    name=name,
                    path=remote_path_join(path, name),
                    file_type=_file_type(attr.st_mode or 0),
                    size=(int(attr.st_size) if attr.st_size is not None else None),
                    mode=((attr.st_mode & 0o7777) if attr.st_mode else None),
                    uid=attr.st_uid,
                    gid=attr.st_gid,
                    modified_at=(
                        datetime.fromtimestamp(attr.st_mtime, tz=timezone.utc)
                        if attr.st_mtime
                        else None
                    ),
                    target_type=(
                        _file_type(target.st_mode or 0) if target is not None else None
                    ),
                )
            )
        return ListDirectoryResult(
            path=path,
            entries=tuple(entries),
            truncated=truncated,
            next_cursor=None,
        )

    def stat_path(
        self,
        request: SftpPathRequest,
        *,
        client_id: ClientId,
        follow_symlinks: bool = True,
    ) -> RemoteFileEntry:
        if type(request) is not SftpPathRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP path request is required")
        self._reject_extra_paths(request)
        record = self._ready_record_for_read(request.service_id, client_id)
        path = _validate_path(request.path)
        client = record.handle.client
        try:
            attr = client.stat(path) if follow_symlinks else client.lstat(path)
        except Exception as exc:
            raise self._map_error(exc, record) from exc
        return self._entry_from_attr(path, attr)

    def lstat_path(self, request: SftpPathRequest, *, client_id: ClientId) -> RemoteFileEntry:
        return self.stat_path(request, client_id=client_id, follow_symlinks=False)

    def directory_size(
        self,
        request: SftpDirectorySizeRequest,
        *,
        client_id: ClientId,
        progress: Optional[Callable[[float], None]] = None,
        cancel: Optional[Callable[[], bool]] = None,
    ) -> SftpDirectorySizeResult:
        """Recursively summarise a remote directory tree owned by the daemon.

        Symlinked entries are never descended into (matching the transfer
        runtime's no-follow policy), so the walk cannot loop on cycles or
        escape the requested tree. When running as a long-lived operation the
        walk reports coarse progress and cooperates with cancellation.
        """
        if type(request) is not SftpDirectorySizeRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST, "A SFTP directory size request is required"
            )
        record = self._ready_record_for_read(request.service_id, client_id)
        path = _validate_path(request.path)
        client = record.handle.client
        try:
            try:
                root_attr = client.lstat(path)
            except Exception as exc:
                raise self._map_error(exc, record) from exc
            if root_attr.is_symlink() or not root_attr.is_dir():
                raise _SftpSummaryError(
                    ErrorCode.VALIDATION_FAILED,
                    "Directory size requires a real directory path, not a symbolic link",
                    SftpFailureCode.DIRECTORY_SIZE_REQUIRES_REAL_DIRECTORY,
                    details={"service_id": record.service_id},
                )
            total, file_count, directory_count = self._walk_directory_size(
                client, path, progress=progress, cancel=cancel
            )
        except OperationCancelled:
            raise
        except SshPilotError:
            raise
        except Exception as exc:
            raise self._map_error(exc, record) from exc
        return SftpDirectorySizeResult(
            path=path,
            size_bytes=total,
            file_count=file_count,
            directory_count=directory_count,
        )

    @staticmethod
    def _walk_directory_size(
        client,
        path: str,
        *,
        progress: Optional[Callable[[float], None]] = None,
        cancel: Optional[Callable[[], bool]] = None,
    ) -> Tuple[int, int, int]:
        """Iterative best-effort tree summary shared by sync and operation paths."""
        total = 0
        file_count = 0
        directory_count = 0
        processed = 0
        pending = [path]
        while pending:
            if cancel is not None and cancel():
                raise OperationCancelled()
            current = pending.pop()
            try:
                attrs = client.listdir_attr(current)
            except Exception as exc:
                if current == path:
                    raise exc
                continue
            processed += 1
            for attr in attrs:
                if attr.is_dir() and not attr.is_symlink():
                    directory_count += 1
                    pending.append(remote_path_join(current, attr.filename or ""))
                else:
                    file_count += 1
                    total += int(attr.st_size or 0)
            if progress is not None:
                progress(_coarse_progress(processed, len(pending)))
        if progress is not None:
            progress(1.0)
        return total, file_count, directory_count

    def start_directory_size(
        self,
        request: SftpDirectorySizeRequest,
        *,
        client_id: ClientId,
    ) -> OperationSummary:
        """Start a daemon operation that recursively measures a remote tree.

        The heavy walk runs on the shared operation worker (not the SFTP
        command stream), reporting progress and honouring cancellation. The
        measured result is attached to the succeeded summary's ``result``.
        """
        if type(request) is not SftpDirectorySizeRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST, "A SFTP directory size request is required"
            )
        path = _validate_path(request.path)
        record = self._ready_record_for_read(request.service_id, client_id)
        runtime = self._require_operation_lifecycle()

        def _body(handle) -> str:
            handle.report("Measuring directory…", 0.0)

            def _should_cancel() -> bool:
                handle.raise_if_cancelled()
                return False

            with self._serialized_target((request.service_id, "sftp-operation")):
                self._ready_record_for_read(request.service_id, client_id)
                handle.raise_if_cancelled()
                result = self.directory_size(
                    request,
                    client_id=client_id,
                    progress=lambda fraction: handle.report(
                        "Measuring directory…", fraction
                    ),
                    cancel=_should_cancel,
                )
            from sshpilot.api.transport.codec import sftp_directory_size_result_to_wire

            handle.set_result(sftp_directory_size_result_to_wire(result))
            return (
                f"Measured {result.file_count} files, "
                f"{result.directory_count} directories"
            )

        return runtime.start_operation(
            OperationKind.SFTP_DIRECTORY_SIZE,
            _body,
            connection_id=record.connection_id,
            owner_client_id=client_id,
            message=f"Measuring {path}",
            failure_mapper=_operation_failure,
        )

    def _require_operation_lifecycle(self):
        runtime = self._operation_lifecycle
        if runtime is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "Long-running SFTP operations are not available",
            )
        return runtime

    def realpath(self, request: SftpPathRequest, *, client_id: ClientId) -> str:
        if type(request) is not SftpPathRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP path request is required")
        self._reject_extra_paths(request)
        record = self._ready_record_for_read(request.service_id, client_id)
        path = _validate_path(request.path)
        try:
            return record.handle.client.realpath(path)
        except Exception as exc:
            raise self._map_error(exc, record) from exc

    def filesystem_usage(
        self, request: SftpPathRequest, *, client_id: ClientId
    ) -> SftpFilesystemUsage:
        """Total, free and available bytes of the filesystem holding a path,
        via ``statvfs@openssh.com``."""
        if type(request) is not SftpPathRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP path request is required")
        self._reject_extra_paths(request)
        record = self._ready_record_for_read(request.service_id, client_id)
        path = self._expand_tilde_path(record, _validate_path(request.path))
        client = record.handle.client
        supports_statvfs = getattr(client, "supports_statvfs", None)
        if not (callable(supports_statvfs) and supports_statvfs()):
            raise SshPilotError(
                ErrorCode.REMOTE_UNSUPPORTED_OPERATION,
                "The SFTP server does not report filesystem usage",
                connection_id=record.connection_id,
            )
        try:
            vfs = client.statvfs(path)
        except Exception as exc:
            raise self._map_error(exc, record) from exc
        return SftpFilesystemUsage(
            path=path,
            total_bytes=vfs.f_blocks * vfs.f_frsize,
            free_bytes=vfs.f_bfree * vfs.f_frsize,
            available_bytes=vfs.f_bavail * vfs.f_frsize,
        )

    def resolve_ids(
        self, request: SftpResolveIdsRequest, *, client_id: ClientId
    ) -> SftpIdNames:
        """Server-side names for remote uids and gids, via
        ``users-groups-by-id@openssh.com``."""
        if type(request) is not SftpResolveIdsRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST, "A SFTP resolve ids request is required"
            )
        record = self._ready_record_for_read(request.service_id, client_id)
        client = record.handle.client
        supported = getattr(client, "supports_users_groups_by_id", None)
        if not (callable(supported) and supported()):
            raise SshPilotError(
                ErrorCode.REMOTE_UNSUPPORTED_OPERATION,
                "The SFTP server does not resolve user and group ids",
                connection_id=record.connection_id,
            )
        try:
            users, groups = client.users_groups_by_id(
                list(request.uids), list(request.gids)
            )
        except Exception as exc:
            raise self._map_error(exc, record) from exc
        return SftpIdNames(
            uids=request.uids,
            gids=request.gids,
            user_names=tuple(name or None for name in users),
            group_names=tuple(name or None for name in groups),
        )

    def readlink(self, request: SftpPathRequest, *, client_id: ClientId) -> str:
        if type(request) is not SftpPathRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP path request is required")
        self._reject_extra_paths(request)
        record = self._ready_record_for_read(request.service_id, client_id)
        path = _validate_path(request.path)
        try:
            return record.handle.client.readlink(path)
        except Exception as exc:
            raise self._map_error(exc, record) from exc

    def mkdir(self, request: SftpPathRequest, *, client_id: ClientId) -> None:
        self._reject_extra_paths(request)
        record = self._ready_record_for_mutation(request.service_id, client_id)
        path = _validate_path(request.path)
        try:
            record.handle.client.mkdir(path)
        except Exception as exc:
            raise self._map_error(exc, record) from exc

    def rmdir(self, request: SftpPathRequest, *, client_id: ClientId) -> None:
        self._reject_extra_paths(request)
        record = self._ready_record_for_mutation(request.service_id, client_id)
        path = _validate_path(request.path)
        try:
            record.handle.client.rmdir(path)
        except Exception as exc:
            raise self._map_error(exc, record) from exc

    @staticmethod
    def _reject_extra_paths(request: SftpPathRequest) -> None:
        if request.paths:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "Extra SFTP paths are only valid for sftp.remove",
            )

    def copy(
        self,
        request: SftpCopyRequest,
        *,
        client_id: ClientId,
        progress: Optional[Callable[[float], None]] = None,
        cancel: Optional[Callable[[], bool]] = None,
    ) -> None:
        if type(request) is not SftpCopyRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP copy request is required")
        record = self._ready_record_for_mutation(request.service_id, client_id)
        source = _validate_path(request.source_path)
        destination = _validate_path(request.destination_path)
        destination_record = self._destination_record(request, record, client_id)
        same_server = destination_record.connection_id == record.connection_id
        if (
            request.recursive
            and same_server
            and _remote_path_is_descendant(source, destination)
        ):
            raise _SftpSummaryError(
                ErrorCode.VALIDATION_FAILED,
                "A directory cannot be copied into itself",
                SftpFailureCode.DIRECTORY_CANNOT_BE_COPIED_INTO_ITSELF,
                details={
                    "service_id": record.service_id,
                    SFTP_FAILURE_CODE_DETAIL: (
                        SftpFailureCode.DIRECTORY_CANNOT_BE_COPIED_INTO_ITSELF.value
                    ),
                },
            )
        client = record.handle.client
        # Two sessions on one server see the same files: copy through the
        # source session alone, so the server can still copy for us. Another
        # server receives the bytes through its own session.
        if same_server:
            destination_client: Any = client
        else:
            destination_client = _DestinationSide(
                destination_record.handle.client, destination_record
            )
        copied = 0
        pending_files = 0

        def _report_copy_progress() -> None:
            if progress is not None:
                progress(_coarse_progress(copied, pending_files))

        def _copy_file(
            source_path: str, destination_path: str, size: Optional[int] = None
        ) -> None:
            """Copy one file; *size* (a single-file copy) turns on byte progress.

            The bytes go to a staging sibling with a name unique to this copy,
            created exclusively, and are published under *destination_path*
            with a plain SFTP RENAME, which never replaces a file. A file that
            appears at the destination meanwhile (another client) is never
            truncated, replaced or removed: cleanup only ever touches the
            staging name.
            """
            nonlocal copied, pending_files
            if cancel is not None and cancel():
                raise OperationCancelled()
            staging = _staging_path(destination_path)
            created = False
            # With overwrite, what is there is replaced only once the copy is
            # whole, by one rename; until then it stays as it was.
            replaced = _existing(destination_path) if request.overwrite else None
            try:
                source_mode = _source_mode(source_path)
                with client.open(source_path, "rb") as source_file:
                    # Entered at once: a refusal below closes the handle too,
                    # or each refused replace would leak one on the server.
                    with destination_client.open(staging, "xb") as staging_file:
                        created = True
                        # Owner-only before any byte is written; the final
                        # mode is set before the copy is published.
                        _set_mode(staging, 0o600)
                        if replaced is not None:
                            if replaced.is_dir() and not replaced.is_symlink():
                                raise _exists_error()
                            if _is_same_file(source_path, destination_path, staging):
                                # Replacing a file by itself would lose it in a move.
                                raise _exists_error()
                        _copy_bytes(source_file, staging_file, size)
                if cancel is not None and cancel():
                    raise OperationCancelled()
                if replaced is not None and not replaced.is_symlink():
                    _keep_mode(staging, replaced)
                elif source_mode is not None:
                    # A new copy keeps the source's permissions, as cp -p and
                    # sftp's cp do: under the server's umask a 0600 key
                    # became 0644, readable by every account there.
                    _set_mode(staging, source_mode)
                try:
                    if request.overwrite:
                        destination_client.atomic_rename(staging, destination_path)
                    else:
                        destination_client.rename(staging, destination_path)
                except Exception as exc:
                    if (
                        not request.overwrite
                        and isinstance(_unwrap_destination_error(exc), sftp_proto.SFTPError)
                        and _path_exists(destination_path)
                    ):
                        # Another client took the name during the copy.
                        raise _exists_error() from exc
                    raise
                created = False
            except BaseException:
                if created:
                    try:
                        destination_client.remove(staging)
                    except Exception:
                        logger.debug("Could not remove staging file %s", staging, exc_info=True)
                raise
            copied += 1
            _report_copy_progress()

        def _copy_bytes(source_file: Any, destination_file: Any, size: Optional[int]) -> None:
            """Stream *source_file* into *destination_file*, unless the server
            copies for us; *size* turns on byte progress."""
            if same_server and _server_side_copy(client, source_file, destination_file):
                return
            done = 0
            reported = 0.0

            def _advance(count: int) -> None:
                nonlocal done, reported
                done += count
                if progress is not None and size:
                    fraction = min(done / size, 0.99)
                    if fraction - reported >= 0.01:
                        reported = fraction
                        progress(fraction)

            iter_chunks = getattr(source_file, "iter_chunks", None)
            stream_writer = getattr(destination_file, "stream_writer", None)
            if callable(iter_chunks) and callable(stream_writer):
                # One read-ahead and one write window for the whole file, so
                # both sides stay busy (#1431). Reading and writing a block at
                # a time waited out both windows per block: a tenth of a
                # download's speed over a 50 ms link.
                writer = stream_writer()
                for chunk in iter_chunks():
                    if cancel is not None and cancel():
                        raise OperationCancelled()
                    writer.write(chunk)
                    _advance(len(chunk))
                writer.flush()
                return
            # A plain file object (paramiko-style) has only read and write.
            while True:
                if cancel is not None and cancel():
                    raise OperationCancelled()
                chunk = source_file.read(_COPY_BLOCK)
                if not chunk:
                    break
                destination_file.write(chunk)
                _advance(len(chunk))

        def _moved_by_rename(source_is_dir: bool) -> bool:
            """Move within one server by renaming, as ``mv`` does (#1356).

            Plain SFTP RENAME never replaces an existing destination. When it
            is refused because something took the name since the check, the
            move fails as "already exists". A server that cannot rename here
            (another filesystem, no permission to link) answers with an error
            and the move falls back to copy and remove, whose exclusive
            creation still never replaces a file. Only a lost connection is
            final.
            """
            if not (request.move and same_server):
                return False
            if cancel is not None and cancel():
                raise OperationCancelled()
            if request.overwrite and _destination_exists():
                return _replaced_by_rename(source_is_dir)
            try:
                client.rename(source, destination)
            except sftp_proto.SFTPError as exc:
                if exc.code == sftp_proto.FX_CONNECTION_LOST:
                    raise
                if _destination_exists():
                    # Something took the name since the check: the rename was
                    # refused for that, and the copy must not replace it.
                    raise _exists_error() from exc
                logger.debug("Rename for a move failed; copying instead: %s", exc)
                return False
            if progress is not None:
                progress(1.0)
            return True

        def _destination_exists() -> bool:
            return _path_exists(destination)

        def _replaced_by_rename(source_is_dir: bool) -> bool:
            """A move with overwrite onto something already there: a file
            replaces it in one rename; a folder merges by copy and remove."""
            if source_is_dir:
                return False
            existing = _existing(destination)
            if existing is not None and existing.is_dir() and not existing.is_symlink():
                raise _exists_error()
            try:
                same = _resolved(source) == _resolved(destination)
            except Exception:
                logger.warning("Could not resolve the paths of a replace; refusing it", exc_info=True)
                same = True
            if not same:
                # REALPATH may leave a link unresolved (Win32-OpenSSH): ask
                # the folders themselves. Unknown counts as the same.
                one_folder = _one_folder(
                    posixpath.dirname(source), posixpath.dirname(destination)
                )
                same = one_folder is None or (
                    one_folder
                    and _one_entry(
                        posixpath.dirname(source),
                        posixpath.basename(source),
                        posixpath.basename(destination),
                    )
                )
            if same:
                raise _exists_error()
            try:
                client.atomic_rename(source, destination)
            except sftp_proto.SFTPError as exc:
                if exc.code == sftp_proto.FX_CONNECTION_LOST:
                    raise
                logger.debug("Replacing rename for a move failed; copying instead: %s", exc)
                return False
            if progress is not None:
                progress(1.0)
            return True

        def _one_entry(folder: str, first: str, second: str) -> bool:
            """Whether the names *first* and *second* in one *folder* are one
            entry. Names equal but for case are (NTFS and APFS fold case).
            So is a name the listing does not show: NTFS answers to the 8.3
            short name of an entry (``LONGFI~1.TXT``) but lists only its
            long name. Two names both listed, in different spellings, are
            two entries; a listing that fails leaves it unknown, which
            counts as one."""
            if first.casefold() == second.casefold():
                return True
            try:
                listed = {
                    entry.filename.casefold() for entry in client.listdir_attr(folder or "/")
                }
            except Exception:
                logger.warning(
                    "Could not list %s to tell two names apart; refusing the replace",
                    folder,
                    exc_info=True,
                )
                return True
            return not (first.casefold() in listed and second.casefold() in listed)

        def _one_folder(source_folder: str, destination_folder: str) -> Optional[bool]:
            """Whether two folders are one, whatever names lead there: a
            probe folder made in *source_folder* shows up in
            *destination_folder*. None when the probe cannot be made."""
            probe = _staging_path(posixpath.join(source_folder or "/", "probe"))
            try:
                client.mkdir(probe)
            except Exception:
                logger.debug("Could not make probe folder %s", probe, exc_info=True)
                return None
            try:
                try:
                    destination_client.lstat(
                        posixpath.join(destination_folder or "/", posixpath.basename(probe))
                    )
                except Exception:
                    return False
                return True
            finally:
                try:
                    client.rmdir(probe)
                except Exception:
                    logger.debug("Could not remove probe folder %s", probe, exc_info=True)

        def _existing(path: str) -> Any:
            """What the destination has at *path* (lstat), or None."""
            try:
                return destination_client.lstat(path)
            except Exception as exc:
                missing = _unwrap_destination_error(exc)
                if (
                    isinstance(missing, sftp_proto.SFTPError)
                    and getattr(missing, "errno", None) == errno.ENOENT
                ):
                    return None
                raise

        def _resolved(path: str) -> str:
            """*path* as the source session resolves it, the last name left
            alone (a link there is the link itself, not its target)."""
            parent = client.realpath(posixpath.dirname(path) or "/")
            return posixpath.normpath(posixpath.join(parent, posixpath.basename(path)))

        def _shares_filesystem(seen_by_destination: str) -> bool:
            """Whether a path the destination just made shows up through the
            source: two saved connections can reach one machine."""
            return same_server or _seen_by_source(seen_by_destination)

        def _seen_by_source(path: str) -> bool:
            try:
                client.lstat(path)
            except Exception:
                return False
            return True

        def _is_same_file(source_path: str, destination_path: str, staging: str) -> bool:
            """Whether replacing *destination_path* would replace the source
            itself. Unknown counts as the same: a wrong "no" loses the file
            in a move, a wrong "yes" only refuses one replace.

            The staging file just made is the probe. It is looked for, by
            its unique name, beside the source: found there, both folders
            are one, whatever names lead to it -- another root
            (``/srv/share/report`` and, in a session rooted at
            ``/srv/share``, ``/report``) or a link the server's REALPATH
            leaves unresolved (Win32-OpenSSH does). In one folder the same
            name is the same file, and so is a name differing only in case:
            NTFS and APFS fold case, and a wrong "yes" is the safe one (see
            :func:`_one_entry` for the other names one entry can have).
            Not found there, the paths are still compared resolved, when
            both sessions see one filesystem.
            """
            beside_source = posixpath.join(
                posixpath.dirname(source_path), posixpath.basename(staging)
            )
            if _seen_by_source(beside_source):
                return _one_entry(
                    posixpath.dirname(source_path),
                    posixpath.basename(source_path),
                    posixpath.basename(destination_path),
                )
            if not _shares_filesystem(staging):
                return False
            try:
                return _resolved(source_path) == _resolved(destination_path)
            except Exception:
                logger.warning(
                    "Could not resolve the paths of a replace; refusing it "
                    "rather than risk replacing the file with itself",
                    exc_info=True,
                )
                return True

        def _source_mode(path: str) -> Optional[int]:
            try:
                mode = getattr(client.stat(path), "st_mode", None)
            except Exception:
                return None
            return None if mode is None else stat_module.S_IMODE(mode) & 0o777

        def _set_mode(path: str, mode: int) -> None:
            try:
                destination_client.chmod(path, mode)
            except Exception as exc:
                if (
                    isinstance(_unwrap_destination_error(exc), sftp_proto.SFTPError)
                    and _unwrap_destination_error(exc).code == sftp_proto.FX_CONNECTION_LOST
                ):
                    raise
                logger.debug("Could not keep the source's mode: %s", exc)

        # New folders take their source's mode once the walk is over, as
        # cp -r does: a read-only source made read-only too early would
        # refuse the files (and the copy's own marker) going into it. Until
        # then, and for good if the connection is lost, a folder others may
        # not enter at the source is closed to them here too.
        folder_modes: List[Tuple[str, int]] = []

        def _make_folder(source_path: str, destination_path: str) -> None:
            mode = _source_mode(source_path)
            if mode is None:
                destination_client.mkdir(destination_path)
                return
            if mode & 0o055 == 0o055:
                destination_client.mkdir(destination_path)
            else:
                destination_client.mkdir(destination_path, mode=0o700)
                # A server may ignore the mode a MKDIR asks for.
                _set_mode(destination_path, 0o700)
            folder_modes.append((destination_path, mode))

        def _apply_folder_modes(*, finished: bool) -> None:
            """Runs however the walk ended. An unfinished copy stays writable
            for its owner, who will want to repeat or remove it."""
            while folder_modes:
                path, mode = folder_modes.pop()
                try:
                    _set_mode(path, mode if finished else mode | 0o700)
                except Exception:
                    if finished:
                        raise
                    logger.debug("Could not set the mode of %s", path, exc_info=True)

        def _keep_mode(staging: str, replaced: Any) -> None:
            """Give the replacing file the permissions of the one it replaces,
            as an upload over a file does."""
            mode = getattr(replaced, "st_mode", None)
            if mode is None:
                return
            try:
                destination_client.chmod(staging, stat_module.S_IMODE(mode))
            except Exception as exc:
                if (
                    isinstance(_unwrap_destination_error(exc), sftp_proto.SFTPError)
                    and _unwrap_destination_error(exc).code == sftp_proto.FX_CONNECTION_LOST
                ):
                    raise
                logger.debug("Could not keep the replaced file's mode: %s", exc)

        def _merge_into(path: str) -> bool:
            """With overwrite, whether the folder at *path* is merged into
            (True) or made (False); anything else there refuses the copy."""
            if not request.overwrite:
                return False
            existing = _existing(path)
            if existing is None:
                return False
            if existing.is_dir() and not existing.is_symlink():
                return True
            raise _exists_error()

        def _path_exists(path: str) -> bool:
            """lstat, never stat: a symlink there, dangling or not, is taken."""
            try:
                destination_client.lstat(path)
            except Exception as exc:
                missing = _unwrap_destination_error(exc)
                if (
                    isinstance(missing, sftp_proto.SFTPError)
                    and getattr(missing, "errno", None) == errno.ENOENT
                ):
                    return False
                raise
            return True

        def _exists_error() -> _SftpSummaryError:
            return _SftpSummaryError(
                ErrorCode.REMOTE_PATH_EXISTS,
                "The destination already exists",
                SftpFailureCode.DESTINATION_ALREADY_EXISTS,
                details={"service_id": destination_record.service_id},
            )

        def _into_itself_error() -> _SftpSummaryError:
            return _SftpSummaryError(
                ErrorCode.VALIDATION_FAILED,
                "A directory cannot be copied into itself",
                SftpFailureCode.DIRECTORY_CANNOT_BE_COPIED_INTO_ITSELF,
                details={
                    "service_id": record.service_id,
                    SFTP_FAILURE_CODE_DETAIL: (
                        SftpFailureCode.DIRECTORY_CANNOT_BE_COPIED_INTO_ITSELF.value
                    ),
                },
            )

        def _resolves_into_source() -> bool:
            """Whether the destination lies inside the source once links are
            resolved (as text alone, ``/home/x`` hides ``/usr/home/x``).

            When the server will not resolve the paths the answer is unknown,
            and unknown counts as inside: a wrong "no" lets the walk copy the
            new folder into itself until the disk is full, a wrong "yes"
            only refuses one copy.
            """
            target = posixpath.normpath(destination)
            try:
                real_source = posixpath.normpath(client.realpath(source))
                real_parent = client.realpath(posixpath.dirname(target) or "/")
            except Exception:
                logger.warning(
                    "Could not resolve the paths of a folder copy; refusing it "
                    "rather than risk copying the folder into itself",
                    exc_info=True,
                )
                return True
            real_target = posixpath.normpath(
                posixpath.join(real_parent, posixpath.basename(target))
            )
            if real_source == "/":
                return True
            if real_target == real_source or real_target.startswith(real_source + "/"):
                return True
            return _probe_seen_from_destination()

        def _probe_seen_from_destination() -> bool:
            """Whether a folder made inside the source shows up in the
            destination or one of the folders above it: then the destination
            lies inside the source, whatever the paths say. REALPATH alone
            misses a link on servers that leave links unresolved
            (Win32-OpenSSH), and the walk would copy the folder into itself
            until the path grew too long. A source the probe cannot be made
            in keeps the REALPATH answer."""
            probe = _staging_path(posixpath.join(source, "probe"))
            try:
                client.mkdir(probe)
            except Exception:
                logger.debug("Could not make probe folder %s", probe, exc_info=True)
                return False
            try:
                name = posixpath.basename(probe)
                folder = posixpath.normpath(destination)
                while True:
                    try:
                        destination_client.lstat(posixpath.join(folder, name))
                    except Exception:
                        pass
                    else:
                        return True
                    parent = posixpath.dirname(folder)
                    if parent == folder:
                        return False
                    folder = parent
            finally:
                try:
                    client.rmdir(probe)
                except Exception:
                    logger.debug("Could not remove probe folder %s", probe, exc_info=True)

        def _refuse_merging_into_source() -> None:
            """Merging into a folder that already exists, through another
            connection: as for a new root, only the files can tell whether it
            lies inside the tree being copied. A probe folder made through
            the destination that shows up through the source settles it."""
            if not _resolves_into_source():
                return
            probe = _staging_path(posixpath.join(destination, "probe"))
            try:
                destination_client.mkdir(probe)
            except Exception:
                # Cannot tell; the merge could not write here anyway.
                raise _into_itself_error() from None
            try:
                shared = _shares_filesystem(probe)
            finally:
                try:
                    destination_client.rmdir(probe)
                except Exception:
                    logger.debug("Could not remove probe folder %s", probe, exc_info=True)
            if shared:
                raise _into_itself_error()

        def _make_root_unless_inside_source() -> None:
            """Create the destination root of a copy between two connections.

            Two saved connections can reach one machine. The destination
            then may lie inside the tree being copied, and the walk would
            copy the new folder into itself without end. Connection ids
            cannot tell; the files can: a folder made through the destination
            that shows up through the source is on the same filesystem.
            """
            try:
                client.lstat(destination)
            except Exception:
                seen_before = False
            else:
                seen_before = True
            _make_folder(source, destination)
            if seen_before:
                # The source had this path while the destination did not:
                # they are different filesystems.
                return
            try:
                client.lstat(destination)
            except Exception:
                return
            if not _resolves_into_source():
                return
            try:
                destination_client.rmdir(destination)
            except Exception:
                pass
            raise _into_itself_error()

        own_output: List[str] = []

        def _copy_tree(source_path: str, destination_path: str, *, made: bool) -> None:
            """Walk *source_path* into *destination_path*, with a marker
            folder in the destination root.

            The checks before the walk resolve paths and probe folders, and
            neither sees every way one folder can sit inside another: a
            link to a subfolder that REALPATH leaves unresolved, a source
            the probe cannot be made in, an 8.3 short name. The marker
            settles it while walking: a source listing that shows it is the
            destination root, and the walk has met its own output. Listings
            are read anyway, so this costs no round trips beyond the marker
            itself.
            """
            if not made and not _merge_into(destination_path):
                _make_folder(source_path, destination_path)
            marker = _staging_path(posixpath.join(destination_path, "marker"))
            try:
                destination_client.mkdir(marker)
            except Exception:
                # The copy cannot write here either; it fails on its own.
                logger.debug("Could not make marker folder %s", marker, exc_info=True)
                _copy_directory(source_path, destination_path, made=True)
                return
            own_output.append(posixpath.basename(marker))
            try:
                _copy_directory(source_path, destination_path, made=True)
            finally:
                own_output.clear()
                try:
                    destination_client.rmdir(marker)
                except Exception:
                    logger.debug("Could not remove marker folder %s", marker, exc_info=True)

        def _copy_whole_tree(*, made: bool) -> None:
            finished = False
            try:
                _copy_tree(source, destination, made=made)
                finished = True
            finally:
                _apply_folder_modes(finished=finished)

        def _copy_directory(
            source_path: str, destination_path: str, *, made: bool = False
        ) -> None:
            nonlocal pending_files
            if cancel is not None and cancel():
                raise OperationCancelled()
            # Listed before the destination folder is made: meeting its own
            # output, the walk stops before adding to it.
            entries = client.listdir_attr(source_path)
            if own_output and any(entry.filename in own_output for entry in entries):
                raise _into_itself_error()
            if not made and not _merge_into(destination_path):
                _make_folder(source_path, destination_path)
            pending_files += sum(
                1 for entry in entries if not (entry.is_dir() and not entry.is_symlink())
            )
            for entry in entries:
                child_source = posixpath.join(source_path, entry.filename)
                child_destination = posixpath.join(destination_path, entry.filename)
                if entry.is_dir() and not entry.is_symlink():
                    _copy_directory(child_source, child_destination)
                else:
                    _copy_file(child_source, child_destination)

        try:
            # lstat (never stat) the root: a symlink must never be classified
            # as a directory here, otherwise a directory-symlink source would
            # be walked as a real tree and (for a move) the cleanup pass would
            # delete through the link into its target, violating the no-follow
            # policy. A non-recursive copy of a symlink still falls through to
            # ``_copy_file`` below, matching prior single-entry link handling.
            source_attr = client.lstat(source)
            if source_attr.is_symlink() and request.recursive:
                raise _SftpSummaryError(
                    ErrorCode.VALIDATION_FAILED,
                    "Recursive copy of a symbolic link is not supported",
                    SftpFailureCode.RECURSIVE_COPY_SYMLINK_UNSUPPORTED,
                    details={"service_id": record.service_id},
                )
            if not request.overwrite and _destination_exists():
                raise _exists_error()
            if source_attr.is_dir():
                if not request.recursive:
                    raise _SftpSummaryError(
                        ErrorCode.VALIDATION_FAILED,
                        "Recursive copy is required for directories",
                        SftpFailureCode.RECURSIVE_COPY_REQUIRED,
                        details={"service_id": record.service_id},
                    )
                if same_server:
                    if _resolves_into_source():
                        raise _into_itself_error()
                    if _moved_by_rename(True):
                        return
                    _copy_whole_tree(made=False)
                elif _merge_into(destination):
                    _refuse_merging_into_source()
                    _copy_whole_tree(made=True)
                else:
                    _make_root_unless_inside_source()
                    _copy_whole_tree(made=True)
            else:
                if request.recursive:
                    raise _SftpSummaryError(
                        ErrorCode.VALIDATION_FAILED,
                        "Recursive copy requires a directory source",
                        SftpFailureCode.RECURSIVE_COPY_REQUIRES_DIRECTORY_SOURCE,
                        details={"service_id": record.service_id},
                    )
                if _moved_by_rename(False):
                    return
                _copy_file(source, destination, size=source_attr.st_size)
            if progress is not None:
                progress(1.0)
            if request.move:
                if source_attr.is_dir():
                    # Same lstat-based, no-follow walker used by ``remove()``,
                    # so move cleanup can never descend through a symlink.
                    self._remove_recursive(client, source, cancel=cancel)
                else:
                    client.remove(source)
        except OperationCancelled:
            raise
        except SshPilotError:
            raise
        except _DestinationSideError as exc:
            raise self._map_error(exc.error, exc.record) from exc.error
        except Exception as exc:
            raise self._map_error(exc, record) from exc

    def _destination_record(
        self,
        request: SftpCopyRequest,
        record: _SftpRecord,
        client_id: ClientId,
    ) -> _SftpRecord:
        """The record a copy writes to: its own, or the named second service."""
        if not request.crosses_services:
            return record
        return self._ready_record_for_mutation(
            request.destination_service_id, client_id
        )

    def start_copy(
        self,
        request: SftpCopyRequest,
        *,
        client_id: ClientId,
    ) -> OperationSummary:
        """Start a daemon operation that copies (or moves) a tree or one file.

        The copy runs on the shared operation worker with progress reporting
        and cooperative cancellation instead of blocking the SFTP command
        stream — and instead of holding a request open longer than the
        client's request timeout. A single file reports byte progress and can
        be cancelled between blocks (not during a server-side ``copy-data``).
        Single files report as ``SFTP_COPY_TREE`` too: a new kind would break
        older clients decoding operation events.
        """
        if type(request) is not SftpCopyRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST, "A SFTP copy request is required"
            )
        source = _validate_path(request.source_path)
        destination = _validate_path(request.destination_path)
        record = self._ready_record_for_mutation(request.service_id, client_id)
        destination_record = self._destination_record(request, record, client_id)
        if (
            request.recursive
            and destination_record.connection_id == record.connection_id
            and _remote_path_is_descendant(source, destination)
        ):
            raise _SftpSummaryError(
                ErrorCode.VALIDATION_FAILED,
                "A directory cannot be copied into itself",
                SftpFailureCode.DIRECTORY_CANNOT_BE_COPIED_INTO_ITSELF,
                details={
                    "service_id": record.service_id,
                    SFTP_FAILURE_CODE_DETAIL: (
                        SftpFailureCode.DIRECTORY_CANNOT_BE_COPIED_INTO_ITSELF.value
                    ),
                },
            )
        runtime = self._require_operation_lifecycle()

        def _body(handle) -> str:
            verb = "Moving" if request.move else "Copying"
            handle.report(f"{verb}…", 0.0)

            def _should_cancel() -> bool:
                handle.raise_if_cancelled()
                return False

            # Both services of a copy between two are held, in one order, so
            # copies running the other way round cannot deadlock.
            services = sorted({request.service_id, destination_record.service_id})
            with ExitStack() as held:
                for service_id in services:
                    held.enter_context(
                        self._serialized_target((service_id, "sftp-operation"))
                    )
                self._ready_record_for_mutation(request.service_id, client_id)
                self._destination_record(request, record, client_id)
                handle.raise_if_cancelled()
                self.copy(
                    request,
                    client_id=client_id,
                    progress=lambda fraction: handle.report(f"{verb}…", fraction),
                    cancel=_should_cancel,
                )
            return f"{verb} complete"

        return runtime.start_operation(
            OperationKind.SFTP_COPY_TREE,
            _body,
            connection_id=record.connection_id,
            owner_client_id=client_id,
            message=f"{'Moving' if request.move else 'Copying'} {source}",
            failure_mapper=_operation_failure,
        )

    def remove(
        self,
        request: SftpPathRequest,
        *,
        client_id: ClientId,
        progress: Optional[Callable[[float], None]] = None,
        cancel: Optional[Callable[[], bool]] = None,
    ) -> Optional[SftpRemoveResult]:
        """Delete path(s). ``cancel``/``progress`` are cooperative hooks for
        operation-wrapped callers (``start_remove``) and direct embedders.

        The bare multi-path wire RPC in dispatch does not pass them: a sync
        command-stream remove has no operation id, so clients cannot cancel
        mid-request. Presentation code cancels between chunked RPCs of
        ``SFTP_REMOVE_CHUNK_SIZE`` paths instead.
        """
        record = self._ready_record_for_mutation(request.service_id, client_id)
        paths = tuple(_validate_path(path) for path in request.all_paths())
        client = record.handle.client
        if request.recursive:
            home = self._resolve_home(record)
            for path in paths:
                _reject_protected_recursive_delete(path, home=home)
        try:
            if request.recursive:
                self._remove_trees(
                    client, paths, progress=progress, cancel=cancel, home=home
                )
                return None
            if len(paths) == 1:
                client.remove(paths[0])
                return None
            return self._remove_paths_sync(client, paths, cancel=cancel, progress=progress)
        except OperationCancelled:
            raise
        except SshPilotError:
            raise
        except Exception as exc:
            raise self._map_error(exc, record) from exc

    def _remove_paths_sync(
        self,
        client,
        paths: Tuple[str, ...],
        *,
        cancel: Optional[Callable[[], bool]] = None,
        progress: Optional[Callable[[float], None]] = None,
    ) -> SftpRemoveResult:
        """Pipelined non-recursive multi-path remove with per-path continue-on-error.

        Large batches run in ``SFTP_REMOVE_CHUNK_SIZE`` slices so cancellation and
        progress stay responsive on slow links (mirrors ``_remove_recursive``).
        """
        failures: List[SftpRemoveFailure] = []
        total = len(paths)
        for offset in range(0, total, SFTP_REMOVE_CHUNK_SIZE):
            if cancel is not None and cancel():
                raise OperationCancelled()
            chunk = paths[offset : offset + SFTP_REMOVE_CHUNK_SIZE]
            failures.extend(self._remove_chunk(client, chunk))
            if progress is not None:
                processed = offset + len(chunk)
                progress(_coarse_progress(processed, total - processed))
        return SftpRemoveResult(failures=tuple(failures))

    @staticmethod
    def _remove_chunk(client, chunk: Tuple[str, ...]) -> List[SftpRemoveFailure]:
        """Remove one chunk of non-directory paths, collecting per-path failures."""
        remove_many = getattr(client, "remove_many", None)
        if callable(remove_many):
            raw_failures = remove_many(list(chunk), continue_on_error=True)
            return [
                SftpRemoveFailure(path=path, message=str(exc) or "remove failed")
                for path, exc in raw_failures
            ]
        chunk_failures: List[SftpRemoveFailure] = []
        for path in chunk:
            try:
                client.remove(path)
            except (FileNotFoundError, sftp_proto.SFTPError) as exc:
                # Missing is idempotent (same policy as ``_remove_recursive``).
                if not isinstance(exc, sftp_proto.SFTPError) or exc.code == sftp_proto.FX_NO_SUCH_FILE:
                    continue
                chunk_failures.append(SftpRemoveFailure(path=path, message=str(exc) or "remove failed"))
            except Exception as exc:
                chunk_failures.append(SftpRemoveFailure(path=path, message=str(exc) or "remove failed"))
        return chunk_failures

    def start_remove(
        self,
        request: SftpPathRequest,
        *,
        client_id: ClientId,
    ) -> OperationSummary:
        """Start a daemon operation that recursively deletes remote path(s).

        The walk runs on the shared operation worker with progress reporting
        and cooperative cancellation instead of blocking the SFTP command
        stream. Extra ``paths`` on the request are deleted in the same
        operation after the primary path.
        """
        if type(request) is not SftpPathRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP path request is required")
        paths = tuple(_validate_path(path) for path in request.all_paths())
        if request.recursive:
            # The login directory is checked again inside remove(), where
            # resolving it may touch the server; this rejects "/", "." and
            # friends synchronously, before an operation is ever started.
            for path in paths:
                _reject_protected_recursive_delete(path, home=None)
        record = self._ready_record_for_mutation(request.service_id, client_id)
        runtime = self._require_operation_lifecycle()
        label = paths[0] if len(paths) == 1 else f"{len(paths)} paths"

        def _body(handle) -> str:
            handle.report("Deleting…", 0.0)

            def _should_cancel() -> bool:
                handle.raise_if_cancelled()
                return False

            with self._serialized_target((request.service_id, "sftp-operation")):
                self._ready_record_for_mutation(request.service_id, client_id)
                handle.raise_if_cancelled()
                self.remove(
                    request,
                    client_id=client_id,
                    progress=lambda fraction: handle.report("Deleting…", fraction),
                    cancel=_should_cancel,
                )
            return "Deleted"

        return runtime.start_operation(
            OperationKind.SFTP_REMOVE_TREE,
            _body,
            connection_id=record.connection_id,
            owner_client_id=client_id,
            message=f"Deleting {label}",
            failure_mapper=_operation_failure,
        )

    def _remove_recursive(
        self,
        client,
        path: str,
        *,
        progress: Optional[Callable[[float], None]] = None,
        cancel: Optional[Callable[[], bool]] = None,
        home: Optional[str] = None,
    ) -> None:
        """Delete one remote tree (see :meth:`_remove_trees`)."""
        self._remove_trees(client, (path,), progress=progress, cancel=cancel, home=home)

    def _remove_trees(
        self,
        client,
        paths: Sequence[str],
        *,
        progress: Optional[Callable[[float], None]] = None,
        cancel: Optional[Callable[[], bool]] = None,
        home: Optional[str] = None,
    ) -> None:
        """Delete remote trees with lstat so symlinks are never followed.

        A symlink is removed as a link (like ``rm -r``), never recursed into,
        which keeps cycles and escapes out of the tree impossible.

        All roots are walked together, one depth level at a time: a level's
        directories are listed with ``listdir_many`` and its files removed
        with pipelined ``FXP_REMOVE``, so a wide tree costs a few round trips
        per level instead of per directory. A directory is removed with
        pipelined ``FXP_RMDIR`` as soon as its whole subtree is gone, so a
        cancel or failure leaves only unfinished subtrees behind, never an
        emptied skeleton. Progress only moves forward and reaches 1.0 once
        every root is gone.
        """
        # ``pending`` counts entries discovered but not yet deleted
        # (directories until their rmdir); it grows as directories are
        # listed, so the reported fraction is clamped to never step back.
        processed = 0
        pending = len(paths)
        reported = 0.0

        def _advance(count: int) -> None:
            nonlocal processed, pending, reported
            processed += count
            pending -= count
            if progress is None:
                return
            fraction = _coarse_progress(processed, pending)
            if fraction > reported:
                reported = fraction
                progress(fraction)

        def _check_cancel() -> None:
            if cancel is not None and cancel():
                raise OperationCancelled()

        def _key(path: str) -> str:
            return path.rstrip("/") or "/"

        # Resolve and check every root before deleting anything. Paths are
        # opaque strings that only the server resolves (``..``, symlinked
        # components), so a directory root is replaced by its REALPATH: that
        # re-checks the protected-path guard on what will really be deleted,
        # and keeps one root's spelling from depending on another root that
        # may already be gone.
        file_roots: List[str] = []
        roots: Dict[str, str] = {}
        for path in paths:
            _check_cancel()
            try:
                attr = client.lstat(path)
            except (FileNotFoundError, sftp_proto.SFTPError) as exc:
                if _is_missing_path_error(exc):
                    _advance(1)
                    continue
                raise
            if not attr.is_dir() or attr.is_symlink():
                file_roots.append(path)
                continue
            try:
                resolved = client.realpath(path)
            except (FileNotFoundError, sftp_proto.SFTPError) as exc:
                if _is_missing_path_error(exc):
                    _advance(1)
                    continue
                raise
            _reject_protected_recursive_delete(resolved, home=home)
            if _key(resolved) in roots:
                _advance(1)
            else:
                roots[_key(resolved)] = resolved
        for path in dict.fromkeys(file_roots):
            self._remove_file(client, path)
        _advance(len(file_roots))

        # A root is never assumed to lie inside another from its spelling.
        # Only when a listing names a resolved root exactly is it tracked as
        # that parent's child instead of being walked a second time.
        parent_of: Dict[str, str] = {}
        open_children: Dict[str, int] = {}
        cleared: Set[str] = set()  # listed, files removed, awaiting rmdir
        removed: Set[str] = set()

        def _child_gone(key: str) -> List[str]:
            parent = parent_of.get(key)
            if parent is None:
                return []
            open_children[parent] -= 1
            if open_children[parent] == 0 and parent in cleared:
                return [parent]
            return []

        def _rmdir_finished(ready: List[str]) -> None:
            # Parents become ready only after their children's batch, so one
            # batch never holds a directory together with its ancestor.
            while ready:
                cascade: List[str] = []
                for offset in range(0, len(ready), SFTP_REMOVE_CHUNK_SIZE):
                    _check_cancel()
                    chunk = ready[offset : offset + SFTP_REMOVE_CHUNK_SIZE]
                    self._remove_directories(client, [paths_by_key[key] for key in chunk])
                    for key in chunk:
                        cleared.discard(key)
                        removed.add(key)
                        cascade.extend(_child_gone(key))
                    _advance(len(chunk))
                ready = cascade

        paths_by_key: Dict[str, str] = dict(roots)
        level = list(roots)
        while level:
            next_level: List[str] = []
            for offset in range(0, len(level), SFTP_REMOVE_CHUNK_SIZE):
                _check_cancel()
                batch = level[offset : offset + SFTP_REMOVE_CHUNK_SIZE]
                listings = self._list_directories(
                    client, [paths_by_key[key] for key in batch], set(roots.values())
                )
                file_children: List[str] = []
                listed: List[str] = []
                ready: List[str] = []
                for key, entries in zip(batch, listings):
                    if entries is None:
                        # A subdirectory deleted concurrently is already gone.
                        removed.add(key)
                        _advance(1)
                        ready.extend(_child_gone(key))
                        continue
                    listed.append(key)
                    open_children[key] = 0
                    for entry in entries:
                        child = paths_by_key[key].rstrip("/") + "/" + entry.filename
                        if not entry.is_dir() or entry.is_symlink():
                            file_children.append(child)
                            pending += 1
                            continue
                        child_key = _key(child)
                        if child_key in removed:
                            continue
                        parent_of[child_key] = key
                        open_children[key] += 1
                        if child_key not in roots:
                            paths_by_key[child_key] = child
                            next_level.append(child_key)
                            pending += 1
                for start in range(0, len(file_children), SFTP_REMOVE_CHUNK_SIZE):
                    _check_cancel()
                    chunk = file_children[start : start + SFTP_REMOVE_CHUNK_SIZE]
                    self._remove_files(client, chunk)
                    _advance(len(chunk))
                cleared.update(listed)
                ready.extend(key for key in listed if open_children[key] == 0)
                # A root listed in this batch may be the child that its
                # already-cleared parent was waiting for.
                ready = list(dict.fromkeys(ready))
                _rmdir_finished(ready)
            level = next_level

    @staticmethod
    def _list_directories(
        client, directories: List[str], roots: Set[str]
    ) -> List[Optional[List[sftp_proto.SFTPAttributes]]]:
        """List *directories*; ``None`` marks a non-root that has vanished.

        ``listdir_many`` fails a whole batch on its first error, so a batch
        that hits a missing directory is split in halves and each half is
        listed again, which isolates a vanished directory in a few rounds
        instead of re-listing the batch one directory at a time.
        """
        listdir_many = getattr(client, "listdir_many", None)
        if callable(listdir_many) and len(directories) > 1:
            try:
                return list(listdir_many(directories))
            except (FileNotFoundError, sftp_proto.SFTPError) as exc:
                if not _is_missing_path_error(exc):
                    raise
            middle = len(directories) // 2
            return SftpServiceRuntime._list_directories(
                client, directories[:middle], roots
            ) + SftpServiceRuntime._list_directories(client, directories[middle:], roots)
        results: List[Optional[List[sftp_proto.SFTPAttributes]]] = []
        for directory in directories:
            try:
                results.append(client.listdir_attr(directory))
            except (FileNotFoundError, sftp_proto.SFTPError) as exc:
                if directory in roots or not _is_missing_path_error(exc):
                    raise
                results.append(None)
        return results

    @staticmethod
    def _remove_directories(client, paths: List[str]) -> None:
        """Remove empty directories, preferring a pipelined batch when available."""
        rmdir_many = getattr(client, "rmdir_many", None)
        if callable(rmdir_many):
            rmdir_many(paths)
            return
        for path in paths:
            try:
                client.rmdir(path)
            except (FileNotFoundError, sftp_proto.SFTPError) as exc:
                # Missing is idempotent, as in ``rmdir_many``.
                if not _is_missing_path_error(exc):
                    raise

    @staticmethod
    def _remove_files(client, paths: List[str]) -> None:
        """Remove file/symlink paths, preferring a pipelined batch when available."""
        if not paths:
            return
        remove_many = getattr(client, "remove_many", None)
        if callable(remove_many):
            try:
                remove_many(paths)
                return
            except sftp_proto.SFTPError as exc:
                if exc.code != sftp_proto.FX_PERMISSION_DENIED:
                    raise
            # One path refused: retry each, so a directory link (below) is
            # told apart from a real refusal. Paths already gone are skipped.
        for path in paths:
            SftpServiceRuntime._remove_file(client, path)

    @staticmethod
    def _remove_file(client, path: str) -> None:
        """Remove one file or symlink; missing is idempotent.

        A Windows server removes a directory symlink or junction only with
        RMDIR (DeleteFile refuses it), so a refused REMOVE of a symlink is
        retried as RMDIR before the refusal is reported.
        """
        try:
            client.remove(path)
        except (FileNotFoundError, sftp_proto.SFTPError) as exc:
            # Missing is idempotent (same policy as ``_remove_recursive``).
            if not isinstance(exc, sftp_proto.SFTPError) or exc.code == sftp_proto.FX_NO_SUCH_FILE:
                return
            if exc.code != sftp_proto.FX_PERMISSION_DENIED:
                raise
            try:
                if not client.lstat(path).is_symlink():
                    raise exc
                client.rmdir(path)
            except (FileNotFoundError, sftp_proto.SFTPError):
                raise exc from None

    def rename(self, request: SftpRenameRequest, *, client_id: ClientId) -> None:
        if type(request) is not SftpRenameRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP rename request is required")
        record = self._ready_record_for_mutation(request.service_id, client_id)
        source = _validate_path(request.source_path)
        destination = _validate_path(request.destination_path)
        client = record.handle.client
        try:
            if request.overwrite:
                client.posix_rename(source, destination)
            else:
                client.rename(source, destination)
        except Exception as exc:
            raise self._map_error(exc, record) from exc

    def chmod(self, request: SftpChmodRequest, *, client_id: ClientId) -> None:
        if type(request) is not SftpChmodRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP chmod request is required")
        record = self._ready_record_for_mutation(request.service_id, client_id)
        path = _validate_path(request.path)
        try:
            record.handle.client.chmod(path, request.mode)
        except Exception as exc:
            raise self._map_error(exc, record) from exc

    def symlink(self, request: SftpSymlinkRequest, *, client_id: ClientId) -> None:
        if type(request) is not SftpSymlinkRequest:
            raise SshPilotError(ErrorCode.INVALID_REQUEST, "A SFTP symlink request is required")
        record = self._ready_record_for_mutation(request.service_id, client_id)
        target = _validate_path(request.target_path)
        link = _validate_path(request.link_path)
        try:
            record.handle.client.symlink(target, link)
        except Exception as exc:
            raise self._map_error(exc, record) from exc

    # -- helpers ------------------------------------------------------
    @contextmanager
    def _serialized_target(self, key: Tuple[Any, ...]):
        """Serialize the compare-and-replace sequence for one file target.

        The per-target mutex is tracked under the runtime state lock but is
        acquired *outside* it, so blocking on or waiting inside the critical
        section never holds the global state lock across filesystem or
        network I/O. The reference count includes waiters, so an entry is
        only removed once no thread can still be holding or waiting on it.
        """

        with self._lock:
            entry = self._target_locks.get(key)
            if entry is None:
                entry = _TargetLockEntry()
                self._target_locks[key] = entry
            entry.users += 1
        try:
            entry.lock.acquire()
        except BaseException:
            with self._lock:
                entry.users -= 1
                if entry.users <= 0:
                    self._target_locks.pop(key, None)
            raise
        try:
            yield
        finally:
            entry.lock.release()
            with self._lock:
                entry.users -= 1
                if entry.users <= 0:
                    self._target_locks.pop(key, None)

    def _require_accepting_commands(self) -> None:
        """Re-validate runtime state after a mutation acquired its target lock."""
        with self._lock:
            self._require_accepting_commands_locked()

    def _entry_from_attr(self, path: str, attr: sftp_proto.SFTPAttributes) -> RemoteFileEntry:
        return RemoteFileEntry(
            name=remote_path_basename(path),
            path=path,
            file_type=_file_type(attr.st_mode or 0),
            size=(int(attr.st_size) if attr.st_size is not None else None),
            mode=((attr.st_mode & 0o7777) if attr.st_mode else None),
            uid=attr.st_uid,
            gid=attr.st_gid,
            modified_at=(
                datetime.fromtimestamp(attr.st_mtime, tz=timezone.utc)
                if attr.st_mtime
                else None
            ),
        )

    def _map_error(self, exc: Exception, record: _SftpRecord) -> SshPilotError:
        details = {"service_id": record.service_id}
        if isinstance(exc, sftp_proto.SFTPError):
            # Keep the server's status code and message in details: the wire
            # message is often the generic FX name, and without these every
            # SFTP failure is indistinguishable from the client side.
            details["sftp_status"] = int(exc.code)
            server_message = str(exc)
            if server_message:
                details["server_message"] = server_message
            code = _SFTP_STATUS_TO_ERROR_CODE.get(exc.code)
            if code is None:
                code = _ERRNO_TO_ERROR_CODE.get(
                    getattr(exc, "errno", None), ErrorCode.SFTP_COMMAND_FAILED
                )
                if (
                    server_message
                    and server_message not in _GENERIC_SFTP_STATUS_TEXT
                ):
                    details["server_message_is_specific"] = True
            error = SshPilotError(
                code,
                code.value,
                details=details,
                connection_id=record.connection_id,
            )
        elif isinstance(exc, (EOFError, OSError)):
            error = SshPilotError(
                ErrorCode.SFTP_PROTOCOL_LOST,
                ErrorCode.SFTP_PROTOCOL_LOST.value,
                details=details,
                connection_id=record.connection_id,
            )
        else:
            error = SshPilotError(
                ErrorCode.SFTP_PROTOCOL_ERROR,
                ErrorCode.SFTP_PROTOCOL_ERROR.value,
                details=details,
                connection_id=record.connection_id,
            )
        if error.code is ErrorCode.SFTP_PROTOCOL_LOST:
            # A live operation just proved the underlying process/connection
            # is dead. The process reaper usually gets there first; this
            # covers protocol EOF while the ssh child is still listed as
            # alive. Flip to FAILED so the file-manager Retry UI appears
            # without waiting for another click.
            # Direct ErrorData keeps the stable code placeholder introduced by
            # the direct-error migration. The lifecycle event below uses the
            # dedicated structured SFTP failure contract.
            self._fail_dead_connection(
                record,
                SshPilotError(
                    error.code,
                    "The SFTP connection was lost",
                    details=error.details,
                    connection_id=record.connection_id,
                ),
            )
        return error

    def _fail_dead_connection(self, record: _SftpRecord, error: SshPilotError) -> None:
        event = None
        with self._lock:
            if record.state is SftpServiceState.READY:
                record.failure = SftpFailure(
                    code=SftpFailureCode.CONNECTION_LOST,
                    error_code=error.code,
                    diagnostic=_specific_server_diagnostic(error),
                )
                event = self._transition_locked(record, SftpServiceState.FAILED)
        if event is not None:
            self._publish((event,))

    def _ready_record_for_read(
        self,
        service_id: SftpServiceId,
        client_id: ClientId,
    ) -> _SftpRecord:
        with self._lock:
            record = self._record_locked(service_id)
            if client_id != record.owner_client_id and client_id not in record.attached_clients:
                raise SshPilotError(
                    ErrorCode.SFTP_SERVICE_NOT_FOUND,
                    "The SFTP service was not found",
                    connection_id=record.connection_id,
                )
            if record.state is not SftpServiceState.READY or record.handle is None:
                raise SshPilotError(
                    ErrorCode.SFTP_SERVICE_NOT_READY,
                    "The SFTP service is not ready",
                    connection_id=record.connection_id,
                )
            return record

    def _ready_record_for_mutation(
        self,
        service_id: SftpServiceId,
        client_id: ClientId,
    ) -> _SftpRecord:
        record = self._ready_record_for_read(service_id, client_id)
        self._require_owner(record, client_id)
        return record

    @staticmethod
    def _require_owner(record: _SftpRecord, client_id: ClientId) -> None:
        if record.owner_client_id != client_id:
            raise SshPilotError(
                ErrorCode.SERVICE_OWNER_REQUIRED,
                "Only the originating client may mutate this SFTP service",
                connection_id=record.connection_id,
                details={"service_id": record.service_id},
            )

    def _transition_locked(
        self,
        record: _SftpRecord,
        new_state: SftpServiceState,
    ) -> CoreEvent:
        if not is_valid_sftp_transition(record.state, new_state):
            raise RuntimeError(
                f"invalid SFTP transition {record.state.value}->{new_state.value}"
            )
        previous_state = record.state
        now = self._clock()
        record.state = new_state
        if new_state is SftpServiceState.CLOSED:
            record.closed_at = now
            record.attached_clients.clear()
            self._evict_closed_locked()
        with log_context(
            sftp_service=record.service_id,
            client=record.owner_client_id,
            connection=record.connection_id,
        ):
            logger.info(
                "sftp service state changed from=%s to=%s",
                previous_state.value,
                new_state.value,
            )
        event_type = EventType.SFTP_STATE_CHANGED
        if new_state is SftpServiceState.CLOSED:
            event_type = EventType.SFTP_CLOSED
        elif new_state is SftpServiceState.FAILED:
            event_type = EventType.SFTP_FAILED
        return self._event_locked(record, event_type)

    def _event_locked(self, record: _SftpRecord, event_type: EventType) -> CoreEvent:
        return CoreEvent(
            type=event_type,
            payload=self._summary_locked(record),
            sequence=0,
            connection_id=record.connection_id,
            # Reuses CoreEvent.session_id as the generic interaction/eligibility
            # correlation key (see module docstring) — not a terminal session.
            session_id=SessionId(str(record.service_id)),
        )

    def _publish(self, events) -> None:
        for event in events:
            try:
                self._publisher.publish(
                    event.type,
                    event.payload,
                    connection_id=event.connection_id,
                    session_id=event.session_id,
                )
            except RuntimeError:
                return

    def _record_locked(self, service_id: SftpServiceId) -> _SftpRecord:
        record = self._records.get(service_id)
        if record is None:
            raise SshPilotError(
                ErrorCode.SFTP_SERVICE_NOT_FOUND,
                "The requested SFTP service does not exist",
                details={"service_id": service_id},
            )
        return record

    @staticmethod
    def _summary_locked(record: _SftpRecord) -> SftpServiceSummary:
        return SftpServiceSummary(
            id=record.service_id,
            connection_id=record.connection_id,
            state=record.state,
            created_at=record.created_at,
            started_at=record.started_at,
            closed_at=record.closed_at,
            attachment_count=len(record.attached_clients),
            owner_client_id=record.owner_client_id,
            failure=record.failure,
        )

    def _evict_closed_locked(self) -> None:
        closed = [
            service_id
            for service_id in self._creation_order
            if (
                service_id in self._records
                and self._records[service_id].state is SftpServiceState.CLOSED
            )
        ]
        excess = len(closed) - self._max_retained_closed_services
        for service_id in closed[: max(0, excess)]:
            self._records.pop(service_id, None)
            try:
                self._creation_order.remove(service_id)
            except ValueError:
                pass

    def _require_accepting_commands_locked(self) -> None:
        if not self._accepting_commands or self._closed:
            raise SshPilotError(
                ErrorCode.DAEMON_SHUTTING_DOWN,
                "The SFTP runtime is shutting down",
                retryable=True,
            )

    def _require_accepting_reads_locked(self) -> None:
        if self._closed:
            raise SshPilotError(
                ErrorCode.DAEMON_SHUTTING_DOWN,
                "The SFTP runtime is shut down",
                retryable=True,
            )
