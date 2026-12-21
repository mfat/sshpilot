"""The path bar's list of favorite and recent folders closes on a click
anywhere outside it, also on a part of the window that takes no focus (the
header bar), while clicks in the list itself still work. Real X clicks
(xdotool) on the app's display."""

from __future__ import annotations

import os
import re
import shutil
import subprocess

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = [
    pytest.mark.gui,
    pytest.mark.skipif(shutil.which("xdotool") is None, reason="needs xdotool"),
    pytest.mark.skipif(
        os.environ.get("GDK_BACKEND") == "wayland",
        reason="drives real X input with xdotool; needs the X11 display",
    ),
]


def _env(win):
    env = dict(os.environ)
    env["DISPLAY"] = win.get_display().get_name()
    return env


def _click_at(win, x, y, *, settle=True):
    if not settle:
        # Move and click in one go. Without a window manager the field never
        # holds the keyboard focus for real, so a pause over the list lets a
        # stray focus change close it (not seen on a desktop).
        subprocess.run(
            ["xdotool", "mousemove", str(int(x)), str(int(y)), "click", "1"],
            env=_env(win), check=True,
        )
        return
    # Move first and let the app see the pointer arrive, then click.
    subprocess.run(
        ["xdotool", "mousemove", str(int(x)), str(int(y))], env=_env(win), check=True
    )
    ctx = GLib.MainContext.default()
    for _ in range(30):
        ctx.iteration(False)
    subprocess.run(["xdotool", "click", "1"], env=_env(win), check=True)


def _click_in_popover(win, popover, widget, x, y):
    from gi.repository import Graphene
    geo = subprocess.run(
        ["xdotool", "getwindowgeometry", str(popover.get_surface().get_xid())],
        env=_env(win), capture_output=True, text=True, check=True,
    ).stdout
    px, py = map(int, re.search(r"Position: (-?\d+),(-?\d+)", geo).groups())
    tx, ty = popover.get_native().get_surface_transform()
    ok, pt = widget.compute_point(popover, Graphene.Point().init(x, y))
    assert ok
    _click_at(win, px + tx + pt.x, py + ty + pt.y, settle=False)


def _empty_header_spot(win):
    """A point of the header bar with no button, tab or field under it."""
    from gi.repository import Graphene
    end = win._headerbar_end_box
    ok, base = end.compute_point(win, Graphene.Point().init(0, end.get_height() / 2))
    for dx in range(10, 800, 10):
        picked = win.pick(base.x - dx, base.y, Gtk.PickFlags.DEFAULT)
        node = picked
        while node is not None:
            if isinstance(node, (Gtk.Button, Gtk.Text)) or node.get_css_name() == "tab":
                break
            node = node.get_parent()
        if picked is not None and node is None:
            return base.x - dx, base.y
    pytest.fail("no empty spot in the header bar")


def test_list_closes_on_a_header_click_and_list_clicks_work(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    controller = h.open_file_manager(h.add_password_connection("P14PATHBAR"))
    pane = controller._left_pane
    bar = pane.toolbar.path_bar
    book = pane._location_book()
    book.set_favorite("local", "/tmp", True)
    book.set_favorite("local", "/var", True)
    win.present()
    h.pump(800)

    def _open():
        # Opening is not under test here (a real first click after start-up
        # can land before the window takes input); the clicks that close or
        # use the list are real.
        bar.begin_edit()
        h.pump_until(lambda: bar._popover.get_visible(), timeout=5, label="list open")
        h.pump(500)  # placed on screen

    _open()
    x, y = _empty_header_spot(win)
    sx, sy = win.get_native().get_surface_transform()
    _click_at(win, x + sx, y + sy)
    h.pump_until(lambda: not bar.is_editing(), timeout=5, label="closed by header click")
    assert not bar._popover.get_visible()
    h.pump(800)  # let the header's own press handling (window drag) finish

    # The x of a favorite removes it and leaves the list open.
    _open()
    row = bar._list.get_row_at_index(1)
    assert row._fm_path == "/tmp"
    remove = row.get_child().get_last_child()
    _click_in_popover(win, bar._popover, remove, remove.get_width() / 2, remove.get_height() / 2)
    h.pump_until(lambda: book.favorites("local") == ["/var"], timeout=5, label="favorite removed")
    h.pump(300)
    assert bar.is_editing() and bar._popover.get_visible()

    # A row goes to its folder.
    row = bar._list.get_row_at_index(1)
    assert row._fm_path == "/var"
    _click_in_popover(win, bar._popover, row, 60, row.get_height() / 2)
    h.pump_until(lambda: pane._current_path == "/var", timeout=10, label="went to /var")
    assert not bar.is_editing()


def _visible_popover_menus(widget):
    found = []

    def _walk(node):
        while node is not None:
            if isinstance(node, Gtk.PopoverMenu) and node.get_visible():
                found.append(node)
            _walk(node.get_first_child())
            node = node.get_next_sibling()

    _walk(widget.get_first_child())
    return found


def test_right_click_in_the_field_keeps_its_menu(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    controller = h.open_file_manager(h.add_password_connection("P14PATHMENU"))
    pane = controller._left_pane
    bar = pane.toolbar.path_bar
    win.present()
    h.pump(800)
    subprocess.run(
        ["xdotool", "windowfocus", "--sync", str(win.get_surface().get_xid())],
        env=_env(win), check=True,
    )
    h.pump_until(lambda: win.is_active(), timeout=5, label="window active")

    # The toolbar is part of the pane, not a window handle (a right-click on
    # one opens the desktop's window menu and a drag moves the window).
    assert not isinstance(pane.toolbar.get_first_child(), Gtk.WindowHandle)

    bar.begin_edit()
    h.pump(500)
    entry = bar.entry
    from gi.repository import Graphene
    ok, pt = entry.compute_point(win, Graphene.Point().init(entry.get_width() / 3, entry.get_height() / 2))
    sx, sy = win.get_native().get_surface_transform()
    subprocess.run(
        ["xdotool", "mousemove", str(int(pt.x + sx)), str(int(pt.y + sy)), "click", "3"],
        env=_env(win), check=True,
    )
    h.pump_until(lambda: _visible_popover_menus(entry), timeout=5, label="context menu open")
    h.pump(1000)  # longer than the field's focus-leave delay
    assert _visible_popover_menus(entry), "the context menu closed"
    assert bar.is_editing()


def test_current_folder_button_opens_the_field(phase14_harness):
    """As in Nautilus: the current folder's button opens the field for
    typing (it used to go to the same folder, a reload); another folder's
    button goes there."""
    h = phase14_harness
    win = h.gui.window
    controller = h.open_file_manager(h.add_password_connection("P14CRUMB"))
    pane = controller._right_pane
    bar = pane.toolbar.path_bar
    controller.set_single_pane(True)
    win.present()
    h.pump_until(lambda: (pane._current_path or "").count("/") >= 2, timeout=10, label="folder shown")
    h.pump(800)
    subprocess.run(
        ["xdotool", "windowfocus", "--sync", str(win.get_surface().get_xid())],
        env=_env(win), check=True,
    )
    shown = pane._current_path
    reloads = []
    original = pane._on_refresh_clicked
    pane._on_refresh_clicked = lambda *a: (reloads.append(True), original(*a))
    navigated = []
    bar.connect("location-chosen", lambda _b, path: navigated.append(path))

    from gi.repository import Graphene
    current = bar._crumbs.get_last_child()
    ok, pt = current.compute_point(win, Graphene.Point().init(current.get_width() / 2, current.get_height() / 2))
    sx, sy = win.get_native().get_surface_transform()
    _click_at(win, pt.x + sx, pt.y + sy)
    h.pump_until(bar.is_editing, timeout=5, label="field open")
    assert navigated == [] and reloads == [] and pane._current_path == shown
    bar.end_edit()
    h.pump(500)

    # The parent folder's button goes there.
    parent = bar._crumbs.get_last_child().get_prev_sibling().get_prev_sibling()
    ok, pt = parent.compute_point(win, Graphene.Point().init(parent.get_width() / 2, parent.get_height() / 2))
    _click_at(win, pt.x + sx, pt.y + sy)
    h.pump_until(lambda: navigated, timeout=5, label="went to parent")
    assert navigated == [parent.get_tooltip_text()]
