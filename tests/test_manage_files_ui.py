import importlib
import sys
import types

import pytest

pytestmark = pytest.mark.usefixtures("restored_modules")


def setup_gi(monkeypatch):
    gi = types.ModuleType("gi")
    def require_version(*args, **kwargs):
        pass
    gi.require_version = require_version
    repository = types.ModuleType("repository")
    gi.repository = repository
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    for name in ["Gtk", "Adw", "Pango", "PangoFT2", "Gio", "GLib", "Gdk", "Vte"]:
        module = types.ModuleType(name)
        setattr(repository, name, module)
        monkeypatch.setitem(sys.modules, f"gi.repository.{name}", module)
    repository.Gtk.Window = type("Window", (), {})
    repository.Adw.Toast = types.SimpleNamespace(new=lambda *_args, **_kwargs: object())
    repository.Adw.Window = type("Window", (), {})
    repository.Adw.PreferencesWindow = type("PreferencesWindow", (), {})
    class SimpleAction:
        def __init__(self, name=None, parameter_type=None):
            self.name = name
        @classmethod
        def new(cls, name, parameter_type):
            return cls(name, parameter_type)
        @classmethod
        def new_stateful(cls, name, parameter_type, _state):
            return cls(name, parameter_type)
        def connect(self, *args, **kwargs):
            pass
    repository.Gio.SimpleAction = SimpleAction
    # Parameterised actions (e.g. sort-connections) construct a VariantType,
    # and stateful ones an initial Variant.
    repository.GLib.VariantType = types.SimpleNamespace(new=lambda *_a, **_k: object())
    class Variant:
        def __init__(self, *_args, **_kwargs):
            pass
        @staticmethod
        def new_boolean(_value):
            return object()
    repository.GLib.Variant = Variant
    repository.Gtk.ToggleButton = type("ToggleButton", (), {})


def reload_module(name):
    if name in sys.modules:
        del sys.modules[name]
    return importlib.import_module(name)


def prepare_actions(monkeypatch):
    setup_gi(monkeypatch)
    return reload_module("sshpilot.actions")


def prepare_file_manager_integration(monkeypatch):
    setup_gi(monkeypatch)
    return reload_module("sshpilot.file_manager_integration")


def create_window():
    class DummyWindow:
        # Any action handler the registration connects to resolves to a no-op,
        # so the test doesn't have to enumerate every on_*_action (they grow).
        # open_file_manager_from_menu is the main-menu file-manager entry point
        # (not an on_* handler name).
        def __getattr__(self, name):
            if name.startswith("on_") or name == "open_file_manager_from_menu":
                return lambda *a, **k: None
            raise AttributeError(name)

        def add_action(self, action):
            pass
        def on_open_new_connection_action(self, *args):
            pass
        def on_open_new_connection_tab_action(self, *args):
            pass
        def on_manage_files_action(self, *args):
            pass
        def on_edit_connection_action(self, *args):
            pass
        def on_delete_connection_action(self, *args):
            pass
        def on_open_in_system_terminal_action(self, *args):
            pass
        def on_broadcast_command_action(self, *args):
             pass
        def on_create_group_action(self, *args):
             pass
        def on_edit_group_action(self, *args):
             pass
        def on_delete_group_action(self, *args):
             pass
        def on_move_to_ungrouped_action(self, *args):
             pass
        def on_move_to_group_action(self, *args):
             pass
        def on_toggle_sidebar_action(self, *args):
             pass
        def on_open_in_split_view_action(self, *args):
             pass
    return DummyWindow()


def test_manage_files_action_is_always_registered(monkeypatch):
    actions = prepare_actions(monkeypatch)
    monkeypatch.setattr(actions, "should_hide_external_terminal_options", lambda: True)
    window = create_window()
    actions.register_window_actions(window)
    assert hasattr(window, "manage_files_action")
    assert hasattr(window, "open_file_manager_action")


def test_launch_remote_file_manager_always_uses_daemon_internal_backend(monkeypatch):
    integration = prepare_file_manager_integration(monkeypatch)

    sentinel = object()
    monkeypatch.setattr(integration, "open_internal_file_manager", lambda **_kwargs: sentinel)

    success, error, window = integration.launch_remote_file_manager(
        user="alice",
        host="example.com",
        port=2022,
        nickname="Example",
    )

    assert success
    assert error is None
    assert window is sentinel


def test_launch_remote_file_manager_uses_internal(monkeypatch):
    integration = prepare_file_manager_integration(monkeypatch)

    sentinel = object()
    captured = {}

    def fake_open_internal_file_manager(**kwargs):
        captured["kwargs"] = kwargs
        return sentinel

    monkeypatch.setattr(integration, "open_internal_file_manager", fake_open_internal_file_manager)

    success, error, window = integration.launch_remote_file_manager(
        user="bob",
        host="example.net",
        port=2222,
        nickname="Internal",
    )

    assert success
    assert error is None
    assert window is sentinel
    assert captured["kwargs"]["user"] == "bob"
    assert captured["kwargs"]["host"] == "example.net"
    assert captured["kwargs"]["nickname"] == "Internal"
    assert "connection" in captured["kwargs"]
    assert captured["kwargs"]["connection"] is None
    assert captured["kwargs"].get("connection_manager") is None
    assert captured["kwargs"].get("ssh_config") is None


def test_manage_files_entry_honors_external_window_preference(monkeypatch):
    setup_gi(monkeypatch)
    module = reload_module("sshpilot.window_file_manager")
    connection = type(
        "Connection",
        (),
        {"nickname": "Example", "hostname": "example.com", "username": "alice", "port": 22},
    )()
    calls = []

    class Config:
        def get_setting(self, key, default=None):
            assert key == "file_manager.open_externally"
            return True

    fake = type("Window", (), {})()
    fake.config = Config()
    fake._open_manage_files_now_for_connection = lambda conn: module.WindowFileManagerMixin._open_manage_files_now_for_connection(fake, conn)
    fake._launch_external_file_manager = lambda conn: calls.append(("external", conn))
    fake._create_file_manager_placeholder_tab = lambda *_args: (_ for _ in ()).throw(
        AssertionError("external preference must not create an embedded tab")
    )
    monkeypatch.setattr(module, "capabilities_for", lambda _connection: {module.Capability.FILE_TRANSFER})

    module.WindowFileManagerMixin._open_manage_files_for_connection(fake, connection)

    assert calls == [("external", connection)]


def test_manage_files_entry_honors_embedded_window_preference(monkeypatch):
    setup_gi(monkeypatch)
    module = reload_module("sshpilot.window_file_manager")
    connection = type(
        "Connection",
        (),
        {"nickname": "Example", "hostname": "example.com", "username": "alice", "port": 22},
    )()
    calls = []

    class Config:
        def get_setting(self, key, default=None):
            assert key == "file_manager.open_externally"
            return False

    fake = type("Window", (), {})()
    fake.config = Config()
    fake._open_manage_files_now_for_connection = lambda conn: module.WindowFileManagerMixin._open_manage_files_now_for_connection(fake, conn)
    fake.connection_manager = object()
    fake._create_file_manager_placeholder_tab = lambda *_args: {
        "page": None,
        "container": None,
    }
    fake._placeholder_is_open = lambda _placeholder: True
    fake._register_file_manager_tab = lambda *_args, **_kwargs: calls.append("embedded")
    fake._handle_file_manager_placeholder_error = lambda *_args: None
    fake._show_manage_files_error = lambda *_args: None
    fake._launch_external_file_manager = lambda _conn: calls.append("external")
    monkeypatch.setattr(module, "capabilities_for", lambda _connection: {module.Capability.FILE_TRANSFER})
    monkeypatch.setattr(
        module.GLib,
        "timeout_add",
        lambda _delay, callback: (callback(), True)[1],
        raising=False,
    )
    monkeypatch.setattr(
        module,
        "create_internal_file_manager_tab",
        lambda **_kwargs: (object(), object()),
    )

    module.WindowFileManagerMixin._open_manage_files_for_connection(fake, connection)

    assert calls == ["embedded"]


def test_separate_file_manager_window_is_a_window_of_its_own(monkeypatch):
    """Made transient for the main window, X11 window managers kept it above
    the main window even when that had focus, with only a close button."""
    import sys
    import types as _types

    from sshpilot import file_manager_integration as fmi

    seen = {}
    fake = _types.SimpleNamespace(
        launch_file_manager_window=lambda **kwargs: seen.update(kwargs) or "win")
    monkeypatch.setitem(sys.modules, "sshpilot.file_manager_window", fake)
    assert fmi.open_internal_file_manager(
        user="sam", host="web01", parent_window=object()) == "win"
    assert seen["transient_for_parent"] is False


def test_file_manager_window_sets_its_window_title():
    """Taskbars read the window title; it was empty (only the header had it)."""
    import inspect

    from sshpilot import file_manager_window as fmw

    source = inspect.getsource(fmw.FileManagerWindow)
    assert source.count('self.set_title(" ".join(title_parts))') == 2
