"""Real widgets: focus after Reconnect, the editor's Undo, menu placement."""
import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def _pump(until, seconds=5.0):
    import time

    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while not until() and time.monotonic() < deadline:
        context.iteration(False)
        time.sleep(0.002)
    return bool(until())


def test_hiding_the_banner_gives_the_keyboard_to_the_terminal():
    """Reconnect hides the button that was clicked. Left to GTK, the focus
    went to the next button in the window, and typing pressed that."""
    from types import SimpleNamespace

    from sshpilot.terminal import TerminalWidget

    banner, terminal = Gtk.Box(), Gtk.Entry()
    reconnect, other = Gtk.Button(label="Reconnect"), Gtk.Button(label="New Local Terminal")
    banner.append(reconnect)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    for child in (other, terminal, banner):
        box.append(child)
    window = Gtk.Window(child=box)
    window.present()
    stub = SimpleNamespace(
        get_root=lambda: window, disconnected_banner=banner,
        backend=SimpleNamespace(grab_focus=terminal.grab_focus),
    )

    def inside(widget):
        focus = window.get_focus()
        return focus is not None and (focus is widget or focus.is_ancestor(widget))

    try:
        assert _pump(window.get_mapped)
        reconnect.grab_focus()
        assert inside(banner)
        TerminalWidget._take_focus_from_banner(stub)
        assert inside(terminal)
        # Focus elsewhere is the user's: a banner that goes away by itself
        # does not take it.
        other.grab_focus()
        TerminalWidget._take_focus_from_banner(stub)
        assert inside(other)
    finally:
        window.destroy()


def test_undo_and_redo_buttons_follow_the_edit():
    """The handlers asked the buffer for ``can_undo``, which GTK 4 does not
    have, so the buttons never lit up."""
    import gi

    try:
        gi.require_version("GtkSource", "5")
        from gi.repository import GtkSource
    except (ValueError, ImportError):
        pytest.skip("needs GtkSourceView 5")
    from types import SimpleNamespace

    from sshpilot.text_editor import RemoteFileEditorWindow as Editor

    buffer = GtkSource.Buffer()
    editor = SimpleNamespace(
        _undo_button=Gtk.Button(sensitive=False), _redo_button=Gtk.Button(sensitive=False)
    )
    buffer.connect("notify::can-undo", lambda *a: Editor._on_undo_state_changed(editor, *a))
    buffer.connect("notify::can-redo", lambda *a: Editor._on_redo_state_changed(editor, *a))
    buffer.begin_user_action()
    buffer.insert_at_cursor("two")
    buffer.end_user_action()
    assert editor._undo_button.get_sensitive()
    assert not editor._redo_button.get_sensitive()
    buffer.undo()
    assert editor._redo_button.get_sensitive()
    assert not editor._undo_button.get_sensitive()
