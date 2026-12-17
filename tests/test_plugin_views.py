"""Plugin views on the rail (plugin API 1.17): what the UI host records,
when it hands a view to the window, and what it takes away. The window
side, with real widgets, is in test_gui_sidebar_views.py."""
from __future__ import annotations

import pytest

from sshpilot import sidebar_views
from sshpilot.core.plugins import API_VERSION
from sshpilot.plugins.api import RailView, _UiFacade
from sshpilot.plugins.host import UiHost
from sshpilot.plugins.loader import _NullUiHost
from tests.test_plugin_host import FakeWindow as _BaseFakeWindow, _patch_gi  # noqa: F401 - fixture


_RAIL_CALLS = []


class FakeWindow(_BaseFakeWindow):
    """The main window's rail methods, recorded instead of built."""

    def add_rail_view(self, name, title, icon, build, plugin_id=None):
        _RAIL_CALLS.append(("add", name, title, icon, plugin_id, build))
        return True

    def remove_rail_view(self, name):
        _RAIL_CALLS.append(("remove", name))

    def open_rail_view(self, name):
        _RAIL_CALLS.append(("open", name))
        return True


@pytest.fixture
def rail():
    _RAIL_CALLS.clear()
    return _RAIL_CALLS


def test_the_main_window_hands_the_rail_calls_to_the_rail(monkeypatch):
    """What the host calls on the window reaches sidebar_views."""
    from sshpilot.window import MainWindow

    calls = []
    monkeypatch.setattr(sidebar_views, "add_view",
                        lambda w, *a, **k: calls.append(("add",) + a) or True)
    monkeypatch.setattr(sidebar_views, "remove_view",
                        lambda w, name: calls.append(("remove", name)))
    monkeypatch.setattr(sidebar_views, "open_view",
                        lambda w, name: calls.append(("open", name)) or True)
    win = object()
    MainWindow.add_rail_view(win, "p:lab", "Lab", "icon", None, plugin_id="p")
    MainWindow.open_rail_view(win, "p:lab")
    MainWindow.remove_rail_view(win, "p:lab")
    assert [c[:2] for c in calls] == [("add", "p:lab"), ("open", "p:lab"),
                                      ("remove", "p:lab")]


def test_the_plugin_host_imports_no_gtk_views():
    """The daemon imports the plugin host: it must not reach the rail."""
    import ast
    import pathlib

    import sshpilot.plugins.host as host_module

    tree = ast.parse(pathlib.Path(host_module.__file__).read_text(encoding="utf-8"))
    names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not {"sshpilot.sidebar_views", "sshpilot.connection_model"} & names


def test_the_api_version_says_views_are_there():
    assert API_VERSION >= (1, 17)


def test_a_view_reaches_the_rail_when_the_window_is_bound(rail):
    ui = UiHost()
    built = []
    ui.register_view("p:lab", "Lab", "icon", lambda: built.append(1) or "VIEW",
                     plugin_id="p")
    ui.open_view("p:lab")               # before bind: queued
    assert rail == [] and built == []

    window = FakeWindow()
    ui.bind_window(window)
    (add, opened) = rail
    assert add[:5] == ("add", "p:lab", "Lab", "icon", "p")
    assert opened == ("open", "p:lab")
    assert built == []                  # plugin code runs when it is shown
    assert add[5]() == "VIEW" and built == [1]
    assert window._plugins_menu_section.items == [("Lab", "win.plugin-view-p-lab")]


def test_a_view_registered_after_bind_appears_at_once(rail):
    ui = UiHost()
    window = FakeWindow()
    ui.bind_window(window)
    ui.register_view("p:lab", "Lab", "icon", lambda: "VIEW", plugin_id="p",
                     add_menu_item=False)
    assert [c[:2] for c in rail] == [("add", "p:lab")]
    assert window._plugins_menu_section.items == []


def test_a_name_is_registered_once(rail):
    ui = UiHost()
    ui.register_page("p:lab", "Lab page", "icon", lambda: "W", plugin_id="p")
    ui.register_view("p:lab", "Lab", "icon", lambda: "VIEW", plugin_id="p")
    ui.register_view("p:other", "Other", "icon", lambda: "VIEW", plugin_id="p")
    ui.register_view("p:other", "Again", "icon", lambda: "VIEW", plugin_id="p")
    ui.bind_window(FakeWindow())
    assert [c[1:3] for c in rail if c[0] == "add"] == [("p:other", "Other")]


def test_the_settings_gear_opens_a_view(rail):
    """Preferences offers the plugin's pages and views behind its gear, and
    opens them with open_page."""
    ui = UiHost()
    ui.register_view("p:lab", "Lab", "icon", lambda: "VIEW", plugin_id="p")
    ui.bind_window(FakeWindow())
    assert ui.page_ids_for_plugin("p") == ["p:lab"]
    ui.open_page("p:lab")
    assert rail[-1] == ("open", "p:lab")


def test_turning_the_plugin_off_takes_its_view_away(rail):
    ui = UiHost()
    window = FakeWindow()
    ui.register_view("p:lab", "Lab", "icon", lambda: "VIEW", plugin_id="p")
    ui.register_view("q:other", "Other", "icon", lambda: "VIEW", plugin_id="q")
    ui.bind_window(window)
    assert "plugin-view-p-lab" in window._actions
    ui.remove_plugin_pages("p")
    assert rail[-1] == ("remove", "p:lab")
    assert "plugin-view-p-lab" not in window._actions
    assert window._plugins_menu_section.items == [("Other", "win.plugin-view-q-other")]
    assert ui.page_ids_for_plugin("p") == []


def test_a_view_queued_then_removed_is_not_opened(rail):
    ui = UiHost()
    ui.register_view("p:lab", "Lab", "icon", lambda: "VIEW", plugin_id="p")
    ui.open_view("p:lab")
    ui.remove_plugin_pages("p")
    ui.bind_window(FakeWindow())
    assert rail == []


def test_the_facade_names_views_by_plugin():
    class _Host:
        def __init__(self):
            self.calls = []

        def register_view(self, *args, **kwargs):
            self.calls.append(("register", args, kwargs))

        def open_view(self, full_id):
            self.calls.append(("open", full_id))

    host = _Host()
    facade = _UiFacade(host, "p")
    factory = lambda: None  # noqa: E731
    facade.register_view("lab", "Lab", "icon", factory)
    facade.open_view("lab")
    assert host.calls == [
        ("register", ("p:lab", "Lab", "icon", factory),
         {"plugin_id": "p", "add_menu_item": True}),
        ("open", "p:lab"),
    ]
    # An older host without views: the calls do nothing rather than fail.
    old = _UiFacade(object(), "p")
    old.register_view("lab", "Lab", "icon", factory)
    old.open_view("lab")


def test_a_process_without_a_window_accepts_views():
    ui = _NullUiHost()
    ui.register_view("p:lab", "Lab", "icon", lambda: None, plugin_id="p")
    ui.open_view("p:lab")


def test_rail_view_hooks_are_optional():
    view = RailView("SIDE", "CONTENT")
    assert view.header is None
    view.shown()
    view.hidden()
    assert view.focus_search() is False
    calls = []
    view = RailView("SIDE", "CONTENT", "HEADER",
                    on_shown=lambda: calls.append("shown"),
                    on_hidden=lambda: calls.append("hidden"),
                    on_search=lambda: calls.append("search") or 1)
    view.shown()
    view.hidden()
    assert view.focus_search() is True
    assert calls == ["shown", "hidden", "search"]


# --- unsaved connections -------------------------------------------------------

def test_an_unsaved_connection_goes_through_the_transient_path():
    from sshpilot.plugins.host import PluginHost

    opened = []
    window = FakeWindow()
    window.open_unsaved_connection_data = lambda data: opened.append(data) or True
    host = PluginHost(connection_manager=None)
    host.ui.bind_window(window)
    host._window = window
    data = {"nickname": "lab", "hostname": "a.box.example", "username": "u",
            "extra_ssh_config": "ProxyCommand ssh -W %h:%p gw"}
    assert host.open_unsaved_connection(data) is True
    (sent,) = opened
    assert sent["nickname"] == "lab" and sent["extra_ssh_config"].startswith("ProxyCommand")
    assert host.open_unsaved_connection({"nickname": "nohost"}) is False
    host._window = None
    assert host.open_unsaved_connection(data) is False


def test_the_context_offers_unsaved_connections():
    from sshpilot.plugins.api import PluginContext

    class Host:
        events = None
        ui = None

        def open_unsaved_connection(self, data):
            self.data = data
            return True

    host = Host()
    ctx = PluginContext(plugin_id="p", app_config=None, connection_manager=None,
                        protocol_registry=None, host=host)
    assert ctx.open_unsaved_connection({"hostname": "h"}) is True
    assert host.data == {"hostname": "h"}
    bare = PluginContext(plugin_id="p", app_config=None, connection_manager=None,
                         protocol_registry=None, host=None)
    assert bare.open_unsaved_connection({"hostname": "h"}) is False


def test_the_main_window_opens_data_as_an_unsaved_target():
    from sshpilot.window import MainWindow

    class Win:
        def open_transient_connection(self, connection, sftp=False):
            self.connection = connection
            self.sftp = sftp
            return True

    win = Win()
    assert MainWindow.open_unsaved_connection_data(win, {"nickname": "lab", "hostname": "h"})
    assert win.connection.nickname == "lab" and win.sftp is False


# --- files (API 1.18) ----------------------------------------------------------

def test_files_open_on_a_saved_connection_and_on_an_unsaved_target():
    from sshpilot.plugins.host import PluginHost

    calls = []
    window = FakeWindow()
    window.open_files_for_nickname = lambda nick: calls.append(("files", nick)) or True
    window.open_unsaved_connection_data = (
        lambda data, files=False: calls.append(("unsaved", data["nickname"], files)) or True)
    host = PluginHost(connection_manager=None)
    host.ui.bind_window(window)
    host._window = window
    assert host.open_files("lab") is True
    assert host.open_unsaved_connection({"nickname": "lab", "hostname": "h"}, files=True) is True
    assert host.open_unsaved_connection({"nickname": "lab", "hostname": "h"}) is True
    assert calls == [("files", "lab"), ("unsaved", "lab", True), ("unsaved", "lab", False)]


def test_the_main_window_opens_files_by_nickname_and_unsaved():
    import types

    from sshpilot.window import MainWindow

    opened = []
    win = types.SimpleNamespace(
        connection_manager=types.SimpleNamespace(
            find_connection_by_nickname=lambda n: "CONN" if n == "lab" else None),
        _open_manage_files_for_connection=opened.append,
        open_transient_connection=lambda conn, sftp=False: opened.append((conn.nickname, sftp)) or True,
    )
    assert MainWindow.open_files_for_nickname(win, "lab") is True
    assert MainWindow.open_files_for_nickname(win, "missing") is False
    assert MainWindow.open_unsaved_connection_data(win, {"nickname": "u", "hostname": "h"}, files=True)
    assert opened == ["CONN", ("u", True)]


# --- split view (API 1.18) -----------------------------------------------------

def test_the_host_hands_a_split_view_to_the_window():
    from sshpilot.plugins.host import PluginHost

    calls = []
    window = FakeWindow()
    window.open_split_view_targets = lambda targets, title: calls.append((targets, title)) or True
    host = PluginHost(connection_manager=None)
    host.ui.bind_window(window)
    host._window = window
    assert host.open_split_view(["a", {"nickname": "b", "hostname": "h"}], "Lab") is True
    assert calls == [(["a", {"nickname": "b", "hostname": "h"}], "Lab")]
    host._window = None
    assert host.open_split_view(["a"]) is False


def _split_window(nicknames=("a", "b")):
    import types

    batches = []
    registered = []

    class Bridge:
        def submit(self, work, on_success, on_error):
            registered.append(work)
            on_success(work())

    services = types.SimpleNamespace(
        open_transient_from_data=lambda data: types.SimpleNamespace(id=f"adhoc-{data['nickname']}"))
    win = types.SimpleNamespace(
        connection_manager=types.SimpleNamespace(
            find_connection_by_nickname=lambda n: types.SimpleNamespace(nickname=n) if n in nicknames else None),
        client=object(), client_bridge=Bridge(), plugin_connection_services=services,
        _open_connection_batch=lambda conns, title: batches.append(([c.nickname for c in conns], title)),
        _show_daemon_unavailable_dialog=lambda: None,
    )
    return win, batches, registered


def test_saved_connections_open_in_one_split_view():
    from sshpilot.window import MainWindow

    win, batches, registered = _split_window()
    assert MainWindow.open_split_view_targets(win, ["a", "missing", "b"], "Lab") is True
    assert batches == [(["a", "b"], "Lab")] and registered == []
    assert MainWindow.open_split_view_targets(win, ["missing"]) is False


def test_unsaved_targets_are_registered_then_opened_together():
    from sshpilot.window import MainWindow

    win, batches, registered = _split_window()
    targets = ["a", {"nickname": "u1", "hostname": "h1"}, {"nickname": "u2", "hostname": "h2"}]
    assert MainWindow.open_split_view_targets(win, targets, "Lab") is True
    assert len(registered) == 2
    assert batches == [(["a", "u1", "u2"], "Lab")]
