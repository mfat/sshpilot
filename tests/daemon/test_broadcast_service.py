"""Focused daemon-owned broadcast lifecycle and composition tests."""

from __future__ import annotations

import threading
import time

import pytest

from sshpilot.daemon import broadcast_service as broadcast_module

from sshpilot.api.models.broadcast import (
    BroadcastCommandRequest,
    BroadcastExecutionPolicy,
    HostCommandState,
)
from sshpilot.api.models.interactions import ExecutionInteractionMode
from sshpilot.api.models.common import ClientId, ConnectionId
from sshpilot.api.models.operations import (
    OperationId,
    OperationKind,
    OperationState,
    OperationSummary,
)
from sshpilot.api.models.common import utc_now
from sshpilot.daemon.broadcast_service import BroadcastCommandService
from sshpilot.daemon.operation_runtime import OperationRuntime
from tests.waiting import wait_until


@pytest.fixture(autouse=True)
def _masters_available(monkeypatch):
    """These tests pin the launch itself; the one-login path has its own."""
    monkeypatch.setattr(broadcast_module, "multiplexing_available", lambda: True)


class LaunchProvider:
    def __init__(self):
        self.calls = []

    def prepare_remote_command_launch(
        self, connection_id, command, *, interaction_policy, require_master=False,
        background=False, login_check="", login_log="",
    ):
        self.background = background
        self.calls.append((connection_id, command, interaction_policy, require_master))
        # Note the shape: the target is argv[-2] and the remote command is
        # argv[-1], which is why the broker cannot derive identity from argv.
        return (("ssh", str(connection_id), command), {"BASE": "1"})

    def remote_identity(self, connection_id):
        return (f"{connection_id}.example.test", "alice", 2222)


class Broker:
    def __init__(self):
        self.calls = []
        self.interaction_modes = []
        self.identities = []
        self.cancelled = []
        self.authenticated = []

    def prepare_operation_launch(
        self,
        argv,
        environment,
        *,
        scope_id,
        connection_id,
        hostname="",
        username="",
        port=22,
        interaction_mode=ExecutionInteractionMode.INTERACTIVE,
    ):
        self.identities.append((hostname, username, port))
        self.interaction_modes.append(interaction_mode)
        self.calls.append((scope_id, connection_id, tuple(argv), dict(environment)))
        return tuple(argv), {**environment, "BROKER": str(connection_id)}

    def mark_authenticated(self, scope_id):
        # Order matters: cancel_session destroys the askpass context and drops
        # anything the user asked to remember.
        assert scope_id not in self.cancelled
        self.authenticated.append(scope_id)

    def cancel_session(self, scope_id):
        self.cancelled.append(scope_id)


class Runner:
    def __init__(self, delays=None, exits=None):
        self.delays = delays or {}
        self.exits = exits or {}
        self.inputs = []
        self.active = 0
        self.maximum = 0
        self.lock = threading.Lock()

    def run(
        self,
        argv,
        environment,
        policy,
        *,
        cancel_event,
        on_process,
        on_output,
        input_data=None,
    ):
        connection_id = argv[1]
        if input_data is not None:
            self.inputs.append(bytes(input_data))
        with self.lock:
            self.active += 1
            self.maximum = max(self.maximum, self.active)
        try:
            deadline = time.monotonic() + self.delays.get(connection_id, 0)
            while time.monotonic() < deadline:
                if cancel_event.is_set():
                    from sshpilot.daemon.operation_runtime import OperationCancelled
                    raise OperationCancelled()
                time.sleep(0.002)
            on_output("stdout", f"out:{connection_id}")
            code = self.exits.get(connection_id, 0)
            return code, f"out:{connection_id}", "err" if code else "", False, False
        finally:
            with self.lock:
                self.active -= 1


def wait_terminal(service, started, owner):
    def _finished():
        summary = service.get(started.operation.operation_id, client_id=owner)
        return summary if summary.operation.state in {
            OperationState.SUCCEEDED,
            OperationState.FAILED,
            OperationState.CANCELLED,
        } else None

    return wait_until(_finished, "broadcast did not finish")


def test_broker_wraps_every_target_and_results_remain_in_request_order():
    runtime = OperationRuntime()
    launch = LaunchProvider()
    broker = Broker()
    runner = Runner(delays={"slow": 0.04, "fast": 0.001})
    service = BroadcastCommandService(runtime, launch, interaction_broker=broker, runner=runner)
    owner = ClientId("client-owner")
    started = service.start(
        BroadcastCommandRequest((ConnectionId("slow"), ConnectionId("fast")), "hostname"),
        owner_client_id=owner,
    )
    result = wait_terminal(service, started, owner)
    assert result.operation.state is OperationState.SUCCEEDED
    assert tuple(item.connection_id for item in result.targets) == ("slow", "fast")
    assert all(item.state is HostCommandState.SUCCEEDED for item in result.targets)
    assert {call[1] for call in broker.calls} == {"slow", "fast"}
    assert all(call[0] == started.operation.operation_id for call in broker.calls)
    assert broker.interaction_modes == [
        ExecutionInteractionMode.INTERACTIVE,
        ExecutionInteractionMode.INTERACTIVE,
    ]
    assert broker.cancelled == [started.operation.operation_id]
    runtime.shutdown()


def test_autofill_only_broadcast_policy_reaches_interaction_broker():
    runtime = OperationRuntime()
    broker = Broker()
    service = BroadcastCommandService(
        runtime, LaunchProvider(), interaction_broker=broker, runner=Runner()
    )
    owner = ClientId("client-owner")
    started = service.start(
        BroadcastCommandRequest(
            (ConnectionId("demo"),),
            "true",
            BroadcastExecutionPolicy(
                interaction_mode=ExecutionInteractionMode.AUTOFILL_ONLY
            ),
        ),
        owner_client_id=owner,
    )
    wait_terminal(service, started, owner)
    assert broker.interaction_modes == [ExecutionInteractionMode.AUTOFILL_ONLY]
    runtime.shutdown()


def _run_policy(service_owner_runner, policy):
    runtime, owner, runner = service_owner_runner
    launch = LaunchProvider()
    service = BroadcastCommandService(
        runtime, launch, interaction_broker=Broker(), runner=runner
    )
    started = service.start(
        BroadcastCommandRequest((ConnectionId("demo"),), "true", policy),
        owner_client_id=owner,
    )
    wait_terminal(service, started, owner)
    runtime.shutdown()
    return launch


def _broadcast_runner():
    return OperationRuntime(), ClientId("client-owner"), Runner()


def test_require_master_policy_reaches_the_launch_provider():
    launch = _run_policy(_broadcast_runner(), BroadcastExecutionPolicy(require_master=True))

    assert launch.calls == [("demo", "true", "broker", True)]


@pytest.mark.parametrize(
    "mode, skipped",
    [
        (ExecutionInteractionMode.AUTOFILL_ONLY, True),
        (ExecutionInteractionMode.INTERACTIVE, False),
    ],
)
def test_only_background_probes_leave_security_keys_out(mode, skipped):
    launch = _run_policy(
        _broadcast_runner(),
        BroadcastExecutionPolicy(require_master=True, interaction_mode=mode),
    )

    assert launch.background is skipped


def test_default_policy_sends_no_master_flag():
    launch = _run_policy(_broadcast_runner(), BroadcastExecutionPolicy())

    assert launch.calls == [("demo", "true", "broker", False)]


def test_concurrency_is_bounded_and_nonzero_exit_fails_parent():
    runtime = OperationRuntime()
    runner = Runner(delays={str(i): 0.01 for i in range(6)}, exits={"3": 7})
    service = BroadcastCommandService(
        runtime, LaunchProvider(), interaction_broker=Broker(), runner=runner
    )
    owner = ClientId("client-owner")
    request = BroadcastCommandRequest(
        tuple(ConnectionId(str(i)) for i in range(6)),
        "false",
        BroadcastExecutionPolicy(concurrency_limit=2),
    )
    result = wait_terminal(service, service.start(request, owner_client_id=owner), owner)
    assert runner.maximum <= 2
    assert result.operation.state is OperationState.FAILED
    assert result.targets[3].exit_code == 7
    runtime.shutdown()


def test_daemon_broadcast_passes_protected_command_input_to_runner():
    runtime = OperationRuntime()
    runner = Runner()
    service = BroadcastCommandService(
        runtime, LaunchProvider(), interaction_broker=Broker(), runner=runner
    )
    owner = ClientId("client-owner")
    request = BroadcastCommandRequest((ConnectionId("demo"),), "sudo true")
    started = service.start(
        request,
        owner_client_id=owner,
        input_data=bytearray(b"password\n"),
    )
    result = wait_terminal(service, started, owner)
    assert result.operation.state is OperationState.SUCCEEDED
    assert runner.inputs == [b"password\n"]
    runtime.shutdown()


def test_daemon_broadcast_publishes_incremental_output():
    runtime = OperationRuntime()
    output = []
    service = BroadcastCommandService(
        runtime,
        LaunchProvider(),
        interaction_broker=Broker(),
        runner=Runner(),
        output_publisher=lambda *event: output.append(event),
    )
    owner = ClientId("client-owner")
    started = service.start(
        BroadcastCommandRequest((ConnectionId("demo"),), "docker logs -f"),
        owner_client_id=owner,
    )
    wait_terminal(service, started, owner)
    assert output == [(started.operation.operation_id, ConnectionId("demo"), "stdout", "out:demo")]
    runtime.shutdown()


def test_terminal_result_retention_is_bounded():
    runtime = OperationRuntime(terminal_retention=1)
    service = BroadcastCommandService(
        runtime,
        LaunchProvider(),
        interaction_broker=Broker(),
        runner=Runner(),
        terminal_retention=1,
    )
    owner = ClientId("client-owner")
    first = service.start(
        BroadcastCommandRequest((ConnectionId("one"),), "true"), owner_client_id=owner
    )
    wait_terminal(service, first, owner)
    second = service.start(
        BroadcastCommandRequest((ConnectionId("two"),), "true"), owner_client_id=owner
    )
    wait_terminal(service, second, owner)
    assert first.operation.operation_id not in service._targets
    assert first.operation.operation_id not in service._cancels
    runtime.shutdown()


def test_real_server_capabilities_survive_refresh_and_client_can_start(tmp_path):
    """Handshake and system.get_capabilities must agree for production clients."""
    from sshpilot.api import DaemonClient
    from sshpilot.api.capabilities import Capability
    from sshpilot.daemon import DaemonServer
    from tests.helpers.fake_connection_repository import make_test_connection_service

    socket_path = tmp_path / "daemon.sock"
    launch_provider = LaunchProvider()
    server = DaemonServer(
        lambda: make_test_connection_service(launch_provider=launch_provider),
        socket_path=socket_path,
    )
    server.start_in_thread()
    client = DaemonClient(socket_path=socket_path)
    try:
        capabilities = client.get_capabilities()
        assert Capability.BROADCAST_READ in capabilities.supported
        assert Capability.BROADCAST_WRITE in capabilities.supported
        assert Capability.BROADCAST_EVENTS in capabilities.supported
        started = client.start_broadcast_command(
            BroadcastCommandRequest((ConnectionId("demo"),), "true")
        )
        assert started.operation.kind.value == "broadcast_command"
    finally:
        client.close()
        server.shutdown()
        assert server.wait_stopped()


def test_cancel_rpc_only_signals_and_workers_finish_cancellation():
    runtime = OperationRuntime()
    stop = threading.Event()

    class HeldRunner(Runner):
        """Runs until cancelled, and then until the test lets it stop."""

        def run(self, argv, *args, cancel_event, **kwargs):
            from sshpilot.daemon.operation_runtime import OperationCancelled

            with self.lock:
                self.active += 1
                self.maximum = max(self.maximum, self.active)
            try:
                cancel_event.wait(60)
                stop.wait(60)
                raise OperationCancelled()
            finally:
                with self.lock:
                    self.active -= 1

    runner = HeldRunner()
    service = BroadcastCommandService(
        runtime, LaunchProvider(), interaction_broker=Broker(), runner=runner
    )
    owner = ClientId("client-owner")
    started = service.start(
        BroadcastCommandRequest(
            (ConnectionId("0"), ConnectionId("1"), ConnectionId("2")),
            "sleep",
            BroadcastExecutionPolicy(concurrency_limit=2),
        ),
        owner_client_id=owner,
    )
    for _ in range(6000):
        if runner.maximum == 2:
            break
        time.sleep(0.005)
    service.cancel(started.operation.operation_id, client_id=owner)
    # It came back with both workers still running: it did not wait for them.
    assert runner.active == 2
    stop.set()
    result = wait_terminal(service, started, owner)
    assert result.operation.state is OperationState.CANCELLED
    assert all(item.state is HostCommandState.CANCELLED for item in result.targets)
    runtime.shutdown()


class QueuedRuntime:
    """Operation runtime double whose worker has not entered its body."""

    def __init__(self):
        self.summary = None

    def start_operation(self, kind, body, *, owner_client_id, message):
        self.summary = OperationSummary(
            operation_id=OperationId("operation-queued"),
            kind=kind,
            state=OperationState.QUEUED,
            message=message,
            created_at=utc_now(),
            owner_client_id=owner_client_id,
        )
        return self.summary

    def get_operation(self, operation_id):
        assert operation_id == self.summary.operation_id
        return self.summary

    def cancel_operation(self, operation_id):
        assert operation_id == self.summary.operation_id
        self.summary = OperationSummary(
            operation_id=self.summary.operation_id,
            kind=OperationKind.BROADCAST_COMMAND,
            state=OperationState.CANCELLED,
            message="cancelled",
            created_at=self.summary.created_at,
            finished_at=utc_now(),
            owner_client_id=self.summary.owner_client_id,
        )
        return self.summary


def test_cancel_before_operation_body_finalizes_pending_targets_and_retention():
    runtime = QueuedRuntime()
    service = BroadcastCommandService(
        runtime, LaunchProvider(), interaction_broker=Broker(), runner=Runner()
    )
    owner = ClientId("client-owner")
    started = service.start(
        BroadcastCommandRequest((ConnectionId("one"), ConnectionId("two")), "true"),
        owner_client_id=owner,
    )
    cancelled = service.cancel(started.operation.operation_id, client_id=owner)
    assert cancelled.operation.state is OperationState.CANCELLED
    assert all(target.state is HostCommandState.CANCELLED for target in cancelled.targets)
    assert started.operation.operation_id in service._terminal_records


def test_the_broker_is_given_the_connection_identity_not_the_nickname():
    """A prompt reads "unknown@host" and misses the keyring without this.

    The connection id is a nickname, and a remote-command argv ends with the
    command rather than the target, so neither the id nor the broker's argv
    fallback yields the account the secret was stored under.
    """

    provider = LaunchProvider()
    broker = Broker()
    runtime = OperationRuntime()
    service = BroadcastCommandService(
        runtime, provider, interaction_broker=broker, runner=Runner()
    )
    owner = ClientId("client-1")

    started = service.start(
        BroadcastCommandRequest((ConnectionId("demo"),), "uptime"),
        owner_client_id=owner,
    )
    wait_terminal(service, started, owner)

    assert broker.identities == [("demo.example.test", "alice", 2222)]


def test_an_unresolvable_identity_falls_back_without_failing_the_command():
    class Bare(LaunchProvider):
        remote_identity = None

    provider = Bare()
    broker = Broker()
    runtime = OperationRuntime()
    service = BroadcastCommandService(
        runtime, provider, interaction_broker=broker, runner=Runner()
    )
    owner = ClientId("client-1")

    started = service.start(
        BroadcastCommandRequest((ConnectionId("demo"),), "uptime"),
        owner_client_id=owner,
    )
    result = wait_terminal(service, started, owner)

    assert result.targets[0].state is HostCommandState.SUCCEEDED
    assert broker.identities == [("demo", "", 22)]


def test_a_remembered_password_is_committed_after_a_successful_run():
    """cancel_session drops pending secrets, so this must happen first."""

    provider = LaunchProvider()
    broker = Broker()
    runtime = OperationRuntime()
    service = BroadcastCommandService(
        runtime, provider, interaction_broker=broker, runner=Runner()
    )
    owner = ClientId("client-1")

    started = service.start(
        BroadcastCommandRequest((ConnectionId("demo"),), "uptime"),
        owner_client_id=owner,
    )
    result = wait_terminal(service, started, owner)

    assert result.targets[0].state is HostCommandState.SUCCEEDED
    assert broker.authenticated == [started.operation.operation_id]
    assert broker.cancelled == [started.operation.operation_id]


def test_nothing_is_remembered_when_every_target_failed():
    """A wrong password must not be saved."""

    provider = LaunchProvider()
    broker = Broker()
    runtime = OperationRuntime()
    service = BroadcastCommandService(
        runtime,
        provider,
        interaction_broker=broker,
        runner=Runner(exits={"demo": 255}),
    )
    owner = ClientId("client-1")

    started = service.start(
        BroadcastCommandRequest((ConnectionId("demo"),), "uptime"),
        owner_client_id=owner,
    )
    result = wait_terminal(service, started, owner)

    assert result.targets[0].state is HostCommandState.FAILED
    assert broker.authenticated == []
    assert broker.cancelled == [started.operation.operation_id]


class ReportingRunner(Runner):
    """A runner that reports its child, as the real select-loop runner does."""

    def __init__(self, process):
        super().__init__()
        self._process = process

    def run(self, argv, environment, policy, *, cancel_event, on_process, on_output, input_data=None):
        on_process(self._process)
        try:
            return super().run(
                argv,
                environment,
                policy,
                cancel_event=cancel_event,
                on_process=lambda _process: None,
                on_output=on_output,
                input_data=input_data,
            )
        finally:
            on_process(None)


def test_broadcast_children_reach_the_process_registry(monkeypatch):
    """Broadcast never recorded its children, and Host Info and exec-mode
    backup inherited that: nothing described those orphans after a daemon was
    killed. Ownership now belongs to the launch scope."""

    recorded = []
    monkeypatch.setattr(
        "sshpilot.daemon.ssh_launch.record_owned_process_or_abandon",
        lambda process, **kwargs: recorded.append(kwargs.get("kind")),
    )

    class FakeProcess:
        pid = 31337

        def poll(self):
            return 0

    runtime = OperationRuntime()
    service = BroadcastCommandService(
        runtime,
        LaunchProvider(),
        interaction_broker=Broker(),
        runner=ReportingRunner(FakeProcess()),
    )
    owner = ClientId("client-owner")
    started = service.start(
        BroadcastCommandRequest((ConnectionId("demo"),), "true", BroadcastExecutionPolicy()),
        owner_client_id=owner,
    )
    wait_terminal(service, started, owner)
    assert recorded == ["helper"]
    runtime.shutdown()


def test_without_masters_a_probe_rides_one_kept_login(monkeypatch):
    """Where OpenSSH cannot share a login the service keeps one open itself."""
    monkeypatch.setattr(broadcast_module, "multiplexing_available", lambda: False)
    runtime, owner, runner = _broadcast_runner()
    launch = LaunchProvider()
    service = BroadcastCommandService(
        runtime, launch, interaction_broker=Broker(), runner=runner
    )
    asked = []

    def run(key, identity, command, policy, *, cancel_event, background, open_process):
        asked.append((key, identity, command, background))
        return 0, "answer", "", False, False

    monkeypatch.setattr(service._channels, "run", run)
    started = service.start(
        BroadcastCommandRequest(
            (ConnectionId("demo"),), "probe",
            BroadcastExecutionPolicy(
                require_master=True,
                interaction_mode=ExecutionInteractionMode.AUTOFILL_ONLY,
            ),
        ),
        owner_client_id=owner,
    )
    result = wait_terminal(service, started, owner)
    assert result.targets[0].stdout == "answer"
    assert asked == [("demo", ("demo.example.test", "alice", 2222), "probe", True)]
    assert launch.calls == [], "nothing is launched while the login is open"

    # Ordinary commands and ones with input never use it.
    started = service.start(
        BroadcastCommandRequest((ConnectionId("demo"),), "true"), owner_client_id=owner
    )
    wait_terminal(service, started, owner)
    assert len(asked) == 1 and len(launch.calls) == 1

    # A slow one logs in by itself: the others would wait for their turn.
    started = service.start(
        BroadcastCommandRequest(
            (ConnectionId("demo"),), "prune",
            BroadcastExecutionPolicy(require_master=True, slow=True)),
        owner_client_id=owner,
    )
    wait_terminal(service, started, owner)
    assert len(asked) == 1 and len(launch.calls) == 2
    runtime.shutdown()


@pytest.mark.parametrize(
    "policy, stdout, stderr, truncated",
    [
        (dict(output_limit_bytes=3), "out", "", True),
        (dict(output_limit_bytes=5), "out", "er", True),
        (dict(capture_stdout=False), "", "error text", False),
        (dict(capture_stderr=False), "out", "", False),
    ],
)
def test_a_kept_login_keeps_what_the_output_policy_allows(
    monkeypatch, policy, stdout, stderr, truncated
):
    monkeypatch.setattr(broadcast_module, "multiplexing_available", lambda: False)
    runtime, owner, runner = _broadcast_runner()
    published = []
    service = BroadcastCommandService(
        runtime, LaunchProvider(), interaction_broker=Broker(), runner=runner,
        output_publisher=lambda _op, _cid, stream, text: published.append((stream, text)),
    )
    monkeypatch.setattr(
        service._channels, "run",
        lambda *args, **kwargs: (0, "out", "error text", False, False),
    )
    started = service.start(
        BroadcastCommandRequest(
            (ConnectionId("demo"),), "probe",
            BroadcastExecutionPolicy(require_master=True, **policy),
        ),
        owner_client_id=owner,
    )
    target = wait_terminal(service, started, owner).targets[0]
    assert (target.stdout, target.stderr, target.truncated) == (stdout, stderr, truncated)
    assert published == [
        (stream, text) for stream, text in (("stdout", stdout), ("stderr", stderr)) if text
    ]
    runtime.shutdown()
