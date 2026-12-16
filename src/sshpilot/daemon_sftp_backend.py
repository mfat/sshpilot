"""Daemon-backed SFTP file-manager backend.

``DaemonSftpManager`` matches the file-manager presentation contract (same
GObject signals, constructor kwargs, and methods) so ``FileManagerWindow``
can remain presentation-focused. It never spawns a local ``ssh -s sftp`` subprocess --
every remote filesystem operation and file transfer is delegated to the
sshPilot daemon over the existing Protocol v1 connection via
:class:`~sshpilot.sftp_service_controller.DaemonSftpServiceController` and
:class:`~sshpilot.transfer_service_controller.TransferServiceController`.

Host-key / password / passphrase prompts during connect reuse the same
``DaemonInteractionDialogs`` GTK surface already wired for daemon terminal
sessions -- no new askpass/interaction mechanism is introduced.

There is intentionally no one-shot ``ssh <host> <command>`` escape hatch here:
every remote action (including the text editor's privileged sudo read/write
and directory transfers) is owned by the daemon through the typed API.
"""

from __future__ import annotations

import errno
import logging
import os
import pathlib
import threading
import weakref
from concurrent.futures import Future
from gettext import gettext as _
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from gi.repository import GObject

from .api.errors import ErrorCode, SshPilotError
from .api.capabilities import Capability
from .api.models.common import SessionId, SftpServiceId
from .api.models.operations import RemoteFileType, SFTP_REMOVE_CHUNK_SIZE, SftpRemoveResult
from .api.models.transfers import (
    StartTransferBatchRequest,
    StartTransferRequest,
    TransferConflictPolicy,
    TransferDirection,
    TransferItem,
    TransferState,
    TransferSummary,
)
from .file_manager.common import FileEntry
from .file_manager.exceptions import TransferCancelledException
from .gtk.sftp_error_messages import format_direct_sftp_error, has_structured_sftp_failure
from .gtk.sftp_error_messages import localize_direct_sftp_error as _localized_direct_error
from .gtk.sftp_failure_messages import format_sftp_failure
from .sftp_service_controller import (
    DaemonSftpServiceController,
    SftpControllerState,
    daemon_sftp_capabilities_missing,
)
from .transfer_service_controller import (
    TransferServiceController,
    daemon_transfer_capabilities_missing,
)

logger = logging.getLogger(__name__)


def daemon_file_manager_capabilities_missing(client) -> frozenset:
    """Union of SFTP + transfer capabilities the file manager backend needs."""
    missing = daemon_sftp_capabilities_missing(client) | daemon_transfer_capabilities_missing(client)
    try:
        supported = client.get_capabilities().supported
    except Exception:
        supported = frozenset()
    if Capability.TRANSFERS_BATCH not in supported:
        missing |= frozenset({Capability.TRANSFERS_BATCH})
    return missing


@dataclass(frozen=True)
class TransferBatchResult:
    """How a batch transfer ended, including a cancelled or aborted one.

    Items ran in index order; ``failures`` maps a failed item's index to a
    localized reason. Every other index below ``items_done`` succeeded, even
    when the batch was then ``cancelled`` or stopped with a batch-level
    ``error`` (e.g. the connection was lost) — so a move can still remove
    the sources that landed.
    """

    items_total: int
    items_done: int
    failures: Dict[int, str] = field(default_factory=dict)
    cancelled: bool = False
    error: Optional[str] = None

    def succeeded(self, index: int) -> bool:
        return index < self.items_done and index not in self.failures


# Which live backends are using each daemon SFTP service, so the last one out
# can end it. The daemon's own attachment count cannot answer this: it counts
# client *connections*, and every view in this app shares one, so two file
# managers on the same service register as a single attachment.
_SERVICE_USERS: Dict[str, Set[int]] = {}
_SERVICE_USERS_LOCK = threading.Lock()


def _register_service_user(service_id, user_id: int) -> None:
    if not service_id:
        return
    with _SERVICE_USERS_LOCK:
        _SERVICE_USERS.setdefault(str(service_id), set()).add(user_id)


def _release_service_user(service_id, user_id: int) -> bool:
    """Drop one user of *service_id*; True when nothing is using it any more."""
    if not service_id:
        return False
    key = str(service_id)
    with _SERVICE_USERS_LOCK:
        users = _SERVICE_USERS.get(key)
        if users is None:
            # Never registered (torn down before the service came up, or already
            # released): closing is still the right call for the caller that
            # holds it, and the daemon ignores a close of an unknown service.
            return True
        users.discard(user_id)
        if users:
            return False
        del _SERVICE_USERS[key]
        return True


def _remote_entry_to_file_entry(entry) -> FileEntry:
    return FileEntry(
        name=entry.name,
        is_dir=entry.file_type is RemoteFileType.DIRECTORY,
        size=int(entry.size or 0),
        modified=(entry.modified_at.timestamp() if entry.modified_at else 0.0),
        is_link=entry.file_type is RemoteFileType.SYMLINK,
        links_to_dir=entry.target_type is RemoteFileType.DIRECTORY,
        mode=getattr(entry, "mode", None),
    )


class _NoOpLock:
    """Compatibility stand-in for ``threading.Lock`` (see ``_sftp`` below).

    Window code does ``with self._manager._lock:`` purely to read
    ``self._manager._sftp`` for a liveness check; every daemon RPC already
    goes through the bridge's own synchronization, so nothing here needs
    real mutual exclusion.
    """

    def __enter__(self) -> "_NoOpLock":
        return self

    def __exit__(self, *_exc) -> None:
        return None


class DaemonSftpManager(GObject.GObject):
    """File-manager backend driven by the daemon's SFTP/transfer RPCs."""

    __gsignals__ = {
        "connected": (GObject.SignalFlags.RUN_FIRST, None, tuple()),
        "connection-error": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "authentication-required": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "progress": (GObject.SignalFlags.RUN_FIRST, None, (float, str)),
        # (bytes_done, bytes_total, progress_key) — key attributes concurrent
        # transfers so the file manager can aggregate a multi-file batch.
        "progress-bytes": (GObject.SignalFlags.RUN_FIRST, None, (object, object, object)),
        # (items_done, items_total, progress_key) for a batch transfer.
        "progress-items": (GObject.SignalFlags.RUN_FIRST, None, (object, object, object)),
        "operation-error": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "directory-loaded": (GObject.SignalFlags.RUN_FIRST, None, (str, object)),
        "directory-counts": (GObject.SignalFlags.RUN_FIRST, None, (str, object)),
    }

    def __init__(
        self,
        host: str,
        username: str,
        port: int = 22,
        password: Optional[str] = None,
        *,
        dispatcher: Optional[Callable[[Callable, tuple, dict], None]] = None,
        connection: Any = None,
        connection_manager: Any = None,
        ssh_config: Optional[Dict[str, Any]] = None,
        connection_id: Any = None,
        daemon_client: Any = None,
        bridge: Any = None,
        parent_widget: Any = None,
    ) -> None:
        super().__init__()
        del dispatcher  # unused: bridge callbacks already land on the GTK main thread
        if connection_id is None or daemon_client is None or bridge is None:
            raise ValueError(
                "DaemonSftpManager requires connection_id, daemon_client, and bridge"
            )
        missing = daemon_file_manager_capabilities_missing(daemon_client)
        if missing:
            raise RuntimeError(
                f"Required daemon SFTP/transfer capabilities unavailable: {missing}"
            )

        self._host = host
        self._username = username
        self._port = port or 22
        self._password = password
        self._connection = connection
        self._connection_manager = connection_manager
        self._ssh_config = dict(ssh_config) if ssh_config else None
        self._connection_id = connection_id
        self._client = daemon_client
        self._bridge = bridge
        self._parent_widget = parent_widget

        self._closed = False
        # Bumped by every count pass; an older pass stops at its next folder.
        self._count_generation = 0
        self._home: Optional[str] = None
        self._cancelled_operations: set = set()
        self._operation_seq = 0
        self._lock = _NoOpLock()  # compatibility alias, see class docstring
        self._interaction_dialogs = None

        self._sftp_controller = DaemonSftpServiceController(
            daemon_client,
            bridge,
            connection_id,
            on_ready=self._on_service_ready,
            on_state_changed=self._on_service_state_changed,
            on_error=self._on_service_error,
        )
        self._transfers = TransferServiceController(daemon_client, bridge)
        # Editor file services handed out by make_file_editor_service; they
        # hold the daemon client too and must follow a transport replacement.
        self._editor_services: "weakref.WeakSet[Any]" = weakref.WeakSet()

    # -- compatibility aliases (mirrors OpenSSHSFTPManager) ---------------
    @property
    def _sftp(self):
        """Non-None while a READY SFTP service is attached (paramiko alias).

        Some window/dialog code probes ``manager._sftp`` for liveness only
        (``is None`` checks) -- see ``OpenSSHSFTPManager._sftp``.
        """
        if self._closed or self._sftp_controller.state is not SftpControllerState.READY:
            return None
        return self._sftp_controller

    @property
    def host(self) -> str:
        return self._host

    @property
    def username(self) -> str:
        return self._username

    def is_connected(self) -> bool:
        return not self._closed and self._sftp_controller.state is SftpControllerState.READY

    # -- connection ---------------------------------------------------
    def connect_to_server(self, password: Optional[str] = None) -> None:
        if password is not None:
            self._password = password
        logger.debug(
            "Daemon SFTP connect_to_server for %s@%s connection_id=%s",
            self._username,
            self._host,
            self._connection_id,
        )
        if self._parent_widget is not None and self._interaction_dialogs is None:
            from .daemon_interaction_dialogs import DaemonInteractionDialogs

            self._interaction_dialogs = DaemonInteractionDialogs(
                self._client, self._bridge, self._parent_widget
            )
        self._sftp_controller.open(self._connection_id)

    def rebind_client(self, client: Any, bridge: Any = None) -> None:
        """Move this backend, and every editor it opened, to a new transport.

        Called when the app replaced a lost daemon connection. The daemon SFTP
        service survives the old connection, so it is re-attached (reclaiming
        ownership) rather than reopened: no re-authentication, and open panes
        and editors keep working.
        """
        if client is None:
            raise ValueError("a daemon client is required")
        if self._closed or client is self._client:
            return
        self._client = client
        if bridge is not None:
            self._bridge = bridge
        if self._interaction_dialogs is not None:
            self._interaction_dialogs.close()
            self._interaction_dialogs = None
            if self._parent_widget is not None:
                from .daemon_interaction_dialogs import DaemonInteractionDialogs

                self._interaction_dialogs = DaemonInteractionDialogs(
                    client, self._bridge, self._parent_widget
                )
                service_id = self._sftp_controller.service_id
                if service_id is not None:
                    self._interaction_dialogs.set_session(SessionId(str(service_id)))
        self._transfers.rebind_client(client, self._bridge)
        self._sftp_controller.rebind_client(client, self._bridge)
        for service in list(self._editor_services):
            rebind = getattr(service, "rebind_client", None)
            if callable(rebind):
                try:
                    rebind(client)
                except Exception:
                    logger.debug("Failed to rebind editor file service", exc_info=True)

    def _on_service_state_changed(self, summary) -> None:
        service_id = self._sftp_controller.service_id
        _register_service_user(service_id, id(self))
        if self._interaction_dialogs is not None and service_id is not None:
            self._interaction_dialogs.set_session(SessionId(str(service_id)))

    def _on_service_ready(self, summary) -> None:
        _register_service_user(self._sftp_controller.service_id, id(self))
        logger.debug(
            "Daemon SFTP service ready for %s@%s id=%s state=%s",
            self._username,
            self._host,
            getattr(summary, "id", None),
            getattr(summary, "state", None),
        )
        self._resolve_home()

    def _resolve_home(self) -> None:
        def _on_success(path: str) -> None:
            self._home = path
            self.emit("connected")

        def _on_error(_exc) -> None:
            # Home resolution is best-effort -- still report connected.
            self.emit("connected")

        self._sftp_controller.realpath(".", on_success=_on_success, on_error=_on_error)

    def _on_service_error(self, error: BaseException) -> None:
        # Host-key/password/passphrase/MFA prompts are handled by
        # DaemonInteractionDialogs (the daemon's interaction broker), so
        # unlike the legacy backend this never emits authentication-required.
        message = getattr(error, "message", str(error))
        # This signal is service-level (auth/startup/session death), never a
        # per-command failure. A connection-lost SFTP status used to arrive
        # here with the canned "The SFTP command failed" text.
        if message == "The SFTP command failed":
            message = _("The SFTP connection was lost")
        logger.warning(
            "Daemon SFTP service error for %s@%s: %s",
            self._username,
            self._host,
            message,
        )
        logger.debug(
            "Daemon SFTP service error detail for %s@%s",
            self._username,
            self._host,
            exc_info=error,
        )
        self.emit("connection-error", message)

    def close(self) -> None:
        """Stop using the service, ending it when nothing else needs it.

        Detaching alone left the daemon holding a READY service with no view
        attached: an SSH connection to the host that outlived the file manager
        that opened it, and a sidebar indicator that stayed green for a tab the
        user had closed (GH #1193). A service is still shared when SSH
        multiplexing reuses one across views, so end it only once the last view
        lets go; the others keep a live service exactly as before.
        """
        if self._closed:
            return
        self._closed = True
        if self._interaction_dialogs is not None:
            self._interaction_dialogs.close()
            self._interaction_dialogs = None
        if _release_service_user(self._sftp_controller.service_id, id(self)):
            self._sftp_controller.close()
        else:
            self._sftp_controller.detach()
        self._transfers.close()

    def disconnect_service(self) -> None:
        """Terminate the daemon-owned SFTP service now (``sftp.close``).

        Unconditional: unlike :meth:`close` this does not wait for other views
        to let go.
        """
        if self._interaction_dialogs is not None:
            self._interaction_dialogs.close()
            self._interaction_dialogs = None
        _release_service_user(self._sftp_controller.service_id, id(self))
        self._sftp_controller.close()
        self._transfers.close()
        self._closed = True

    # -- path helpers -------------------------------------------------
    def _expand(self, path: str) -> str:
        if path == "~":
            return self._home or "."
        if path.startswith("~/"):
            home = self._home or "."
            return home.rstrip("/") + "/" + path[2:]
        return path

    def _require_ready_service_id(self) -> SftpServiceId:
        service_id = self._sftp_controller.service_id
        state = self._sftp_controller.state
        if state is not SftpControllerState.READY or service_id is None:
            logger.warning(
                "SFTP connection is not available for %s@%s "
                "(closed=%s, controller_state=%s, service_id=%s, connection_id=%s)",
                self._username,
                self._host,
                self._closed,
                state.value if hasattr(state, "value") else state,
                service_id,
                self._connection_id,
            )
            raise OSError(_("The SFTP service is not ready"))
        return service_id

    def make_file_editor_service(self, path: str) -> Any:
        """Build a daemon-backed file editor service for a remote ``path``.

        The returned adapter performs the read/replace (and their sudo
        variants) through the daemon SFTP file RPCs; the editor never falls
        back to a frontend-owned SSH command."""
        from .remote_file_editor_service import DaemonRemoteFileService

        service_id = self._require_ready_service_id()
        capabilities = getattr(self._client, "get_capabilities", None)
        privileged = False
        if capabilities is not None:
            try:
                privileged = capabilities().supports(Capability.SFTP_PRIVILEGED_FILE)
            except Exception:  # noqa: BLE001 - capability inspection must not block editing
                logger.debug("Failed to inspect privileged-file capability", exc_info=True)
        service = DaemonRemoteFileService(
            self._client,
            service_id,
            path,
            privileged_supported=privileged,
        )
        self._editor_services.add(service)
        return service

    @staticmethod
    def _format_size(num_bytes: float) -> str:
        size = float(num_bytes)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024 or unit == "TB":
                return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
            size /= 1024
        return f"{size:.1f} TB"

    # -- futures / cancellation ----------------------------------------
    def _next_operation_id(self, kind: str) -> str:
        self._operation_seq += 1
        return f"{kind}_{id(self)}_{self._operation_seq}"

    @staticmethod
    def _safe_set(future: Future, *, result: Any = None, exc: Optional[BaseException] = None) -> None:
        if future.done():
            return
        if exc is not None:
            future.set_exception(exc)
        else:
            future.set_result(result)

    def _cancellable(
        self,
        future: Future,
        operation_id: str,
        get_transfer_id: Callable[[], Optional[Any]] = lambda: None,
    ) -> Future:
        """Cooperative cancel: mark cancelled + cancel the active daemon
        transfer (if any); the future itself resolves later with
        ``TransferCancelledException`` once the daemon confirms. Mirrors
        ``OpenSSHSFTPManager._cancellable`` -- ``future.cancelled()`` stays
        False, but ``.exception()``/``.done()`` reflect the cancellation."""

        def cancel_with_cleanup() -> bool:
            if future.done():
                return False
            self._cancelled_operations.add(operation_id)
            transfer_id = get_transfer_id()
            if transfer_id is not None:
                self._transfers.cancel_transfer(transfer_id)
            return True

        future.cancel = cancel_with_cleanup
        return future

    def _operation_cancellable(self, future: Future) -> tuple:
        """Wire ``future.cancel()`` to the daemon's ``operations.cancel``.

        The daemon operation id is only known once the start RPC returns, so
        this tracks a pending-cancel flag: if ``future.cancel()`` is called
        before the id arrives, the cancel is issued as soon as it does
        (``on_operation_started``), instead of being silently dropped.
        """
        state: Dict[str, Any] = {"operation_id": None, "cancel_requested": False}

        def _on_operation_started(operation_id) -> None:
            state["operation_id"] = operation_id
            if state["cancel_requested"]:
                self._sftp_controller.cancel_operation(operation_id)

        def cancel_with_cleanup() -> bool:
            if future.done():
                return False
            state["cancel_requested"] = True
            if state["operation_id"] is not None:
                self._sftp_controller.cancel_operation(state["operation_id"])
            return True

        future.cancel = cancel_with_cleanup
        return future, _on_operation_started

    @staticmethod
    def _resolve_operation_exception(exc: BaseException) -> BaseException:
        """Map a cancelled daemon operation onto the file-manager's cancel type.

        Mirrors ``_finish_transfer``'s ``TransferCancelledException`` handling
        so operation-backed futures (directory size, recursive copy/move,
        recursive remove) look the same to callers as transfer futures.
        """
        if isinstance(exc, SshPilotError) and exc.code is ErrorCode.OPERATION_CANCELLED:
            return TransferCancelledException(str(exc) or "Operation was cancelled")
        return exc

    # -- directory listing ------------------------------------------------
    def listdir(self, path: str) -> None:
        target = self._expand(path)
        try:
            self._require_ready_service_id()
        except OSError as exc:
            self.emit("operation-error", str(exc))
            return

        def _on_success(result) -> None:
            entries = [_remote_entry_to_file_entry(e) for e in result.entries]
            self.emit("directory-loaded", target, entries)
            self._start_count_pass(target, entries)

        def _on_error(exc) -> None:
            self.emit("operation-error", format_direct_sftp_error(exc))

        self._sftp_controller.list_directory(target, on_success=_on_success, on_error=_on_error)

    def _start_count_pass(self, path: str, entries: List[FileEntry]) -> None:
        # A newer listing supersedes this pass. Its one-request-per-folder
        # listings are serialized with every other SFTP command, so a stale
        # pass left running (one per refresh) delays the user's next action.
        generation = getattr(self, "_count_generation", 0) + 1
        self._count_generation = generation
        folders = [e.name for e in entries if e.is_dir]
        if not folders:
            return

        def _count_next(index: int) -> None:
            # Quit / panel close abandons the background pass — do not kick
            # off another list_directory against a detached SFTP service.
            if self._closed or index >= len(folders) or generation != self._count_generation:
                return
            name = folders[index]
            child = path.rstrip("/") + "/" + name

            def _on_success(result) -> None:
                # A superseded pass drops its in-flight answer too.
                if self._closed or generation != self._count_generation:
                    return
                self.emit("directory-counts", path, {name: len(result.entries)})
                _count_next(index + 1)

            def _on_error(exc) -> None:
                if self._closed:
                    return
                if isinstance(exc, SshPilotError) and exc.code in (
                    ErrorCode.SFTP_SERVICE_NOT_READY,
                    # A server too slow to list one folder in time is not
                    # asked about every other one: the pass is a courtesy.
                    ErrorCode.TRANSPORT_TIMEOUT,
                ):
                    return
                _count_next(index + 1)

            self._sftp_controller.list_directory(
                child, on_success=_on_success, on_error=_on_error
            )

        _count_next(0)

    def directory_size(self, path: str) -> Future:
        """Future resolving to the recursive byte size of a remote directory.

        The whole tree walk happens daemon-side as a long-lived operation
        (``sftp.directory_size`` returns an ``OperationSummary``); the frontend
        resolves the size from the succeeded operation's typed result and never
        recurses through per-directory listings.
        """
        future: Future = Future()
        target = self._expand(path)
        try:
            self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future

        future, on_operation_started = self._operation_cancellable(future)

        def _on_success(result) -> None:
            self._safe_set(future, result=result.size_bytes)

        def _on_error(exc) -> None:
            self._safe_set(future, exc=self._resolve_operation_exception(exc))

        progress_message = _("Measuring directory…")

        def _on_progress(summary) -> None:
            self.emit(
                "progress",
                summary.progress or 0.0,
                progress_message,
            )

        self._sftp_controller.directory_size(
            target,
            on_success=_on_success,
            on_error=_on_error,
            on_operation_started=on_operation_started,
            on_progress=_on_progress,
        )
        return future

    # -- simple operations ------------------------------------------------
    def mkdir(self, path: str) -> Future:
        future: Future = Future()
        target = self._expand(path)
        try:
            self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future
        self._sftp_controller.mkdir(
            target,
            on_success=lambda r: self._safe_set(future, result=r),
            on_error=lambda e: self._safe_set(
                future, exc=_localized_direct_error(e)
            ),
        )
        return future

    def path_exists(self, path: str) -> Future:
        future: Future = Future()
        target = self._expand(path)
        try:
            self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future

        def _on_success(_entry) -> None:
            self._safe_set(future, result=True)

        def _on_error(exc) -> None:
            if isinstance(exc, SshPilotError) and exc.code is ErrorCode.REMOTE_PATH_NOT_FOUND:
                self._safe_set(future, result=False)
            else:
                self._safe_set(future, exc=_localized_direct_error(exc))

        self._sftp_controller.stat(target, on_success=_on_success, on_error=_on_error)
        return future

    def stat(self, path: str, *, follow_symlinks: bool = True) -> Future:
        """Fetch typed daemon metadata for a remote ``path``.

        Resolves to a :class:`~sshpilot.api.models.operations.RemoteFileEntry`
        with mode, uid, gid, and modification time owned by the daemon.
        """
        future: Future = Future()
        target = self._expand(path)
        try:
            self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future

        def _on_success(entry) -> None:
            self._safe_set(future, result=entry)

        def _on_error(exc) -> None:
            self._safe_set(future, exc=_localized_direct_error(exc))

        self._sftp_controller.stat(
            target,
            follow_symlinks=follow_symlinks,
            on_success=_on_success,
            on_error=_on_error,
        )
        return future

    def filesystem_usage(self, path: str) -> Future:
        """Future resolving to the
        :class:`~sshpilot.api.models.operations.SftpFilesystemUsage` of the
        remote filesystem holding ``path``."""
        future: Future = Future()
        target = self._expand(path)
        try:
            self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future
        self._sftp_controller.filesystem_usage(
            target,
            on_success=lambda usage: self._safe_set(future, result=usage),
            on_error=lambda exc: self._safe_set(future, exc=_localized_direct_error(exc)),
        )
        return future

    def resolve_ids(self, uids, gids) -> Future:
        """Future resolving to the server's
        :class:`~sshpilot.api.models.operations.SftpIdNames` for remote ids."""
        future: Future = Future()
        try:
            self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future
        self._sftp_controller.resolve_ids(
            tuple(uids),
            tuple(gids),
            on_success=lambda names: self._safe_set(future, result=names),
            on_error=lambda exc: self._safe_set(future, exc=_localized_direct_error(exc)),
        )
        return future

    def rename(self, source: str, target: str) -> Future:
        future: Future = Future()
        source = self._expand(source)
        target = self._expand(target)
        try:
            self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future
        self._sftp_controller.rename(
            source,
            target,
            on_success=lambda r: self._safe_set(future, result=r),
            on_error=lambda e: self._safe_set(
                future, exc=_localized_direct_error(e)
            ),
        )
        return future

    def chmod(self, path: str, mode: int) -> Future:
        future: Future = Future()
        target = self._expand(path)
        try:
            self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future
        self._sftp_controller.chmod(
            target,
            mode,
            on_success=lambda r: self._safe_set(future, result=r),
            on_error=lambda e: self._safe_set(
                future, exc=_localized_direct_error(e)
            ),
        )
        return future

    def touch(self, path: str) -> Future:
        future: Future = Future()
        target = self._expand(path)
        try:
            self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future

        def _on_error(exc) -> None:
            if isinstance(exc, SshPilotError) and exc.code is ErrorCode.REMOTE_PATH_EXISTS:
                self._safe_set(
                    future,
                    exc=FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), target),
                )
            elif isinstance(exc, SshPilotError):
                self._safe_set(future, exc=OSError(format_direct_sftp_error(exc)))
            else:
                self._safe_set(future, exc=exc)

        self._sftp_controller.create_file(
            target,
            on_success=lambda _result: self._safe_set(future, result=None),
            on_error=_on_error,
        )
        return future

    def copy_remote(
        self,
        source: str,
        destination: str,
        *,
        recursive: bool = False,
        move: bool = False,
        destination_manager: Optional["DaemonSftpManager"] = None,
        overwrite: bool = False,
    ) -> Future:
        """Copy or move *source* to *destination* on this server, or, with
        *destination_manager*, to the server that manager is connected to.
        *overwrite* replaces what is already there (folders merge)."""
        future: Future = Future()
        source = self._expand(source)
        destination_service_id = None
        try:
            self._require_ready_service_id()
            if destination_manager is not None and destination_manager is not self:
                destination_service_id = destination_manager._require_ready_service_id()
                destination = destination_manager._expand(destination)
            else:
                destination = self._expand(destination)
        except OSError as exc:
            future.set_exception(exc)
            return future

        # Every copy runs as a daemon operation: a large single file used to
        # hold one request open past the client's timeout, which tore down
        # the daemon connection while the copy carried on regardless.
        future, on_operation_started = self._operation_cancellable(future)
        progress_message = _("Moving…") if move else _("Copying…")

        def on_progress(summary) -> None:
            self.emit("progress", summary.progress or 0.0, progress_message)

        def _on_error(exc) -> None:
            resolved = self._resolve_operation_exception(exc)
            # Operation failures arrive translated by the controller, except a
            # rejection before the operation starts (e.g. copying a folder
            # into itself), which names its reason.
            if has_structured_sftp_failure(resolved):
                resolved = _localized_direct_error(resolved)
            self._safe_set(future, exc=resolved)

        # Named only for a copy to another service, so the plain call keeps
        # its shape for every other caller of the controller.
        extra = (
            {"destination_service_id": destination_service_id}
            if destination_service_id is not None else {}
        )
        if overwrite:
            extra["overwrite"] = True
        self._sftp_controller.copy(
            source,
            destination,
            recursive=recursive,
            move=move,
            as_operation=True,
            on_success=lambda _result: self._safe_set(future, result=None),
            on_error=_on_error,
            on_operation_started=on_operation_started,
            on_progress=on_progress,
            **extra,
        )
        return future

    def remove(
        self,
        path: str,
        *,
        recursive: bool = False,
        report_progress: bool = True,
    ) -> Future:
        """Delete *path*; a recursive delete runs as a cancellable operation.

        ``report_progress=False`` keeps a background delete (e.g. the source
        cleanup after a cut → paste) off the shared ``progress`` signal, which
        would otherwise repaint whatever transfer dialog is open.
        """
        future: Future = Future()
        target = self._expand(path)
        try:
            self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future

        if recursive:
            future, on_operation_started = self._operation_cancellable(future)
            progress_message = _("Deleting…")

            def _on_progress(summary) -> None:
                if report_progress:
                    self.emit("progress", summary.progress or 0.0, progress_message)

            def _on_recursive_error(exc) -> None:
                resolved = self._resolve_operation_exception(exc)
                # A rejection before the operation starts (e.g. the protected
                # root/home guard) arrives as a direct error; operation
                # failures are already translated by the controller.
                if has_structured_sftp_failure(resolved):
                    resolved = _localized_direct_error(resolved)
                self._safe_set(future, exc=resolved)

            self._sftp_controller.remove(
                target,
                recursive=True,
                on_success=lambda _result: self._safe_set(future, result=None),
                on_error=_on_recursive_error,
                on_operation_started=on_operation_started,
                on_progress=_on_progress,
            )
            return future

        # Non-recursive file/symlink delete: sync RPC, not cancellable via
        # operations.cancel (no operation id).
        self._sftp_controller.remove(
            target,
            recursive=False,
            on_success=lambda _result: self._safe_set(future, result=None),
            on_error=lambda exc: self._safe_set(
                future, exc=self._resolve_operation_exception(exc)
            ),
        )
        return future

    def remove_many(self, items: Sequence[tuple[str, bool]]) -> Future:
        """Delete several remote paths with a single ``Future``.

        Each item is ``(path, recursive)``. Non-recursive paths are deleted in
        pipelined multi-path ``sftp.remove`` RPCs of at most
        ``SFTP_REMOVE_CHUNK_SIZE`` paths so cancellation and progress stay
        responsive; directories still use the ``SFTP_REMOVE_TREE`` operation
        lifecycle, chained after the file batches.

        The future resolves to ``(failures, completed)`` where ``failures`` is
        a list of ``(path, exception)`` and ``completed`` is how many paths
        finished successfully. Cancelling stops further work after the
        in-flight delete; already-deleted paths stay deleted and the future
        still resolves with the partial result (it does not raise).
        """
        future: Future = Future()
        expanded = [(self._expand(path), recursive, path) for path, recursive in items]
        try:
            self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future
        if not expanded:
            future.set_result(([], 0))
            return future

        file_items = [(expanded_path, original) for expanded_path, recursive, original in expanded if not recursive]
        dir_items = [(expanded_path, original) for expanded_path, recursive, original in expanded if recursive]
        failures: List[tuple[str, BaseException]] = []
        state: Dict[str, Any] = {
            "file_offset": 0,
            "dir_index": 0,
            "completed": 0,
            "operation_id": None,
            "cancel_requested": False,
        }
        progress_message = _("Deleting…")
        total = len(expanded)
        # Same window the daemon uses for its cancel/progress checkpoints.
        file_chunk = SFTP_REMOVE_CHUNK_SIZE

        def cancel_with_cleanup() -> bool:
            if future.done():
                return False
            state["cancel_requested"] = True
            if state["operation_id"] is not None:
                self._sftp_controller.cancel_operation(state["operation_id"])
            return True

        future.cancel = cancel_with_cleanup  # type: ignore[method-assign]

        def _finish() -> None:
            self.emit("progress", 1.0, progress_message)
            self._safe_set(future, result=(failures, state["completed"]))

        def _emit_progress() -> None:
            done = state["completed"] + len(failures)
            self.emit("progress", min(done / total, 1.0) if total else 1.0, progress_message)

        def _map_file_failures(chunk: List[tuple[str, str]], result) -> None:
            if isinstance(result, SftpRemoveResult):
                failed_paths = {item.path for item in result.failures}
                for item in result.failures:
                    original = next(
                        (orig for expanded_path, orig in chunk if expanded_path == item.path),
                        item.path,
                    )
                    err_msg = _("Delete failed") if item.message == "remove failed" else item.message
                    failures.append((original, OSError(err_msg)))
                state["completed"] += len(chunk) - len(failed_paths)
            else:
                state["completed"] += len(chunk)

        def _run_dirs() -> None:
            if future.done():
                return
            if state["cancel_requested"] or state["dir_index"] >= len(dir_items):
                _finish()
                return
            target, original = dir_items[state["dir_index"]]
            state["dir_index"] += 1

            def _on_operation_started(operation_id) -> None:
                state["operation_id"] = operation_id
                if state["cancel_requested"]:
                    self._sftp_controller.cancel_operation(operation_id)

            def _on_success(_result) -> None:
                state["operation_id"] = None
                state["completed"] += 1
                _emit_progress()
                _run_dirs()

            def _on_error(exc) -> None:
                state["operation_id"] = None
                resolved = self._resolve_operation_exception(exc)
                if isinstance(resolved, TransferCancelledException):
                    _finish()
                    return
                resolved = _localized_direct_error(resolved)
                failures.append((original, resolved))
                _emit_progress()
                _run_dirs()

            def _on_progress(summary) -> None:
                base = state["completed"] + len(failures)
                fraction = (base + (summary.progress or 0.0)) / total if total else 1.0
                self.emit("progress", min(fraction, 1.0), progress_message)

            self._sftp_controller.remove(
                target,
                recursive=True,
                on_success=_on_success,
                on_error=_on_error,
                on_operation_started=_on_operation_started,
                on_progress=_on_progress,
            )

        def _run_file_chunks() -> None:
            if future.done():
                return
            if state["cancel_requested"]:
                _finish()
                return
            offset = state["file_offset"]
            if offset >= len(file_items):
                _run_dirs()
                return
            chunk = file_items[offset : offset + file_chunk]
            state["file_offset"] = offset + len(chunk)

            def _on_success(result, _chunk=chunk) -> None:
                if future.done():
                    return
                _map_file_failures(_chunk, result)
                _emit_progress()
                if state["cancel_requested"]:
                    _finish()
                    return
                _run_file_chunks()

            def _on_error(exc, _chunk=chunk) -> None:
                if future.done():
                    return
                resolved = self._resolve_operation_exception(exc)
                if isinstance(resolved, TransferCancelledException):
                    _finish()
                    return
                resolved = _localized_direct_error(resolved)
                for _expanded_path, original in _chunk:
                    failures.append((original, resolved))
                _emit_progress()
                if state["cancel_requested"]:
                    _finish()
                    return
                _run_file_chunks()

            self._sftp_controller.remove_paths(
                [path for path, _original in chunk],
                on_success=_on_success,
                on_error=_on_error,
            )

        self.emit("progress", 0.0, progress_message)
        if file_items:
            _run_file_chunks()
        else:
            _run_dirs()
        return future

    # -- transfers --------------------------------------------------------
    def _emit_transfer_progress(
        self,
        base: int,
        summary: TransferSummary,
        grand_total: int,
        *,
        progress_key: str = "",
        keyed_only: bool = False,
    ) -> None:
        done = base + summary.bytes_completed
        key = progress_key or str(getattr(summary, "id", "") or "")
        self.emit("progress-bytes", done, grand_total, key)
        if keyed_only:
            # Batch transfers: the unkeyed "progress" signal would reach any
            # other dialog's handlers (copy/move/delete) as their own.
            return
        if grand_total > 0:
            self.emit(
                "progress",
                done / grand_total,
                _("Transferred {done} of {total}").format(
                    done=self._format_size(done),
                    total=self._format_size(grand_total),
                ),
            )
        else:
            self.emit(
                "progress",
                0.0,
                _("Transferred {size}").format(size=self._format_size(done)),
            )

    def upload(self, source: pathlib.Path, destination: str) -> Future:
        future: Future = Future()
        progress_key = f"fut-{id(future)}"
        target = self._expand(destination)
        try:
            service_id = self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future

        try:
            total = int(source.stat().st_size)
        except OSError:
            total = 0
        state = {"transfer_id": None}

        def _on_progress(summary: TransferSummary) -> None:
            state["transfer_id"] = summary.id
            self._emit_transfer_progress(
                0, summary, total, progress_key=progress_key
            )

        def _on_done(summary: TransferSummary) -> None:
            self._finish_transfer(future, summary)

        def _on_error(exc) -> None:
            self._safe_set(future, exc=exc)

        self.emit("progress", 0.0, _("Starting upload…"))
        self._transfers.start_transfer(
            StartTransferRequest(
                connection_id=self._connection_id,
                sftp_service_id=service_id,
                direction=TransferDirection.UPLOAD,
                remote_path=target,
                local_path=str(source),
                conflict_policy=TransferConflictPolicy.OVERWRITE,
            ),
            on_progress=_on_progress,
            on_done=_on_done,
            on_error=_on_error,
        )
        operation_id = self._next_operation_id("upload")
        return self._cancellable(future, operation_id, lambda: state["transfer_id"])

    def download(self, source: str, destination: pathlib.Path) -> Future:
        future: Future = Future()
        progress_key = f"fut-{id(future)}"
        target = self._expand(source)
        try:
            service_id = self._require_ready_service_id()
        except OSError as exc:
            future.set_exception(exc)
            return future

        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
        except Exception as exc:  # pragma: no cover - best effort
            logger.debug("Download: prepare parent failed: %s", exc)

        state = {"transfer_id": None}

        def _on_progress(summary: TransferSummary) -> None:
            state["transfer_id"] = summary.id
            self._emit_transfer_progress(
                0,
                summary,
                summary.bytes_total or 0,
                progress_key=progress_key,
            )

        def _on_done(summary: TransferSummary) -> None:
            if summary.state is TransferState.CANCELLED:
                self._cleanup_local(destination)
            self._finish_transfer(future, summary)

        def _on_error(exc) -> None:
            self._safe_set(future, exc=exc)

        self.emit("progress", 0.0, _("Starting download…"))
        self._transfers.start_transfer(
            StartTransferRequest(
                connection_id=self._connection_id,
                sftp_service_id=service_id,
                direction=TransferDirection.DOWNLOAD,
                remote_path=target,
                local_path=str(destination),
                conflict_policy=TransferConflictPolicy.OVERWRITE,
            ),
            on_progress=_on_progress,
            on_done=_on_done,
            on_error=_on_error,
        )
        operation_id = self._next_operation_id("download")
        return self._cancellable(future, operation_id, lambda: state["transfer_id"])

    def transfer_batch(
        self,
        direction: TransferDirection,
        items: Sequence[Tuple[str, str, bool]],
    ) -> Future:
        """Run ``(local_path, remote_path, recursive)`` items as one daemon transfer.

        Resolves with a :class:`TransferBatchResult` whenever the daemon
        reports an end state (completed, failed, cancelled); raises ``OSError``
        only when the batch could not be started.
        """
        future: Future = Future()
        progress_key = f"fut-{id(future)}"
        try:
            service_id = self._require_ready_service_id()
            request = StartTransferBatchRequest(
                connection_id=self._connection_id,
                sftp_service_id=service_id,
                direction=direction,
                items=tuple(
                    TransferItem(
                        local_path=str(local),
                        remote_path=self._expand(remote),
                        recursive=bool(recursive),
                    )
                    for local, remote, recursive in items
                ),
                conflict_policy=TransferConflictPolicy.OVERWRITE,
            )
        except OSError as exc:
            future.set_exception(exc)
            return future
        except (ValueError, TypeError):
            logger.debug("Invalid transfer batch request", exc_info=True)
            future.set_exception(
                SshPilotError(ErrorCode.INVALID_REQUEST, "Invalid transfer batch request")
            )
            return future

        state: Dict[str, Any] = {"transfer_id": None, "items_done": -1}

        def _on_started(summary: TransferSummary) -> None:
            state["transfer_id"] = summary.id

        def _on_progress(summary: TransferSummary) -> None:
            state["transfer_id"] = summary.id
            self._emit_transfer_progress(
                0,
                summary,
                summary.bytes_total or 0,
                progress_key=progress_key,
                keyed_only=True,
            )
            if summary.items_total is not None and summary.items_done != state["items_done"]:
                state["items_done"] = summary.items_done
                self.emit("progress-items", summary.items_done, summary.items_total, progress_key)

        def _on_done(summary: TransferSummary) -> None:
            _on_progress(summary)
            items_total = summary.items_total or len(request.items)
            error = None
            # A batch that ran to its last item fails only for its item
            # failures; one that stopped short failed as a whole.
            if summary.state is TransferState.FAILED and summary.items_done < items_total:
                error = (
                    format_sftp_failure(summary.failure)
                    if summary.failure is not None
                    else _("Transfer failed")
                )
            self._safe_set(
                future,
                result=TransferBatchResult(
                    items_total=items_total,
                    items_done=summary.items_done,
                    failures={
                        item.index: format_sftp_failure(item.failure)
                        for item in summary.item_failures
                    },
                    cancelled=summary.state is TransferState.CANCELLED,
                    error=error,
                ),
            )

        def _on_error(exc) -> None:
            self._safe_set(future, exc=exc)

        self._transfers.start_transfer_batch(
            request,
            on_started=_on_started,
            on_progress=_on_progress,
            on_done=_on_done,
            on_error=_on_error,
        )
        operation_id = self._next_operation_id(direction.value)
        return self._cancellable(future, operation_id, lambda: state["transfer_id"])

    def _finish_transfer(self, future: Future, summary: TransferSummary) -> None:
        if summary.state is TransferState.COMPLETED:
            self._safe_set(future, result=summary.bytes_completed)
        elif summary.state is TransferState.CANCELLED:
            self._safe_set(future, exc=TransferCancelledException("Transfer was cancelled"))
        else:
            failure = summary.failure
            message = (
                format_sftp_failure(failure)
                if failure is not None
                else "Transfer failed"
            )
            self._safe_set(future, exc=OSError(message))

    @staticmethod
    def _cleanup_local(destination: pathlib.Path) -> None:
        try:
            if destination.exists():
                destination.unlink()
        except Exception as exc:  # pragma: no cover - best effort
            logger.debug("Partial download cleanup failed: %s", exc)
