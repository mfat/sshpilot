"""Real GTK: links carry a badge in the list and grid views, other rows do not."""

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def _pump(iterations: int = 120) -> None:
    context = GLib.MainContext.default()
    for _ in range(iterations):
        while context.pending():
            context.iteration(False)


def _badges(widget, out):
    """{row position: badge visible} for every bound cell under *widget*."""
    badge = getattr(widget, "link_badge", None)
    if badge is not None and widget.get_mapped():
        out[widget.drag_position] = badge.get_visible()
    child = widget.get_first_child()
    while child is not None:
        _badges(child, out)
        child = child.get_next_sibling()
    return out


@pytest.mark.parametrize("view", ["list", "grid"])
def test_only_links_are_badged(view):
    from sshpilot.file_manager.common import FileEntry
    from sshpilot.file_manager.pane import FilePane

    pane = FilePane("Local")
    window = Gtk.Window()
    window.set_default_size(700, 600)
    window.set_child(pane)
    window.present()
    try:
        pane._stack.set_visible_child_name(view)
        pane.show_entries(
            "/srv",
            [
                FileEntry("docs", True, 0, 1700000000.0),
                FileEntry("www", False, 4, 1700000000.0, is_link=True, links_to_dir=True),
                FileEntry("a.txt", False, 4, 1700000000.0),
                FileEntry("b-link.txt", False, 4, 1700000000.0, is_link=True),
            ],
        )
        _pump()
        assert [e.name for e in pane._entries] == ["docs", "www", "a.txt", "b-link.txt"]
        assert _badges(pane, {}) == {0: False, 1: True, 2: False, 3: True}

        # Cells are pooled: a folder without links must not inherit a badge.
        pane.show_entries("/", [FileEntry("plain", True, 0, 1700000000.0)])
        _pump()
        assert _badges(pane, {}) == {0: False}
    finally:
        window.destroy()
        _pump(20)
