"""A narrow pane's toolbar turns compact: the location button shows only
its icon, Search and Reload leave (they stay in the view menu), Up stays,
Forward shows only when usable, and the Access column hides. A wide pane
shows all."""

from __future__ import annotations

import os

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def _save(widget, path):
    if not path:
        return
    paintable = Gtk.WidgetPaintable.new(widget)
    snap = Gtk.Snapshot()
    paintable.snapshot(snap, widget.get_width(), widget.get_height())
    texture = widget.get_native().get_renderer().render_texture(snap.to_node(), None)
    texture.save_to_png(path)


def test_narrow_panes_get_a_compact_toolbar(phase14_harness):
    h = phase14_harness
    shots = os.environ.get("SSHPILOT_TEST_SHOTS")
    win = h.gui.window
    controller = h.open_file_manager(h.add_password_connection("P14COMPACT"))
    right = controller._right_pane
    toolbar = right.toolbar
    controls = toolbar.controls

    # One pane, wide: everything shown; the folder is loaded first, so the
    # later shrink happens with the path already in the bar.
    controller.set_single_pane(True)
    h.pump_until(
        lambda: toolbar.get_width() >= 720 and not toolbar.is_compact()
        and right._current_path not in (None, "", "/"),
        timeout=10, label="wide, folder shown",
    )
    assert controller._remote_host_label.get_visible()
    assert controls.up_button.get_visible() and controls.refresh_button.get_visible()
    assert toolbar.search_button.get_visible()
    assert controls.forward_button.get_visible()
    assert right._list_columns["access"].get_visible()
    h.pump(500)
    if shots:
        _save(win, os.path.join(shots, "full-one-pane.png"))

    # Two panes: narrow, compact.
    controller.set_single_pane(False)
    h.pump_until(lambda: toolbar.is_compact(), timeout=5, label="compact")
    assert toolbar.get_width() < 720
    assert not controller._remote_host_label.get_visible()
    assert controls.up_button.get_visible()
    assert not toolbar.search_button.get_visible()
    assert not controls.refresh_button.get_visible()
    assert controls.forward_button.get_visible() == controls.forward_button.get_sensitive()
    assert not right._list_columns["access"].get_visible()
    h.pump(500)
    if shots:
        _save(win, os.path.join(shots, "compact-two-panes.png"))
    # The path bar still shows the current folder: what is drawn at its
    # right edge is the last folder button (not only the scroll value).
    from gi.repository import Graphene
    scroller = right.toolbar.path_bar._crumb_scroller
    ok, pt = scroller.compute_point(
        win, Graphene.Point().init(scroller.get_width() * 0.8, scroller.get_height() / 2)
    )
    node = win.pick(pt.x, pt.y, Gtk.PickFlags.DEFAULT)
    while node is not None and not isinstance(node, Gtk.Button):
        node = node.get_parent()
    last = right.toolbar.path_bar._crumbs.get_last_child()
    assert node is last, (node and node.get_label(), last.get_label())

    # With its button hidden, the menu's Search in Folder still searches.
    right._menu_action_group.activate_action("search", None)
    h.pump_until(toolbar.is_searching, timeout=5, label="searching")
    assert toolbar._location_stack.get_visible_child_name() == "search"
    toolbar.set_searching(False)
    h.pump(300)

    # One pane again: everything back.
    controller.set_single_pane(True)
    h.pump_until(lambda: not toolbar.is_compact(), timeout=5, label="not compact again")
    assert controls.up_button.get_visible()

    # Search and Reload stay reachable from the view menu.
    group = right._menu_action_group
    assert group.has_action("reload") and group.has_action("search")
