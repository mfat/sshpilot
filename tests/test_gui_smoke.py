"""Smoke test: the real app boots under the GUI harness and a window comes up."""

import threading
import time

import pytest

from tests._gui_harness import requires_gui  # the `gui` fixture comes from conftest

requires_gui()

pytestmark = pytest.mark.gui


def test_app_boots_and_window_present(gui):
    assert gui.window is not None
    # The pinned Start tab means at least one page exists on a fresh window.
    assert gui.window.tab_view.get_n_pages() >= 1
    # No stray confirmation dialogs on a clean boot.
    assert gui.message_dialogs() == []


def test_open_local_tabs(gui):
    gui.open_local_tabs(2)
    assert len(gui.user_pages()) == 2


def test_real_window_composes_welcome_page_with_application_services(gui):
    from sshpilot.api import DaemonClient

    window = gui.window
    client = window.client
    welcome = window.welcome_view
    client_calls = []
    manager_calls = []
    original_client_list = client.list_connections
    original_manager_list = window.connection_manager.get_connections

    def list_through_client():
        client_calls.append(True)
        return []

    def direct_manager_read():
        manager_calls.append(True)
        raise AssertionError("WelcomePage bypassed SshPilotClient")

    client.list_connections = list_through_client
    window.connection_manager.get_connections = direct_manager_read
    try:
        welcome._populate_recent_box()
        gui.pump(50)
    finally:
        client.list_connections = original_client_list
        window.connection_manager.get_connections = original_manager_list

    # The window's client is the daemon's (authority: daemon); it used to be
    # an in-process ConnectionApplicationService.
    assert isinstance(client, DaemonClient)
    assert welcome.client is client
    assert client_calls == [True]
    assert manager_calls == []


def _client_restorer(gui):
    """Remember the app's own daemon client; the returned call puts it back.

    The tests below point the window at a daemon of their own. Afterwards the
    window must get the client it booted with, the way it was attached, not a
    stand-in: later tests in the session share this window.
    """
    window, app = gui.window, gui.app
    selection = app._api_client_selection
    app_bridge = getattr(app, "_api_client_bridge", None)
    window_bridge = window.client_bridge

    def restore():
        app._api_client_bridge = app_bridge
        window.client_bridge = window_bridge
        window.welcome_view._closed = False
        window._apply_client_selection(selection)
        gui.pump(100)

    return restore


def _label_texts(gui, widget):
    texts = []
    if isinstance(widget, gui.Gtk.Label):
        texts.append(widget.get_text())
    child = widget.get_first_child()
    while child is not None:
        texts.extend(_label_texts(gui, child))
        child = child.get_next_sibling()
    return texts


def _wait_until(gui, predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        gui.pump(10)
    return bool(predicate())


def test_connection_selection_survives_rename_rebuild(gui):
    from sshpilot.api.models.connections import ConnectionSummary

    window = gui.window
    store = window.connection_manager

    def summary(nickname):
        return ConnectionSummary(
            id="RenameDemo",
            nickname=nickname,
            host=nickname,
            hostname="rename.example.test",
            username="alice",
            port=22,
        )

    store.rebuild([summary("BeforeRename")])
    window.group_manager.bind_connections(store.connections)
    try:
        window.rebuild_connection_list()
        original_row = window.connection_rows[store.connections[0]][0]
        window.connection_list.select_row(original_row)

        # A rename arrives as a new summary with the same id.
        store.rebuild([summary("AfterRename")])
        window.rebuild_connection_list()

        selected = list(window.connection_list.get_selected_rows())
        assert len(selected) == 1
        assert selected[0].connection.id == "RenameDemo"
        assert selected[0].connection.nickname == "AfterRename"
    finally:
        store.refresh()  # back to the app daemon's own connections
        window.group_manager.bind_connections(store.connections)
        window.rebuild_connection_list()


@pytest.mark.parametrize("_repeat", range(3))
def test_real_window_daemon_read_keeps_gtk_main_context_responsive(
    gui,
    tmp_path,
    _repeat,
):
    """The welcome page reads connections off the GTK thread.

    Attaching a client fetches the store snapshot on the GTK thread on
    purpose (the first frame shows the rows, see MainWindow's early client
    hand-over), so only ``list_connections`` stalls here: the read the
    welcome page makes through the bridge.
    """
    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.api import DaemonClient
    from sshpilot.api.client_factory import ClientSelection
    from sshpilot.daemon import DaemonServer
    from sshpilot.gtk_client_bridge import GtkClientBridge
    from tests.helpers.fake_connection_repository import make_test_repository

    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    class _SlowListService(ConnectionApplicationService):
        def list_connections(self):
            entered.set()
            # Wait until the test releases — never time out on our own, or the
            # intentional stall races the client transport timeout.
            release.wait(30)
            completed.set()
            return super().list_connections()

    socket_dir = tmp_path / "daemon-gui"
    socket_dir.mkdir(mode=0o700)
    server = DaemonServer(
        lambda: _SlowListService(make_test_repository(), client_name="gtk-test-daemon"),
        socket_path=socket_dir / "sshpilotd.sock",
    )
    server.start_in_thread()

    window = gui.window
    welcome = window.welcome_view
    app = gui.app
    restore = _client_restorer(gui)
    bridge = GtkClientBridge()
    daemon_client = DaemonClient(socket_path=server.socket_path, timeout=10)
    calls = []
    original_list = daemon_client.list_connections

    def _recorded_list():
        calls.append(True)
        return original_list()

    daemon_client.list_connections = _recorded_list
    app._api_client_bridge = bridge
    window.client_bridge = bridge
    try:
        window._apply_client_selection(ClientSelection(client=daemon_client))
        assert entered.wait(1)

        main_context_tick = []
        gui.GLib.idle_add(lambda: main_context_tick.append(True) or False)
        gui.pump(100)

        assert main_context_tick == [True]
        assert completed.is_set() is False
        assert window.client is daemon_client
        assert welcome.client is daemon_client
        assert calls == [True]
        assert daemon_client.server_instance_id
        alive = daemon_client.threads_alive()
        assert alive["reader"] and alive["event"] and alive["terminal"]

        release.set()
        gui.pump(200)
        assert completed.is_set()
    finally:
        release.set()
        app.clear_api_event_subscription()
        daemon_client.close()
        bridge.shutdown()
        restore()
        server.shutdown()
        assert server.wait_stopped()


@pytest.mark.parametrize("_repeat", range(3))
def test_real_window_refreshes_after_idle_daemon_connection_event(
    gui,
    tmp_path,
    _repeat,
):
    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.api import DaemonClient
    from sshpilot.api.client_factory import ClientSelection
    from sshpilot.daemon import DaemonServer
    from sshpilot.gtk_client_bridge import GtkClientBridge
    from tests.helpers.fake_connection_repository import make_test_repository

    repository = make_test_repository()
    socket_dir = tmp_path / f"daemon-event-gui-{_repeat}"
    socket_dir.mkdir(mode=0o700)
    server = DaemonServer(
        lambda: ConnectionApplicationService(
            repository,
            client_name="gtk-event-daemon",
            allow_cross_thread_commands=True,
        ),
        socket_path=socket_dir / "sshpilotd.sock",
    )
    server.start_in_thread()

    window = gui.window
    welcome = window.welcome_view
    app = gui.app
    restore = _client_restorer(gui)
    store = window.connection_manager
    old_get_metadata = store.get_metadata
    bridge = GtkClientBridge()
    daemon_client = DaemonClient(socket_path=server.socket_path, timeout=2)
    calls = []
    original_list = daemon_client.list_connections

    def _recorded_list():
        calls.append(True)
        return original_list()

    daemon_client.list_connections = _recorded_list
    # Recent lists only used connections; mark every one as used.
    store.get_metadata = lambda _nickname: {"last_used": 1}
    app._api_client_bridge = bridge
    window.client_bridge = bridge
    try:
        window._apply_client_selection(ClientSelection(client=daemon_client))
        assert _wait_until(gui, lambda: len(calls) >= 1)

        nickname = f"EventDemo{_repeat}"
        # A change committed in the daemon's repository, with the window idle.
        repository.create_connection(
            {"nickname": nickname, "hostname": "event.example.test", "username": "alice"}
        )
        ticked = []
        gui.GLib.idle_add(lambda: ticked.append(True) or False)

        assert _wait_until(gui, lambda: bool(ticked))
        assert _wait_until(gui, lambda: len(calls) >= 2)
        assert _wait_until(
            gui, lambda: nickname in _label_texts(gui, welcome._recent_box)
        )
    finally:
        app.clear_api_event_subscription()
        daemon_client.close()
        bridge.shutdown()
        store.get_metadata = old_get_metadata
        restore()
        server.shutdown()
        assert server.wait_stopped()


def test_real_window_refreshes_after_daemon_owned_external_config_reload(
    gui,
    tmp_path,
):
    import json
    import os

    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.core.connections.repository import ConnectionRepository
    from sshpilot.core.connections.ssh_config_store import SshConfigStore
    from sshpilot.api import DaemonClient
    from sshpilot.api.client_factory import ClientSelection
    from sshpilot.daemon.config_reload import AuthoritativeConfigurationBackend
    from sshpilot.daemon.server import CoreServices, DaemonServer
    from sshpilot.gtk_client_bridge import GtkClientBridge

    ssh_dir = tmp_path / "external-reload-ssh"
    ssh_dir.mkdir(mode=0o700)
    root = ssh_dir / "config"
    root.write_text(
        "Host Alpha\n    HostName alpha.example.test\n    User tester\n",
        encoding="utf-8",
    )
    os.chmod(root, 0o600)
    config_path = tmp_path / "daemon-config.json"
    config_path.write_text(json.dumps({"config_version": 3}), encoding="utf-8")
    repository = ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=tmp_path / "connections.json",
        legacy_config_path=config_path,
        isolated=False,
    )
    core = ConnectionApplicationService(
        repository,
        client_name="gtk-external-reload",
        allow_cross_thread_commands=True,
    )
    backend = AuthoritativeConfigurationBackend(repository)
    socket_dir = tmp_path / "daemon-external-reload"
    socket_dir.mkdir(mode=0o700)
    server = DaemonServer(
        lambda: CoreServices(core, backend),
        socket_path=socket_dir / "sshpilotd.sock",
        configuration_reload_debounce=0.02,
        configuration_poll_interval=0.02,
    )
    server.start_in_thread()

    window = gui.window
    welcome = window.welcome_view
    app = gui.app
    restore = _client_restorer(gui)
    store = window.connection_manager
    old_get_metadata = store.get_metadata
    bridge = GtkClientBridge()
    daemon_client = DaemonClient(socket_path=server.socket_path, timeout=2)
    # Recent lists only used connections; mark every one as used.
    store.get_metadata = lambda _nickname: {"last_used": 1}
    app._api_client_bridge = bridge
    window.client_bridge = bridge
    try:
        window._apply_client_selection(ClientSelection(client=daemon_client))
        # Edited behind the daemon's back, as another editor would.
        root.write_text(
            root.read_text(encoding="utf-8")
            + "\nHost NL1\n    HostName nl1.example.test\n    User tester\n",
            encoding="utf-8",
        )
        ticked = []
        gui.GLib.idle_add(lambda: ticked.append(True) or False)
        assert _wait_until(gui, lambda: bool(ticked))
        assert _wait_until(gui, lambda: "NL1" in _label_texts(gui, welcome._recent_box))
    finally:
        app.clear_api_event_subscription()
        daemon_client.close()
        bridge.shutdown()
        store.get_metadata = old_get_metadata
        restore()
        server.shutdown()
        assert server.wait_stopped()


@pytest.mark.parametrize("_repeat", range(5))
def test_real_gtk_session_open_is_non_blocking_and_observes_events(
    gui,
    tmp_path,
    _repeat,
):
    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.api import DaemonClient
    from sshpilot.api.client_factory import ClientSelection
    from sshpilot.api.models.sessions import SessionExitInfo, SessionState
    from sshpilot.daemon import DaemonServer
    from sshpilot.daemon.session_runtime import SessionRuntime
    from sshpilot.gtk_client_bridge import GtkClientBridge
    from tests.helpers.fake_connection_repository import _record, make_test_repository

    entered = threading.Event()
    release = threading.Event()

    class _Handle:
        def __init__(self, on_exit):
            self.on_exit = on_exit
            self.exit_info = None

        def terminate(self):
            if self.exit_info is None:
                self.exit_info = SessionExitInfo(exit_code=0, reason="terminated")
                self.on_exit(self.exit_info)

        def kill(self):
            self.terminate()

        def wait(self, _timeout):
            return self.exit_info

    class _Runner:
        def start(self, _spec, on_exit):
            entered.set()
            release.wait(2)
            return _Handle(on_exit)

        def close(self):
            return None

    connection_id = f"SessionDemo{_repeat}"
    repository = make_test_repository(
        _record(connection_id, hostname="session.example.test")
    )
    socket_dir = tmp_path / f"daemon-session-gui-{_repeat}"
    socket_dir.mkdir(mode=0o700)
    server = DaemonServer(
        lambda: ConnectionApplicationService(repository, client_name="gtk-session-daemon"),
        socket_path=socket_dir / "sshpilotd.sock",
        session_runtime_factory=lambda core: SessionRuntime(core, runner=_Runner()),
    )
    server.start_in_thread()

    window = gui.window
    app = gui.app
    restore = _client_restorer(gui)
    bridge = GtkClientBridge()
    daemon_client = DaemonClient(socket_path=server.socket_path, timeout=2)
    probe_client = DaemonClient(
        socket_path=server.socket_path,
        client_id=f"gtk-session-probe:{_repeat}",
        timeout=2,
    )
    completed = []
    observed = []
    old_is_quitting = window._is_quitting
    old_summary = getattr(app, "_last_api_session_summary", None)
    app._api_session_event_callback = observed.append
    app._api_client_bridge = bridge
    window.client_bridge = bridge
    try:
        window._apply_client_selection(ClientSelection(client=daemon_client))
        if _repeat == 4:
            window._is_quitting = True
        app.open_daemon_session_for_diagnostics(
            connection_id,
            on_success=completed.append,
        )
        assert entered.wait(1)

        ticked = []
        gui.GLib.idle_add(lambda: ticked.append(True) or False)
        gui.pump(100)

        assert ticked == [True]
        assert probe_client.list_connections()
        assert probe_client.list_sessions()[0].state is SessionState.STARTING
        release.set()
        if _repeat == 4:
            assert completed == []
            assert _wait_until(
                gui,
                lambda: probe_client.list_sessions()[0].state is SessionState.RUNNING,
            )
            gui.pump(100)
            assert getattr(app, "_last_api_session_summary", None) is old_summary
        else:
            assert _wait_until(gui, lambda: bool(completed))
            assert completed[0].state is SessionState.STARTING
            assert _wait_until(
                gui,
                lambda: any(
                    getattr(event.payload, "state", None) is SessionState.RUNNING
                    for event in observed
                ),
            )
            assert getattr(app, "_last_api_session_summary") == completed[0]
        assert window.client is daemon_client
    finally:
        release.set()
        window._is_quitting = old_is_quitting
        app.clear_api_event_subscription()
        app._api_session_event_callback = None
        probe_client.close()
        daemon_client.close()
        bridge.shutdown()
        restore()
        server.shutdown()
        assert server.wait_stopped()
