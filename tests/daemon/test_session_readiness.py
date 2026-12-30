"""SessionRuntime readiness: OpenSSH diagnostics primary, PTY evidence fallback."""

from __future__ import annotations

import threading

import pytest

from sshpilot.core.connection_application_service import ConnectionApplicationService
from sshpilot.api.errors import ErrorCode
from sshpilot.api.models.common import ClientId
from sshpilot.api.models.sessions import (
    AttachSessionRequest,
    CloseSessionRequest,
    OpenSessionRequest,
    SessionExitInfo,
    SessionFailureCode,
    SessionState,
)
from sshpilot.api.models.terminal import TerminalDimensions
from sshpilot.core.ssh_diagnostics import SshDiagnosticResult, SshDiagnosticState
from sshpilot.daemon.session_runtime import SessionRuntime
from tests.helpers.fake_connection_repository import make_test_repository


class _Handle:
    def __init__(self, on_exit, on_output, on_eof):
        self._on_exit = on_exit
        self._on_output = on_output
        self._on_eof = on_eof
        self.writes: list[bytes] = []
        self._exit_info = None
        self.terminated = False
        self.killed = False

    def write(self, data: bytes) -> bool:
        self.writes.append(data)
        return True

    def resize(self, dimensions: TerminalDimensions) -> None:
        return None

    def terminate(self):
        self.terminated = True
        self.exit(SessionExitInfo(exit_code=0, reason="terminated"))

    def kill(self):
        self.killed = True
        self.exit(SessionExitInfo(signal=9, reason="killed"))

    def wait(self, timeout):
        return self._exit_info

    def poll(self):
        return None if self._exit_info is None else 0

    def exit(self, info):
        if self._exit_info is not None:
            return
        self._exit_info = info
        self._on_exit(info)


class _EvidenceTerminalRunner:
    terminal_capable = True

    def __init__(self):
        self.started = threading.Event()
        self.handle: _Handle | None = None

    def start(self, spec, on_exit, on_output=None, on_eof=None):
        del spec
        self.handle = _Handle(on_exit, on_output, on_eof)
        self.started.set()
        return self.handle

    def emit(self, data: bytes):
        assert self.handle is not None
        self.handle._on_output(data)

    def close(self):
        return None


class _FakeReadiness:
    """Real-contract stub of the SshReadinessManager for runtime tests.

    ``finish()`` releases the session's engagement exactly like the real
    manager (which pops its lease record), so an early decisive result that
    parks on the runtime must not have finished the lease yet — the handoff
    race is surfaced instead of masked.
    """

    def __init__(self, engaged=True, immediate_result=None):
        self._engaged = engaged
        self._immediate_result = immediate_result
        self.subscribed: list[str] = []
        self.finished: list[str] = []
        self.result_cb = None
        self.grace_cb = None
        self.sharing_cb = None
        self.unread = None          # a result still in the log
        self.logging = False        # ssh writes to its log

    def subscribe(self, session_id, on_result, on_grace_expired=None, on_sharing=None):
        self.subscribed.append(session_id)
        self.result_cb = on_result
        self.grace_cb = on_grace_expired
        self.sharing_cb = on_sharing
        if self._immediate_result is not None:
            on_result(session_id, self._immediate_result)

    def is_engaged(self, session_id):
        return self._engaged

    def log_in_use(self, session_id):
        return self.logging

    def catch_up(self, session_id):
        if self.unread is not None:
            self.result_cb(session_id, self.unread)

    def finish(self, session_id):
        if session_id not in self.finished:
            self.finished.append(session_id)
        # Mirror the real manager: finishing a lease releases engagement.
        self._engaged = False

    def deliver(self, session_id, result):
        assert self.result_cb is not None
        self.result_cb(session_id, result)

    def fire_grace(self, session_id):
        assert self.grace_cb is not None
        self.grace_cb(session_id)


def _prepared(core, runtime, client_id="client:a"):
    return runtime.prepare_open_session(
        OpenSessionRequest(
            connection_id=core.list_connections()[0].id,
            dimensions=TerminalDimensions(rows=24, columns=80),
        ),
        client_id=ClientId(client_id),
    )


def _attach(runtime, session_id, client_id="client:a"):
    return runtime.attach_session(
        AttachSessionRequest(
            session_id=session_id,
            request_input=True,
            want_terminal_output=True,
        ),
        client_id=ClientId(client_id),
    )


def test_diagnostic_gate_defers_running_until_authenticated_marker():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-gate")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    runtime.enable_connection_evidence_gate()
    authenticated: list[str] = []
    runtime.set_authenticated_callback(lambda sid: authenticated.append(sid))
    outputs: list[bytes] = []
    runtime.subscribe_terminal(lambda item: outputs.append(item.data))

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    assert readiness.subscribed == [prepared.id]

    # Connected-looking PTY evidence must NOT promote a diagnostics session.
    runner.emit(b"\r\n\x1b[32malice@host\x1b[0m:\x1b[34m~\x1b[0m$ ")
    assert runtime.get_session(prepared.id).state is SessionState.STARTING

    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.AUTHENTICATED,
            'debug1: Authenticated to example.test ([127.0.0.1]:22) using "publickey".',
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    assert authenticated == [prepared.id]
    # Diagnostics stay engaged after auth so ExitOnForwardFailure lines in
    # the -E file can still be classified; finish happens on session exit.
    assert readiness.finished == []

    runtime.shutdown()
    core.close()


def test_diagnostic_marker_before_handle_is_stored_still_promotes():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-early")
    runner = _EvidenceTerminalRunner()
    marker = SshDiagnosticResult(
        SshDiagnosticState.AUTHENTICATED,
        'debug1: Authenticated to example.test ([127.0.0.1]:22) using "password".',
    )
    readiness = _FakeReadiness(engaged=True, immediate_result=marker)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING

    runtime.shutdown()
    core.close()


def test_diagnostic_mux_marker_promotes():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-mux")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    assert runtime.get_session(prepared.id).state is SessionState.STARTING

    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.MUX_SESSION_OPENED,
            "debug1: mux_client_request_session: master session id: 0",
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING

    runtime.shutdown()
    core.close()


def test_denial_with_no_accepted_method_tried_has_its_own_reason():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-untried")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    detail = "alice@example.test: Permission denied (keyboard-interactive)."
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.FAILED, detail, no_accepted_method_tried=True
        ),
    )
    failed = runtime.get_session(prepared.id)
    assert failed.state is SessionState.FAILED
    assert failed.failure.code is SessionFailureCode.AUTH_METHODS_NOT_TRIED
    assert failed.failure.diagnostic == detail

    runtime.shutdown()
    core.close()


def test_diagnostic_failure_fails_session_with_trusted_detail():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-fail")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    states: list[str] = []
    runtime.subscribe_events(
        lambda event: states.append(getattr(event.payload, "state", None))
    )

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.FAILED,
            "alice@example.test: Permission denied (publickey).",
        ),
    )
    failed = runtime.get_session(prepared.id)
    assert failed.state is SessionState.FAILED
    assert failed.failure is not None
    assert failed.failure.code is SessionFailureCode.SSH_DIAGNOSTIC
    assert failed.failure.diagnostic == "alice@example.test: Permission denied (publickey)."
    assert SessionState.RUNNING not in states
    # ANT-2026-3H9RWF54: the server can forge this line; an ssh left running
    # would log in and stream into the failed session for ever.
    assert runner.handle.terminated

    runtime.shutdown()
    core.close()


def test_diagnostic_failure_while_running_does_not_tear_session_down():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-latefail")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.AUTHENTICATED,
            'debug1: Authenticated to example.test using "publickey".',
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.FAILED,
            "bind [127.0.0.1]:53: Permission denied",
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    # Detail is retained for the eventual exit banner. The log is read on: ssh
    # may have more to say about the other forwards.
    assert runtime.get_session(prepared.id).failure is None
    assert readiness.finished == []

    assert runner.handle is not None
    runner.handle.exit(SessionExitInfo(exit_code=255, reason="process_exit"))
    runner.handle._on_eof()
    closed = runtime.get_session(prepared.id)
    assert closed.failure is not None
    assert "Permission denied" in closed.failure.diagnostic
    assert readiness.finished == [prepared.id]

    runtime.shutdown()
    core.close()


def test_grace_expiry_falls_back_to_pty_evidence():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-grace")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    runtime.enable_connection_evidence_gate()

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    assert runtime.get_session(prepared.id).state is SessionState.STARTING

    readiness.fire_grace(prepared.id)
    # Grace expiry keeps the diagnostics lease armed so a late verdict can
    # still be applied; only promotion/failure/exit/close finish it.
    assert readiness.finished == []
    assert runtime.get_session(prepared.id).state is SessionState.STARTING

    runner.emit(b"\r\n\x1b[32malice@host\x1b[0m:\x1b[34m~\x1b[0m$ ")
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING

    runtime.shutdown()
    core.close()


@pytest.mark.parametrize("logging_from", ["before the grace period ended", "after it"])
def test_a_log_ssh_writes_to_is_waited_for_past_the_grace_period(logging_from):
    """#1496: a password dialog stays open for longer than the grace period,
    and ssh may start only after it (a slow pre-connection command)."""
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-grace-log")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    runtime.enable_connection_evidence_gate()
    authenticated: list[str] = []
    runtime.set_authenticated_callback(authenticated.append)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    if logging_from == "after it":
        readiness.fire_grace(prepared.id)
        readiness.logging = True
        runner.emit(b"router>")          # text the guess would take for a login
    else:
        readiness.logging = True
        runner.emit(b"router>")
        readiness.fire_grace(prepared.id)
    assert runtime.get_session(prepared.id).state is SessionState.STARTING
    assert authenticated == []

    readiness.deliver(prepared.id, SshDiagnosticResult(
        SshDiagnosticState.AUTHENTICATED,
        'Authenticated to example.test ([127.0.0.1]:22) using "password".'))
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    assert authenticated == [prepared.id]

    runtime.shutdown()
    core.close()


def test_a_banner_is_not_a_login_without_a_log():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="banner-no-log")
    runner = _EvidenceTerminalRunner()
    runtime = SessionRuntime(core, runner=runner, readiness_manager=_FakeReadiness(engaged=False))
    runtime.enable_connection_evidence_gate()

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    runner.emit(b"Authorised use only.\r\n")
    assert runtime.get_session(prepared.id).state is SessionState.STARTING
    # A command that says something and ends well did not fail.
    runner.handle.exit(SessionExitInfo(exit_code=0, reason="process_exit"))
    runner.handle._on_eof()
    assert runtime.get_session(prepared.id).failure is None

    runtime.shutdown()
    core.close()


def test_grace_expiry_promotes_on_buffered_connected_evidence():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-grace2")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    runtime.enable_connection_evidence_gate()

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    runner.emit(b"\x1b[32muser@host\x1b[0m:~$ ")

    readiness.fire_grace(prepared.id)
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING

    runtime.shutdown()
    core.close()


def test_grace_expiry_does_not_promote_without_evidence():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-grace3")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    runtime.enable_connection_evidence_gate()

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    runner.emit(b"alice@example.test's password: ")
    readiness.fire_grace(prepared.id)
    assert runtime.get_session(prepared.id).state is SessionState.STARTING
    assert runner.handle is not None
    assert runtime.get_session(prepared.id).failure is None

    runtime.shutdown()
    core.close()


def test_not_engaged_session_promotes_immediately():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-unengaged")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=False)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    assert readiness.finished == []

    runtime.shutdown()
    core.close()


def test_diagnostic_failure_code_preserves_interaction_cancellation():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-cancel")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    def _classify(_session_id):
        return ErrorCode.OPERATION_CANCELLED

    runtime._auth_failure_classifier = _classify

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.FAILED,
            "alice@example.test: Permission denied (publickey).",
        ),
    )
    failed = runtime.get_session(prepared.id)
    assert failed.failure is not None
    assert failed.failure.code is SessionFailureCode.AUTH_CANCELLED
    assert failed.failure.error_code is ErrorCode.OPERATION_CANCELLED

    runtime.shutdown()
    core.close()


def test_readiness_finished_on_clean_exit_and_terminal_close():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-exit")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.AUTHENTICATED,
            'debug1: Authenticated to example.test using "publickey".',
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    assert readiness.finished == []

    assert runner.handle is not None
    runner.handle.exit(SessionExitInfo(exit_code=0, reason="process_exit"))
    runner.handle._on_eof()
    assert runtime.get_session(prepared.id).state is SessionState.CLOSED
    assert readiness.finished == [prepared.id]

    runtime.shutdown()
    core.close()


def test_exit_before_authentication_does_not_claim_running():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-earlyexit")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    states: list[str] = []
    runtime.subscribe_events(
        lambda event: states.append(getattr(event.payload, "state", None))
    )

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    assert runner.handle is not None
    runner.handle.exit(SessionExitInfo(exit_code=255, reason="process_exit"))
    runner.handle._on_eof()
    assert SessionState.RUNNING not in states
    assert readiness.finished == [prepared.id]
    assert runtime.get_session(prepared.id).state is SessionState.CLOSED

    runtime.shutdown()
    core.close()


def test_exit_before_authentication_with_zero_output_and_clean_code_still_fails():
    """A session that exits from STARTING with exit_code=0 but *no PTY output
    at all* must not be silently treated as an expected/clean close — it has
    never proven it did anything useful. This is the exact shape of GH #1166
    (frozen macOS build: ssh never actually launched, so the session exited
    "cleanly" a moment later with zero output and no diagnostic verdict)."""
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-silent-exit")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    states: list[str] = []
    runtime.subscribe_events(
        lambda event: states.append(getattr(event.payload, "state", None))
    )

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    assert runner.handle is not None
    # No runner.emit(...) call: the session never produces any terminal
    # output before exiting, unlike a genuinely clean "user typed exit".
    runner.handle.exit(SessionExitInfo(exit_code=0, reason="process_exit"))
    runner.handle._on_eof()

    assert SessionState.RUNNING not in states
    closed = runtime.get_session(prepared.id)
    assert closed.state is SessionState.CLOSED
    assert closed.failure is not None
    assert closed.failure.code is SessionFailureCode.ENDED_BEFORE_OUTPUT
    assert closed.failure.diagnostic == ""

    runtime.shutdown()
    core.close()


def test_gated_session_without_result_stays_alive_until_marker():
    """A diagnostics-gated session must not have its process reaped while the
    decisive verdict is still outstanding (regression for the over-eager
    terminate-after-start cleanup)."""
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-keepalive")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    assert runner.handle is not None
    assert not runner.handle.terminated
    assert runtime.get_session(prepared.id).state is SessionState.STARTING

    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.AUTHENTICATED,
            'debug1: Authenticated to example.test using "publickey".',
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    assert not runner.handle.terminated

    runtime.shutdown()
    core.close()


def test_parked_authenticated_marker_applies_atomically_when_handle_stored():
    """A marker that arrives before the process handle is stored is parked on
    the record with the lease still engaged, then applied by start_session:
    RUNNING exactly once; diagnostics stay engaged for post-auth -E lines."""
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-park-ok")
    runner = _EvidenceTerminalRunner()
    marker = SshDiagnosticResult(
        SshDiagnosticState.AUTHENTICATED,
        'debug1: Authenticated to example.test using "publickey".',
    )
    readiness = _FakeReadiness(engaged=True, immediate_result=marker)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    assert readiness.finished == []
    assert readiness.is_engaged(prepared.id)

    runtime.shutdown()
    core.close()


def test_parked_failure_applies_atomically_and_terminates_handle():
    """A FAILED marker that arrives before the process handle is stored is
    parked, then applied by start_session: the session fails (never RUNNING),
    the lease finishes, and the freshly spawned process is reaped."""
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-park-fail")
    runner = _EvidenceTerminalRunner()
    failed = SshDiagnosticResult(
        SshDiagnosticState.FAILED,
        "alice@example.test: Permission denied (publickey).",
    )
    readiness = _FakeReadiness(engaged=True, immediate_result=failed)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    states: list = []
    runtime.subscribe_events(
        lambda event: states.append(getattr(event.payload, "state", None))
    )

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    assert runner.handle is not None
    assert runtime.get_session(prepared.id).state is SessionState.FAILED
    assert SessionState.RUNNING not in states
    assert readiness.finished == [prepared.id]
    assert not readiness.is_engaged(prepared.id)
    assert runner.handle.terminated

    runtime.shutdown()
    core.close()


def test_grace_after_promotion_is_a_noop():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-grace-late")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.AUTHENTICATED,
            'debug1: Authenticated to example.test using "publickey".',
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    readiness.fire_grace(prepared.id)
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING

    runtime.shutdown()
    core.close()


def test_late_success_after_grace_promotes_still_starting_session():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-late-ok")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    readiness.fire_grace(prepared.id)
    assert runtime.get_session(prepared.id).state is SessionState.STARTING

    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.AUTHENTICATED,
            'debug1: Authenticated to example.test using "publickey".',
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING

    runtime.shutdown()
    core.close()


def test_late_failure_after_grace_fails_still_starting_session():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-late-fail")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    states: list = []
    runtime.subscribe_events(
        lambda event: states.append(getattr(event.payload, "state", None))
    )

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    readiness.fire_grace(prepared.id)
    assert runtime.get_session(prepared.id).state is SessionState.STARTING

    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.FAILED,
            "alice@example.test: Connection closed by 127.0.0.1.",
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.FAILED
    assert SessionState.RUNNING not in states
    assert readiness.finished == [prepared.id]

    runtime.shutdown()
    core.close()


def test_late_diagnostics_after_pty_fallback_promotion_are_idempotent():
    """Once the PTY fallback promotes a session, a late decisive marker must
    neither promote again nor regress RUNNING to FAILED, and the authenticated
    callback fires exactly once."""
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-late-pty")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    runtime.enable_connection_evidence_gate()
    authenticated: list = []
    runtime.set_authenticated_callback(lambda sid: authenticated.append(sid))

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    runner.emit(b"\r\n\x1b[32malice@host\x1b[0m:\x1b[34m~\x1b[0m$ ")
    readiness.fire_grace(prepared.id)
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    assert authenticated == [prepared.id]

    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.AUTHENTICATED,
            'debug1: Authenticated to host ([::1]:22) using "publickey".',
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    assert authenticated == [prepared.id]
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.FAILED,
            "alice@host: Connection closed by 127.0.0.1.",
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    assert authenticated == [prepared.id]

    runtime.shutdown()
    core.close()


def test_close_while_diagnostics_pending_finishes_lease():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-close-pending")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    assert runtime.get_session(prepared.id).state is SessionState.STARTING

    runtime.close_session(CloseSessionRequest(session_id=prepared.id))
    assert readiness.finished == [prepared.id]
    # A late verdict after close must not resurrect the session.
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.AUTHENTICATED,
            'debug1: Authenticated to example.test using "publickey".',
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.CLOSING

    runtime.shutdown()
    core.close()


def test_exit_before_authentication_with_failure_evidence_fails_and_finishes_lease():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-exit-fail")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    states: list = []
    runtime.subscribe_events(
        lambda event: states.append(getattr(event.payload, "state", None))
    )

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    runner.emit(b"alice@example.test: Permission denied (publickey).\r\n")
    assert runner.handle is not None
    runner.handle.exit(SessionExitInfo(exit_code=255, reason="process_exit"))
    runner.handle._on_eof()
    assert SessionState.RUNNING not in states
    assert SessionState.FAILED in states
    assert readiness.finished == [prepared.id]

    runtime.shutdown()
    core.close()


def test_success_delivered_twice_promotes_and_notifies_exactly_once():
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-twice")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    authenticated: list = []
    runtime.set_authenticated_callback(lambda sid: authenticated.append(sid))
    running_events: list = []
    runtime.subscribe_events(
        lambda event: running_events.append(
            getattr(event.payload, "state", None)
        )
    )

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    marker = SshDiagnosticResult(
        SshDiagnosticState.AUTHENTICATED,
        'debug1: Authenticated to example.test using "publickey".',
    )
    readiness.deliver(prepared.id, marker)
    readiness.deliver(prepared.id, marker)
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING
    assert authenticated == [prepared.id]
    assert running_events.count(SessionState.RUNNING) == 1

    runtime.shutdown()
    core.close()


def test_exit_on_forward_failure_after_running_sets_session_failure():
    """ExitOnForwardFailure after auth must not leave failure=None.

    OpenSSH authenticates, promotes to RUNNING, then dies with 255 when a
    LocalForward/RemoteForward cannot be set up. The PTY still has the
    diagnostic; the session summary must carry it for the reconnect banner.
    """
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-fwd-fail")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    states: list = []
    runtime.subscribe_events(
        lambda event: states.append(getattr(event.payload, "state", None))
    )

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.AUTHENTICATED,
            'debug1: Authenticated to example.test using "publickey".',
        ),
    )
    assert runtime.get_session(prepared.id).state is SessionState.RUNNING

    runner.emit(
        b"Error: remote port forwarding failed for listen port 2222.\r\n"
    )
    assert runner.handle is not None
    runner.handle.exit(SessionExitInfo(exit_code=255, reason="process_exit"))
    runner.handle._on_eof()

    assert SessionState.FAILED in states
    closed = runtime.get_session(prepared.id)
    assert closed.state is SessionState.CLOSED
    assert closed.exit_info is not None
    assert closed.exit_info.exit_code == 255
    assert closed.failure is not None
    assert closed.failure.code is SessionFailureCode.SSH_DIAGNOSTIC
    assert closed.failure.error_code is ErrorCode.SESSION_STARTUP_FAILED
    assert "port forwarding failed" in closed.failure.diagnostic

    runtime.shutdown()
    core.close()


def test_the_reason_still_in_the_log_when_ssh_ends_is_the_failure():
    """The log is read by another thread, which may be behind."""
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-behind")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    readiness.deliver(prepared.id, SshDiagnosticResult(
        SshDiagnosticState.AUTHENTICATED, "debug1: Authenticated to example.test"))
    reason = "bind [127.0.0.1]:8080: Address already in use"
    readiness.unread = SshDiagnosticResult(SshDiagnosticState.FAILED, reason)
    runner.handle.exit(SessionExitInfo(exit_code=255, reason="process_exit"))
    runner.handle._on_eof()

    failure = runtime.get_session(prepared.id).failure
    assert (failure.code, failure.diagnostic) == (SessionFailureCode.SSH_DIAGNOSTIC, reason)
    runtime.shutdown()
    core.close()


def test_nonzero_exit_from_running_without_failure_evidence_stays_clean():
    """A non-zero shell exit after a live session must not invent a failure."""
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-shell-exit")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    states: list = []
    runtime.subscribe_events(
        lambda event: states.append(getattr(event.payload, "state", None))
    )

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.AUTHENTICATED,
            'debug1: Authenticated to example.test using "publickey".',
        ),
    )
    runner.emit(b"alice@host:~$ \r\n")
    assert runner.handle is not None
    runner.handle.exit(SessionExitInfo(exit_code=17, reason="process_exit"))
    runner.handle._on_eof()

    assert SessionState.FAILED not in states
    closed = runtime.get_session(prepared.id)
    assert closed.state is SessionState.CLOSED
    assert closed.failure is None
    assert closed.exit_info.exit_code == 17

    runtime.shutdown()
    core.close()


def test_exit_255_from_running_with_empty_pty_still_sets_failure():
    """ExitOnForwardFailure can leave an empty PTY (LogLevel QUIET / mux).

    Still classify exit 255 so the UI does not fall back to Connection lost.
    """
    repo = make_test_repository()
    core = ConnectionApplicationService(repo, client_name="diag-silent-255")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)

    prepared = _prepared(core, runtime)
    runtime.start_session(prepared.id)
    assert runner.started.wait(60)
    readiness.deliver(
        prepared.id,
        SshDiagnosticResult(
            SshDiagnosticState.AUTHENTICATED,
            'debug1: Authenticated to example.test using "publickey".',
        ),
    )
    assert runner.handle is not None
    runner.handle.exit(SessionExitInfo(exit_code=255, reason="process_exit"))
    runner.handle._on_eof()

    closed = runtime.get_session(prepared.id)
    assert closed.state is SessionState.CLOSED
    assert closed.failure is not None
    assert closed.failure.code is SessionFailureCode.SSH_EXITED
    assert dict(closed.failure.parameters) == {"status": 255}
    assert closed.failure.diagnostic == ""

    runtime.shutdown()
    core.close()


def _exit_from_starting(protocol, output, exit_code):
    """Run a session with *protocol* that exits from STARTING."""
    repo = make_test_repository()
    repo.get_record("demo").protocol = protocol
    core = ConnectionApplicationService(repo, client_name=f"exit-{protocol}")
    runner = _EvidenceTerminalRunner()
    runtime = SessionRuntime(core, runner=runner)
    runtime.enable_connection_evidence_gate()
    try:
        prepared = _prepared(core, runtime)
        runtime.start_session(prepared.id)
        assert runner.started.wait(60)
        if output:
            runner.emit(output)
        runner.handle.exit(SessionExitInfo(exit_code=exit_code, reason="process_exit"))
        runner.handle._on_eof()
        return runtime.get_session(prepared.id).failure
    finally:
        runtime.shutdown()
        core.close()


def test_a_refused_telnet_connection_is_not_an_ssh_failure():
    """``Unable to connect to remote host:`` is telnet's own refusal. The
    OpenSSH-shaped classifier still recognises it, but the banner must not
    call a telnet tab "The SSH session"."""
    failure = _exit_from_starting(
        "telnet",
        b"Trying 192.0.2.1...\r\n"
        b"telnet: Unable to connect to remote host: Connection refused\r\n",
        1,
    )

    assert failure is not None
    assert failure.code is SessionFailureCode.PROCESS_FAILED
    assert "connection refused" in failure.diagnostic.lower()


def test_a_silent_non_zero_plugin_exit_is_not_incomplete_authentication():
    failure = _exit_from_starting("serial", b"", 1)

    assert failure is not None
    assert failure.code is SessionFailureCode.PROCESS_EXITED
    assert dict(failure.parameters) == {"status": 1}


def test_a_silent_non_zero_ssh_exit_keeps_its_ssh_reason():
    failure = _exit_from_starting("ssh", b"", 1)

    assert failure is not None
    assert failure.code is SessionFailureCode.AUTH_INCOMPLETE


def test_a_plugin_session_exiting_255_while_running_is_not_an_ssh_exit():
    repo = make_test_repository()
    repo.get_record("demo").protocol = "mosh"
    core = ConnectionApplicationService(repo, client_name="exit-mosh-running")
    runner = _EvidenceTerminalRunner()
    readiness = _FakeReadiness(engaged=True)
    runtime = SessionRuntime(core, runner=runner, readiness_manager=readiness)
    try:
        prepared = _prepared(core, runtime)
        runtime.start_session(prepared.id)
        assert runner.started.wait(60)
        readiness.deliver(
            prepared.id,
            SshDiagnosticResult(
                SshDiagnosticState.AUTHENTICATED,
                'debug1: Authenticated to example.test using "publickey".',
            ),
        )
        runner.handle.exit(SessionExitInfo(exit_code=255, reason="process_exit"))
        runner.handle._on_eof()
        failure = runtime.get_session(prepared.id).failure
    finally:
        runtime.shutdown()
        core.close()

    assert failure is not None
    assert failure.code is SessionFailureCode.PROCESS_EXITED
    assert dict(failure.parameters) == {"status": 255}
