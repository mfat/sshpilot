"""The window's Connections / Configuration dropdown, with real widgets.

Built directly, without the application: a plain window stands in for the
main window, laid out as it is (a sidebar box, and a content box holding the
tabs), with the client the Advanced Configuration tests use.
"""
from __future__ import annotations

import shutil
import types

import pytest

from tests import test_gui_advanced_config as _advanced_config
from tests.test_gui_advanced_config import _Client  # noqa: F401
from tests.waiting import pump_for, pump_until

# The ``gtk`` fixture, bound as a plain name: importing it directly made each
# test parameter named ``gtk`` a redefinition of an unused import (F811).
gtk = _advanced_config.gtk

pytestmark = [
    pytest.mark.gui,
    pytest.mark.skipif(shutil.which("ssh") is None, reason="needs the OpenSSH client"),
]

CONFIG = """\
ServerAliveInterval 30

Host web1
    HostName 192.0.2.77

Host *.prod
    User ops
    IdentityFile ~/.ssh/prod

Match host *.corp
    ProxyJump gate

Host *
    ForwardAgent no
"""


@pytest.fixture(autouse=True)
def _keys_named_exist():
    """The key CONFIG names exists in the test session's home: a save is
    not stopped by "Save With Problems?"."""
    import pathlib

    key = pathlib.Path.home() / ".ssh" / "prod"
    made = not key.exists()
    if made:
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text("key")
        key.chmod(0o600)
    yield
    if made:
        key.unlink()


class _Capable(_Client):
    def get_capabilities(self):
        return types.SimpleNamespace(supports=lambda _capability: True)


@pytest.fixture
def window(gtk, tmp_path):  # noqa: F811
    from sshpilot.sidebar_views import build_sidebar_view_stack, build_view_rail

    path = tmp_path / "config"
    path.write_text(CONFIG)
    win = gtk.ApplicationWindow()       # has actions, as the main window
    win.config_path = path
    win.client = _Capable(path)
    win.opened = []
    win.toasts = []
    win.open_advanced_config = lambda **kw: win.opened.append(kw) or None
    win.show_toast = win.toasts.append

    sidebar = gtk.Box(orientation=gtk.Orientation.VERTICAL)
    win.search_button = gtk.Button()
    win._sidebar_add_button = gtk.MenuButton()
    win._sidebar_view_button = gtk.MenuButton()
    win.search_container = gtk.Box()
    win.search_container.set_visible(False)       # as in the app, until search is opened
    win.search_entry = gtk.SearchEntry()
    win.search_container.append(win.search_entry)
    win.connection_scrolled = gtk.ScrolledWindow()
    win._sidebar_toolbar_clip = gtk.Box()
    sidebar.append(win.search_button)
    sidebar.append(win._sidebar_add_button)
    sidebar.append(win._sidebar_view_button)
    sidebar.append(win.search_container)
    build_sidebar_view_stack(win, sidebar)
    sidebar.append(win._sidebar_toolbar_clip)

    content = gtk.Box(orientation=gtk.Orientation.VERTICAL)
    win.tab_overview = gtk.Label(label="tabs")      # stands for the tabs
    win.tab_overview.set_vexpand(True)
    content.append(win.tab_overview)

    # The window's title row, switched as the main window switches it.
    from sshpilot.window import MainWindow

    win._content_title_stack = gtk.Stack()
    win._content_empty_title = gtk.Box()
    win._content_title_stack.add_named(win._content_empty_title, "empty")
    win._update_tab_button_visibility = types.MethodType(
        MainWindow._move_title_to_content_header, win)
    content.prepend(win._content_title_stack)

    paned = gtk.Paned()
    paned.set_start_child(sidebar)
    paned.set_end_child(content)
    paned.set_position(260)
    root = gtk.Box(orientation=gtk.Orientation.HORIZONTAL)
    root.append(build_view_rail(win))
    root.append(paned)
    win.set_child(root)
    win.set_default_size(1400, 760)
    win.present()
    pump_for(0.2)
    yield win
    view = getattr(win, "_config_sections_view", None)
    if view is not None:
        view._closing = True
    win.destroy()


def _sections(window, blocks=5):
    from sshpilot.sidebar_views import SECTIONS, show_view

    show_view(window, SECTIONS)
    view = window._config_sections_view
    assert view is not None
    assert pump_until(lambda: len(view.sidebar._rows) == blocks), len(view.sidebar._rows)
    return view


def _rows(view):
    return [view.sidebar._rows[block.uid] for block in view.editor.blocks]


def _selected_patterns(view):
    return getattr(view.editor.find_block(view.selected_uid), "patterns", None)


def test_the_rail_switches_the_whole_window(window):
    stack = window._sidebar_view_stack
    assert stack.get_visible_child_name() == "connections"
    assert _current(window) == "connections"
    assert window._config_sections_view is None          # made on first use

    _click(window, "sections")
    view = window._config_sections_view
    assert stack.get_visible_child_name() == "sections"
    assert pump_until(lambda: len(view.sidebar._rows) == 5)
    # The sidebar lists the blocks, each said to be what it is (a host by
    # its own address).
    assert view.sidebar_column.get_parent() is window._sidebar_sections_holder
    assert [(r.title.get_label(), r.caption.get_label()) for r in _rows(view)] == [
        ("Global Options", "All hosts"),
        ("web1", "192.0.2.77"),
        ("*.prod", "Host pattern"),
        ("Match host *.corp", "Match rule"),
        ("Host *", "Wildcard Host block"),
    ]
    # The content area shows the configuration in the tabs' place.
    assert view.get_visible() and not window.tab_overview.get_visible()
    assert view.get_parent() is window.tab_overview.get_parent()
    # Its controls are in the window's own title row: one bar, not two.
    title = window._content_title_stack
    assert title.get_visible_child() is view.header_widget
    assert view.switcher.get_ancestor(type(title)) is title
    for widget in (
        window._sidebar_toolbar_clip, window.search_button, window.search_container,
        window._sidebar_add_button, window._sidebar_view_button,
    ):
        assert not widget.get_visible()                  # the connections' own

    assert _current(window) == "sections"
    _click(window, "connections")
    assert stack.get_visible_child_name() == "connections"
    assert window.tab_overview.get_visible() and not view.get_visible()
    assert title.get_visible_child() is not view.header_widget
    for widget in (
        window._sidebar_toolbar_clip, window.search_button,
        window._sidebar_add_button, window._sidebar_view_button,
    ):
        assert widget.get_visible()


def _edit_user(view, value):
    """Type a value into the User option of the *.prod block."""
    prod = next(b for b in view.editor.blocks if b.patterns == "*.prod")
    view.select_block(prod.uid)
    user = next(o for o in prod.options if o.key == "User")
    field = view.structured.line_rows[user.uid]
    field.value.set_text(value)
    assert pump_until(lambda: view.dirty)
    return prod


def _click(window, name):
    window._view_rail_buttons[name].emit("clicked")


def _current(window):
    (name,) = [name for name, button in window._view_rail_buttons.items()
               if button.has_css_class("current")]
    return name


def _unsaved(window):
    """The rail says the configuration has unsaved changes."""
    dot = window._view_rail_unsaved_dot.get_visible()
    tooltip = window._view_rail_buttons["sections"].get_tooltip_text()
    assert dot == ("unsaved" in tooltip)
    return dot


def test_the_sections_are_edited_and_saved_there(window):
    view = _sections(window)
    assert view.embedded
    assert view.save_button.get_visible() and not view.save_button.get_sensitive()
    assert not view.sidebar_button.get_visible()         # the list is the main sidebar's
    assert not _unsaved(window)

    _edit_user(view, "deploy")
    assert view.save_button.get_sensitive()
    assert _unsaved(window)                                           # unsaved, said
    assert _current(window) == "sections"                             # still this view
    assert window.config_path.read_text() == CONFIG                   # not yet written

    view.save()
    assert pump_until(lambda: "User deploy" in window.config_path.read_text())
    assert pump_until(lambda: not view.dirty)
    assert not _unsaved(window)


def test_a_draft_is_kept_when_the_view_is_left(window):
    from sshpilot.sidebar_views import CONNECTIONS, leave_sections, refresh_sections, show_view

    view = _sections(window)
    _edit_user(view, "deploy")
    leave_sections(window)                    # a tab was selected
    assert window._sidebar_view_stack.get_visible_child_name() == "connections"
    assert _unsaved(window)                            # said from the other view too
    # Nothing reads the file over the draft: not a rebuild of the list...
    refresh_sections(window)
    # ...and not coming back.
    show_view(window, "sections")
    pump_for(0.5)
    assert view.dirty and "User deploy" in view.editor.text
    show_view(window, CONNECTIONS)
    assert view.dirty


def test_openings_go_to_the_view_at_the_place_asked(window):
    from sshpilot.sidebar_views import open_sections

    view = open_sections(window, host="web1")
    assert view is window._config_sections_view
    assert window._sidebar_view_stack.get_visible_child_name() == "sections"
    assert pump_until(lambda: _selected_patterns(view) == "web1"), _selected_patterns(view)

    # A new block is begun there, unsaved.
    open_sections(window, new_block=("*.lab", [("User", "lab")]))
    assert pump_until(lambda: _selected_patterns(view) == "*.lab")
    assert view.dirty and window.config_path.read_text() == CONFIG


def test_quitting_asks_about_unsaved_changes(window, monkeypatch):
    from sshpilot.sidebar_views import CONNECTIONS, confirm_quit, show_view

    went = []
    assert confirm_quit(window, lambda: went.append(1)) is False     # no view yet
    view = _sections(window)
    assert confirm_quit(window, lambda: went.append(1)) is False     # nothing unsaved

    _edit_user(view, "deploy")
    show_view(window, CONNECTIONS)
    asked = []
    monkeypatch.setattr(
        view, "_confirm_discard", lambda proceed, stay=None: asked.append(proceed)
    )
    assert confirm_quit(window, lambda: went.append(1)) is True      # closing waits
    assert window._sidebar_view_stack.get_visible_child_name() == "sections"  # shown what
    assert asked and not went
    asked[0]()                                # Discard
    assert went == [1]
    # The close that Discard asks for is not questioned again...
    assert confirm_quit(window, lambda: went.append(2)) is False
    # ...but that close may still be called off (running sessions): the
    # window stays, the draft is as unsaved as before and is asked about
    # at the next quit, and the editor goes on working.
    assert view.dirty and not view._closing
    assert confirm_quit(window, lambda: went.append(3)) is True
    assert len(asked) == 2 and went == [1]
    view.save()                               # its background work still reports back
    assert pump_until(lambda: "User deploy" in window.config_path.read_text())
    assert pump_until(lambda: not view.dirty)


def test_a_block_begun_while_the_file_is_read_again_is_kept(window):
    """Coming back to the view reads the file again, off the main loop. A
    new block asked for before that read is back was added to the old
    draft and then read away with it."""
    from sshpilot.sidebar_views import CONNECTIONS, open_sections, show_view

    view = _sections(window)
    show_view(window, CONNECTIONS)
    open_sections(window, new_block=("*.lab", [("User", "lab")]))     # shows it: reloads
    assert view._reloading                    # the read is not back yet
    assert pump_until(lambda: not view._reloading and view._loaded)
    assert pump_until(lambda: _selected_patterns(view) == "*.lab"), _selected_patterns(view)
    pump_for(0.5)
    assert [b.patterns for b in view.editor.blocks][-1] == "*.lab"    # still there
    assert view.dirty and window.config_path.read_text() == CONFIG


def test_an_edit_made_while_the_file_is_read_again_is_kept(window):
    from sshpilot.sidebar_views import CONNECTIONS, show_view

    view = _sections(window)
    show_view(window, CONNECTIONS)
    window.config_path.write_text(CONFIG + "\nHost other\n    User x\n")
    show_view(window, "sections")
    assert view._reloading
    _edit_user(view, "typed-meanwhile")
    assert pump_until(lambda: not view._reloading and view._loaded)
    pump_for(0.5)
    assert "User typed-meanwhile" in view.editor.text and view.dirty


def test_a_search_of_the_connections_is_not_left_filtering_out_of_sight(window):
    from sshpilot.sidebar_views import CONNECTIONS, show_view

    window.search_container.set_visible(True)
    window.search_entry.set_text("web")
    _sections(window)
    assert not window.search_container.get_visible()
    show_view(window, CONNECTIONS)
    assert window.search_container.get_visible()         # the query is in sight again
    assert window.search_entry.get_text() == "web"

    window.search_entry.set_text("")
    window.search_container.set_visible(False)           # search closed
    _sections(window)
    show_view(window, CONNECTIONS)
    assert not window.search_container.get_visible()     # and stays closed


def test_a_tab_selected_brings_the_connections_back(window):
    from sshpilot.sidebar_views import current_view, leave_sections

    view = _sections(window)
    leave_sections(window)                    # what selecting a tab calls
    assert current_view(window) == "connections"
    assert _current(window) == "connections"
    assert window.tab_overview.get_visible() and not view.get_visible()
    leave_sections(window)                    # already there: nothing to do
    assert current_view(window) == "connections"


def test_the_sections_follow_the_file(window):
    from sshpilot.sidebar_views import CONNECTIONS, refresh_sections, show_view

    view = _sections(window)
    prod = next(b for b in view.editor.blocks if b.patterns == "*.prod")
    view.sidebar.list.select_row(view.sidebar._rows[prod.uid])
    assert pump_until(lambda: view.selected_uid == prod.uid)

    window.config_path.write_text(CONFIG + "\nHost *.new\n    User fresh\n")
    refresh_sections(window)
    assert pump_until(lambda: len(view.sidebar._rows) == 6)
    # The block that was selected still is.
    assert pump_until(lambda: _selected_patterns(view) == "*.prod"), _selected_patterns(view)

    show_view(window, CONNECTIONS)
    window.config_path.write_text(CONFIG)
    refresh_sections(window)                  # not shown: nothing is read
    pump_for(0.4)
    assert len(view.sidebar._rows) == 6
    _sections(window)                         # shown again: read again (5 blocks)


def test_new_host_rule_asks_for_a_new_block(window):
    window.lookup_action("new-host-rule").activate(None)
    assert window.opened == [{"new_block": ("", ())}]


def test_without_the_background_service_the_connections_stay(window):
    window.client = object()                  # no capabilities to ask
    _click(window, "sections")
    assert window._sidebar_view_stack.get_visible_child_name() == "connections"
    assert _current(window) == "connections"
    assert window.toasts and "background service" in window.toasts[0]
    assert window.tab_overview.get_visible()


def test_the_rail_stays_with_the_sidebar_hidden(window):
    """The view shown again brings a hidden sidebar back, and never hides
    it; the other view brings the sidebar back too."""
    calls = []
    window._sidebar_visible = True

    def toggle(_button):
        window._sidebar_visible = not window._sidebar_visible
        calls.append(("toggle", window._sidebar_visible))

    def show(visible):
        window._sidebar_visible = visible
        calls.append(("show", visible))

    window.on_sidebar_toggle = toggle
    window._apply_sidebar_visible = show
    _click(window, "connections")             # the view shown: left as it is
    assert calls == [] and _current(window) == "connections"
    window._sidebar_visible = False           # hidden by F9
    _click(window, "connections")             # the view shown: brought back
    assert calls == [("show", True)] and _current(window) == "connections"
    _click(window, "sections")                # the other: shown, sidebar left
    assert len(calls) == 1 and _current(window) == "sections"
    window._sidebar_visible = False
    _click(window, "connections")             # the other, sidebar hidden: shown
    assert calls[-1] == ("show", True) and _current(window) == "connections"
    assert ("toggle", False) not in calls     # never hidden by the rail


def test_ctrl_f_is_the_search_of_the_view_on_screen(window):
    from sshpilot.sidebar_views import CONNECTIONS, focus_sections_search, show_view

    assert focus_sections_search(window) is False        # connections: their own search
    view = _sections(window)
    assert focus_sections_search(window) is True
    assert pump_until(lambda: view.target_entry.has_focus() or view.target_entry.get_focus_child())
    show_view(window, CONNECTIONS)
    assert focus_sections_search(window) is False


# --- views plugins add -------------------------------------------------------

def _lab(gtk):
    """A plugin's view, as ``ctx.ui.register_view``'s factory returns it."""
    from sshpilot.plugins.api import RailView

    calls = []
    view = RailView(
        gtk.Label(label="workspaces"), gtk.Label(label="details"),
        gtk.Button(label="New"),
        on_shown=lambda: calls.append("shown"),
        on_hidden=lambda: calls.append("hidden"),
        on_search=lambda: calls.append("search") or True,
    )
    return view, calls


def _add_lab(window, view, built=None):
    from sshpilot.sidebar_views import add_view

    def build():
        if built is not None:
            built.append(1)
        return view

    assert add_view(window, "demo:lab", "Lab", "network-server-symbolic", build,
                    plugin_id="demo")


def _connections_chrome(window):
    return (window._sidebar_toolbar_clip, window.search_button,
            window._sidebar_add_button, window._sidebar_view_button)


def test_a_plugin_view_takes_the_sidebar_and_the_content(window, gtk):
    from sshpilot.sidebar_views import focus_sections_search

    view, calls = _lab(gtk)
    built = []
    _add_lab(window, view, built)
    assert list(window._view_rail_buttons) == ["connections", "sections", "demo:lab"]
    assert built == []                                  # made on first use

    _click(window, "demo:lab")
    assert _current(window) == "demo:lab" and built == [1]
    stack = window._sidebar_view_stack
    assert stack.get_visible_child() is view.sidebar.get_parent()
    assert view.content.get_visible() and not window.tab_overview.get_visible()
    assert view.content.get_parent() is window.tab_overview.get_parent()
    assert window._content_title_stack.get_visible_child() is view.header
    assert not any(w.get_visible() for w in _connections_chrome(window))
    assert focus_sections_search(window) is True
    assert calls == ["shown", "search"]

    # Configuration next: the plugin's content leaves the screen, and only
    # one view's content is ever shown.
    _click(window, "sections")
    config = window._config_sections_view
    assert config.get_visible() and not view.content.get_visible()
    assert calls[-1] == "hidden"
    assert window._content_title_stack.get_visible_child() is config.header_widget

    _click(window, "demo:lab")
    assert view.content.get_visible() and not config.get_visible()
    _click(window, "connections")
    assert window.tab_overview.get_visible() and not view.content.get_visible()
    assert window._content_title_stack.get_visible_child() is window._content_empty_title
    assert all(w.get_visible() for w in _connections_chrome(window))
    assert built == [1]                                 # made once
    assert calls == ["shown", "search", "hidden", "shown", "hidden"]


def test_the_rail_stays_while_a_plugin_view_is_shown(window, gtk):
    """With the sidebar hidden the rail would go; a view keeps it, as the
    way back to the connections."""
    from sshpilot.sidebar_views import sync_rail_visibility

    view, _calls = _lab(gtk)
    _add_lab(window, view)
    _click(window, "demo:lab")
    window._sidebar_visible = False
    sync_rail_visibility(window)
    assert window.view_rail.get_visible()


def test_a_tab_selected_leaves_a_plugin_view(window, gtk):
    from sshpilot.sidebar_views import leave_sections

    view, _calls = _lab(gtk)
    _add_lab(window, view)
    _click(window, "demo:lab")
    leave_sections(window)
    assert _current(window) == "connections" and window.tab_overview.get_visible()


def test_a_plugin_view_removed_while_shown(window, gtk):
    from sshpilot.sidebar_views import remove_view

    view, calls = _lab(gtk)
    _add_lab(window, view)
    _click(window, "demo:lab")
    remove_view(window, "demo:lab")
    assert _current(window) == "connections"
    assert "demo:lab" not in window._view_rail_buttons
    assert window._sidebar_view_stack.get_child_by_name("demo:lab") is None
    assert view.sidebar.get_parent() is None and view.content.get_parent() is None
    assert view.header.get_parent() is None
    assert window.tab_overview.get_visible() and calls[-1] == "hidden"
    remove_view(window, "sections")                     # the app's own stay
    assert "sections" in window._view_rail_buttons


def test_a_view_that_cannot_be_made_leaves_the_connections(window, gtk):
    from sshpilot.sidebar_views import add_view

    def broken():
        raise RuntimeError("no")

    add_view(window, "demo:broken", "Broken", "network-server-symbolic", broken)
    add_view(window, "demo:empty", "Empty", "network-server-symbolic",
             lambda: object())                          # no widgets
    _click(window, "demo:broken")
    _click(window, "demo:empty")
    assert _current(window) == "connections"
    assert window.tab_overview.get_visible()
    assert window.toasts == ["Failed to open Broken", "Failed to open Empty"]


def test_without_the_rail_a_plugin_view_opens_as_a_tab(window, gtk):
    from gi.repository import Adw

    from sshpilot.sidebar_views import open_view, sync_rail_visibility

    window.tab_view = Adw.TabView()
    view, _calls = _lab(gtk)
    _add_lab(window, view)
    window._sidebar_visible = False                     # the rail goes with it
    sync_rail_visibility(window)
    assert not window.view_rail.get_visible()

    assert open_view(window, "demo:lab")
    assert window.tab_view.get_n_pages() == 1
    page = window.tab_view.get_selected_page()
    assert page.get_title() == "Lab"
    tab = page.get_child()
    paned = view.sidebar.get_parent()
    assert isinstance(paned, gtk.Paned) and paned.get_end_child() is view.content
    assert paned.get_ancestor(gtk.Box) is tab and view.header.get_ancestor(gtk.Box)
    assert view.header.is_ancestor(tab)
    assert _current(window) == "connections"            # the window's view stays
    assert open_view(window, "demo:lab")                # focused, not doubled
    assert window.tab_view.get_n_pages() == 1

    # The rail back: the view leaves its tab for the window.
    window._sidebar_visible = True
    sync_rail_visibility(window)
    _click(window, "demo:lab")
    assert _current(window) == "demo:lab"
    assert view.content.get_parent() is window.tab_overview.get_parent()
    assert window._content_title_stack.get_visible_child() is view.header
    assert pump_until(lambda: window.tab_view.get_n_pages() == 0)


def test_with_the_rail_open_view_shows_it_in_the_window(window, gtk):
    from sshpilot.sidebar_views import open_view

    view, _calls = _lab(gtk)
    _add_lab(window, view)
    assert open_view(window, "demo:lab")
    assert _current(window) == "demo:lab"
