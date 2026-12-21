"""Exercise the real window controller without a remote RDP server."""

from unittest.mock import Mock

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def test_connected_rdp_tab_can_leave_fullscreen(phase14_harness, monkeypatch):
    from sshpilot.rdp_tab import RdpTab

    window = phase14_harness.gui.window
    monkeypatch.setattr(RdpTab, "connect_session", lambda self: None)
    monkeypatch.setattr(window.terminal_manager, "record_last_used", Mock())
    connection = Mock(id="fullscreen-test", nickname="Desktop", host="desk.example")
    tab = window.open_rdp_tab(connection, {"host": "desk.example", "display_mode": "fullscreen"})
    assert not window.is_fullscreen_active()
    # A focusable stand-in for the RDP view. Not a text field: closing the
    # tab destroys it while focused, and on Wayland GTK's input method then
    # touches the dead widget and crashes the process after the test.
    display = Gtk.Button(label="RDP")
    tab._overlay.set_child(display)
    tab._display = display
    try:
        status_bar = window.host_status_bar
        status_bar.sync()
        assert status_bar.get_visible()
        tab._on_connected(display)
        assert window.fullscreen_controller.terminal_presentation_active
        assert window.fullscreen_button.get_visible()
        # The desktop gets the whole window: no status bar under it.
        assert not status_bar.get_visible()
        window.fullscreen_button.emit("clicked")
        assert not window.is_fullscreen_active()
        assert status_bar.get_visible()
    finally:
        tab._display = None
        window.close_rdp_tab(tab)


def _f11_keycode():
    """F11's hardware keycode on the first group and level, from GDK.

    ``xdotool key F11`` can pick a key that needs a modifier on Xvfb's map,
    so the app sees Alt+F11 and the shortcut never fires; a keycode is exact.
    """
    from gi.repository import Gdk

    ok, keys = Gdk.Display.get_default().map_keyval(Gdk.KEY_F11)
    assert ok and keys, "no key produces F11 on this display"
    return min(keys, key=lambda k: (k.group, k.level)).keycode


def _mapped_toplevels():
    windows = Gtk.Window.get_toplevels()
    return [w for w in (windows.get_item(i) for i in range(windows.get_n_items()))
            if w.get_mapped()]


def test_f11_leaves_fullscreen_while_the_real_rdp_view_has_focus(gui, monkeypatch):
    """The RDP view claims every key it gets, Escape included; F11 must
    still reach the window's shortcut, or a fullscreen session has no
    keyboard way out. Real X input on the real gtk4-frdp widget."""
    import os

    from tests.fixtures import host_tools
    from sshpilot.rdp_tab import RdpTab, embedded_rdp_available

    if os.environ.get("GDK_BACKEND") == "wayland":
        pytest.skip("drives real X input with xdotool; needs the X11 display")
    if not embedded_rdp_available():
        pytest.skip("gtk4-frdp is not built (scripts/build-rdp-tab.sh)")
    if host_tools.which("xdotool") is None:
        pytest.skip("needs xdotool")
    from gi.repository import GtkFrdp

    window = gui.window
    env = host_tools.x11_env(window.get_display().get_name())

    def xdotool(*args):
        # Its own bound: --sync waits for the X server, which could hang.
        done = host_tools.run(["xdotool", *args], env=env, capture_output=True,
                              text=True, timeout=30)
        assert done.returncode == 0, (
            f"xdotool {' '.join(args)} failed ({done.returncode}): {done.stderr.strip()}")
        return done.stdout

    monkeypatch.setattr(RdpTab, "connect_session", lambda self: None)
    monkeypatch.setattr(window.terminal_manager, "record_last_used", Mock())
    connection = Mock(id="fullscreen-keys", nickname="Desktop", host="desk.example")
    tab = window.open_rdp_tab(connection, {"host": "desk.example", "display_mode": "fullscreen"})
    display = GtkFrdp.Display()
    tab._overlay.set_child(display)
    tab._display = display
    controller = window.fullscreen_controller
    # What the window had received, and whether fullscreen was still on when
    # F11 arrived: the capture phase sees each key before the RDP view.
    from gi.repository import Gdk
    seen = {}
    probe = Gtk.EventControllerKey()
    probe.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    probe.connect("key-pressed", lambda _c, keyval, _code, _state: seen.setdefault(
        Gdk.keyval_name(keyval), controller.active) and False)
    window.add_controller(probe)

    def wait_until(condition, seconds=60):
        # Events, not a timing: the deadline only ends a hung run.
        context = GLib.MainContext.default()
        deadline = GLib.get_monotonic_time() + seconds * 1_000_000
        while not condition() and GLib.get_monotonic_time() < deadline:
            context.iteration(False) or GLib.usleep(10_000)
        return condition()

    history = []  # for the failure message
    handlers = [
        window.connect("notify::is-active", lambda w, _p: history.append(
            ("active", w.is_active(), w.get_mapped()))),
        window.connect("notify::fullscreened", lambda w, _p: history.append(
            ("fullscreened", w.is_fullscreen()))),
    ]
    try:
        tab._on_connected(display)
        assert controller.active
        # Going fullscreen can remap the window, which drops X input focus
        # taken before it settles; keys typed then go nowhere. Focus until
        # GTK reports the window active.
        assert wait_until(lambda: window.get_mapped())
        xid = str(window.get_surface().get_xid())

        def focus_window():
            xdotool("windowfocus", "--sync", xid)
            return window.is_active()

        assert wait_until(focus_window), "the window never got keyboard focus"
        display.grab_focus()
        assert window.get_focus() is display

        # Nothing else may take the keys: a dialog left by an earlier test
        # (one that closed while a daemon reply was in flight) swallowed them.
        others = [w.get_title() for w in _mapped_toplevels() if w is not window]
        assert not others, f"other windows would take the keys: {others}"

        # X delivers both in order: when F11 arrives, Escape was handled.
        xdotool("key", "Escape")
        xdotool("key", str(_f11_keycode()))
        assert wait_until(lambda: "F11" in seen), (
            f"F11 never reached the window: seen={seen} history={history} "
            f"active={window.is_active()} focus={type(window.get_focus()).__name__} "
            f"x_focus={xdotool('getwindowfocus').strip()} our={xid}")
        assert "Escape" in seen, f"Escape never reached the RDP view: {seen}"
        assert seen["F11"] is True, "Escape left fullscreen; it belongs to the remote session"
        assert wait_until(lambda: not controller.active), "F11 did not leave fullscreen"
    finally:
        if controller.active:
            controller.exit()
        for handler in handlers:
            window.disconnect(handler)
        window.remove_controller(probe)
        tab._display = None
        window.close_rdp_tab(tab)
