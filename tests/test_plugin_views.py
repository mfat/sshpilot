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
from tests.test_plugin_host import FakeWindow, _patch_gi  # noqa: F401 - fixture


@pytest.fixture
def rail(monkeypatch):
    """The window side of the rail, recorded instead of built."""
    calls = []
    monkeypatch.setattr(
        sidebar_views, "add_view",
        lambda window, name, title, icon, build, plugin_id=None:
            calls.append(("add", name, title, icon, plugin_id, build)) or True,
    )
    monkeypatch.setattr(sidebar_views, "remove_view",
                        lambda window, name: calls.append(("remove", name)))
    monkeypatch.setattr(sidebar_views, "open_view",
                        lambda window, name: calls.append(("open", name)) or True)
    return calls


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
    window.open_transient_connection = lambda conn: opened.append(conn) or True
    host = PluginHost(connection_manager=None)
    host.ui.bind_window(window)
    host._window = window
    data = {"nickname": "lab", "hostname": "a.box.example", "username": "u",
            "extra_ssh_config": "ProxyCommand ssh -W %h:%p gw"}
    assert host.open_unsaved_connection(data) is True
    (conn,) = opened
    assert conn.nickname == "lab" and conn.data["extra_ssh_config"].startswith("ProxyCommand")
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
