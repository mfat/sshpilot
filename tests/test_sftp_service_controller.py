"""DaemonSftpServiceController: not-ready errors go through on_error, not raises."""

import types
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.models.common import ClientId, ConnectionId, SftpServiceId, utc_now
from sshpilot.api.models.operations import (
    OperationId,
    OperationKind,
    OperationState,
    OperationSummary,
    SFTP_REMOVE_CHUNK_SIZE,
    SftpDirectorySizeResult,
    SftpFilesystemUsage,
    SftpIdNames,
    SftpRemoveFailure,
    SftpRemoveResult,
)
from sshpilot.api.transport.codec import sftp_directory_size_result_to_wire
from sshpilot.daemon_sftp_backend import DaemonSftpManager
from sshpilot.file_manager.common import FileEntry
from sshpilot.file_manager.exceptions import TransferCancelledException
from sshpilot.sftp_service_controller import (
    DaemonSftpServiceController,
    SftpControllerState,
    required_daemon_sftp_capabilities,
)


@pytest.fixture
def mock_client():
    client = Mock()
    capabilities = Mock()
    capabilities.supported = required_daemon_sftp_capabilities()
    client.get_capabilities.return_value = capabilities
    return client


@pytest.fixture
def mock_bridge():
    return Mock()


@pytest.fixture
def controller(mock_client, mock_bridge):
    return DaemonSftpServiceController(
        client=mock_client,
        bridge=mock_bridge,
        connection_id=ConnectionId("conn-1"),
    )


def _mark_ready(controller, service_id="svc-1"):
    with controller._lock:
        controller._state = SftpControllerState.READY
        controller._service_id = SftpServiceId(service_id)


def test_chmod_bridge_submission_failure_is_structured_and_localized(controller, mock_bridge, monkeypatch):
    from sshpilot import daemon_sftp_backend
    from sshpilot.gtk import sftp_error_messages

    _mark_ready(controller)
    mock_bridge.submit.side_effect = RuntimeError("GTK client bridge is closed")
    monkeypatch.setattr(sftp_error_messages, "_", lambda msgid: "Échec de la commande SFTP")
    manager = _bound_manager(controller)
    future = DaemonSftpManager.chmod(manager, "/a", 0o600)

    error = future.exception()
    assert isinstance(error, SshPilotError)
    assert error.code is ErrorCode.INTERNAL_ERROR
    assert str(error) == "Échec de la commande SFTP"
    assert daemon_sftp_backend.format_direct_sftp_error(error) == str(error)


@pytest.mark.parametrize("code", [ErrorCode.TRANSPORT_CLOSED, ErrorCode.SFTP_SERVICE_NOT_FOUND])
def test_copy_start_rpc_failure_is_localized_before_operation_adapter(controller, mock_bridge, monkeypatch, code):
    from sshpilot.gtk import sftp_error_messages

    _mark_ready(controller)
    monkeypatch.setattr(sftp_error_messages, "_", lambda _msgid: "Erreur SFTP traduite")
    manager = _bound_manager(controller)
    future = DaemonSftpManager.copy_remote(manager, "/a", "/b")
    callback = mock_bridge.submit.call_args.kwargs["on_error"]
    callback(SshPilotError(code, "unstable error message", retryable=True, request_id="request-1"))

    error = future.exception()
    assert error.code is code and error.retryable
    assert error.request_id == "request-1"
    assert str(error) == "Erreur SFTP traduite"


def test_copy_service_close_is_localized_before_future_callback(controller, mock_bridge, monkeypatch):
    from sshpilot.gtk import sftp_error_messages

    _mark_ready(controller)
    monkeypatch.setattr(sftp_error_messages, "_", lambda _msgid: "Le service SFTP n’est pas prêt")
    manager = _bound_manager(controller)
    future = DaemonSftpManager.copy_remote(manager, "/a", "/b")
    callback = mock_bridge.submit.call_args.kwargs["on_success"]
    callback(OperationSummary(
        operation_id=OperationId("op-copy"), kind=OperationKind.SFTP_COPY_TREE,
        state=OperationState.RUNNING, message="Copying", created_at=utc_now(),
        owner_client_id=ClientId("client-1"),
    ))
    controller._stop_operation_poller()

    assert future.exception().code is ErrorCode.SFTP_SERVICE_NOT_READY
    assert str(future.exception()) == "Le service SFTP n’est pas prêt"


def test_list_directory_not_ready_calls_on_error(controller, mock_bridge):
    """Callback APIs must not raise when the service is gone (e.g. mid-shutdown)."""
    errors = []

    controller.list_directory(
        "/tmp",
        on_success=lambda _r: pytest.fail("should not succeed"),
        on_error=errors.append,
    )

    assert len(errors) == 1
    assert isinstance(errors[0], SshPilotError)
    assert errors[0].code is ErrorCode.SFTP_SERVICE_NOT_READY
    mock_bridge.submit.assert_not_called()


def test_detach_marks_not_ready_immediately(controller, mock_bridge):
    _mark_ready(controller)
    controller.detach()

    assert controller.state is SftpControllerState.DETACHED
    errors = []
    controller.list_directory(
        "/tmp",
        on_success=lambda _r: pytest.fail("should not succeed"),
        on_error=errors.append,
    )
    assert errors and errors[0].code is ErrorCode.SFTP_SERVICE_NOT_READY


def test_directory_size_starts_operation_and_resolves_result(controller, mock_client, mock_bridge):
    _mark_ready(controller)
    result = SftpDirectorySizeResult(
        path="/tree", size_bytes=123, file_count=3, directory_count=1
    )
    started = OperationSummary(
        operation_id=OperationId("operation-size-1"),
        kind=OperationKind.SFTP_DIRECTORY_SIZE,
        state=OperationState.QUEUED,
        message="Measuring /tree",
        created_at=utc_now(),
        owner_client_id=ClientId("client-1"),
    )
    succeeded = OperationSummary(
        operation_id=started.operation_id,
        kind=OperationKind.SFTP_DIRECTORY_SIZE,
        state=OperationState.SUCCEEDED,
        message="Measured 3 files, 1 directories",
        created_at=started.created_at,
        owner_client_id=ClientId("client-1"),
        result=sftp_directory_size_result_to_wire(result),
    )
    mock_client.sftp_directory_size.return_value = started
    mock_client.get_operation.return_value = succeeded
    mock_bridge.submit.side_effect = (
        lambda factory, on_success=None, on_error=None: on_success(factory())
    )

    seen = []
    controller.directory_size(
        "/tree",
        on_success=seen.append,
        on_error=lambda e: pytest.fail(f"unexpected error: {e}"),
    )
    request = mock_client.sftp_directory_size.call_args[0][0]
    assert request.service_id == SftpServiceId("svc-1")
    assert request.path == "/tree"
    controller._poll_operations()
    assert seen == [result]


def test_directory_size_operation_progress_is_polled_and_delivered(
    controller, mock_client, mock_bridge
):
    """Non-terminal polls must reach ``on_progress`` (not only the terminal
    ``on_terminal`` callback), so the file-manager progress dialog can show
    live daemon progress instead of just resolving at the end."""
    _mark_ready(controller)
    started = OperationSummary(
        operation_id=OperationId("operation-progress-1"),
        kind=OperationKind.SFTP_DIRECTORY_SIZE,
        state=OperationState.RUNNING,
        message="Measuring /tree",
        created_at=utc_now(),
        owner_client_id=ClientId("client-1"),
    )
    running_progress = OperationSummary(
        operation_id=started.operation_id,
        kind=OperationKind.SFTP_DIRECTORY_SIZE,
        state=OperationState.RUNNING,
        message="Measuring /tree",
        created_at=started.created_at,
        owner_client_id=ClientId("client-1"),
        progress=0.4,
    )
    mock_client.sftp_directory_size.return_value = started
    mock_bridge.submit.side_effect = (
        lambda factory, on_success=None, on_error=None: on_success(factory())
    )

    progress_events = []
    controller.directory_size(
        "/tree",
        on_success=lambda _s: None,
        on_error=lambda e: pytest.fail(f"unexpected error: {e}"),
        on_progress=progress_events.append,
    )

    mock_client.get_operation.return_value = running_progress
    controller._poll_operations()

    assert progress_events == [running_progress]
    # Still tracked -- not terminal, so it must stay in the watcher table.
    assert started.operation_id in controller._operation_watchers


def test_directory_size_not_ready_calls_on_error(controller, mock_bridge):
    errors = []
    controller.directory_size(
        "/tree",
        on_success=lambda _r: pytest.fail("should not succeed"),
        on_error=errors.append,
    )
    assert len(errors) == 1
    assert isinstance(errors[0], SshPilotError)
    assert errors[0].code is ErrorCode.SFTP_SERVICE_NOT_READY
    mock_bridge.submit.assert_not_called()


def test_daemon_manager_directory_size_delegates_to_daemon():
    """DaemonSftpManager.directory_size issues one controller call and resolves
    with the daemon-computed size — the frontend never walks the tree.

    Uses a SimpleNamespace self (same pattern as the other manager tests): the
    stubbed gi environment instantiates ``GObject.GObject`` subclasses as bare
    ``object()``, so the real manager cannot be constructed here.
    """
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = types.SimpleNamespace(
        _sftp_controller=controller,
        _home="/home/alice",
        _closed=False,
    )
    manager._expand = DaemonSftpManager._expand.__get__(manager)
    manager._require_ready_service_id = (
        DaemonSftpManager._require_ready_service_id.__get__(manager)
    )
    manager._safe_set = DaemonSftpManager._safe_set
    manager._operation_cancellable = (
        DaemonSftpManager._operation_cancellable.__get__(manager)
    )
    manager.emit = lambda *_args, **_kwargs: None
    result = SftpDirectorySizeResult(
        path="/home/alice/tree", size_bytes=777, file_count=2, directory_count=1
    )
    controller.directory_size.side_effect = (
        lambda path, on_success=None, on_error=None, on_operation_started=None, on_progress=None: on_success(
            result
        )
    )

    total = DaemonSftpManager.directory_size(manager, "/tree").result(timeout=5)
    assert total == 777
    # Only ``~``/``~/`` prefixes are expanded; absolute paths pass through.
    assert controller.directory_size.call_args[0][0] == "/tree"
    assert DaemonSftpManager.directory_size(
        manager, "~/tree"
    ).result(timeout=5) == 777
    assert controller.directory_size.call_args[0][0] == "/home/alice/tree"


def _bound_manager(controller):
    """Same SimpleNamespace-self pattern as the directory-size delegation
    test above, extended with the operation-cancel wiring bound methods."""
    manager = types.SimpleNamespace(
        _sftp_controller=controller,
        _home="/home/alice",
        _closed=False,
    )
    manager._expand = DaemonSftpManager._expand.__get__(manager)
    manager._require_ready_service_id = (
        DaemonSftpManager._require_ready_service_id.__get__(manager)
    )
    manager._safe_set = DaemonSftpManager._safe_set
    manager._operation_cancellable = (
        DaemonSftpManager._operation_cancellable.__get__(manager)
    )
    manager._resolve_operation_exception = DaemonSftpManager._resolve_operation_exception
    manager.emit = Mock()
    return manager


def test_directory_size_future_cancel_calls_operations_cancel():
    """``future.cancel()`` must reach ``operations.cancel``, not just mark the
    local ``Future`` -- otherwise the daemon keeps measuring/copying/deleting
    after the user presses Cancel."""
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    captured = {}

    def _directory_size(path, *, on_success=None, on_error=None, on_operation_started=None, on_progress=None):
        captured["on_operation_started"] = on_operation_started
        on_operation_started(OperationId("operation-1"))

    controller.directory_size.side_effect = _directory_size

    future = DaemonSftpManager.directory_size(manager, "/tree")
    assert future.cancel() is True
    controller.cancel_operation.assert_called_once_with(OperationId("operation-1"))


def test_directory_size_future_cancel_before_operation_id_is_known_still_cancels():
    """Cancel pressed before the start RPC returns its operation id must not
    be silently dropped -- it must fire as soon as the id becomes known."""
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    captured = {}

    def _directory_size(path, *, on_success=None, on_error=None, on_operation_started=None, on_progress=None):
        # The start RPC is still in flight: don't deliver the operation id yet.
        captured["on_operation_started"] = on_operation_started

    controller.directory_size.side_effect = _directory_size

    future = DaemonSftpManager.directory_size(manager, "/tree")
    assert future.cancel() is True
    controller.cancel_operation.assert_not_called()

    captured["on_operation_started"](OperationId("operation-2"))
    controller.cancel_operation.assert_called_once_with(OperationId("operation-2"))


def test_directory_size_progress_uses_frontend_status_not_wire_message(monkeypatch):
    from sshpilot import daemon_sftp_backend as backend_module

    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    translated = []

    def _translate(message):
        translated.append(message)
        return "measuring-localized"

    monkeypatch.setattr(backend_module, "_", _translate)

    def _directory_size(path, *, on_success=None, on_error=None, on_operation_started=None, on_progress=None):
        on_progress(SimpleNamespace(progress=0.25, message="wire message one"))
        on_progress(SimpleNamespace(progress=0.5, message="wire message two /private"))

    controller.directory_size.side_effect = _directory_size
    DaemonSftpManager.directory_size(manager, "/tree")
    assert manager.emit.call_args_list == [
        (("progress", 0.25, "measuring-localized"), {}),
        (("progress", 0.5, "measuring-localized"), {}),
    ]
    assert translated == ["Measuring directory…"]


@pytest.mark.parametrize(
    ("move", "msgid", "localized"),
    [
        (False, "Copying…", "copying-localized"),
        (True, "Moving…", "moving-localized"),
    ],
)
def test_recursive_copy_progress_uses_structured_operation_not_wire_message(
    monkeypatch, move, msgid, localized
):
    from sshpilot import daemon_sftp_backend as backend_module

    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    translated = []

    def _translate(message):
        translated.append(message)
        return localized

    monkeypatch.setattr(backend_module, "_", _translate)
    expected_move = move

    def _copy(
        source_path,
        destination_path,
        *,
        recursive,
        move,
        as_operation=False,
        on_success=None,
        on_error=None,
        on_operation_started=None,
        on_progress=None,
    ):
        assert recursive is True
        assert as_operation is True
        assert move is expected_move
        on_progress(SimpleNamespace(progress=0.25, message="wire message one"))
        on_progress(SimpleNamespace(progress=0.75, message="wire message two /private"))

    controller.copy.side_effect = _copy
    DaemonSftpManager.copy_remote(
        manager, "/tree", "/destination", recursive=True, move=move
    )

    assert manager.emit.call_args_list == [
        (("progress", 0.25, localized), {}),
        (("progress", 0.75, localized), {}),
    ]
    assert translated == [msgid]


def test_recursive_remove_progress_uses_frontend_status_not_wire_message(monkeypatch):
    from sshpilot import daemon_sftp_backend as backend_module

    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    translated = []

    def _translate(message):
        translated.append(message)
        return "deleting-localized"

    monkeypatch.setattr(backend_module, "_", _translate)

    def _remove(
        path,
        *,
        recursive,
        on_success=None,
        on_error=None,
        on_operation_started=None,
        on_progress=None,
    ):
        assert recursive is True
        on_progress(SimpleNamespace(progress=0.4, message="wire message one"))
        on_progress(SimpleNamespace(progress=0.8, message="wire message two /private"))

    controller.remove.side_effect = _remove
    DaemonSftpManager.remove(manager, "/tree", recursive=True)

    assert manager.emit.call_args_list == [
        (("progress", 0.4, "deleting-localized"), {}),
        (("progress", 0.8, "deleting-localized"), {}),
    ]
    assert translated == ["Deleting…"]


def test_terminal_operation_summary_message_remains_opaque_diagnostic(monkeypatch):
    from sshpilot import daemon_sftp_backend as backend_module

    monkeypatch.setattr(
        backend_module,
        "_",
        lambda message: pytest.fail(f"diagnostic passed to gettext: {message}"),
    )
    diagnostic = "opaque server diagnostic /private"
    summary = OperationSummary(
        operation_id=OperationId("operation-failed-1"),
        kind=OperationKind.SFTP_REMOVE_TREE,
        state=OperationState.FAILED,
        message=diagnostic,
        created_at=utc_now(),
        owner_client_id=ClientId("client-1"),
    )

    error = DaemonSftpServiceController._operation_failure(summary)

    assert error.code is ErrorCode.SFTP_COMMAND_FAILED
    assert str(error) == diagnostic


def test_directory_size_cancelled_operation_resolves_as_transfer_cancelled():
    """A CANCELLED terminal operation must resolve the future the same way a
    cancelled transfer does, not as an opaque ``sftp_command_failed``."""
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)

    def _directory_size(path, *, on_success=None, on_error=None, on_operation_started=None, on_progress=None):
        on_error(SshPilotError(ErrorCode.OPERATION_CANCELLED, "The operation was cancelled"))

    controller.directory_size.side_effect = _directory_size
    future = DaemonSftpManager.directory_size(manager, "/tree")
    with pytest.raises(TransferCancelledException):
        future.result(timeout=1)


def test_recursive_remove_can_stay_off_shared_progress_signal():
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)

    def _remove(path, *, recursive, on_success=None, on_error=None,
                on_operation_started=None, on_progress=None):
        on_progress(SimpleNamespace(progress=0.5, message="wire"))

    controller.remove.side_effect = _remove
    DaemonSftpManager.remove(manager, "/tree", recursive=True, report_progress=False)

    manager.emit.assert_not_called()


def test_recursive_remove_translates_protected_path_rejection(monkeypatch):
    from sshpilot.gtk import sftp_failure_messages

    monkeypatch.setattr(sftp_failure_messages, "_", lambda value: f"translated:{value}")
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    rejection = SshPilotError(
        ErrorCode.VALIDATION_FAILED,
        "Refusing to recursively delete the root or home directory",
        details={"sftp_failure_code": "recursive_delete_protected_path"},
    )

    def _remove(path, *, recursive, on_success=None, on_error=None,
                on_operation_started=None, on_progress=None):
        on_error(rejection)

    controller.remove.side_effect = _remove
    future = DaemonSftpManager.remove(manager, "/", recursive=True)

    error = future.exception()
    assert isinstance(error, SshPilotError)
    assert error.code is ErrorCode.VALIDATION_FAILED
    assert str(error) == "translated:The root folder and your home folder cannot be deleted"


def test_recursive_remove_keeps_already_translated_operation_errors():
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    # What the controller builds from a failed operation summary.
    translated = SshPilotError(ErrorCode.REMOTE_PERMISSION_DENIED, "Zugriff verweigert\n\nEACCES")

    def _remove(path, *, recursive, on_success=None, on_error=None,
                on_operation_started=None, on_progress=None):
        on_error(translated)

    controller.remove.side_effect = _remove
    future = DaemonSftpManager.remove(manager, "/tree", recursive=True)

    assert future.exception() is translated


def test_recursive_remove_future_cancel_calls_operations_cancel():
    """Cancelling a recursive-remove future must reach ``operations.cancel``
    -- this is the highest-risk case, since an uncancelled daemon delete
    keeps destroying the tree after the user gives up on it."""
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)

    def _remove(path, *, recursive, on_success=None, on_error=None, on_operation_started=None, on_progress=None):
        on_operation_started(OperationId("operation-remove-1"))

    controller.remove.side_effect = _remove

    future = DaemonSftpManager.remove(manager, "/tree", recursive=True)
    assert future.cancel() is True
    controller.cancel_operation.assert_called_once_with(OperationId("operation-remove-1"))


def test_recursive_remove_cancel_propagates_end_to_end_through_controller(
    controller, mock_client, mock_bridge
):
    """Full round trip through the real ``DaemonSftpServiceController``:

    start recursive remove -> Future returned -> ``future.cancel()`` ->
    ``operations.cancel`` called -> daemon reaches CANCELLED -> the frontend
    Future terminates as cancelled (``TransferCancelledException``), matching
    a cancelled transfer.
    """
    _mark_ready(controller)
    manager = _bound_manager(controller)

    started = OperationSummary(
        operation_id=OperationId("operation-remove-9"),
        kind=OperationKind.SFTP_REMOVE_TREE,
        state=OperationState.RUNNING,
        message="Deleting /tree",
        created_at=utc_now(),
        owner_client_id=ClientId("client-1"),
    )
    cancelled = OperationSummary(
        operation_id=started.operation_id,
        kind=OperationKind.SFTP_REMOVE_TREE,
        state=OperationState.CANCELLED,
        message="The operation was cancelled",
        created_at=started.created_at,
        owner_client_id=ClientId("client-1"),
    )
    mock_client.sftp_remove.return_value = started
    mock_bridge.submit.side_effect = (
        lambda factory, on_success=None, on_error=None: on_success(factory())
    )

    future = DaemonSftpManager.remove(manager, "/tree", recursive=True)

    assert future.cancel() is True
    mock_client.cancel_operation.assert_called_once_with(started.operation_id)

    mock_client.get_operation.return_value = cancelled
    controller._poll_operations()

    with pytest.raises(TransferCancelledException):
        future.result(timeout=1)


def test_recursive_move_future_cancel_calls_operations_cancel():
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)

    def _copy(
        source_path,
        destination_path,
        *,
        recursive,
        move,
        as_operation=False,
        on_success=None,
        on_error=None,
        on_operation_started=None,
        on_progress=None,
    ):
        assert recursive is True
        assert as_operation is True
        assert move is True
        on_operation_started(OperationId("operation-move-1"))

    controller.copy.side_effect = _copy

    future = DaemonSftpManager.copy_remote(
        manager, "/tree", "/dest", recursive=True, move=True
    )
    assert future.cancel() is True
    controller.cancel_operation.assert_called_once_with(OperationId("operation-move-1"))


def test_recursive_copy_translates_copy_into_itself_rejection(monkeypatch):
    from sshpilot.gtk import sftp_failure_messages

    monkeypatch.setattr(sftp_failure_messages, "_", lambda value: f"translated:{value}")
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    rejection = SshPilotError(
        ErrorCode.VALIDATION_FAILED,
        "A directory cannot be copied into itself",
        details={
            "service_id": "svc-1",
            "sftp_failure_code": "directory_cannot_be_copied_into_itself",
        },
    )

    def _copy(source, destination, *, recursive, move, as_operation=False, on_success=None,
              on_error=None, on_operation_started=None, on_progress=None):
        on_error(rejection)

    controller.copy.side_effect = _copy
    future = DaemonSftpManager.copy_remote(
        manager, "/tree", "/tree/sub", recursive=True, move=False
    )

    error = future.exception()
    assert error.code is ErrorCode.VALIDATION_FAILED
    assert str(error) == "translated:A directory cannot be copied into itself"


def test_recursive_copy_keeps_already_translated_operation_errors():
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    translated = SshPilotError(ErrorCode.REMOTE_PERMISSION_DENIED, "Zugriff verweigert\n\nEACCES")

    def _copy(source, destination, *, recursive, move, as_operation=False, on_success=None,
              on_error=None, on_operation_started=None, on_progress=None):
        on_error(translated)

    controller.copy.side_effect = _copy
    future = DaemonSftpManager.copy_remote(
        manager, "/tree", "/dest", recursive=True, move=False
    )

    assert future.exception() is translated


def test_count_pass_skips_when_closed():
    """A closed manager must not start further directory-count RPCs."""
    controller = Mock()
    fake = types.SimpleNamespace(
        _closed=True,
        _sftp_controller=controller,
        emit=Mock(),
    )
    folders = [
        FileEntry(name="a", is_dir=True, size=0, modified=0),
        FileEntry(name="b", is_dir=True, size=0, modified=0),
    ]
    DaemonSftpManager._start_count_pass(fake, "/home/user", folders)
    controller.list_directory.assert_not_called()


def test_count_pass_abandons_on_service_not_ready():
    """Not-ready mid-pass must stop chaining (quit race), not raise."""
    calls = []

    def _list(path, *, on_success, on_error, cursor=None, limit=None):
        calls.append(path)
        on_error(SshPilotError(ErrorCode.SFTP_SERVICE_NOT_READY, "The SFTP service is not ready"))

    fake = types.SimpleNamespace(
        _closed=False,
        _sftp_controller=types.SimpleNamespace(list_directory=_list),
        emit=Mock(),
    )
    folders = [
        FileEntry(name="a", is_dir=True, size=0, modified=0),
        FileEntry(name="b", is_dir=True, size=0, modified=0),
    ]
    DaemonSftpManager._start_count_pass(fake, "/home/user", folders)
    assert calls == ["/home/user/a"]
    fake.emit.assert_not_called()


def test_a_newer_count_pass_stops_the_older_one():
    """Stale passes (one per refresh) must not keep listing folders."""
    pending = []

    def _list(path, *, on_success, on_error, cursor=None, limit=None):
        pending.append((path, on_success))

    fake = types.SimpleNamespace(
        _closed=False,
        _sftp_controller=types.SimpleNamespace(list_directory=_list),
        emit=Mock(),
    )
    folders = [
        FileEntry(name="a", is_dir=True, size=0, modified=0),
        FileEntry(name="b", is_dir=True, size=0, modified=0),
    ]
    DaemonSftpManager._start_count_pass(fake, "/home/user", folders)
    DaemonSftpManager._start_count_pass(fake, "/home/user", folders)
    assert [path for path, _ in pending] == ["/home/user/a", "/home/user/a"]

    pending[0][1](types.SimpleNamespace(entries=[]))  # the older pass answers
    assert len(pending) == 2  # ...and stops instead of listing "b"
    fake.emit.assert_not_called()  # without reporting its stale count
    pending[1][1](types.SimpleNamespace(entries=[]))
    fake.emit.assert_called_once_with("directory-counts", "/home/user", {"a": 0})
    assert [path for path, _ in pending][2:] == ["/home/user/b"]


def test_open_attaches_ready_service_when_controlmaster_enabled(
    controller, mock_client, monkeypatch
):
    """With multiplexing on, a second open reuses a READY daemon SFTP service."""
    from datetime import datetime, timezone

    from sshpilot.api.models.operations import SftpServiceState, SftpServiceSummary

    existing = SftpServiceSummary(
        id=SftpServiceId("svc-ready"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.READY,
        created_at=datetime.now(timezone.utc),
    )
    mock_client.list_sftp_services.return_value = [existing]
    mock_client.attach_sftp.return_value = existing
    monkeypatch.setattr(controller, "_controlmaster_reuse_enabled", lambda: True)

    def _bridge_submit(op, on_success=None, on_error=None):
        try:
            result = op()
        except Exception as exc:  # pragma: no cover
            on_error(exc)
            return
        on_success(result)

    controller._submit = (
        lambda op, on_success=None, on_error=None: _bridge_submit(
            op, on_success=on_success, on_error=on_error
        )
    )

    controller.open(ConnectionId("conn-1"))

    mock_client.attach_sftp.assert_called_once()
    mock_client.open_sftp.assert_not_called()
    assert controller.service_id == SftpServiceId("svc-ready")


def test_open_creates_service_when_controlmaster_disabled(
    controller, mock_client, monkeypatch
):
    from datetime import datetime, timezone

    from sshpilot.api.models.operations import (
        OpenSftpRequest,
        SftpServiceState,
        SftpServiceSummary,
    )

    existing = SftpServiceSummary(
        id=SftpServiceId("svc-ready"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.READY,
        created_at=datetime.now(timezone.utc),
    )
    created = SftpServiceSummary(
        id=SftpServiceId("svc-new"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.READY,
        created_at=datetime.now(timezone.utc),
    )
    mock_client.list_sftp_services.return_value = [existing]
    mock_client.open_sftp.return_value = created
    monkeypatch.setattr(controller, "_controlmaster_reuse_enabled", lambda: False)

    def _bridge_submit(op, on_success=None, on_error=None):
        on_success(op())

    controller._submit = (
        lambda op, on_success=None, on_error=None: _bridge_submit(
            op, on_success=on_success, on_error=on_error
        )
    )

    controller.open(ConnectionId("conn-1"))

    mock_client.open_sftp.assert_called_once()
    assert isinstance(mock_client.open_sftp.call_args.args[0], OpenSftpRequest)
    mock_client.attach_sftp.assert_not_called()
    assert controller.service_id == SftpServiceId("svc-new")


def test_late_starting_event_does_not_regress_ready(controller):
    """CREATED/STARTING after READY must not flip the controller back to opening.

    Reproduces the GoogleRouter file-manager race: open RPC reports READY,
    UI starts listdir, then a queued STARTING event used to set state=opening
    and surface "SFTP connection is not available".
    """
    from datetime import datetime, timezone

    from sshpilot.api.models.operations import SftpServiceState, SftpServiceSummary

    ready_events = []
    controller._on_ready = ready_events.append
    generation = 1
    with controller._lock:
        controller._generation = generation

    ready = SftpServiceSummary(
        id=SftpServiceId("svc-1"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.READY,
        created_at=datetime.now(timezone.utc),
    )
    starting = SftpServiceSummary(
        id=SftpServiceId("svc-1"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.STARTING,
        created_at=datetime.now(timezone.utc),
    )

    controller._on_open_accepted(ready, generation)
    assert controller.state is SftpControllerState.READY
    assert len(ready_events) == 1

    controller._on_open_accepted(starting, generation)
    assert controller.state is SftpControllerState.READY
    assert controller.service_id == SftpServiceId("svc-1")
    assert len(ready_events) == 1  # on_ready fires only on transition into READY


def test_closing_event_leaves_ready_and_rejects_ops(controller, mock_bridge):
    """READY → CLOSING must leave READY so local ops are rejected immediately.

    CREATED/STARTING must not regress READY, but CLOSING is shutdown: keeping
    READY lets is_connected stay true and sends list/upload/download to a
    service already shutting down.
    """
    from datetime import datetime, timezone

    from sshpilot.api.models.operations import SftpServiceState, SftpServiceSummary

    generation = 1
    with controller._lock:
        controller._generation = generation

    ready = SftpServiceSummary(
        id=SftpServiceId("svc-1"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.READY,
        created_at=datetime.now(timezone.utc),
    )
    closing = SftpServiceSummary(
        id=SftpServiceId("svc-1"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.CLOSING,
        created_at=datetime.now(timezone.utc),
    )

    controller._on_open_accepted(ready, generation)
    assert controller.state is SftpControllerState.READY

    controller._on_open_accepted(closing, generation)
    assert controller.state is not SftpControllerState.READY
    assert controller.state is SftpControllerState.CLOSING
    assert controller.service_id == SftpServiceId("svc-1")

    errors = []
    controller.list_directory(
        "/tmp",
        on_success=lambda _r: pytest.fail("should not succeed while closing"),
        on_error=errors.append,
    )
    assert len(errors) == 1
    assert isinstance(errors[0], SshPilotError)
    assert errors[0].code is ErrorCode.SFTP_SERVICE_NOT_READY
    mock_bridge.submit.assert_not_called()


def test_closed_event_fires_on_error_and_leaves_service_stuck(controller, mock_bridge):
    """READY → CLOSED must fire on_error, same as FAILED (see companion
    test_failed_event_fires_on_error below).

    A CLOSED event reaching here (as opposed to a self-initiated close/
    detach, which sets local state via _mark() and never reaches
    _on_open_accepted for its own close) means the service went away for a
    reason this tab did not request -- e.g. another attached client closed a
    shared/reused service. Previously this fired no signal at all, leaving
    the file manager tab's connection-error UI
    (FileManagerWindow._on_connection_error) permanently silent.
    """
    from datetime import datetime, timezone

    from sshpilot.api.models.operations import SftpServiceState, SftpServiceSummary

    errors = []
    controller._on_error = errors.append

    generation = 1
    with controller._lock:
        controller._generation = generation

    ready = SftpServiceSummary(
        id=SftpServiceId("svc-1"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.READY,
        created_at=datetime.now(timezone.utc),
    )
    closed = SftpServiceSummary(
        id=SftpServiceId("svc-1"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.CLOSED,
        created_at=datetime.now(timezone.utc),
    )

    controller._on_open_accepted(ready, generation)
    assert controller.state is SftpControllerState.READY

    controller._on_open_accepted(closed, generation)
    assert controller.state is SftpControllerState.CLOSED

    op_errors = []
    controller.list_directory(
        "/tmp",
        on_success=lambda _r: pytest.fail("must not succeed once closed"),
        on_error=op_errors.append,
    )
    assert len(op_errors) == 1
    assert op_errors[0].code is ErrorCode.SFTP_SERVICE_NOT_READY
    mock_bridge.submit.assert_not_called()

    assert len(errors) == 1
    assert errors[0].code is ErrorCode.SFTP_SERVICE_NOT_READY
    assert "closed" in str(errors[0]).lower()


def test_failed_event_fires_on_error(controller, mock_bridge):
    """READY → FAILED must fire on_error — same signal CLOSED fires above."""
    from datetime import datetime, timezone

    from sshpilot.api.models.operations import (
        SftpFailure,
        SftpFailureCode,
        SftpServiceState,
        SftpServiceSummary,
    )

    errors = []
    controller._on_error = errors.append

    generation = 1
    with controller._lock:
        controller._generation = generation

    ready = SftpServiceSummary(
        id=SftpServiceId("svc-1"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.READY,
        created_at=datetime.now(timezone.utc),
    )
    failed = SftpServiceSummary(
        id=SftpServiceId("svc-1"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.FAILED,
        created_at=datetime.now(timezone.utc),
        failure=SftpFailure(
            code=SftpFailureCode.CONNECTION_LOST,
            error_code=ErrorCode.SFTP_PROTOCOL_LOST,
        ),
    )

    controller._on_open_accepted(ready, generation)
    controller._on_open_accepted(failed, generation)

    assert controller.state is SftpControllerState.FAILED
    assert len(errors) == 1
    assert errors[0].code is ErrorCode.SFTP_SERVICE_NOT_READY
    assert "SFTP connection was lost" in str(errors[0])


def test_created_event_keeps_opening_before_ready(controller):
    from datetime import datetime, timezone

    from sshpilot.api.models.operations import SftpServiceState, SftpServiceSummary

    generation = 1
    with controller._lock:
        controller._generation = generation
        controller._state = SftpControllerState.OPENING

    created = SftpServiceSummary(
        id=SftpServiceId("svc-1"),
        connection_id=ConnectionId("conn-1"),
        state=SftpServiceState.CREATED,
        created_at=datetime.now(timezone.utc),
    )
    controller._on_open_accepted(created, generation)
    assert controller.state is SftpControllerState.OPENING
    assert controller.service_id == SftpServiceId("svc-1")


def test_event_for_other_connection_ignored_while_unbound(controller):
    from datetime import datetime, timezone

    from sshpilot.api.events import CoreEvent, EventType
    from sshpilot.api.models.operations import SftpServiceState, SftpServiceSummary

    events = []

    def _subscribe(cb):
        events.append(cb)
        return Mock(unsubscribe=Mock())

    controller._client.subscribe_events = _subscribe
    controller._ensure_events()
    assert events

    foreign = SftpServiceSummary(
        id=SftpServiceId("svc-other"),
        connection_id=ConnectionId("conn-other"),
        state=SftpServiceState.STARTING,
        created_at=datetime.now(timezone.utc),
    )
    events[0](
        CoreEvent(
            type=EventType.SFTP_STATE_CHANGED,
            payload=foreign,
            sequence=1,
            timestamp=datetime.now(timezone.utc),
        )
    )
    assert controller.service_id is None
    assert controller.state is SftpControllerState.IDLE


class _SyncBridge:
    def submit(self, factory, *, on_success, on_error):
        try:
            result = factory()
        except Exception as exc:  # noqa: BLE001 - mirror the bridge contract
            on_error(exc)
        else:
            on_success(result)


def _new_client():
    client = Mock()
    capabilities = Mock()
    capabilities.supported = required_daemon_sftp_capabilities()
    client.get_capabilities.return_value = capabilities
    return client


def test_rebind_reattaches_the_service_on_the_new_client_without_resetting():
    from sshpilot.api.models.operations import SftpServiceState

    old_client, new_client = _new_client(), _new_client()
    ready = []
    controller = DaemonSftpServiceController(
        client=old_client,
        bridge=_SyncBridge(),
        connection_id=ConnectionId("conn-1"),
        on_ready=ready.append,
    )
    _mark_ready(controller)
    old_subscription = Mock()
    controller._event_subscription = old_subscription
    new_client.attach_sftp.return_value = SimpleNamespace(
        id=SftpServiceId("svc-1"),
        state=SftpServiceState.READY,
        connection_id=ConnectionId("conn-1"),
    )

    controller.rebind_client(new_client)

    old_subscription.unsubscribe.assert_called_once()
    new_client.subscribe_events.assert_called_once()
    (request,), _ = new_client.attach_sftp.call_args
    assert request.service_id == SftpServiceId("svc-1")
    assert controller.state is SftpControllerState.READY
    assert controller.service_id == SftpServiceId("svc-1")
    # Already READY: panes must not be re-initialised by a second on_ready.
    assert ready == []
    old_client.attach_sftp.assert_not_called()


def test_rebind_leaves_a_closed_controller_alone():
    old_client, new_client = _new_client(), _new_client()
    controller = DaemonSftpServiceController(
        client=old_client, bridge=_SyncBridge(), connection_id=ConnectionId("conn-1")
    )
    _mark_ready(controller)
    controller.close()

    controller.rebind_client(new_client)

    new_client.attach_sftp.assert_not_called()


def test_manager_rebind_moves_controllers_and_open_editors():
    import weakref

    from sshpilot.remote_file_editor_service import DaemonRemoteFileService

    old_client, new_client = _new_client(), _new_client()
    manager = DaemonSftpManager.__new__(DaemonSftpManager)
    manager._client = old_client
    manager._bridge = "bridge"
    manager._closed = False
    manager._parent_widget = None
    manager._interaction_dialogs = None
    manager._sftp_controller = Mock()
    manager._transfers = Mock()
    manager._editor_services = weakref.WeakSet()
    editor = DaemonRemoteFileService(old_client, "svc-1", "/srv/.env")
    manager._editor_services.add(editor)

    manager.rebind_client(new_client)

    manager._sftp_controller.rebind_client.assert_called_once_with(new_client, "bridge")
    manager._transfers.rebind_client.assert_called_once_with(new_client, "bridge")
    assert editor._client is new_client
    editor.close()


def test_open_file_manager_windows_follow_a_replaced_client(monkeypatch):
    from sshpilot import file_manager_window

    windows = [Mock(), Mock()]
    windows[0].rebind_daemon_client.side_effect = RuntimeError("one broken window")
    monkeypatch.setattr(file_manager_window, "_file_manager_windows_registry", windows)
    new_client = object()

    file_manager_window.rebind_file_manager_windows(new_client, "bridge")

    for window in windows:
        window.rebind_daemon_client.assert_called_once_with(new_client, "bridge")


def test_filesystem_usage_asks_the_daemon_for_the_path(controller, mock_client, mock_bridge):
    _mark_ready(controller)
    usage = SftpFilesystemUsage(
        path="/srv", total_bytes=1000, free_bytes=400, available_bytes=300
    )
    mock_client.sftp_filesystem_usage.return_value = usage
    mock_bridge.submit.side_effect = (
        lambda factory, on_success=None, on_error=None: on_success(factory())
    )

    seen = []
    controller.filesystem_usage(
        "/srv",
        on_success=seen.append,
        on_error=lambda e: pytest.fail(f"unexpected error: {e}"),
    )

    request = mock_client.sftp_filesystem_usage.call_args[0][0]
    assert request.service_id == SftpServiceId("svc-1")
    assert request.path == "/srv"
    assert seen == [usage]


def test_resolve_ids_asks_the_daemon_for_the_ids(controller, mock_client, mock_bridge):
    _mark_ready(controller)
    names = SftpIdNames(uids=(0,), gids=(0,), user_names=("root",), group_names=(None,))
    mock_client.sftp_resolve_ids.return_value = names
    mock_bridge.submit.side_effect = (
        lambda factory, on_success=None, on_error=None: on_success(factory())
    )

    seen = []
    controller.resolve_ids(
        (0,),
        (0,),
        on_success=seen.append,
        on_error=lambda e: pytest.fail(f"unexpected error: {e}"),
    )

    request = mock_client.sftp_resolve_ids.call_args[0][0]
    assert request.service_id == SftpServiceId("svc-1")
    assert (request.uids, request.gids) == ((0,), (0,))
    assert seen == [names]


def test_file_remove_uses_non_recursive_sync_path():
    """Plain files must not pay the SFTP_REMOVE_TREE operation lifecycle."""
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)

    seen = {}

    def _remove(path, *, recursive, on_success=None, on_error=None,
                on_operation_started=None, on_progress=None):
        seen["path"] = path
        seen["recursive"] = recursive
        on_success(None)

    controller.remove.side_effect = _remove
    future = DaemonSftpManager.remove(manager, "/notes.txt", recursive=False)

    assert future.result(timeout=1) is None
    assert seen == {"path": "/notes.txt", "recursive": False}


def test_remove_many_uses_sync_path_for_files_and_recursive_for_dirs():
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    file_batches = []
    dir_calls = []

    def _remove_paths(paths, *, on_success=None, on_error=None):
        file_batches.append(list(paths))
        on_success(SftpRemoveResult())

    def _remove(path, *, recursive, on_success=None, on_error=None,
                on_operation_started=None, on_progress=None):
        dir_calls.append((path, recursive))
        if recursive:
            on_operation_started(OperationId(f"op-{path}"))
        on_success(None)

    controller.remove_paths.side_effect = _remove_paths
    controller.remove.side_effect = _remove
    future = DaemonSftpManager.remove_many(
        manager,
        [("/a.txt", False), ("/tree", True), ("/b.txt", False)],
    )

    assert future.result(timeout=1) == ([], 3)
    assert file_batches == [["/a.txt", "/b.txt"]]
    assert dir_calls == [("/tree", True)]


def test_remove_many_collects_per_path_errors_and_continues():
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)

    def _remove_paths(paths, *, on_success=None, on_error=None):
        on_success(
            SftpRemoveResult(
                failures=(SftpRemoveFailure(path="/missing.txt", message="gone"),)
            )
        )

    controller.remove_paths.side_effect = _remove_paths
    future = DaemonSftpManager.remove_many(
        manager,
        [("/a.txt", False), ("/missing.txt", False), ("/b.txt", False)],
    )

    failures, completed = future.result(timeout=1)
    assert completed == 2
    assert len(failures) == 1
    assert failures[0][0] == "/missing.txt"
    assert "gone" in str(failures[0][1])
    controller.remove.assert_not_called()


def test_remove_many_empty_resolves_immediately():
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)

    future = DaemonSftpManager.remove_many(manager, [])

    assert future.result(timeout=1) == ([], 0)
    controller.remove.assert_not_called()
    controller.remove_paths.assert_not_called()


def test_remove_many_cancel_stops_before_next_dir():
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    calls = []
    captured = {}

    def _remove_paths(paths, *, on_success=None, on_error=None):
        calls.append(("files", list(paths)))
        on_success(SftpRemoveResult())

    def _remove(path, *, recursive, on_success=None, on_error=None,
                on_operation_started=None, on_progress=None):
        calls.append(("dir", path))
        captured["on_error"] = on_error
        on_operation_started(OperationId("op-tree"))

    controller.remove_paths.side_effect = _remove_paths
    controller.remove.side_effect = _remove
    future = DaemonSftpManager.remove_many(
        manager, [("/a.txt", False), ("/tree", True), ("/late", True)]
    )

    assert future.cancel() is True
    controller.cancel_operation.assert_called_once_with(OperationId("op-tree"))
    captured["on_error"](
        SshPilotError(ErrorCode.OPERATION_CANCELLED, "cancelled")
    )
    failures, completed = future.result(timeout=1)
    assert failures == []
    assert completed == 1  # file batch finished; cancelled dir not counted
    assert calls == [("files", ["/a.txt"]), ("dir", "/tree")]


def test_remove_many_chunks_file_batches_and_honours_cancel_between_chunks():
    controller = Mock()
    controller.state = SftpControllerState.READY
    controller.service_id = SftpServiceId("svc-1")
    manager = _bound_manager(controller)
    batches = []
    pending = {}

    def _remove_paths(paths, *, on_success=None, on_error=None):
        batches.append(list(paths))
        pending["on_success"] = on_success

    controller.remove_paths.side_effect = _remove_paths
    items = [(f"/f{i}.txt", False) for i in range(300)]
    future = DaemonSftpManager.remove_many(manager, items)

    assert len(batches) == 1
    assert len(batches[0]) == SFTP_REMOVE_CHUNK_SIZE
    assert future.cancel() is True
    pending["on_success"](SftpRemoveResult())

    failures, completed = future.result(timeout=1)
    assert failures == []
    assert completed == SFTP_REMOVE_CHUNK_SIZE
    # Cancel prevented the remaining chunk from starting.
    assert len(batches) == 1
    controller.remove.assert_not_called()


def test_count_pass_stops_at_the_first_timeout():
    """ANT-2026-LI4PXOJE: a server too slow for one folder is not asked about
    every other one, each holding the shared request worker for its budget."""
    calls = []

    def _list(path, *, on_success, on_error, cursor=None, limit=None):
        calls.append(path)
        on_error(SshPilotError(ErrorCode.TRANSPORT_TIMEOUT, "The daemon request timed out"))

    fake = types.SimpleNamespace(
        _closed=False,
        _sftp_controller=types.SimpleNamespace(list_directory=_list),
        emit=Mock(),
    )
    folders = [
        FileEntry(name=name, is_dir=True, size=0, modified=0) for name in "abc"
    ]
    DaemonSftpManager._start_count_pass(fake, "/home/user", folders)
    assert calls == ["/home/user/a"]
