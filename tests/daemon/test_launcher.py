import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from sshpilot.core.connection_application_service import ConnectionApplicationService
from sshpilot.api import (
    Capability,
    ErrorCode,
    SshPilotError,
)
from sshpilot.daemon import DaemonServer
from sshpilot.daemon.launcher import (
    DaemonLaunchError,
    DaemonLauncher,
    DaemonStartupFailure,
)


def _stop_owned_daemon(result, *, socket_path=None):
    result.client.close()
    handle = result.process
    if handle is not None and handle.process.poll() is None:
        handle.process.terminate()
        try:
            handle.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            handle.process.kill()
            handle.process.wait(timeout=3)
        deadline = time.monotonic() + 60
        while handle.process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
    if socket_path is not None:
        deadline = time.monotonic() + 60
        while Path(socket_path).exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        # Last resort: unlink a leftover socket after the process is gone.
        if Path(socket_path).exists() and (handle is None or handle.process.poll() is not None):
            try:
                Path(socket_path).unlink()
            except OSError:
                pass


def test_existing_compatible_daemon_is_reused_without_launch(daemon_factory):
    server, _manager = daemon_factory()

    def _forbidden_popen(*_args, **_kwargs):
        raise AssertionError("an existing daemon must not launch another process")

    launcher = DaemonLauncher(
        socket_path=server.socket_path,
        popen=_forbidden_popen,
    )
    result = launcher.connect_or_start()
    try:
        assert result.process is None
        assert result.client.list_connections()[0].nickname == "demo"
    finally:
        result.client.close()


def test_launcher_keeps_request_timeout_separate_from_probe(daemon_factory):
    """Probe budget is for connect only; RPCs must keep DEFAULT_REQUEST_TIMEOUT.

    Regression: wiring probe_timeout (0.25s) into DaemonClient.timeout made
    sftp.list (and other slow methods) report false transport_timeout.
    """
    from sshpilot.api.daemon_client import DEFAULT_REQUEST_TIMEOUT

    server, _manager = daemon_factory()

    launcher = DaemonLauncher(
        socket_path=server.socket_path,
        probe_timeout=0.25,
        popen=lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("must reuse existing daemon")
        ),
    )
    result = launcher.connect_or_start()
    try:
        assert result.client._timeout == DEFAULT_REQUEST_TIMEOUT
        assert result.client._connect_timeout == 0.25
        assert result.client.list_connections()[0].nickname == "demo"
    finally:
        result.client.close()


def test_real_on_demand_process_is_ready_via_handshake_and_owned(tmp_path):
    probe = subprocess.run(
        [sys.executable, "-c", "import gi"],
        capture_output=True,
        check=False,
    )
    if probe.returncode:
        pytest.skip("production daemon dependencies unavailable to subprocess")
    socket_path = tmp_path / "runtime" / "sshpilotd.sock"
    environment = dict(os.environ)
    environment.update(
        {
            "HOME": str(tmp_path / "home"),
            "XDG_RUNTIME_DIR": str(tmp_path / "xdg-runtime"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
        }
    )
    for key in ("XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "HOME"):
        Path(environment[key]).mkdir(parents=True, exist_ok=True)
    launcher = DaemonLauncher(
        socket_path=socket_path,
        startup_timeout=60,
        environment=environment,
    )

    result = launcher.connect_or_start()
    try:
        assert result.process is not None
        assert result.process.started_by_frontend is True
        assert result.process.command[:3] == (
            launcher.executable,
            "-m",
            "sshpilot.daemon",
        )
        assert result.client.get_capabilities().supported == frozenset(
            {
                Capability.CONNECTIONS_READ,
                Capability.CONNECTIONS_EVENTS,
                Capability.CONNECTIONS_WRITE,
                Capability.CONNECTIONS_CONFIG_READ,
                Capability.CONNECTIONS_CONFIG_WRITE,
                Capability.OPERATION_MODE,
                Capability.CONNECTIONS_SECRETS_WRITE,
                Capability.CONNECTIONS_SECRETS_STATUS_READ,
                Capability.CONNECTIONS_SECRETS_REVEAL,
                Capability.CONNECTIONS_METADATA_WRITE,
                Capability.CONNECTIONS_GROUPS,
                Capability.CONNECTIONS_SPLIT,
                Capability.SESSIONS_READ,
                Capability.SESSIONS_WRITE,
                Capability.SESSIONS_COMMAND,
                Capability.SESSIONS_EVENTS,
                Capability.TERMINAL_OUTPUT,
                Capability.TERMINAL_INPUT,
                Capability.TERMINAL_RESIZE,
                Capability.TERMINAL_REPLAY,
                Capability.TERMINAL_FLOW_CONTROL,
                Capability.EXTERNAL_TERMINAL_LAUNCH,
                Capability.BROADCAST_READ,
                    Capability.BROADCAST_WRITE,
                    Capability.BROADCAST_EVENTS,
                    Capability.HOST_INFO_READ,
                    Capability.PLUGIN_SETTINGS_READ,
                    Capability.PLUGIN_SETTINGS_WRITE,
                Capability.INTERACTIONS_READ,
                Capability.INTERACTIONS_RESPOND,
                Capability.INTERACTIONS_EVENTS,
                Capability.INTERACTIONS_HOST_KEY,
                Capability.INTERACTIONS_PASSWORD,
                Capability.INTERACTIONS_PASSPHRASE,
                Capability.INTERACTIONS_SESSION_SECRETS,
                Capability.LOGIN_PROFILES_READ,
                Capability.LOGIN_PROFILES_WRITE,
                Capability.SFTP_READ,
                Capability.SFTP_WRITE,
                Capability.SFTP_EVENTS,
                Capability.SFTP_METADATA,
                Capability.SFTP_MUTATE,
                Capability.SFTP_PRIVILEGED_FILE,
                Capability.OPERATIONS_READ,
                Capability.OPERATIONS_CONTROL,
                Capability.TRANSFERS_READ,
                Capability.TRANSFERS_WRITE,
                Capability.TRANSFERS_EVENTS,
                Capability.TRANSFERS_UPLOAD,
                Capability.TRANSFERS_DOWNLOAD,
                Capability.TRANSFERS_BATCH,
                Capability.TRANSFERS_SCP,
                Capability.FORWARDS_READ,
                Capability.FORWARDS_WRITE,
                Capability.FORWARDS_EVENTS,
                Capability.FORWARDS_LOCAL,
                Capability.FORWARDS_REMOTE,
                Capability.FORWARDS_DYNAMIC,
                Capability.KNOWN_HOSTS_READ,
                Capability.KNOWN_HOSTS_WRITE,
                Capability.KEYS_READ,
                Capability.KEYS_WRITE,
                Capability.SSH_OVERRIDES_READ,
                Capability.SSH_OVERRIDES_WRITE,
                Capability.SECRETS_READ,
                Capability.SECRETS_WRITE,
                Capability.SECRETS_OPERATE,
                Capability.SECRETS_TRANSFER,
                Capability.IDENTITY_READ,
                Capability.IDENTITY_WRITE,
                Capability.IDENTITY_OPERATE,
                Capability.DAEMON_STATUS,
                Capability.DAEMON_CONTROL,
                Capability.DAEMON_EVENTS,
            }
        )
        assert result.client.list_connections() == []

        reused = launcher.connect_or_start()
        try:
            assert reused.process is None
            assert reused.client.list_connections() == []
        finally:
            reused.client.close()
    finally:
        _stop_owned_daemon(result, socket_path=socket_path)

    assert not socket_path.exists()


def test_process_launch_uses_argv_no_shell_and_sanitized_environment(
    tmp_path,
    monkeypatch,
):
    captured = {}
    client = object()

    class _Process:
        def poll(self):
            return None

    def _popen(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return _Process()

    launcher = DaemonLauncher(
        socket_path=tmp_path / "runtime" / "sshpilotd.sock",
        environment={
            "PATH": "/usr/bin",
            "BW_SESSION": "must-not-cross",
            "SSHPILOT_KDBX_KEY": "must-not-cross",
        },
        popen=_popen,
    )
    monkeypatch.setattr(launcher, "_wait_until_ready", lambda _process: client)

    result = launcher.connect_or_start()

    assert result.client is client
    assert captured["argv"] == [
        launcher.executable,
        "-m",
        "sshpilot.daemon",
        "--socket",
        str(launcher.socket_path),
    ]
    assert captured["shell"] is False
    assert captured["stdin"] is subprocess.DEVNULL
    assert captured["stdout"] is subprocess.DEVNULL
    assert captured["stderr"] is subprocess.DEVNULL
    assert captured["env"]["PATH"] == "/usr/bin"
    assert "BW_SESSION" not in captured["env"]
    assert "SSHPILOT_KDBX_KEY" not in captured["env"]
    assert captured["env"]["PYTHONPATH"].endswith("/src")


def test_frozen_process_launch_uses_bundle_dispatch_and_resets_bootloader(
    tmp_path,
    monkeypatch,
):
    captured = {}
    client = object()
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    class _Process:
        def poll(self):
            return None

    def _popen(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return _Process()

    launcher = DaemonLauncher(
        socket_path=tmp_path / "runtime" / "sshpilotd.sock",
        environment={"PATH": "/usr/bin"},
        popen=_popen,
    )
    monkeypatch.setattr(launcher, "_wait_until_ready", lambda _process: client)

    result = launcher.connect_or_start()

    assert result.client is client
    assert captured["argv"] == [
        launcher.executable,
        "--daemon",
        "--socket",
        str(launcher.socket_path),
    ]
    assert captured["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def _captured_launch(tmp_path, monkeypatch):
    captured = {}

    class _Process:
        def poll(self):
            return None

    def _popen(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return _Process()

    launcher = DaemonLauncher(
        socket_path=tmp_path / "runtime" / "sshpilotd.sock",
        environment={"PATH": "/usr/bin"},
        popen=_popen,
    )
    monkeypatch.setattr(launcher, "_wait_until_ready", lambda _process: object())
    launcher.connect_or_start()
    return launcher, captured


def test_macos_launch_leaves_posix_spawn_available_and_daemon_detaches(
    tmp_path, monkeypatch
):
    """Issue #1430: fork() beside gtk_init's setlocale deadlocks on macOS."""

    monkeypatch.setattr(sys, "platform", "darwin")
    launcher, captured = _captured_launch(tmp_path, monkeypatch)

    assert captured["argv"][-1] == "--new-session"
    assert captured["close_fds"] is False
    assert "start_new_session" not in captured
    assert "preexec_fn" not in captured


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX spawn path")
def test_macos_launch_options_take_cpythons_posix_spawn_path(monkeypatch):
    """CPython falls back to fork_exec for any option posix_spawn cannot do."""

    from sshpilot.daemon import launcher as launcher_module

    monkeypatch.setattr(sys, "platform", "darwin")
    options = launcher_module.detached_process_options()
    monkeypatch.undo()

    def _no_fork(*_args, **_kwargs):
        raise AssertionError("daemon spawn fell back to fork()")

    monkeypatch.setattr(subprocess, "_USE_POSIX_SPAWN", True)
    monkeypatch.setattr(subprocess, "_fork_exec", _no_fork)
    process = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=dict(os.environ),
        **options,
    )
    assert process.wait(timeout=30) == 0


@pytest.mark.skipif(sys.platform in {"win32", "darwin"}, reason="Linux/BSD options")
def test_other_posix_launch_keeps_popen_session_and_closed_fds(tmp_path, monkeypatch):
    _launcher, captured = _captured_launch(tmp_path, monkeypatch)

    assert "--new-session" not in captured["argv"]
    assert captured["close_fds"] is True
    assert captured["start_new_session"] is True


def test_verbose_launch_passes_flag_and_starts_askpass_forwarder(tmp_path, monkeypatch):
    class _Process:
        def poll(self):
            return None

        def terminate(self):
            return None

        def kill(self):
            return None

        def wait(self, timeout=None):
            return 0

    client = object()
    captured = {}
    forwarder_calls = []

    def _popen(argv, **kwargs):
        captured["argv"] = argv
        return _Process()

    monkeypatch.setattr(
        "sshpilot.askpass_utils.ensure_askpass_log_forwarder",
        lambda: forwarder_calls.append(True),
    )
    monkeypatch.setattr(
        "sshpilot.logging_support.ensure_daemon_log_forwarder",
        lambda *_args, **_kwargs: None,
    )
    launcher = DaemonLauncher(
        socket_path=tmp_path / "runtime" / "sshpilotd.sock",
        environment={"PATH": "/usr/bin"},
        popen=_popen,
        verbose=True,
    )
    monkeypatch.setattr(launcher, "_wait_until_ready", lambda _process: client)

    result = launcher.connect_or_start()

    assert result.client is client
    assert captured["argv"][-1] == "--verbose"
    assert forwarder_calls == [True]


def test_verbose_failed_start_forwards_startup_daemon_log(tmp_path, monkeypatch):
    from sshpilot.daemon import launcher as launcher_module
    from sshpilot.logging_support import (
        close_managed_handlers,
        configure_frontend_logging,
        stop_daemon_log_forwarder,
    )

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(launcher_module, "_state_dir", lambda: str(state))
    close_managed_handlers()
    configure_frontend_logging(state, "debug")

    class _Process:
        def poll(self):
            return None

        def terminate(self):
            return None

        def kill(self):
            return None

        def wait(self, timeout=None):
            return 1

    def _popen(_argv, **_kwargs):
        (state / "daemon.log").write_text(
            "2026-08-09 12:00:04 - sshpilot.daemon.startup - ERROR - handshake failed\n"
        )
        return _Process()

    launcher = DaemonLauncher(
        socket_path=tmp_path / "runtime" / "sshpilotd.sock",
        startup_timeout=0.2,
        poll_interval=0.02,
        verbose=True,
        popen=_popen,
    )
    monkeypatch.setattr(
        launcher,
        "_wait_until_ready",
        lambda _process: (_ for _ in ()).throw(
            DaemonLaunchError(DaemonStartupFailure.HANDSHAKE_FAILED)
        ),
    )
    try:
        with pytest.raises(DaemonLaunchError):
            launcher.connect_or_start()
        master = state / "sshpilot.log"
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and "handshake failed" not in master.read_text():
            time.sleep(0.02)
        assert "handshake failed" in master.read_text()
    finally:
        stop_daemon_log_forwarder()
        close_managed_handlers()


def _exited_child_launcher(
    tmp_path, monkeypatch, *, owner_alive, connects, not_ready=ErrorCode.DAEMON_UNAVAILABLE
):
    """A launcher whose child has exited, facing a scripted socket state.

    ``_connect`` fails with ``not_ready`` until attempt ``connects``.
    """
    import sshpilot.daemon.launcher as launcher_module

    class _ExitedProcess:
        def poll(self):
            return 1

    launcher = DaemonLauncher(
        socket_path=tmp_path / "runtime" / "sshpilotd.sock",
        startup_timeout=5,
        poll_interval=0.01,
    )
    monkeypatch.setattr(launcher_module, "validate_client_socket_path", lambda _p: True)
    monkeypatch.setattr(
        launcher_module,
        "probe_socket_owner",
        lambda _p, **kw: (probes.append(kw), (owner_alive, 4242 if owner_alive else None))[1],
    )
    attempts = []
    probes = []

    def _connect(_timeout):
        attempts.append(1)
        if len(attempts) < connects:
            raise SshPilotError(not_ready, "not ready yet")
        return "client"

    launcher._connect = _connect
    launcher.probes = probes
    return launcher, _ExitedProcess(), attempts


def test_a_child_that_lost_the_launch_race_waits_for_the_winner(tmp_path, monkeypatch):
    """Two launches each started a daemon; ours lost the socket and exited."""
    launcher, process, attempts = _exited_child_launcher(
        tmp_path, monkeypatch, owner_alive=True, connects=6
    )

    assert launcher._wait_until_ready(process) == "client"
    assert len(attempts) == 6


def test_an_exited_child_with_no_live_socket_owner_still_fails_fast(tmp_path, monkeypatch):
    launcher, process, attempts = _exited_child_launcher(
        tmp_path, monkeypatch, owner_alive=False, connects=99
    )

    with pytest.raises(DaemonLaunchError) as caught:
        launcher._wait_until_ready(process)
    # Waiting until the deadline reports a timeout instead.
    assert caught.value.reason is DaemonStartupFailure.PROCESS_EXITED
    assert len(attempts) < 10


def test_a_lost_race_waits_out_a_winner_that_accepts_but_does_not_serve_yet(
    tmp_path, monkeypatch
):
    """The winner has bound its socket: connects complete, handshakes fail."""
    launcher, process, attempts = _exited_child_launcher(
        tmp_path,
        monkeypatch,
        owner_alive=True,
        connects=6,
        not_ready=ErrorCode.TRANSPORT_CLOSED,
    )

    assert launcher._wait_until_ready(process) == "client"
    assert len(attempts) == 6


def test_a_lost_race_against_an_incompatible_winner_fails_at_once(tmp_path, monkeypatch):
    launcher, process, attempts = _exited_child_launcher(
        tmp_path,
        monkeypatch,
        owner_alive=True,
        connects=99,
        not_ready=ErrorCode.API_VERSION_MISMATCH,
    )

    with pytest.raises(DaemonLaunchError) as caught:
        launcher._wait_until_ready(process)
    assert caught.value.reason is DaemonStartupFailure.API_VERSION_MISMATCH
    assert len(attempts) == 1


def test_a_lost_race_probes_without_the_windows_refusal_settle(tmp_path, monkeypatch):
    """A crashed child must fail on the short probe, not a ~3 s settle."""
    launcher, process, _attempts = _exited_child_launcher(
        tmp_path, monkeypatch, owner_alive=False, connects=99
    )

    with pytest.raises(DaemonLaunchError):
        launcher._wait_until_ready(process)
    assert launcher.probes and all(kw.get("settle") is False for kw in launcher.probes)


def test_early_process_exit_is_bounded_and_classified(tmp_path):
    class _ExitedProcess:
        def poll(self):
            return 7

    launcher = DaemonLauncher(
        socket_path=tmp_path / "runtime" / "sshpilotd.sock",
        startup_timeout=0.2,
        popen=lambda *_args, **_kwargs: _ExitedProcess(),
    )

    with pytest.raises(DaemonLaunchError) as caught:
        launcher.connect_or_start()

    assert caught.value.reason is DaemonStartupFailure.PROCESS_EXITED


def test_socket_readiness_timeout_is_bounded_and_stops_exact_child(tmp_path):
    class _HangingProcess:
        terminated = False

        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout):
            del timeout
            return 0

    process = _HangingProcess()
    launcher = DaemonLauncher(
        socket_path=tmp_path / "runtime" / "sshpilotd.sock",
        startup_timeout=0.05,
        poll_interval=0.01,
        popen=lambda *_args, **_kwargs: process,
    )

    with pytest.raises(DaemonLaunchError) as caught:
        launcher.connect_or_start()

    assert caught.value.reason is DaemonStartupFailure.STARTUP_TIMEOUT
    assert process.terminated is True


def test_verbose_launcher_uses_shared_daemon_log_forwarder(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "sshpilot.daemon.launcher._state_dir",
        lambda: str(tmp_path),
    )
    monkeypatch.setattr(
        "sshpilot.logging_support.ensure_daemon_log_forwarder",
        lambda path, *, enabled: calls.append((Path(path), enabled)),
    )
    launcher = DaemonLauncher(verbose=True)
    launcher._ensure_daemon_log_forwarder()
    assert calls == [(tmp_path / "daemon.log", True)]


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (
            ErrorCode.PROTOCOL_VERSION_UNSUPPORTED,
            DaemonStartupFailure.INCOMPATIBLE_PROTOCOL,
        ),
        (ErrorCode.PROTOCOL_ERROR, DaemonStartupFailure.HANDSHAKE_FAILED),
    ],
)
def test_existing_incompatible_or_malformed_daemon_is_not_restarted(
    tmp_path,
    monkeypatch,
    code,
    reason,
):
    launches = []
    launcher = DaemonLauncher(
        socket_path=tmp_path / "runtime" / "sshpilotd.sock",
        popen=lambda *_args, **_kwargs: launches.append(True),
    )
    monkeypatch.setattr(
        launcher,
        "_connect",
        lambda _timeout: (_ for _ in ()).throw(
            SshPilotError(code, "safe protocol failure")
        ),
    )

    with pytest.raises(DaemonLaunchError) as caught:
        launcher.connect_or_start()

    assert caught.value.reason is reason
    assert launches == []


@pytest.mark.parametrize(
    "supported",
    [
        frozenset(),
        frozenset({Capability.CONNECTIONS_READ}),
        frozenset({Capability.CONNECTIONS_EVENTS}),
        frozenset(
            {
                Capability.CONNECTIONS_READ,
                Capability.CONNECTIONS_EVENTS,
            }
        ),
    ],
)
def test_daemon_without_required_gtk_connection_capabilities_is_replaced(
    tmp_path,
    supported,
):
    """A partial daemon is never *used* — it is now replaced instead.

    The rule that no required backend domain may disappear behind a
    partial/legacy daemon is unchanged: this client still refuses to run
    against it. What changed is the remedy. In production a reduced
    capability set means the resident daemon is a different build, so the
    launcher stops it and starts a current one rather than leaving startup
    with nowhere to go.
    """
    class _NoCapabilityCore:
        def __init__(self):
            from tests.helpers.fake_connection_repository import make_test_repository

            self._base = ConnectionApplicationService(make_test_repository())

        def get_capabilities(self):
            return replace(
                self._base.get_capabilities(),
                supported=supported,
            )

        def close(self):
            self._base.close()

    socket_dir = tmp_path / "no-capability"
    socket_dir.mkdir(mode=0o700)
    socket_path = socket_dir / "sshpilotd.sock"
    server = DaemonServer(_NoCapabilityCore, socket_path=socket_path)
    server.start_in_thread()
    launches = []

    def _record_launch(command, **_kwargs):
        launches.append(command)
        raise OSError("replacement launch suppressed for this test")

    try:
        launcher = DaemonLauncher(socket_path=socket_path, popen=_record_launch)
        with pytest.raises(DaemonLaunchError) as caught:
            launcher.connect_or_start()

        # The partial daemon was evicted and a replacement was attempted;
        # only the suppressed launch stops this from being a live client.
        assert caught.value.reason is DaemonStartupFailure.PROCESS_EXITED
        assert launches, "a replacement daemon must have been launched"
        assert server.wait_stopped(timeout=60), "the partial daemon must be stopped"
        assert not socket_path.exists()
    finally:
        server.shutdown()
        assert server.wait_stopped()


def test_unsafe_socket_target_is_refused_before_process_launch(tmp_path):
    """A socket location that is not really ours still fails closed.

    Repairable local litter (a stray file at the endpoint, a runtime directory
    left at the wrong mode) is now healed instead — see
    ``tests/daemon/test_launcher_self_healing.py``. A symlinked directory is
    not repairable: following it would place this user's private socket
    somewhere they did not choose.
    """
    real = tmp_path / "elsewhere"
    real.mkdir(mode=0o700)
    directory = tmp_path / "runtime"
    directory.symlink_to(real, target_is_directory=True)
    socket_path = directory / "sshpilotd.sock"
    launches = []
    launcher = DaemonLauncher(
        socket_path=socket_path,
        popen=lambda *_args, **_kwargs: launches.append(True),
    )

    with pytest.raises(DaemonLaunchError) as caught:
        launcher.connect_or_start()

    assert caught.value.reason is DaemonStartupFailure.UNSAFE_SOCKET
    assert launches == []
