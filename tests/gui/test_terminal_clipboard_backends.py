"""Copy and paste in a real local tab, on every terminal backend offered.

Two layers, each run on every backend ``test_terminal_backends`` knows:

* The backend contract, read from the live tab: a finished selection reaches
  copy-on-select, and the shortcut controllers sit on the widget that takes
  the keyboard focus, so they run ahead of the terminal's own key handler.
  The built-in view (the Windows terminal) broke both, and the tests that
  existed used fake backends that kept them.

* Real X input (xdotool): drag across text with the mouse, press
  Ctrl+Shift+C and Ctrl+Shift+V, and read the clipboard. GTK decides at run
  time which controller sees a key first; only real events prove that.

A backend this build lacks skips, unless ``SSHPILOT_EXPECT_BACKENDS`` names
it (see ``test_terminal_backends``).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess

import pytest

from tests._gui_harness import requires_gui
from tests.gui._tab_proof import type_into, wait_for, wait_for_prompt
from tests.gui.test_terminal_backends import PARAMS, _assert_backend, _select_backend

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui

needs_xdotool = pytest.mark.skipif(
    shutil.which("xdotool") is None or os.environ.get("GDK_BACKEND") == "wayland",
    reason="drives real X input with xdotool; needs xdotool and the X11 display",
)

WORD = "QZXcopyQZX"
#: Fills the screen with one unbroken stream of the word: every row wraps
#: full, so a drag across the middle of the view always lands on text.
FILL_COMMAND = "clear; printf '%.0s" + WORD + " ' $(seq 3000); echo\n"
SENTINEL = "SENTINEL-not-copied"


# -- helpers ---------------------------------------------------------------------


def _open_local_tab(h, monkeypatch, name, *, copy_on_select=False):
    _select_backend(h, name, monkeypatch)
    win = h.gui.window
    win.config.set_setting("terminal.copy_on_select", copy_on_select)
    before = set(win.terminal_to_connection)
    assert win.terminal_manager.show_local_terminal()
    h.pump_until(lambda: set(win.terminal_to_connection) - before,
                 timeout=10.0, label="local terminal tab")
    (term,) = set(win.terminal_to_connection) - before
    _assert_backend(h, term, name)
    wait_for_prompt(h, term, timeout=30.0)
    return term


def _fill_command(n):
    # The shell prints FILLED_<40+n> only once it ran the loop; the typed
    # command line itself shows $((40+n)), so the marker cannot match early.
    return FILL_COMMAND.rstrip("\n") + f"; echo FILLED_$((40+{n}))"


def _settle(h, term):
    """Wait until the terminal has drawn everything it was fed.

    The marker check reads the bytes the tab received; xterm.js writes them
    into its page asynchronously, and output landing under a fresh selection
    clears it. An empty write that asks for an ack is answered only after
    every earlier write (xterm.js runs write callbacks in order); the app
    itself requests acks only every ~100 KB. The other backends draw what
    they were fed before the main loop is idle again.
    """
    backend = term.backend
    done = []
    write = getattr(backend, "_write_to_term", None)
    if write is not None:
        write("", bulk=True)
        backend.call_when_output_processed(lambda: done.append(True))
    else:
        GLib.idle_add(lambda: done.append(True) and False, priority=GLib.PRIORITY_LOW)
    h.pump_until(lambda: done, timeout=10.0, label="terminal drew its output")


def _fill(h, term):
    """Fill the screen by writing to the shell (before any real input)."""
    type_into(h, term, _fill_command(0) + "\n")
    wait_for(h, term, "FILLED_40")
    _settle(h, term)


def _clipboard():
    from gi.repository import Gdk

    return Gdk.Display.get_default().get_clipboard()


def _set_clipboard(h, text):
    _clipboard().set(text)
    h.pump_until(lambda: _read_clipboard(h) == text, timeout=5.0, label="clipboard set")


def _read_clipboard(h):
    done = []

    def _finish(clipboard, result):
        try:
            done.append(clipboard.read_text_finish(result) or "")
        except GLib.Error:
            done.append("")

    _clipboard().read_text_async(None, _finish)
    h.pump_until(lambda: done, timeout=5.0, label="clipboard read")
    return done[0]


def _is_marker_text(text):
    """A piece of the marker rows: non-empty and only the repeated word."""
    text = text.strip()
    return len(text) >= 5 and text in (WORD + " ") * 200


def _xdotool(win, *args):
    env = dict(os.environ, DISPLAY=win.get_display().get_name())
    return subprocess.run(["xdotool", *args], env=env, check=True,
                          capture_output=True, text=True).stdout


def _screen_rect(win, widget):
    """The widget's (x, y, width, height) in root-window coordinates."""
    from gi.repository import Graphene

    geo = _xdotool(win, "getwindowgeometry", str(win.get_surface().get_xid()))
    wx, wy = map(int, re.search(r"Position: (-?\d+),(-?\d+)", geo).groups())
    tx, ty = win.get_surface_transform()
    ok, origin = widget.compute_point(win, Graphene.Point().init(0, 0))
    assert ok
    return wx + tx + origin.x, wy + ty + origin.y, widget.get_width(), widget.get_height()


def _drag_across(h, win, widget):
    x, y, w, height = _screen_rect(win, widget)
    row = int(y + height * 0.5)
    start, end = int(x + w * 0.2), int(x + w * 0.7)
    _xdotool(win, "mousemove", str(start), str(row))
    h.pump(200)
    _xdotool(win, "mousedown", "1")
    for step in range(1, 11):
        _xdotool(win, "mousemove", str(start + (end - start) * step // 10), str(row))
        h.pump(30)
    _xdotool(win, "mouseup", "1")
    h.pump(300)


def _click(h, win, widget):
    """Click once on the text, away from the drag's row."""
    x, y, w, height = _screen_rect(win, widget)
    _xdotool(win, "mousemove", str(int(x + w * 0.4)), str(int(y + height * 0.3)))
    h.pump(200)
    _xdotool(win, "click", "1")
    h.pump(300)


def _keys(h, win, combo):
    # With no window manager the X focus follows the pointer, which the
    # drag left over the terminal.
    _xdotool(win, "key", "--clearmodifiers", combo)
    h.pump(100)


def _type_real(h, win, text):
    """Type through the X keyboard, like a person.

    Once real keys are in play every keystroke has to take that route:
    xterm.js handles keys asynchronously in its page, so text written
    straight to the shell could overtake a key press still queued there.
    """
    _xdotool(win, "type", "--delay", "5", text)
    h.pump(100)


# -- the backend contract ------------------------------------------------------


@pytest.mark.parametrize("name", PARAMS)
def test_backend_reports_selections_and_hosts_shortcuts_on_its_focus(
    phase14_harness, monkeypatch, name
):
    """Two halves of the contract a backend owes TerminalWidget.

    Its selection changes reach copy-on-select (``setup_link_handling``).
    And the shortcut controllers sit on the widget that takes the keyboard
    focus: there they run ahead of that widget's own key handler
    (add_controller prepends), while on an ancestor they run only after the
    terminal declined the key, and every terminal here encodes Ctrl+Shift+C.
    """
    h = phase14_harness
    term = _open_local_tab(h, monkeypatch, name, copy_on_select=True)
    win = h.gui.window
    _fill(h, term)
    _set_clipboard(h, SENTINEL)

    term.backend.select_all()
    h.pump_until(lambda: _read_clipboard(h) != SENTINEL, timeout=10.0,
                 label=f"{name}: a selection reaching copy-on-select")
    assert WORD in _read_clipboard(h)

    term.backend.grab_focus()
    h.pump_until(lambda: win.get_focus() is not None, timeout=5.0, label="terminal focus")
    focus, host = win.get_focus(), term.controller_host()
    node = focus
    while node is not None and node is not host:
        node = node.get_parent()
    assert node is host, f"{name}: shortcut host {host!r} is neither the focus nor above it"
    if term.backend.supports_feature("native-clipboard-shortcuts"):
        return  # the terminal copies and pastes itself (xterm.js)
    assert focus is host, (
        f"{name}: shortcuts on {host!r}, keys go to {focus!r}: "
        "they would run only after the terminal took Ctrl+Shift+C"
    )


# -- real input ------------------------------------------------------------------


@needs_xdotool
@pytest.mark.parametrize("name", PARAMS)
def test_mouse_selection_copies_and_pastes_with_real_input(phase14_harness, monkeypatch, name):
    h = phase14_harness
    term = _open_local_tab(h, monkeypatch, name)
    win = h.gui.window
    widget = term.backend.widget
    _fill(h, term)
    _set_clipboard(h, SENTINEL)

    # Copy on selection off: a drag selects but leaves the clipboard alone.
    _drag_across(h, win, widget)
    # xterm.js reports its selection from the page, asynchronously.
    h.pump_until(term.backend.get_has_selection, timeout=10.0,
                 label=f"{name}: a selection from the drag")
    assert _read_clipboard(h) == SENTINEL, "copy on selection is off: a drag must not copy"

    _keys(h, win, "ctrl+shift+c")
    h.pump_until(lambda: _read_clipboard(h) != SENTINEL, timeout=10.0,
                 label=f"{name}: Ctrl+Shift+C reaching the clipboard")
    copied = _read_clipboard(h)
    assert _is_marker_text(copied), f"{name}: Ctrl+Shift+C copied {copied!r}"

    # Paste it into the shell, which shows what arrived.
    _type_real(h, win, "clear; echo PASTED_")
    _keys(h, win, "ctrl+shift+v")
    _keys(h, win, "Return")
    # echo joins its words with one space; a copy may keep a leading one.
    wait_for(h, term, " ".join(("PASTED_" + copied).split()))

    # Copy on selection on: the next drag copies by itself.
    win.config.set_setting("terminal.copy_on_select", True)
    _type_real(h, win, _fill_command(1))
    _keys(h, win, "Return")
    wait_for(h, term, "FILLED_41")
    _settle(h, term)
    _set_clipboard(h, SENTINEL)
    _drag_across(h, win, widget)
    h.pump_until(lambda: _read_clipboard(h) != SENTINEL, timeout=10.0,
                 label=f"{name}: copy on selection after a drag")
    copied = _read_clipboard(h)
    assert _is_marker_text(copied), f"{name}: the drag copied {copied!r}"

    # Type (which clears the selection in xterm.js) and select the very same
    # cells again: xterm.js 5.3 announces nothing for a range equal to the
    # last one it reported when only typing or output cleared it in between.
    _type_real(h, win, "x")
    _keys(h, win, "BackSpace")
    try:
        h.pump_until(lambda: not term.backend.get_has_selection(), timeout=3.0,
                     label=f"{name}: typing clearing the selection")
    except AssertionError:
        # VTE keeps a selection while you type; dragging the same cells
        # again is then no new selection. Clear it the way a user would.
        _click(h, win, widget)
        h.pump_until(lambda: not term.backend.get_has_selection(), timeout=10.0,
                     label=f"{name}: a click clearing the selection")
    _set_clipboard(h, SENTINEL)
    _drag_across(h, win, widget)
    h.pump_until(lambda: _read_clipboard(h) != SENTINEL, timeout=10.0,
                 label=f"{name}: copy on selection for the same cells again")
    assert _is_marker_text(_read_clipboard(h))
