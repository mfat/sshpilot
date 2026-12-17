"""Test terminal session controller state machine with mocked client/bridge."""

from unittest.mock import Mock

import pytest

from sshpilot.api.models.common import AttachmentId, ConnectionId, SessionId
from sshpilot.api.models.sessions import AttachmentInfo
from sshpilot.api.models.terminal import TerminalDimensions, TerminalOutput
from sshpilot.terminal_session_controller import (
    DaemonTerminalSessionController,
    TerminalSessionState,
    daemon_terminal_capabilities_missing,
    required_daemon_terminal_capabilities,
)


@pytest.fixture
def mock_client():
    """Mock daemon client with required capabilities."""
    client = Mock()
    capabilities = Mock()
    capabilities.supported = required_daemon_terminal_capabilities()
    client.get_capabilities.return_value = capabilities
    client.server_instance_id = "test-instance"
    return client


@pytest.fixture
def mock_bridge():
    """Mock GTK client bridge."""
    return Mock()


@pytest.fixture
def connection_id():
    """Test connection ID."""
    return ConnectionId("test-connection")


@pytest.fixture
def controller(mock_client, mock_bridge, connection_id):
    """Create a terminal session controller."""
    return DaemonTerminalSessionController(
        client=mock_client,
        bridge=mock_bridge,
        connection_id=connection_id,
        view_id="test-view",
    )


def test_initial_state(controller):
    """Test initial controller state."""
    assert controller.state == TerminalSessionState.IDLE
    assert not controller.input_owner
    assert controller.tab_state.session_id is None
    assert controller.tab_state.attachment_id is None
    assert controller.tab_state.expected_sequence == 0


def test_missing_capabilities():
    """Test controller creation with missing capabilities."""
    client = Mock()
    capabilities = Mock()
    capabilities.supported = frozenset()  # No capabilities
    client.get_capabilities.return_value = capabilities
    
    bridge = Mock()
    connection_id = ConnectionId("test")
    
    with pytest.raises(RuntimeError, match="Required daemon terminal capabilities unavailable"):
        DaemonTerminalSessionController(
            client=client,
            bridge=bridge,
            connection_id=connection_id,
            view_id="test-view",
        )


def test_open_session_success(controller, mock_client, mock_bridge):
    """Test successful session opening."""
    session_id = SessionId("test-session")
    session_summary = Mock()
    session_summary.id = session_id
    session_summary.state = None
    mock_client.subscribe_events = Mock(return_value=Mock(unsubscribe=Mock()))
    
    # Configure mocks
    mock_client.open_session.return_value = session_summary
    
    # Start opening
    dimensions = TerminalDimensions(rows=24, columns=80)
    controller.open(ConnectionId("test"), dimensions)
    
    # Should transition to opening state
    assert controller.state == TerminalSessionState.OPENING
    
    # Simulate successful open callback
    controller._on_session_opened(session_summary)
    
    # Should have stored session ID and attempt attach
    assert controller.tab_state.session_id == session_id
    
    # Bridge should have been called to submit open request
    mock_bridge.submit.assert_called()


def test_open_session_wrong_state(controller):
    """Test opening session in wrong state."""
    # Change to non-idle state
    controller._tab_state.state = TerminalSessionState.ACTIVE
    
    with pytest.raises(RuntimeError, match="Cannot open session in state"):
        controller.open(ConnectionId("test"))


def test_attach_session_success(controller, mock_client, mock_bridge):
    """Test successful session attachment."""
    session_id = SessionId("test-session")
    attachment_id = AttachmentId("test-attachment")
    
    # Set up session
    controller._tab_state.session_id = session_id
    controller._tab_state.state = TerminalSessionState.OPENING
    
    # Mock attachment result
    attachment_info = AttachmentInfo(
        id=attachment_id,
        session_id=session_id,
        client_id="test-client",
        input_owner=True,
    )
    attach_result = Mock()
    attach_result.attachment = attachment_info
    attach_result.available_start = 0
    attach_result.live_sequence = 0  # No replay data
    
    # Call attach
    controller.attach()
    
    # Should transition to attaching state
    assert controller.state == TerminalSessionState.ATTACHING
    
    # Simulate successful attach callback
    controller._on_session_attached(attach_result)
    
    # Should update state
    assert controller.tab_state.attachment_id == attachment_id
    assert controller.input_owner
    assert controller.tab_state.expected_sequence == 0
    # Should be in active state since available_start == live_sequence (no replay)
    assert controller.state == TerminalSessionState.ACTIVE


def test_attach_with_replay(controller):
    """Test attachment with replay data."""
    session_id = SessionId("test-session")
    attachment_id = AttachmentId("test-attachment")
    
    controller._tab_state.session_id = session_id
    controller._tab_state.state = TerminalSessionState.OPENING
    
    # Mock attachment result with replay
    attachment_info = AttachmentInfo(
        id=attachment_id,
        session_id=session_id,
        client_id="test-client",
        input_owner=False,
    )
    attach_result = Mock()
    attach_result.attachment = attachment_info
    attach_result.available_start = 0
    attach_result.live_sequence = 100  # Has replay data
    
    controller._on_session_attached(attach_result)
    
    # Should be in replaying state since available_start < live_sequence
    assert controller.state == TerminalSessionState.REPLAYING
    assert controller.tab_state.expected_sequence == 0
    assert not controller.input_owner


def _attach_result(session_id, attachment_id, *, available_start, live_sequence):
    attachment_info = AttachmentInfo(
        id=attachment_id,
        session_id=session_id,
        client_id="test-client",
        input_owner=True,
    )
    attach_result = Mock()
    attach_result.attachment = attachment_info
    attach_result.available_start = available_start
    attach_result.live_sequence = live_sequence
    return attach_result


def test_reattach_idle_session_already_caught_up_goes_active(controller):
    """Reattach to a retained but idle session must not wait for replay frames
    that never arrive.

    Scenario: the tab quit while fully caught up (from_sequence == live) and
    the shell produced no output since. The daemon replay slice is empty, so
    no terminal frames will follow attach — REPLAYING would be terminal and
    the widget would show "Connecting" forever.
    """
    session_id = SessionId("test-session")
    controller._tab_state.session_id = session_id
    controller._tab_state.state = TerminalSessionState.DETACHED

    controller.attach(from_sequence=100)
    controller._on_session_attached(
        _attach_result(
            session_id,
            AttachmentId("test-attachment"),
            available_start=0,  # history is retained…
            live_sequence=100,  # …but the tab was already caught up
        )
    )

    assert controller.state == TerminalSessionState.ACTIVE


def test_replay_caught_up_at_live_boundary_activates_without_live_frame(controller):
    """Replay frames reaching the attach-time live sequence must end REPLAYING
    even when every frame is replay-flagged (idle session after reattach)."""
    session_id = SessionId("test-session")
    controller._tab_state.session_id = session_id
    controller._tab_state.state = TerminalSessionState.DETACHED

    controller.attach(from_sequence=0)
    controller._on_session_attached(
        _attach_result(
            session_id,
            AttachmentId("test-attachment"),
            available_start=0,
            live_sequence=100,
        )
    )
    assert controller.state == TerminalSessionState.REPLAYING

    controller._handle_output(
        TerminalOutput(session_id=session_id, sequence=0, data=b"x" * 60, replay=True)
    )
    # Not yet caught up to the live boundary (60 < 100).
    assert controller.state == TerminalSessionState.REPLAYING

    controller._handle_output(
        TerminalOutput(session_id=session_id, sequence=60, data=b"y" * 40, replay=True)
    )
    # Replay reached the attach-time live sequence: stream is caught up even
    # though no live (non-replay) frame has arrived.
    assert controller.state == TerminalSessionState.ACTIVE


def test_output_handling(controller):
    """Test terminal output handling."""
    controller._tab_state.state = TerminalSessionState.REPLAYING
    
    output_data = b"test output"
    on_output_calls = []
    
    def capture_output(data):
        on_output_calls.append(data)
    
    controller._on_output = capture_output
    
    # Simulate replay output
    replay_output = TerminalOutput(
        session_id="test-session",
        sequence=0,
        data=output_data,
        replay=True,
    )
    
    controller._handle_output(replay_output)
    
    # Should still be replaying
    assert controller.state == TerminalSessionState.REPLAYING
    assert on_output_calls == [output_data]
    
    # Simulate live output
    live_output = TerminalOutput(
        session_id="test-session",
        sequence=len(output_data),
        data=b"live data",
        replay=False,
    )
    
    controller._handle_output(live_output)
    
    # Should transition to active
    assert controller.state == TerminalSessionState.ACTIVE
    assert len(on_output_calls) == 2


def test_send_input_without_ownership(controller):
    """Test sending input without ownership."""
    controller._tab_state.input_owner = False
    controller._tab_state.session_id = SessionId("test")
    controller._tab_state.attachment_id = AttachmentId("test")
    
    # Should not send input
    controller.send_input(b"test")
    
    # Bridge should not be called
    controller._bridge.submit.assert_not_called()


def test_send_input_with_ownership(controller, mock_bridge):
    """Test sending input with ownership."""
    controller._tab_state.input_owner = True
    controller._tab_state.session_id = SessionId("test")
    controller._tab_state.attachment_id = AttachmentId("test")
    
    # Send input
    test_data = b"test input"
    controller.send_input(test_data)
    
    # Bridge should be called
    mock_bridge.submit.assert_called()


def test_resize_without_ownership(controller):
    """Test resize without ownership."""
    controller._tab_state.input_owner = False
    
    dimensions = TerminalDimensions(rows=30, columns=100)
    controller.resize(dimensions)
    
    # Bridge should not be called
    controller._bridge.submit.assert_not_called()


def test_resize_with_ownership(controller, mock_bridge):
    """Test resize with ownership."""
    controller._tab_state.input_owner = True
    controller._tab_state.session_id = SessionId("test")
    controller._tab_state.attachment_id = AttachmentId("test")
    
    dimensions = TerminalDimensions(rows=30, columns=100)
    controller.resize(dimensions)
    
    # Bridge should be called
    mock_bridge.submit.assert_called()


def test_detach_session(controller, mock_bridge):
    """Test session detachment."""
    controller._tab_state.session_id = SessionId("test")
    controller._tab_state.attachment_id = AttachmentId("test")
    controller._tab_state.input_owner = True
    
    # Set up a mock stream
    mock_stream = Mock()
    controller._stream = mock_stream
    
    controller.detach()
    
    # Should update state
    assert controller.state == TerminalSessionState.DETACHED
    assert not controller.input_owner
    
    # Should close stream
    mock_stream.close.assert_called_once()
    assert controller._stream is None
    
    # Should call detach on bridge
    mock_bridge.submit.assert_called()


@pytest.mark.parametrize(
    "submit_call, rpc",
    [
        (lambda c: c.send_input(b"x"), "send_terminal_input"),
        (lambda c: c.resize(TerminalDimensions(rows=30, columns=100)), "resize_terminal"),
        (lambda c: c.detach(), "detach_session"),
    ],
)
def test_queued_request_keeps_the_attachment_it_was_made_for(
    controller, mock_client, mock_bridge, submit_call, rpc
):
    """The worker runs after the GTK thread may have cleared the attachment
    (a detach or a closing tab). The request is built when queued, so the
    worker never sees an empty attachment id and fails the tab."""
    controller._tab_state.input_owner = True
    controller._tab_state.session_id = SessionId("test")
    controller._tab_state.attachment_id = AttachmentId("att-1")

    submit_call(controller)
    work = mock_bridge.submit.call_args.args[0]
    controller._tab_state.attachment_id = None

    work()

    request = getattr(mock_client, rpc).call_args.args[0]
    assert request.attachment_id == AttachmentId("att-1")


def test_resize_of_an_ended_session_is_not_an_error(controller, mock_bridge):
    """A failed launch races the tab's first resize; that answer must not
    replace the reason the session itself reported."""
    from sshpilot.api.errors import ErrorCode, SshPilotError

    errors = []
    controller._on_error = errors.append
    controller._tab_state.input_owner = True
    controller._tab_state.session_id = SessionId("test")
    controller._tab_state.attachment_id = AttachmentId("att-1")

    controller.resize(TerminalDimensions(rows=30, columns=100))
    failed = mock_bridge.submit.call_args.kwargs["on_error"]
    failed(SshPilotError(ErrorCode.TERMINAL_UNAVAILABLE, "gone"))

    assert errors == []
    assert controller._resize_in_flight is False


def test_close_session(controller, mock_bridge):
    """Test session termination."""
    controller._tab_state.session_id = SessionId("test")
    
    # Set up a mock stream
    mock_stream = Mock()
    controller._stream = mock_stream
    
    controller.close()
    
    # Should update state
    assert controller.state == TerminalSessionState.CLOSING
    assert controller._closed
    
    # Should close stream
    mock_stream.close.assert_called_once()
    
    # Should call close on bridge
    mock_bridge.submit.assert_called()


def test_close_during_opening(controller, mock_client, mock_bridge):
    """Test closing while session is opening."""
    controller._tab_state.state = TerminalSessionState.OPENING
    controller._opening_session_id = SessionId("test")
    # Set session_id so it tries to close
    controller._tab_state.session_id = SessionId("test")
    
    controller.close()
    
    # Should set closed flag
    assert controller._closed
    # State should transition to closing first
    assert controller.state == TerminalSessionState.CLOSING


def test_continuity_lost_starts_recovery(controller, mock_bridge):
    """A damaged stream is replaced and replayed, not marked then continued."""
    continuity_lost_calls = []
    
    def capture_continuity_lost():
        continuity_lost_calls.append(True)
    
    controller._on_continuity_lost = capture_continuity_lost
    controller._tab_state.session_id = SessionId("test-session")
    controller._tab_state.attachment_id = AttachmentId("attachment")
    controller._tab_state.state = TerminalSessionState.ACTIVE
    controller._stream = Mock()
    mock_bridge.bind_terminal.return_value = Mock()

    controller._handle_continuity_lost("test-session", 100, 50)

    assert controller.state is TerminalSessionState.RECOVERING
    assert len(continuity_lost_calls) == 0
    mock_bridge.submit.assert_called_once()


def test_error_handling(controller):
    """Test error handling."""
    error_calls = []
    
    def capture_error(error):
        error_calls.append(error)
    
    controller._on_error = capture_error
    
    test_error = Exception("Test error")
    controller._on_open_error(test_error)
    
    # Should transition to failed state
    assert controller.state == TerminalSessionState.FAILED
    assert len(error_calls) == 1


def test_required_capabilities():
    """Test required capabilities helper."""
    required = required_daemon_terminal_capabilities()
    
    # Should include key terminal capabilities
    from sshpilot.api.capabilities import Capability
    assert Capability.SESSIONS_READ in required
    assert Capability.SESSIONS_WRITE in required
    assert Capability.TERMINAL_INPUT in required
    assert Capability.TERMINAL_OUTPUT in required


def test_missing_capabilities_helper():
    """Test missing capabilities helper."""
    client = Mock()
    capabilities = Mock()
    capabilities.supported = frozenset()
    client.get_capabilities.return_value = capabilities
    
    missing = daemon_terminal_capabilities_missing(client)

    # Should return all required capabilities as missing
    required = required_daemon_terminal_capabilities()
    assert missing == required


def _run_submit(fn, on_success=None, on_error=None, **kwargs):
    """Bridge stub that executes the operation synchronously."""
    try:
        result = fn()
    except Exception as exc:  # pragma: no cover - defensive
        if on_error is not None:
            on_error(exc)
        return
    if on_success is not None:
        on_success(result)


@pytest.fixture
def active_session(mock_client, mock_bridge, connection_id):
    """Controller on a live daemon session with its event callback captured.

    Returns (controller, on_event, on_state_changed) where on_event is the
    callback the controller registered via client.subscribe_events.
    """
    on_state_changed = Mock()
    controller = DaemonTerminalSessionController(
        client=mock_client,
        bridge=mock_bridge,
        connection_id=connection_id,
        view_id="test-view",
        on_state_changed=on_state_changed,
    )
    mock_client.subscribe_events = Mock(return_value=Mock(unsubscribe=Mock()))
    mock_bridge.submit.side_effect = _run_submit
    session_id = SessionId("test-session")
    controller._tab_state.session_id = session_id
    controller._tab_state.state = TerminalSessionState.ACTIVE
    controller._subscribe_session_events(session_id)
    on_event = mock_client.subscribe_events.call_args[0][0]
    return controller, on_event, on_state_changed


def _session_event(event_type, payload, session_id):
    from sshpilot.api.events import CoreEvent

    return CoreEvent(
        type=event_type,
        payload=payload,
        sequence=1,
        session_id=session_id,
    )


def test_session_exited_event_closes_tab_state(active_session):
    """Remote exit (e.g. host reboot) must close the tab state and notify."""
    from sshpilot.api.events import EventType
    from sshpilot.api.models.sessions import SessionExitInfo

    controller, on_event, on_state_changed = active_session
    info = SessionExitInfo(exit_code=255, reason="process_exit")

    on_event(_session_event(EventType.SESSION_EXITED, info, controller.tab_state.session_id))

    assert controller.state == TerminalSessionState.CLOSED
    assert controller.exit_info == info
    on_state_changed.assert_called_once()


def test_session_exited_clean_exit_records_exit_code(active_session):
    """A clean exit (user typed exit) is reported with exit code 0."""
    from sshpilot.api.events import EventType
    from sshpilot.api.models.sessions import SessionExitInfo

    controller, on_event, on_state_changed = active_session
    info = SessionExitInfo(exit_code=0, reason="process_exit")

    on_event(_session_event(EventType.SESSION_EXITED, info, controller.tab_state.session_id))

    assert controller.state == TerminalSessionState.CLOSED
    assert controller.exit_info is not None
    assert controller.exit_info.exit_code == 0
    on_state_changed.assert_called_once()


def test_session_closed_event_closes_tab_state(active_session):
    """SESSION_CLOSED carries a SessionSummary and must also notify."""
    from sshpilot.api.events import EventType
    from sshpilot.api.models.sessions import SessionState, SessionSummary

    controller, on_event, on_state_changed = active_session
    summary = SessionSummary(
        id=controller.tab_state.session_id,
        connection_id=ConnectionId("test-connection"),
        state=SessionState.CLOSED,
    )

    on_event(_session_event(EventType.SESSION_CLOSED, summary, controller.tab_state.session_id))

    assert controller.state == TerminalSessionState.CLOSED
    on_state_changed.assert_called_once()


def test_exited_then_closed_notifies_once(active_session):
    """The daemon sends EXITED then CLOSED; the tab must be notified once."""
    from sshpilot.api.events import EventType
    from sshpilot.api.models.sessions import (
        SessionExitInfo,
        SessionState,
        SessionSummary,
    )

    controller, on_event, on_state_changed = active_session
    info = SessionExitInfo(exit_code=255, reason="process_exit")

    on_event(_session_event(EventType.SESSION_EXITED, info, controller.tab_state.session_id))
    on_event(
        _session_event(
            EventType.SESSION_CLOSED,
            SessionSummary(
                id=controller.tab_state.session_id,
                connection_id=ConnectionId("test-connection"),
                state=SessionState.CLOSED,
                exit_info=info,
            ),
            controller.tab_state.session_id,
        )
    )

    assert controller.state == TerminalSessionState.CLOSED
    assert controller.exit_info == info
    on_state_changed.assert_called_once()


def test_exited_then_closed_with_failure_reports_failure(active_session):
    """SESSION_EXITED racing ahead of CLOSED-with-failure must still surface it."""
    from sshpilot.api.events import EventType
    from sshpilot.api.errors import ErrorCode
    from sshpilot.api.models.sessions import (
        SessionExitInfo,
        SessionFailure,
        SessionFailureCode,
        SessionState,
        SessionSummary,
    )

    controller, on_event, on_state_changed = active_session
    errors = []
    controller._on_error = errors.append

    info = SessionExitInfo(exit_code=255, reason="process_exit")
    on_event(_session_event(EventType.SESSION_EXITED, info, controller.tab_state.session_id))
    assert controller.state == TerminalSessionState.CLOSED

    on_event(
        _session_event(
            EventType.SESSION_CLOSED,
            SessionSummary(
                id=controller.tab_state.session_id,
                connection_id=ConnectionId("test-connection"),
                state=SessionState.CLOSED,
                exit_info=info,
                failure=SessionFailure(
                    SessionFailureCode.SSH_DIAGNOSTIC,
                    ErrorCode.SESSION_STARTUP_FAILED,
                    diagnostic="Error: remote port forwarding failed for listen port 2222.",
                ),
            ),
            controller.tab_state.session_id,
        )
    )

    assert len(errors) == 1
    assert "port forwarding failed" in str(errors[0])
    # EXITED notified once; CLOSED-with-failure re-notifies to refresh UI.
    assert on_state_changed.call_count == 2


def test_session_failure_uses_frontend_presenter(active_session, monkeypatch):
    from sshpilot.api.errors import ErrorCode
    from sshpilot.api.events import EventType
    from sshpilot.api.models.sessions import (
        SessionFailure,
        SessionFailureCode,
        SessionState,
        SessionSummary,
    )
    import sshpilot.terminal_session_controller as controller_module

    controller, on_event, _on_state_changed = active_session
    errors = []
    controller._on_error = errors.append
    seen = []
    monkeypatch.setattr(
        controller_module,
        "format_session_failure",
        lambda failure, *, include_diagnostic: (
            seen.append((failure.code, include_diagnostic)), "translated reason"
        )[1],
    )
    on_event(
        _session_event(
            EventType.SESSION_STATE_CHANGED,
            SessionSummary(
                id=controller.tab_state.session_id,
                connection_id=ConnectionId("test-connection"),
                state=SessionState.FAILED,
                failure=SessionFailure(
                    SessionFailureCode.COMMAND_QUEUE_FULL,
                    ErrorCode.SERVER_BUSY,
                ),
            ),
            controller.tab_state.session_id,
        )
    )

    assert len(errors) == 1
    assert errors[0].code is ErrorCode.SERVER_BUSY
    assert str(errors[0]) == "translated reason"
    assert seen == [(SessionFailureCode.COMMAND_QUEUE_FULL, True)]


@pytest.mark.parametrize(
    "path,expected",
    [
        ("opened", "The session could not be started"),
        ("state", "The session process could not be started"),
        ("attach", "The daemon session failed before attachment"),
    ],
)
def test_local_session_failure_fallbacks_use_gettext(
    active_session, monkeypatch, path, expected
):
    from sshpilot.api.models.sessions import SessionState, SessionSummary
    import sshpilot.terminal_session_controller as controller_module

    controller, _on_event, _on_state_changed = active_session
    errors = []
    controller._on_error = errors.append
    monkeypatch.setattr(controller_module, "_", lambda msgid: f"translated:{msgid}")
    summary = SessionSummary(
        id=controller.tab_state.session_id,
        connection_id=ConnectionId("test-connection"),
        state=SessionState.FAILED,
    )

    if path == "opened":
        controller._on_session_opened(summary)
    elif path == "state":
        controller._on_async_session_state(summary)
    else:
        controller._on_failed_attach_session(summary)

    assert len(errors) == 1
    assert str(errors[0]) == f"translated:{expected}"


def test_session_events_after_close_ignored(active_session):
    """User-initiated close must not be overwritten by late daemon events."""
    from sshpilot.api.events import EventType
    from sshpilot.api.models.sessions import SessionExitInfo

    controller, on_event, on_state_changed = active_session
    controller.close()

    on_event(
        _session_event(
            EventType.SESSION_EXITED,
            SessionExitInfo(exit_code=255, reason="process_exit"),
            controller.tab_state.session_id,
        )
    )

    assert controller.exit_info is None
    on_state_changed.assert_not_called()


def test_session_state_changed_non_terminal_ignored(active_session):
    """Non-terminal session states must not disturb the tab."""
    from sshpilot.api.events import EventType
    from sshpilot.api.models.sessions import SessionState, SessionSummary

    controller, on_event, on_state_changed = active_session
    summary = SessionSummary(
        id=controller.tab_state.session_id,
        connection_id=ConnectionId("test-connection"),
        state=SessionState.STARTING,
    )

    on_event(_session_event(EventType.SESSION_STATE_CHANGED, summary, controller.tab_state.session_id))

    assert controller.state == TerminalSessionState.ACTIVE
    assert controller.session_running is False
    on_state_changed.assert_not_called()


def test_session_state_changed_running_observed(active_session):
    """RUNNING is surfaced so automated feeds can wait for authentication."""
    from sshpilot.api.events import EventType
    from sshpilot.api.models.sessions import SessionState, SessionSummary

    controller, on_event, on_state_changed = active_session
    summary = SessionSummary(
        id=controller.tab_state.session_id,
        connection_id=ConnectionId("test-connection"),
        state=SessionState.RUNNING,
    )

    on_event(_session_event(EventType.SESSION_STATE_CHANGED, summary, controller.tab_state.session_id))

    assert controller.session_running is True
    assert controller.state == TerminalSessionState.ACTIVE
    on_state_changed.assert_called_once()


def test_plugin_startup_failure_is_formatted_when_frontend_handles_event(
    active_session,
    monkeypatch,
):
    from sshpilot.api.errors import ErrorCode
    from sshpilot.api.events import EventType
    from sshpilot.api.models.sessions import (
        PluginSessionFailure,
        PluginSessionFailureCode,
        SessionState,
        SessionSummary,
    )
    import sshpilot.terminal_session_controller as controller_module

    controller, on_event, _on_state_changed = active_session
    errors = []
    controller._on_error = errors.append
    monkeypatch.setattr(
        controller_module,
        "format_plugin_session_failure",
        lambda failure: f"translated:{failure.parameters['runtime']}",
    )
    summary = SessionSummary(
        id=controller.tab_state.session_id,
        connection_id=ConnectionId("test-connection"),
        state=SessionState.FAILED,
        failure=PluginSessionFailure(
            code=PluginSessionFailureCode.CONTAINER_RUNTIME_UNAVAILABLE,
            error_code=ErrorCode.SESSION_STARTUP_FAILED,
            parameters={"runtime": "podman"},
        ),
    )

    on_event(
        _session_event(
            EventType.SESSION_STATE_CHANGED,
            summary,
            controller.tab_state.session_id,
        )
    )

    assert controller.state is TerminalSessionState.FAILED
    assert len(errors) == 1
    assert errors[0].code is ErrorCode.SESSION_STARTUP_FAILED
    assert errors[0].message == "translated:podman"


def test_session_closed_event_with_wrong_payload_ignored(active_session):
    """Malformed SESSION_CLOSED payloads must not affect the tab."""
    from types import SimpleNamespace

    from sshpilot.api.events import EventType
    from sshpilot.api.models.sessions import SessionState

    controller, on_event, on_state_changed = active_session

    on_event(
        SimpleNamespace(
            type=EventType.SESSION_CLOSED,
            payload=Mock(state=SessionState.CLOSED),
            session_id=controller.tab_state.session_id,
        )
    )

    assert controller.state == TerminalSessionState.ACTIVE
    on_state_changed.assert_not_called()


@pytest.mark.parametrize("slice_bytes", [None, 8 * 1024])
def test_output_slice_size_reaches_the_bridge(mock_client, mock_bridge, connection_id, slice_bytes):
    """A slower emulator asks the bridge for smaller output dispatches."""
    controller = DaemonTerminalSessionController(
        client=mock_client,
        bridge=mock_bridge,
        connection_id=connection_id,
        view_id="test-view",
        output_slice_bytes=slice_bytes,
    )
    controller._tab_state.session_id = SessionId("test-session")
    controller._replace_output_binding(mock_client, paused=False)
    kwargs = mock_bridge.bind_terminal.call_args.kwargs
    if slice_bytes is None:
        assert "max_pending_bytes" not in kwargs
    else:
        assert kwargs["max_pending_bytes"] == slice_bytes


# ---- Flow control (#1426): ack displayed output only ----------------------


class _ManualBridge:
    """Bridge double whose submitted operations complete on demand."""

    def __init__(self):
        self.pending = []

    def submit(self, operation, *, on_success, on_error):
        self.pending.append((operation, on_success, on_error))

    def bind_terminal(self, *args, **kwargs):
        return Mock()

    def complete_all(self):
        while self.pending:
            operation, on_success, on_error = self.pending.pop(0)
            try:
                result = operation()
            except Exception as error:  # noqa: BLE001
                on_error(error)
            else:
                on_success(result)


def _flow_controller(mock_client, *, barrier=True, capable=True):
    from sshpilot.api.capabilities import Capability

    supported = set(required_daemon_terminal_capabilities())
    if capable:
        supported.add(Capability.TERMINAL_FLOW_CONTROL)
    mock_client.get_capabilities.return_value.supported = frozenset(supported)
    waiters = []
    bridge = _ManualBridge()
    controller = DaemonTerminalSessionController(
        client=mock_client,
        bridge=bridge,
        connection_id=ConnectionId("test-connection"),
        view_id="test-view",
        on_output=lambda _data: None,
        display_barrier=waiters.append if barrier else None,
    )
    return controller, bridge, waiters


def _active(controller):
    controller._tab_state.session_id = SessionId("test-session")
    controller._tab_state.attachment_id = AttachmentId("test-attachment")
    controller._tab_state.state = TerminalSessionState.ACTIVE


def _live(sequence, size):
    return TerminalOutput(
        session_id=SessionId("test-session"), sequence=sequence, data=b"x" * size
    )


def _acked(mock_client):
    return [
        call.args[0].sequence
        for call in mock_client.acknowledge_terminal_output.call_args_list
    ]


@pytest.mark.parametrize(
    "barrier, capable, expected",
    [(True, True, True), (False, True, False), (True, False, False)],
)
def test_attach_asks_for_flow_control_only_with_a_barrier_and_capability(
    mock_client, barrier, capable, expected
):
    controller, bridge, _waiters = _flow_controller(
        mock_client, barrier=barrier, capable=capable
    )
    controller._tab_state.session_id = SessionId("test-session")
    controller._tab_state.state = TerminalSessionState.OPENING
    controller.attach(request_input=True, want_output=True)
    operation, _ok, _err = bridge.pending[-1]
    operation()
    request = mock_client.attach_session.call_args.args[0]
    assert request.flow_control is expected


def test_output_is_acknowledged_only_after_the_display_caught_up(mock_client):
    controller, bridge, waiters = _flow_controller(mock_client)
    _active(controller)

    controller._handle_output(_live(0, 100))
    bridge.complete_all()
    assert _acked(mock_client) == []  # fed, not yet displayed
    assert len(waiters) == 1

    waiters.pop()()
    bridge.complete_all()
    assert _acked(mock_client) == [100]
    request = mock_client.acknowledge_terminal_output.call_args.args[0]
    assert request.attachment_id == AttachmentId("test-attachment")


def test_one_barrier_at_a_time_and_it_rearms_for_later_output(mock_client):
    controller, bridge, waiters = _flow_controller(mock_client)
    _active(controller)

    controller._handle_output(_live(0, 100))
    controller._handle_output(_live(100, 50))
    assert len(waiters) == 1  # the second output waits for the first barrier

    waiters.pop()()
    bridge.complete_all()
    # The first barrier vouches only for what was fed when it was armed.
    assert _acked(mock_client) == [100]
    assert len(waiters) == 1

    waiters.pop()()
    bridge.complete_all()
    assert _acked(mock_client) == [100, 150]


def test_acks_coalesce_while_one_is_in_flight(mock_client):
    controller, bridge, waiters = _flow_controller(mock_client)
    _active(controller)

    controller._handle_output(_live(0, 10))
    waiters.pop()()
    for sequence in (10, 20, 30):
        controller._handle_output(_live(sequence, 10))
        waiters.pop()()
    assert len(bridge.pending) == 1  # only the first ack is in flight

    bridge.complete_all()
    assert _acked(mock_client) == [10, 40]


def test_output_before_the_attachment_is_acknowledged_once_attached(mock_client):
    controller, bridge, waiters = _flow_controller(mock_client)
    controller._tab_state.session_id = SessionId("test-session")
    controller._tab_state.state = TerminalSessionState.ATTACHING
    # A reattach whose replay frames are displayed before the attach reply.
    controller._attach_from_sequence = 64

    controller._handle_output(_live(0, 64))
    assert waiters == []  # no attachment to acknowledge for yet

    result = Mock()
    result.attachment = AttachmentInfo(
        id=AttachmentId("test-attachment"),
        session_id=SessionId("test-session"),
        client_id="client",
        input_owner=True,
    )
    result.live_sequence = 64
    controller._on_session_attached(result)
    assert len(waiters) == 1
    waiters.pop()()
    bridge.complete_all()
    assert _acked(mock_client) == [64]


def test_no_acks_without_a_display_barrier(mock_client):
    controller, bridge, _waiters = _flow_controller(mock_client, barrier=False)
    _active(controller)
    controller._handle_output(_live(0, 100))
    bridge.complete_all()
    assert _acked(mock_client) == []


# ---- Recovery that cannot be completed continues past the gap (#1426) ----


def _recovering_controller(mock_client):
    from sshpilot.api.capabilities import Capability  # noqa: F401

    losses = []
    bridge = _ManualBridge()
    controller = DaemonTerminalSessionController(
        client=mock_client,
        bridge=bridge,
        connection_id=ConnectionId("test-connection"),
        view_id="test-view",
        on_output=lambda _data: None,
        on_continuity_lost=lambda: losses.append(True),
    )
    _active(controller)
    controller._tab_state.expected_sequence = 100
    return controller, bridge, losses


def _replay_result(first, next_sequence, *, truncated, earliest=None, latest=None):
    from sshpilot.api.models.terminal import ReplayBounds, ReplayResult

    return ReplayResult(
        session_id=SessionId("test-session"),
        first_sequence=first,
        next_sequence=next_sequence,
        bounds=ReplayBounds(
            earliest_sequence=first if earliest is None else earliest,
            latest_sequence=next_sequence if latest is None else latest,
            retained_bytes=next_sequence - first,
        ),
        truncated=truncated,
    )


def test_replay_past_evicted_output_marks_the_gap_and_continues(mock_client):
    controller, bridge, losses = _recovering_controller(mock_client)
    mock_client.replay_terminal.side_effect = [
        _replay_result(500, 1000, truncated=True, latest=1000),  # 100..500 gone
        _replay_result(500, 1000, truncated=False),
    ]

    controller._begin_output_recovery(reattach=False)
    bridge.complete_all()

    assert losses == [True]  # the marker and parser reset, once
    assert controller.state is TerminalSessionState.RECOVERING
    assert controller.tab_state.expected_sequence == 500
    requests = [call.args[0] for call in mock_client.replay_terminal.call_args_list]
    assert [request.after_sequence for request in requests] == [100, 500]


def test_reattach_past_evicted_output_continues_instead_of_failing(mock_client):
    errors = []
    controller, bridge, losses = _recovering_controller(mock_client)
    controller._on_error = errors.append
    result = Mock()
    result.attachment = AttachmentInfo(
        id=AttachmentId("new-attachment"),
        session_id=SessionId("test-session"),
        client_id="client",
        input_owner=True,
    )
    result.replay_truncated = True
    result.available_start = 700
    result.live_sequence = 900
    mock_client.attach_session.return_value = result
    mock_client.replay_terminal.return_value = _replay_result(700, 900, truncated=False)

    controller._begin_output_recovery(reattach=True)
    bridge.complete_all()

    assert errors == []
    assert losses == [True]
    assert controller.tab_state.attachment_id == AttachmentId("new-attachment")
    assert controller.tab_state.expected_sequence == 700
    request = mock_client.replay_terminal.call_args.args[0]
    assert request.after_sequence == 700
    assert request.attachment_id == AttachmentId("new-attachment")


def test_reattach_past_evicted_output_sends_input_typed_meanwhile(mock_client):
    """Keys typed while the attachment was missing are not left queued."""

    controller, bridge, _losses = _recovering_controller(mock_client)
    controller._tab_state.input_owner = True
    result = Mock()
    result.attachment = AttachmentInfo(
        id=AttachmentId("new-attachment"),
        session_id=SessionId("test-session"),
        client_id="client",
        input_owner=True,
    )
    result.replay_truncated = True
    result.available_start = 700
    result.live_sequence = 900
    mock_client.attach_session.return_value = result
    mock_client.replay_terminal.return_value = _replay_result(700, 900, truncated=False)

    controller._begin_output_recovery(reattach=True)
    controller.send_input(b"ls\r")  # no attachment yet: held
    assert list(controller._recovery_input) == [b"ls\r"]
    bridge.complete_all()

    assert not controller._recovery_input
    sent = [call.args[0] for call in mock_client.send_terminal_input.call_args_list]
    assert [(item.attachment_id, item.data) for item in sent] == [
        (AttachmentId("new-attachment"), b"ls\r")
    ]


def test_acks_use_the_bridge_ack_lane_when_it_has_one(mock_client):
    controller, bridge, waiters = _flow_controller(mock_client)
    _active(controller)
    lanes = []
    shared = bridge.submit

    def submit_terminal_ack(operation, *, on_success, on_error):
        lanes.append("ack")
        return shared(operation, on_success=on_success, on_error=on_error)

    bridge.submit_terminal_ack = submit_terminal_ack
    bridge.submit = lambda *args, **kwargs: lanes.append("api")

    controller._handle_output(_live(0, 10))
    waiters.pop()()
    bridge.submit = shared
    bridge.complete_all()

    assert lanes == ["ack"]
    assert _acked(mock_client) == [10]
