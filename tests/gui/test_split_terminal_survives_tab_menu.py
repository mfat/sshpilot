"""A terminal moved between a tab and a split pane stays where it was put.

The tab menu keeps the page it last opened on. Splitting a tab from its menu
and right-clicking the new tab let go of the old page, whose container still
claimed the terminal and pulled it out of its pane: the pane went blank.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_split_terminal_survives_tab_menu.py
"""

from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def _wait(gui, done, what):
    for _ in range(600):
        if done():
            return
        gui.pump(100)
    raise AssertionError(what)


def _local_tab(gui):
    gui.open_local_tabs(1)
    gui.pump(500)
    page = gui.window.tab_view.get_selected_page()
    return page, page.get_child()


def test_right_click_after_splitting_from_the_menu(gui):
    win = gui.window
    page, terminal = _local_tab(gui)
    win._on_tab_setup_menu(win.tab_view, page)  # right click
    win.lookup_action("tabmenu-layout-horizontal").activate(None)
    del page
    _wait(gui, lambda: terminal.get_mapped() and terminal.is_ancestor(
        win.tab_view.get_selected_page().get_child()), "the terminal never reached its pane")
    split_page = win.tab_view.get_selected_page()

    win._on_tab_setup_menu(win.tab_view, split_page)  # right click again
    gui.pump(100)
    assert terminal.is_ancestor(split_page.get_child())
    assert terminal.get_mapped()


def test_pane_moved_to_its_own_tab_outlives_the_pane(gui):
    win = gui.window
    svt = win._create_split_view_tab()
    pane = svt._panes[0]
    pane.add_local_terminal()
    gui.pump(500)
    [terminal] = pane.get_terminals()
    old_page = pane._inner_tab_view.get_page(terminal)
    svt.move_pane_to_own_tab(pane)
    gui.pump(500)
    assert terminal.get_mapped()

    del pane, svt, old_page  # whatever was still holding the old place
    import gc
    gc.collect()
    gui.pump(200)
    assert terminal.get_parent() is not None and terminal.get_mapped()
