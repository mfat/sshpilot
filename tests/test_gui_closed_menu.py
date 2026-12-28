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


def test_older_gtk_keeps_the_menu_while_the_pointer_rests_in_it(monkeypatch):
    """GTK 4.14 died here: the pointer had not moved since the menu closed."""
    from sshpilot.gtk import closed_menu

    monkeypatch.setattr(closed_menu, "gtk_survives_detached_menus", lambda: False)
    monkeypatch.setattr(closed_menu, "_DELAY_MS", 1)
    parent, popover = _menu()
    window = Gtk.Window(child=parent)
    popover.set_state_flags(Gtk.StateFlags.PRELIGHT, False)
    closed_menu.detach_closed_menu(popover)
    pump_for(0.1)
    assert popover.get_parent() is parent
    popover.unset_state_flags(Gtk.StateFlags.PRELIGHT)
    pump_until(lambda: popover.get_parent() is None)
    window.destroy()


def test_older_gtk_keeps_the_parent_alive_while_the_menu_waits(monkeypatch):
    """A parent collected by Python goes without a "destroy": the menu was left
    pointing at freed memory."""
    import gc

    from sshpilot.gtk import closed_menu

    monkeypatch.setattr(closed_menu, "gtk_survives_detached_menus", lambda: False)
    monkeypatch.setattr(closed_menu, "_DELAY_MS", 1)
    parent, popover = _menu()
    parent.callbacks = [parent]
    freed = parent.weak_ref()
    closed_menu.detach_closed_menu(popover)
    del parent
    gc.collect()
    assert freed() is not None
    pump_until(lambda: popover.get_parent() is None)


def _host_picker(anchor):
    from sshpilot.host_picker import show_host_picker

    class host:
        nickname, hostname, username = "web", "10.0.0.1", "me"

    return show_host_picker(None, anchor, lambda _c: None, connections=[host])


def _peek_hint(anchor):
    from sshpilot.sidebar_peek_hint import _build_popover

    popover, _button = _build_popover(anchor, None)
    popover.popup()
    return popover


def _grip_hint(anchor):
    from types import SimpleNamespace

    from sshpilot.sidebar_grip_hint import _build_popover

    popover, _button = _build_popover(SimpleNamespace(connection_list=anchor), anchor)
    popover.popup()
    return popover


@pytest.mark.parametrize("show", [_host_picker, _peek_hint, _grip_hint])
def test_older_gtk_keeps_these_after_they_close(show, monkeypatch):
    from sshpilot.gtk import closed_menu

    monkeypatch.setattr(closed_menu, "gtk_survives_detached_menus", lambda: False)
    monkeypatch.setattr(closed_menu, "_DELAY_MS", 600_000)
    window, anchor = Gtk.Window(), Gtk.Button(label="x")
    window.set_child(anchor)
    window.present()
    pump_until(window.get_mapped)
    popover = show(anchor)
    pump_until(popover.get_mapped)
    popover.popdown()
    pump_until(lambda: not popover.get_visible())
    pump_for(0.1)
    assert popover.get_parent() is anchor
    window.destroy()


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
    assert not menu.get_visible() and menu.get_parent() is None


def _drop_old_gtk_tooltip_messages(messages):
    """GTK 4.14 leaves its tooltip timer running when an open menu goes, and
    then looks for the pointer in it: two messages, no harm. Wait for that
    timer (500 ms) here, or the next test gets them."""
    from sshpilot.gtk.closed_menu import gtk_survives_detached_menus

    if gtk_survives_detached_menus():
        return
    fired = []
    _GLib.timeout_add(1000, fired.append, True, priority=_GLib.PRIORITY_LOW)
    pump_until(lambda: fired)
    known = ("gdk_surface_get_device_position: assertion 'GDK_IS_SURFACE (surface)' failed",
             "_gtk_widget_find_at_coords: assertion 'GDK_IS_SURFACE (surface)' failed")
    messages.found = [m for m in messages.found if not m.endswith(known)]


def test_an_open_menu_goes_with_its_row(rows, _no_gtk_errors):
    menu = _show(rows.get_row_at_index(0), [])
    pump_until(menu.get_mapped)
    rows.remove(rows.get_row_at_index(0))
    pump_for(0.1)
    assert menu.get_parent() is None and not menu.get_mapped()
    _drop_old_gtk_tooltip_messages(_no_gtk_errors)
