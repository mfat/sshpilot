"""Clear Screen in the terminal's right-click menu, on every backend.

The menu item clears the screen and the scrollback, then sends Ctrl+L so the
shell draws its prompt (with the half-typed command) at the top again. Each
backend keeps its text differently, so the lines are read from the emulator
itself: VTE's whole buffer, the built-in models, gtkghostty's view, and
xterm.js's buffer through the page.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_terminal_clear_screen.py
"""

from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui
from tests.gui._tab_proof import open_tab, type_into, wait_for, wait_for_prompt
from tests.gui.test_terminal_backends import PARAMS, _assert_backend, _select_backend

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui

#: 80 numbered lines: more than a screen, so most of them are in the scrollback.
FILL = "for i in $(seq 1 80); do printf 'OLD_%03d\\n' $i; done\n"
HALF_TYPED = "echo HALF_TYPED"


def _xterm_text(h, backend) -> str:
    """Every line of xterm.js's active buffer, scrollback included."""
    script = (
        "(function(){var b=window.term.buffer.active,o=[];"
        "for(var i=0;i<b.length;i++){var l=b.getLine(i);"
        "if(l)o.push(l.translateToString(true));}return o.join('\\n');})()"
    )
    box = {}

    def done(webview, result, _data=None):
        try:
            box["text"] = webview.evaluate_javascript_finish(result).to_string()
        except Exception as error:  # noqa: BLE001
            box["text"] = f"<js error {error}>"

    backend._webview.evaluate_javascript(script, -1, None, None, None, done, None)
    h.pump_until(lambda: "text" in box, timeout=10.0, label="xterm.js buffer")
    return box["text"]


def _all_text(h, term) -> str:
    """The screen and the scrollback, as the emulator holds them."""
    backend = term.backend
    name = term.get_backend_name()
    if name == "pyxterm":
        return _xterm_text(h, backend)
    if name == "vte":
        from gi.repository import Vte

        vte = backend.vte
        adj = vte.get_vadjustment()
        first, last = int(adj.get_lower()), int(adj.get_upper())
        text = vte.get_text_range_format(Vte.Format.TEXT, first, 0, last, -1)
        return (text[0] if isinstance(text, tuple) else text) or ""
    if name == "gtkghostty":
        return backend.view.get_text() or ""
    return backend.view.model.all_text() or ""


def _screen_lines(h, term) -> list:
    """The rows on screen. VTE moves the screen a clear erases into the
    scrollback (bash's Ctrl+L sends one), so only its visible rows count."""
    if term.get_backend_name() == "vte":
        from gi.repository import Vte

        text = term.backend.vte.get_text_format(Vte.Format.TEXT)  # the visible rows
        return ((text[0] if isinstance(text, tuple) else text) or "").splitlines()
    return _all_text(h, term).splitlines()


def _joined(h, term) -> str:
    """The text with line ends removed: a long prompt (CI's work folder)
    wraps the typed command onto the next row, which reads as a line end."""
    return "".join(_all_text(h, term).splitlines())


def _until(h, term, predicate, label: str) -> None:
    """Wait for ``predicate``; on a timeout, show what the emulator holds."""
    try:
        h.pump_until(predicate, timeout=15.0, label=label)
    except Exception as error:
        raise AssertionError(f"{error}; text now: {_all_text(h, term)[-1500:]!r}") from error


def _clear_and_check(h, term, label: str) -> None:
    type_into(h, term, FILL)
    wait_for(h, term, "OLD_080")
    _until(h, term, lambda: "OLD_001" in _all_text(h, term),
           f"{label}: early lines readable in the scrollback")
    type_into(h, term, HALF_TYPED)
    _until(h, term, lambda: HALF_TYPED in _joined(h, term),
           f"{label}: half-typed command echoed")

    assert term.activate_action("term.clear_screen", None)

    def cleared() -> bool:
        text = _joined(h, term)
        return "OLD_" not in text and HALF_TYPED in text

    _until(h, term, cleared, f"{label}: cleared, prompt back")
    # The prompt is redrawn on the top row of the screen.
    lines = _screen_lines(h, term)
    assert lines and lines[0].strip(), lines[:3]


def test_menu_has_clear_screen(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    before = set(win.terminal_to_connection)
    assert win.terminal_manager.show_local_terminal()
    h.pump_until(lambda: set(win.terminal_to_connection) - before, timeout=10.0,
                 label="local terminal tab")
    (term,) = set(win.terminal_to_connection) - before
    model = term._menu_model
    actions = []

    def walk(menu):
        for i in range(menu.get_n_items()):
            target = menu.get_item_attribute_value(i, "action", None)
            if target is not None:
                actions.append(target.get_string())
            section = menu.get_item_link(i, "section")
            if section is not None:
                walk(section)

    walk(model)
    assert "term.clear_screen" in actions


@pytest.mark.parametrize("name", PARAMS)
def test_clear_screen_in_a_local_tab(phase14_harness, monkeypatch, name):
    h = phase14_harness
    _select_backend(h, name, monkeypatch)
    win = h.gui.window
    before = set(win.terminal_to_connection)
    assert win.terminal_manager.show_local_terminal()
    h.pump_until(lambda: set(win.terminal_to_connection) - before, timeout=10.0,
                 label="local terminal tab")
    (term,) = set(win.terminal_to_connection) - before
    _assert_backend(h, term, name)
    wait_for_prompt(h, term, timeout=30.0)
    _clear_and_check(h, term, f"local ({name})")


@pytest.mark.parametrize("name", PARAMS)
def test_clear_screen_in_an_ssh_tab(phase14_harness, monkeypatch, name):
    h = phase14_harness
    _select_backend(h, name, monkeypatch)
    h.stop_auth_helper()
    conn = h.add_key_connection(
        f"Clear{name.title().replace('.', '').replace('-', '')}", encrypted=False)
    term = open_tab(h, conn)
    _assert_backend(h, term, name)
    wait_for_prompt(h, term, timeout=30.0)
    _clear_and_check(h, term, f"SSH ({name})")
