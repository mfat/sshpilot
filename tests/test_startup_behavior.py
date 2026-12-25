import sys
import types

import pytest


def _ensure_cairo_stub():
    if 'cairo' not in sys.modules:
        sys.modules['cairo'] = types.SimpleNamespace()


def _setup_glib_stub(window_module, calls, monkeypatch):
    """Install GLib stubs that track idle and timeout usage."""

    def idle_add(callback, *args, **kwargs):
        calls.setdefault('idle', []).append(callback)
        if callable(callback):
            callback(*args, **kwargs)
        return 0

    def timeout_add(interval, callback, *args, **kwargs):
        calls.setdefault('timeout', []).append(interval)
        if callable(callback):
            callback(*args, **kwargs)
        return 0

    monkeypatch.setattr(window_module.GLib, 'idle_add', idle_add, raising=False)
    monkeypatch.setattr(window_module.GLib, 'timeout_add', timeout_add, raising=False)
    monkeypatch.setattr(window_module, 'install_sidebar_css', lambda: None, raising=False)
    monkeypatch.setattr(window_module, 'apply_interface_monospace_font', lambda _config=None: None, raising=False)


def _build_main_window(window_module, startup_value, calls):
    window = window_module.MainWindow.__new__(window_module.MainWindow)
    window.client = None
    window._api_client_selection_pending = True
    window._startup_tasks_scheduled = False
    window._pending_focus_operations = []
    window._startup_complete = False
    window._queue_focus_operation = lambda func: calls.setdefault('queued', []).append(func)
    window._on_startup_complete = lambda: calls.setdefault('startup_complete', []).append(True) or False
    window._focus_connection_list_first_row = lambda: calls.setdefault('welcome_focus', []).append(True)

    class StubConfig:
        def get_setting(self, key, default=None):
            if key == 'app-startup-behavior':
                return startup_value if startup_value is not None else default
            return default

    window.config = StubConfig()

    window.terminal_manager = types.SimpleNamespace(
        show_local_terminal=lambda: calls.setdefault('terminal_shown', []).append(True)
    )

    terminal_widget = types.SimpleNamespace(
        vte=types.SimpleNamespace(
            grab_focus=lambda: calls.setdefault('terminal_focused', []).append(True)
        )
    )
    page = types.SimpleNamespace(get_child=lambda: terminal_widget)
    window.tab_view = types.SimpleNamespace(get_selected_page=lambda: page)

    return window


def test_startup_defaults_to_welcome(monkeypatch):
    _ensure_cairo_stub()
    from sshpilot import window as window_module

    calls = {}
    _setup_glib_stub(window_module, calls, monkeypatch)
    main_window = _build_main_window(window_module, startup_value=None, calls=calls)

    main_window._schedule_startup_tasks()

    assert 'terminal_shown' not in calls
    # Welcome focus is scheduled twice: early (100 ms) for immediate feedback and
    # late (700 ms) to win focus back after startup settles.
    assert calls.get('welcome_focus') == [True, True]
    assert 100 in calls.get('timeout', [])
    assert calls.get('idle', []) == []


def test_startup_honors_terminal_preference(monkeypatch):
    _ensure_cairo_stub()
    from sshpilot import window as window_module

    calls = {}
    _setup_glib_stub(window_module, calls, monkeypatch)
    main_window = _build_main_window(window_module, startup_value='terminal', calls=calls)

    main_window._schedule_startup_tasks()

    assert calls.get('terminal_shown') == [True]
    # The shell opens synchronously, before the daemon can restore pins.
    assert not calls.get('idle')
    assert 100 not in calls.get('timeout', [])
    assert calls.get('queued') and callable(calls['queued'][0])


def test_terminal_startup_adds_only_pins_after_mode_settles(monkeypatch):
    _ensure_cairo_stub()
    from sshpilot import window as window_module

    calls = {}
    _setup_glib_stub(window_module, calls, monkeypatch)
    win = _build_main_window(window_module, 'terminal', calls)
    win._operation_mode_pending = True
    restored = []
    win.restore_session = lambda data, replace, startup: restored.append((data, replace))
    win._schedule_startup_tasks()
    assert calls['terminal_shown'] == [True]
    assert win._startup_session_still_unrestored()
    win.client = object()
    win._run_client_ready_callbacks(True)
    assert win._startup_session_still_unrestored()
    assert not restored

    pins = [{'type': 'ssh', 'nickname': 'prod', 'pinned': True},
            {'type': 'local', 'pinned': True}]
    previous = {'tabs': [*pins, {'type': 'local'}, {'type': 'ssh', 'pinned': False}]}
    win.session_manager = types.SimpleNamespace(get_previous=lambda: previous)
    win._operation_mode_settled()
    assert restored == [({'tabs': pins}, False)]
    assert not win._startup_session_still_unrestored()
    assert len(previous['tabs']) == 4


def test_terminal_startup_without_pins_only_opens_shell(monkeypatch):
    _ensure_cairo_stub()
    from sshpilot import window as window_module

    calls = {}
    _setup_glib_stub(window_module, calls, monkeypatch)
    win = _build_main_window(window_module, 'terminal', calls)
    win.session_manager = types.SimpleNamespace(get_previous=lambda: {'tabs': [{'type': 'local'}]})
    win.restore_session = lambda *a, **kw: calls.update(restored=True)
    win._schedule_startup_tasks()
    win._run_client_ready_callbacks(False)
    assert calls['terminal_shown'] == [True]
    assert 'restored' not in calls
    assert not win._startup_session_still_unrestored()


def _starting_window(monkeypatch, behavior, previous, *, isolated=lambda: False):
    """Fake tabs, while the daemon and the saved tabs are still to come."""
    _ensure_cairo_stub()
    from sshpilot import window as window_module
    from tests.test_sessions import _FakePage, _FakeTabView
    from sshpilot import tab_pinning

    monkeypatch.setattr(tab_pinning.icon_utils, 'new_gicon_from_icon_name', str)
    calls = {}
    _setup_glib_stub(window_module, calls, monkeypatch)
    win = _build_main_window(window_module, behavior, calls)
    win._start_tab_page = None
    view = win.tab_view = _FakeTabView()

    def open_page(title):
        page = _FakePage(object(), title)
        view.append(page)
        view.set_selected_page(page)
        return page

    open_page('shell')
    win.terminal_manager = types.SimpleNamespace(
        show_local_terminal=lambda: open_page('local'),
        connect_to_host=lambda conn, force_new, on_page: on_page(open_page(conn)))
    win.connection_manager = types.SimpleNamespace(find_connection_by_nickname=str)
    win._close_all_tabs = view.pages.clear

    class Store:
        is_isolated = property(lambda self: isolated())

        def get_previous(self):
            return previous() if callable(previous) else previous

        def save_previous(self, data):
            nonlocal previous
            previous = data

    win.session_manager = Store()
    win._api_client_selection_pending = False
    win._startup_restore_state = 'waiting'
    return win


def _failed_start_window(monkeypatch, behavior, previous, **kwargs):
    """A real restore against fake tabs, after the daemon failed to start."""
    win = _starting_window(monkeypatch, behavior, previous, **kwargs)
    win._restore_startup_session(behavior)
    return win


def _titles(win):
    return [page.title for page in win.tab_view.pages]


def test_pins_open_when_retry_brings_the_daemon(monkeypatch):
    previous = {'tabs': [
        {'type': 'ssh', 'nickname': 'prod', 'pinned': True},
        {'type': 'local', 'pinned': True},
    ]}
    win = _failed_start_window(monkeypatch, 'terminal', previous)
    assert _titles(win) == ['local', 'shell']
    assert win._startup_session_still_unrestored()

    win._run_client_ready_callbacks(False)  # Retry fails too
    assert _titles(win) == ['local', 'shell']

    win.client = object()
    win._operation_mode_pending = True
    win._run_client_ready_callbacks(True)
    assert win._startup_session_still_unrestored()  # mode not known yet
    win._operation_mode_settled()
    assert _titles(win) == ['prod', 'local', 'shell']  # saved order
    assert win.tab_view.get_selected_page().title == 'shell'
    assert not win._startup_session_still_unrestored()
    win._run_client_ready_callbacks(True)
    assert len(win.tab_view.pages) == 3


def test_previous_session_continues_after_retry(monkeypatch):
    previous = {'tabs': [{'type': 'ssh', 'nickname': 'prod'}, {'type': 'local'}]}
    win = _failed_start_window(monkeypatch, 'previous-session', previous)
    assert _titles(win) == ['local']
    win.client = object()
    win._run_client_ready_callbacks(True)
    assert _titles(win) == ['prod', 'local']


def test_start_page_offers_its_pins_once_the_daemon_is_there(monkeypatch):
    mode = {'isolated': False}
    names = {False: 'default-host', True: 'isolated-host'}
    counts = []
    from sshpilot import window as window_module
    monkeypatch.setattr(window_module.MainWindow, 'welcome_view', types.SimpleNamespace(
        set_pinned_tab_count=counts.append), raising=False)
    monkeypatch.setattr(window_module.MainWindow, 'has_user_tabs', lambda self: False)

    def previous():
        return {'tabs': [{'type': 'ssh', 'nickname': names[mode['isolated']], 'pinned': True},
                         {'type': 'ssh', 'nickname': 'other'}]}

    win = _failed_start_window(
        monkeypatch, 'welcome', previous, isolated=lambda: mode['isolated'])
    assert _titles(win) == ['shell']
    assert counts[-1] == 0  # they could not open; Retry is shown
    assert win._startup_session_still_unrestored()
    mode['isolated'] = True
    win.client = object()
    win._run_client_ready_callbacks(True)
    assert _titles(win) == ['shell'], 'nothing opens by itself'
    assert counts[-1] == 1
    assert [pin['nickname'] for pin in win._held_pins] == ['isolated-host']
    assert not win._startup_session_still_unrestored()


def test_retry_in_the_other_mode_uses_that_modes_pins(monkeypatch):
    mode = {'isolated': False}
    names = {False: 'default-host', True: 'isolated-host'}

    def previous():
        return {'tabs': [{'type': 'ssh', 'nickname': names[mode['isolated']],
                          'pinned': True}]}

    win = _failed_start_window(
        monkeypatch, 'terminal', previous, isolated=lambda: mode['isolated'])
    mode['isolated'] = True
    win.client = object()
    win._run_client_ready_callbacks(True)
    assert _titles(win) == ['isolated-host', 'shell']


def _saved_on_quit(win):
    """The previous session after quitting, as (name, pinned) pairs."""
    win._capture_page = lambda page: (
        {'type': 'local'} if page.title in ('shell', 'local')
        else {'type': 'ssh', 'nickname': page.title})
    win._save_session_on_quit()
    return [(tab.get('nickname', 'local'), tab.get('pinned', False))
            for tab in win.session_manager.get_previous()['tabs']]


def _set_pinned(win, title, pinned):
    from sshpilot.tab_pinning import set_tab_pinned
    page = next(page for page in win.tab_view.pages if page.title == title)
    set_tab_pinned(win.tab_view, page, pinned)


SAVED = {'tabs': [{'type': 'ssh', 'nickname': 'prod', 'pinned': True},
                  {'type': 'ssh', 'nickname': 'other'}]}


def test_a_tab_pinned_before_the_daemon_is_ready_is_saved(monkeypatch):
    win = _starting_window(monkeypatch, 'terminal', SAVED)
    assert _saved_on_quit(win) == [('prod', True), ('other', False)]
    assert win.session_manager.get_previous() is SAVED  # nothing to add

    _set_pinned(win, 'shell', True)
    saved = [('local', True), ('prod', True), ('other', False)]
    assert _saved_on_quit(win) == saved
    assert _saved_on_quit(win) == saved, 'closing twice must not add it twice'


@pytest.mark.parametrize('start', [_starting_window, _failed_start_window])
@pytest.mark.parametrize('titles', [('Logs', 'Deploy'), (None, None)])
def test_an_early_quit_keeps_the_pin_on_its_own_tab(monkeypatch, start, titles):
    """Two tabs of one server, only the second pinned."""
    first, second = (
        {'type': 'ssh', 'nickname': 'prod', 'custom_title': title} for title in titles)
    saved = {'tabs': [first, {**second, 'pinned': True}]}
    win = start(monkeypatch, 'terminal', saved)
    _saved_on_quit(win)
    assert win.session_manager.get_previous() is saved  # no change, not touched

    _set_pinned(win, 'shell', True)
    _saved_on_quit(win)
    assert win.session_manager.get_previous()['tabs'] == [
        {'type': 'local', 'pinned': True}, *saved['tabs']]


def test_an_early_quit_that_is_called_off_does_not_double_the_pin(monkeypatch):
    win = _starting_window(monkeypatch, 'terminal', SAVED)
    _set_pinned(win, 'shell', True)
    _saved_on_quit(win)
    win.client = object()
    win._restore_startup_session('terminal')
    assert sorted(_titles(win)) == ['prod', 'shell']
    assert sorted(_saved_on_quit(win)) == [('local', True), ('prod', True)]


def test_an_early_pin_is_not_saved_where_its_mode_is_unknown(monkeypatch):
    """A connection's name means another server in the other mode."""
    from sshpilot.api.models.daemon import OperationMode
    win = _starting_window(monkeypatch, 'terminal', SAVED)
    win.tab_view.pages[0].title = 'web'
    _set_pinned(win, 'web', True)
    assert _saved_on_quit(win) == [('prod', True), ('other', False)]
    win.tab_view.pages[0].title = 'shell'
    win._requested_operation_mode = OperationMode.ISOLATED
    assert _saved_on_quit(win) == [('prod', True), ('other', False)]


def test_pin_changes_are_saved_when_the_daemon_never_came(monkeypatch):
    saved = {'tabs': [{'type': 'local', 'pinned': True}, *SAVED['tabs']]}
    win = _failed_start_window(monkeypatch, 'terminal', saved)
    assert _titles(win) == ['local', 'shell']
    _saved_on_quit(win)
    assert win.session_manager.get_previous() is saved  # no change, not touched

    _set_pinned(win, 'shell', True)
    assert _saved_on_quit(win) == [
        ('local', True), ('local', True), ('prod', True), ('other', False)]
    _set_pinned(win, 'shell', False)
    _set_pinned(win, 'local', False)
    assert ('prod', True) in _saved_on_quit(win), 'still waiting for the daemon'
    assert ('local', True) not in _saved_on_quit(win)
    assert ('other', False) in _saved_on_quit(win), 'the rest of the session stays'


def test_pin_changes_do_not_cross_into_the_other_modes_session(monkeypatch):
    mode = {'isolated': False}
    win = _failed_start_window(
        monkeypatch, 'terminal', SAVED, isolated=lambda: mode['isolated'])
    _set_pinned(win, 'shell', True)
    mode['isolated'] = True  # confirmed after Retry, its session not read yet
    _saved_on_quit(win)
    assert win.session_manager.get_previous() is SAVED


def _storage_info(verbose=True, config=None):
    """Build only the storage section — the full gather resolves the GLib config
    dir, which is unreliable headless."""
    from sshpilot.startup_info import StartupInfo

    info = StartupInfo.__new__(StartupInfo)
    info.verbose = verbose
    info.isolated = False
    info._config = config
    return info._get_storage_info()


def test_startup_info_storage_unavailable_without_daemon():
    """Without a daemon client/controller the storage section reports unreachable —
    it never falls back to instantiating a local SecretManager."""
    storage = _storage_info()
    assert storage['metadata_status'] == 'unreachable'
    assert storage['effective_backend'] == 'none'
    assert storage['available_backends'] == []
    assert storage['selected_backend'] == 'none'
    assert storage['session_locked'] is False
    assert storage['libsecret']['accessible'] is False
    assert storage['keyring']['accessible'] is False


def test_startup_info_storage_pending_while_client_selection_in_progress():
    """While the async daemon client selection hasn't settled yet, the source
    (really the window) has no secrets_controller/client attached at all — this
    must be reported as "pending"/unknown, never fabricated as "unavailable".
    Regression: startup diagnostics used to fire on a single GLib.idle_add
    immediately after window construction, well before
    MainWindow._apply_client_selection runs, so the Secure Storage section
    always printed "libsecret: not available" even when libsecret was fine."""

    class FakeConfigSource:
        _api_client_selection_pending = True

    storage = _storage_info(config=FakeConfigSource())
    assert storage['metadata_status'] == 'pending'
    assert storage['libsecret']['available'] is None
    assert storage['keyring']['available'] is None


def test_startup_info_storage_reads_through_daemon_controller():
    """When config exposes a secrets controller, storage metadata comes from the
    daemon secrets API (registry/state/configuration)."""

    class Descriptor:
        name = "bitwarden"
        available = True

    class FakeRegistry:
        backends = (Descriptor(),)
        selected_backend = "bitwarden"

    class FakeState:
        effective_backend = "bitwarden"
        selected_backend = "bitwarden"
        needs_unlock = True

    class FakeConfiguration:
        backend = "bitwarden"
        session_timeout = 300
        remember_in_keyring = False

    class FakeController:
        def load_registry(self):
            return FakeRegistry()

        def load_state(self):
            return FakeState()

        def load_configuration(self):
            return FakeConfiguration()

    class FakeConfigSource:
        secrets_controller = FakeController()

    storage = _storage_info(config=FakeConfigSource())
    assert storage['effective_backend'] == "bitwarden"
    assert storage['available_backends'] == ["bitwarden"]
    assert storage['selected_backend'] == "bitwarden"
    assert storage['session_locked'] is True
    assert storage['backend'] == "bitwarden"
    assert storage['session_timeout'] == 300
    assert storage['remember_in_keyring'] is False


def test_startup_info_storage_reads_through_daemon_client():
    """A raw daemon client with the secrets capability is used for storage metadata."""
    class Descriptor:
        name = "keepassxc"
        available = True

    class FakeRegistry:
        backends = (Descriptor(),)
        selected_backend = "keepassxc"

    class FakeState:
        effective_backend = "keepassxc"
        selected_backend = "keepassxc"
        needs_unlock = False

    class FakeConfiguration:
        backend = "keepassxc"
        session_timeout = 600
        remember_in_keyring = True

    class FakeClient:
        def get_capabilities(self):
            from sshpilot.api.capabilities import Capabilities, Capability

            return Capabilities(
                protocol_version="1",
                api_implementation_version="test",
                client=None,
                core=None,
                supported=frozenset({Capability.SECRETS_READ}),
                compatibility=None,
            )

        def get_secret_backends(self):
            return FakeRegistry()

        def get_secret_state(self):
            return FakeState()

        def get_secret_configuration(self):
            return FakeConfiguration()

    class FakeConfigSource:
        client = FakeClient()

    storage = _storage_info(config=FakeConfigSource())
    assert storage['effective_backend'] == "keepassxc"
    assert storage['available_backends'] == ["keepassxc"]


def test_daemon_read_waits_out_a_busy_controller(monkeypatch):
    """The storage section shares the window's SecretBackendsController with the
    startup vault unlock, which rejects overlapping operations and can hold the
    controller for as long as the user takes to answer the master-password
    prompt. Giving up printed a fabricated "unknown" Secure Storage section on
    exactly the runs where a vault was being unlocked; the diagnostics worker
    waits instead (nothing but the console banner waits on it)."""
    from sshpilot import startup_info as si

    monkeypatch.setattr(si.time, "sleep", lambda _seconds: None)
    attempts = []

    class BusyController:
        def load_state(self):
            attempts.append(1)
            if len(attempts) < 4:
                raise RuntimeError("a secret backend operation is already in progress")
            return "state"

    assert si._daemon_read(BusyController(), "state") == "state"
    assert len(attempts) == 4


def test_daemon_read_gives_up_on_a_controller_that_never_frees_up():
    from sshpilot import startup_info as si

    attempts = []

    class AlwaysBusyController:
        def load_state(self):
            attempts.append(1)
            raise RuntimeError("a secret backend operation is already in progress")

    assert si._daemon_read(AlwaysBusyController(), "state", timeout=0.01) is None
    assert attempts  # tried at least once, then bailed out instead of hanging


def test_daemon_read_does_not_retry_a_failed_daemon_request():
    """Transport/daemon failures are not "busy" — re-running a request whose
    transport is already gone would only stall the banner."""
    from sshpilot import startup_info as si
    from sshpilot.api.errors import ErrorCode, SshPilotError

    attempts = []

    class FailingController:
        def load_state(self):
            attempts.append(1)
            raise SshPilotError(
                ErrorCode.TRANSPORT_TIMEOUT, "The daemon request timed out"
            )

    assert si._daemon_read(FailingController(), "state") is None
    assert len(attempts) == 1


def test_startup_info_has_no_secret_storage_import():
    """GTK diagnostics must never import secret_storage (daemon owns backends)."""
    import ast
    import inspect
    from sshpilot import startup_info

    tree = ast.parse(inspect.getsource(startup_info))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        assert not any("secret_storage" in (name or "") for name in names), (
            f"startup_info.py:{node.lineno} imports secret_storage"
        )


def test_verbose_startup_info_reports_semantic_daemon_config_without_paths(capsys):
    """The verbose path must match the semantic-only config DTO."""
    from sshpilot.startup_info import StartupInfo

    info = StartupInfo.__new__(StartupInfo)
    info.info = {
        "version": {"version": "test"},
        "platform": {"system": "Linux", "distro": "test", "architecture": "x86_64", "flatpak": False},
        "python": {"version": "3", "implementation": "CPython"},
        "libraries": {},
        "tools": {
            "ssh": {"available": False},
            "sshpass": {"available": False, "executable": False},
            "ssh_askpass": {"available": False},
        },
        "storage": {"effective_backend": "none", "libsecret": {}, "keyring": {}},
        "config": {"operation_mode": "isolated", "config_authority": "daemon"},
    }

    info.print_info()
    output = capsys.readouterr().out
    assert "Operation mode: isolated" in output
    assert "SSH configuration authority: daemon" in output
    assert "Config directory:" not in output
    assert "SSH directory:" not in output


def test_startup_diagnostics_run_off_the_main_thread():
    """print_startup_info() reads the secret backend registry through a
    blocking daemon RPC (SecretBackendsController.load_registry()); building
    that registry can shell out to e.g. `bw login --check`, observed taking
    3+ seconds. Calling it directly from the GLib timeout callback used to
    freeze the whole GTK main loop for that long — nothing in it touches
    widgets, so it must run on a background thread instead."""
    import threading

    import pytest

    pytest.importorskip("gi")
    from sshpilot import main as main_module

    call_thread = []
    ready = threading.Event()

    def fake_print_startup_info(**_kwargs):
        call_thread.append(threading.current_thread())
        ready.set()

    orig = main_module.print_startup_info
    main_module.print_startup_info = fake_print_startup_info
    try:
        app = main_module.SshPilotApplication.__new__(main_module.SshPilotApplication)
        app.isolated_mode = False
        app.verbose_override = False
        app.window = types.SimpleNamespace(
            _api_client_selection_pending=False,
            _confirmed_operation_mode=None,
        )

        calling_thread = threading.current_thread()
        app._schedule_startup_diagnostics()

        assert ready.wait(60), "print_startup_info was never called"
        assert call_thread[0] is not calling_thread
    finally:
        main_module.print_startup_info = orig

