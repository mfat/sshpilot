"""A closed menu leaves its parent at once, or later where GTK could crash."""
import time

import pytest

from tests._gui_harness import requires_gui

Gtk, _Adw, _Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def _menu():
    parent = Gtk.Box()
    popover = Gtk.Popover()
    popover.set_parent(parent)
    return parent, popover


def test_a_menu_is_detached_at_once_where_gtk_is_fixed(monkeypatch):
    from sshpilot.gtk import closed_menu

    monkeypatch.setattr(closed_menu, "gtk_survives_detached_menus", lambda: True)
    _parent, popover = _menu()
    closed_menu.detach_closed_menu(popover)
    assert popover.get_parent() is None
    closed_menu.detach_closed_menu(popover)  # again: nothing to do


def test_older_gtk_keeps_the_menu_until_the_pointer_has_moved_on(monkeypatch):
    from sshpilot.gtk import closed_menu

    monkeypatch.setattr(closed_menu, "gtk_survives_detached_menus", lambda: False)
    parent, popover = _menu()
    closed_menu.detach_closed_menu(popover)
    closed_menu.detach_closed_menu(popover)
    assert popover.get_parent() is parent
    deadline = time.monotonic() + 60
    while popover.get_parent() is not None and time.monotonic() < deadline:
        GLib.MainContext.default().iteration(True)
    assert popover.get_parent() is None


def test_older_gtk_lets_the_menu_go_with_its_parent(monkeypatch):
    from sshpilot.gtk import closed_menu

    monkeypatch.setattr(closed_menu, "gtk_survives_detached_menus", lambda: False)
    parent, popover = _menu()
    closed_menu.detach_closed_menu(popover)
    parent.run_dispose()
    assert popover.get_parent() is None
