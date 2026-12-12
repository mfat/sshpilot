"""Real GTK and a real folder: the local pane follows changes made elsewhere
without moving the view, the selection or the rows it already shows."""

import os
import time

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def _pump_until(condition, timeout=8.0) -> bool:
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        if condition():
            return True
        time.sleep(0.01)
    return False


def _pump(seconds=0.5):
    _pump_until(lambda: False, seconds)


@pytest.fixture
def host(tmp_path):
    from sshpilot.file_manager.pane import FilePane
    from sshpilot.file_manager_window import FileManagerWindow

    class Host:
        """The parts of the window that load and watch the local folder."""

        _load_local = FileManagerWindow._load_local
        _scan_local = staticmethod(FileManagerWindow._scan_local)
        _watch_local_folder = FileManagerWindow._watch_local_folder
        _update_watched_local = FileManagerWindow._update_watched_local
        _start_local_count_pass = FileManagerWindow._start_local_count_pass

        def __init__(self):
            self._left_pane = FilePane("Local")
            self._refreshing_panes = set()
            self.toasts = []
            self._left_pane.show_toast = lambda *a, **k: self.toasts.append(a)

        def _local_pane(self):
            return self._left_pane

        def _apply_pending_highlight(self, _pane):
            pass

    host = Host()
    pane = host._left_pane
    pane.set_remote(False)
    window = Gtk.Window()
    window.set_default_size(700, 400)
    window.set_child(pane)
    window.present()
    try:
        yield host
    finally:
        host._watch_local_folder(None)
        window.destroy()
        _pump(0.2)


def _names(pane):
    return [entry.name for entry in pane._entries]


def _bound(widget, out):
    """{position: name shown} for every mapped name cell."""
    label = getattr(widget, "name_label", None)
    if label is not None and widget.get_mapped():
        out[widget.drag_position] = label.get_text()
    child = widget.get_first_child()
    while child is not None:
        _bound(child, out)
        child = child.get_next_sibling()
    return out


def test_outside_changes_appear(host, tmp_path):
    pane = host._left_pane
    (tmp_path / "docs").mkdir()
    (tmp_path / "b.txt").write_text("b")
    host._load_local(str(tmp_path))
    _pump(0.3)

    (tmp_path / "a-link").symlink_to("docs")
    assert _pump_until(lambda: _names(pane) == ["a-link", "docs", "b.txt"])
    assert pane._entries[0].links_to_dir

    (tmp_path / "b.txt").rename(tmp_path / "c.txt")
    assert _pump_until(lambda: _names(pane) == ["a-link", "docs", "c.txt"])

    (tmp_path / "c.txt").write_text("longer")
    assert _pump_until(lambda: pane._entries[2].size == 6)

    (tmp_path / "a-link").unlink()
    assert _pump_until(lambda: _names(pane) == ["docs", "c.txt"])
    _pump(0.2)
    # Rows that only moved know their new place (drags and menus use it).
    assert _bound(pane, {}) == {0: "docs", 1: "c.txt"}
    assert host.toasts == []


def test_view_selection_and_focus_stay_put(host, tmp_path):
    pane = host._left_pane
    for index in range(200):
        (tmp_path / f"file{index:03}").write_text("x")
    host._load_local(str(tmp_path))
    _pump(0.3)
    pane._scroll_to_position(120)
    pane._selection_model.select_item(120, True)
    _pump(0.5)
    adjustment = pane._stack.get_visible_child().get_vadjustment()
    assert adjustment.get_value() > 0

    def _screen_rows():
        return sorted(_bound(pane._list_view, {}).values())

    top = adjustment.get_value()
    (tmp_path / "zzz").write_text("x")
    assert _pump_until(lambda: "zzz" in _names(pane))
    _pump(0.3)
    assert adjustment.get_value() == top
    assert [e.name for e in pane.get_selected_entries()] == ["file120"]

    # A row added above shifts the list, but the same files stay in view.
    focus = pane.get_root().get_focus()
    (tmp_path / "aaa").write_text("x")
    assert _pump_until(lambda: "aaa" in _names(pane))
    _pump(0.3)
    assert [e.name for e in pane.get_selected_entries()] == ["file120"]
    assert "file120" in _screen_rows()
    assert pane.get_root().get_focus() is focus

    # The selected file itself changes.
    (tmp_path / "file120").write_text("longer")
    assert _pump_until(lambda: pane.get_selected_entries()[0].size == 6)
    assert [e.name for e in pane.get_selected_entries()] == ["file120"]
    assert adjustment.get_value() > 0


def test_waits_for_a_drag_and_follows_navigation(host, tmp_path):
    from sshpilot.file_manager.pane import FilePane

    pane = host._left_pane
    sub = tmp_path / "sub"
    sub.mkdir()
    host._load_local(str(tmp_path))
    _pump(0.3)

    FilePane._active_drag_source = lambda: pane
    try:
        (tmp_path / "new").write_text("x")
        _pump(1.0)
        assert _names(pane) == ["sub"]
    finally:
        FilePane._active_drag_source = None
    assert _pump_until(lambda: _names(pane) == ["sub", "new"])

    host._load_local(str(sub))
    (tmp_path / "elsewhere").write_text("x")
    (sub / "inside").write_text("x")
    assert _pump_until(lambda: _names(pane) == ["inside"])
    assert host._local_watch.path == str(sub)

    # A folder that cannot be opened leaves the shown one watched.
    host._load_local(str(tmp_path / "missing"))
    assert host._local_watch.path == str(sub)

    host._watch_local_folder(None)
    (sub / "unseen").write_text("x")
    _pump(1.0)
    assert _names(pane) == ["inside"]


def test_folder_deleted_elsewhere_is_quiet(host, tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    host._load_local(str(sub))
    _pump(0.2)
    os.rmdir(sub)
    _pump(1.0)
    assert host.toasts == []
