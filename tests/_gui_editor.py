"""Drive the connection editor of the real app, for the GUI tests.

Open it, press its buttons, save, and read back what it wrote and what OpenSSH
makes of it. Take these from here, not from another test file.
"""
from __future__ import annotations

import itertools
import re
import subprocess
from pathlib import Path

import pytest

from tests.waiting import pump_until

BASE_LINES = ("HostName 192.0.2.30",)
_names = itertools.count()


# -- the SSH config ----------------------------------------------------------

@pytest.fixture(name="root")
def root_fixture(gui):
    """The daemon's root SSH config; restored after the test."""
    from sshpilot.api.models.daemon import OperationMode

    mode = gui.window.client.get_operation_mode()
    files = (mode.isolated_files if mode.active_mode == OperationMode.ISOLATED
             else mode.default_files)
    path = Path(files.root_config_path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    original = path.read_bytes() if path.exists() else None
    yield path
    for dialog in _editors():
        dialog.close()
    if original is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(original)


def _host(root, gui, extra=()):
    """Write a fresh Host block and wait for the daemon to list it."""
    name = f"contract{next(_names)}"
    lines = [f"Host {name}", *(f"    {line}" for line in (*BASE_LINES, *extra))]
    root.write_text("\n".join(lines) + "\n")
    assert pump_until(lambda: _find(gui.window, name) is not None), (
        f"the daemon never listed {name}"
    )
    return name


def _block(root, name):
    """The non-blank lines of ``Host name``'s block, normalised."""
    out, inside = [], False
    for raw in root.read_text().splitlines():
        line = raw.strip()
        if re.match(r"(?i)^(host|match)\s", line):
            inside = line.split(None, 1)[1].strip() == name
            continue
        if inside and line and not line.startswith("#"):
            out.append(re.sub(r"\s+", " ", line))
    return out


def _canon(lines):
    return sorted(line.split(" ", 1)[0].lower() + " " + line.split(" ", 1)[1]
                  for line in lines)


def _ssh_g(root, host):
    out = subprocess.run(
        ["ssh", "-G", "-F", str(root), host],
        capture_output=True, text=True, check=True,
    ).stdout
    found = {}
    for line in out.splitlines():
        key, _sep, value = line.partition(" ")
        found.setdefault(key, value)
    return found


# -- the editor --------------------------------------------------------------

def _find(window, nickname):
    manager = window.connection_manager
    try:
        manager.refresh()
    except Exception:
        pass
    return manager.find_connection_by_nickname(nickname)


def _editors():
    from gi.repository import Gtk
    from sshpilot.connection_dialog import ConnectionDialog

    return [
        w for w in Gtk.Window.list_toplevels()
        if isinstance(w, ConnectionDialog) and w.get_visible()
    ]


def _open(gui, name):
    before = set(map(id, _editors()))
    gui.window.show_connection_dialog(_find(gui.window, name))
    assert pump_until(lambda: [d for d in _editors() if id(d) not in before])
    dialog = next(d for d in _editors() if id(d) not in before)
    assert pump_until(lambda: getattr(dialog, "_daemon_editor_loaded", False)), (
        "the editor never received the daemon snapshot"
    )
    # As a user sees it: OpenSSH's answer fills fields too, and one that arrives
    # later would be taken for what the test did.
    assert pump_until(dialog.effective_settled), "OpenSSH never answered for the form"
    return dialog


def _new_editor(gui):
    before = set(map(id, _editors()))
    gui.window.show_connection_dialog(None)
    assert pump_until(lambda: [d for d in _editors() if id(d) not in before])
    return next(d for d in _editors() if id(d) not in before)


def _save(dialog):
    # As a user saves: after OpenSSH has answered the last edit. An answer
    # arriving between an edit and Save once dropped the edit from the save.
    assert pump_until(dialog.effective_settled), "OpenSSH never answered the edit"
    dialog.on_save_clicked()
    assert pump_until(lambda: not dialog.get_visible()), "Save did not complete"


def _rule_rows(window):
    from gi.repository import Adw

    rows = {w.get_title(): w for w in _walk(window) if isinstance(w, Adw.EntryRow)}
    kind = next(w for w in _walk(window) if isinstance(w, Adw.ComboRow))
    return kind, rows


# -- widgets and windows -----------------------------------------------------

def _walk(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from _walk(child)
        child = child.get_next_sibling()


def _text(widget):
    for getter in ("get_tooltip_text", "get_label", "get_icon_name"):
        try:
            text = getattr(widget, getter)()
        except Exception:
            continue
        if text:
            return text
    child = widget.get_child() if hasattr(widget, "get_child") else None
    return child.get_label() if hasattr(child, "get_label") else ""


def _buttons(root_widget, text=None):
    from gi.repository import Gtk

    return [w for w in _walk(root_widget)
            if type(w) is Gtk.Button and (text is None or _text(w) == text)]


def _can_press(button):
    """Shown in its window and not greyed out, itself and all it sits in."""
    return button.get_mapped() and button.is_sensitive()


def _go_to_page_of(widget):
    """Choose the page ``widget`` is on in the editor's sidebar, if on one."""
    window = widget.get_root()
    page = window._page_containing(widget) if hasattr(window, "_page_containing") else None
    if page is not None:
        assert window.select_page(page), f"the sidebar does not offer the page {page!r}"


def _click(button):
    """Click a button the way a user can: ``clicked`` alone also works on one
    that is hidden or greyed out. Waits, as a user does, for one still busy."""
    if not button.get_mapped():
        _go_to_page_of(button)
    if not _can_press(button):
        pump_until(lambda: _can_press(button), lambda: (
            f"a user cannot press {_text(button)!r}: "
            f"shown={button.get_mapped()} enabled={button.is_sensitive()}"))
    button.emit("clicked")


def _press(root_widget, text):
    found = _buttons(root_widget, text)
    assert found, f"no button {text!r}; there are {sorted(map(_text, _buttons(root_widget)))}"
    _click(next(filter(_can_press, found), found[0]))


def _windows():
    from gi.repository import Gtk

    return [w for w in Gtk.Window.list_toplevels() if w.get_visible()]


def _opened_by(action, label):
    # The windows themselves, held: a freed wrapper's id() is given out again,
    # and a window that was already there then counts as the new one.
    before = _windows()
    action()
    assert pump_until(lambda: [w for w in _windows() if w not in before]), (
        f"{label} opened nothing"
    )
    return next(w for w in _windows() if w not in before)


def _close(window):
    """Close it and wait: a message still closing is a window to the next test."""
    window.close()
    assert pump_until(lambda: window not in _windows()), "a window did not close"
