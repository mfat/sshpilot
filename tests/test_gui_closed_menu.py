"""A closed menu leaves its parent at once, or later where GTK could crash; one
whose row is gone is not opened."""
import pytest

from tests._gui_harness import requires_gui
from tests.waiting import pump_for, pump_until

Gtk, _Adw, _Gio, _GLib = requires_gui()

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
    pump_until(lambda: popover.get_parent() is None)


def test_older_gtk_lets_the_menu_go_with_its_parent(monkeypatch):
    from sshpilot.gtk import closed_menu

    monkeypatch.setattr(closed_menu, "gtk_survives_detached_menus", lambda: False)
    parent, popover = _menu()
    closed_menu.detach_closed_menu(popover)
    parent.run_dispose()
    assert popover.get_parent() is None


@pytest.fixture
def rows():
    window, rows = Gtk.Window(), Gtk.ListBox()
    window.set_child(rows)
    for name in "ab":
        rows.append(Gtk.ListBoxRow(child=Gtk.Label(label=name)))
    window.present()
    pump_until(window.get_mapped)
    yield rows
    window.destroy()


def _show(row, closed):
    from sshpilot.context_menu import IconContextMenu

    menu = IconContextMenu()
    menu.add_section(menu.add_item("edit-symbolic", "Edit", lambda: None))
    return menu.show(row, on_closed=closed.append)


def test_a_menu_whose_row_was_replaced_is_let_go_not_opened(rows):
    """GTK died here: the list was drawn again between click and menu."""
    closed = []
    menu = _show(rows.get_row_at_index(0), closed)
    rows.remove(rows.get_row_at_index(0))
    pump_until(lambda: closed)
    assert closed == [menu] and not menu.get_visible()
    assert menu.get_parent() is None


def test_a_menu_on_a_row_that_stays_opens(rows):
    closed = []
    menu = _show(rows.get_row_at_index(0), closed)
    pump_until(menu.get_mapped)
    pump_for(0.1)
    assert closed == []
    menu.popdown()
    pump_until(lambda: closed)
    menu.unparent()


def test_a_menu_whose_row_is_kept_elsewhere_is_not_opened_either(rows):
    closed = []
    row = rows.get_row_at_index(0)
    menu = _show(row, closed)
    rows.remove(row)
    pump_until(lambda: closed)
    assert not menu.get_visible()
    menu.unparent()


def test_an_open_menu_goes_with_its_row(rows):
    menu = _show(rows.get_row_at_index(0), [])
    pump_until(menu.get_mapped)
    rows.remove(rows.get_row_at_index(0))
    pump_for(0.1)
    assert menu.get_parent() is None and not menu.get_mapped()
