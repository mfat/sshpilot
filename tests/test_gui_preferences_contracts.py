"""Every control in Settings saves, and shows what was saved when reopened.

Walks the live pages, so a new switch is covered the day it is added: each is
changed the way a user changes it, the settings file must then differ, a
Settings window built anew must show the new value, and changing it back must
leave the file as it was. Controls that are not a plain stored setting are in
``NOT_PLAIN`` with the reason.

Opt-in only: scripts/run-gui-tests.sh tests/test_gui_preferences_contracts.py
"""
import copy
import json
from pathlib import Path

import pytest

from tests._gui_harness import requires_gui
from tests.waiting import pump_until

requires_gui()

pytestmark = pytest.mark.gui

PAGES = ("general", "appearance", "sidebar", "terminal", "file-management", "ssh-options",
         "security-&-credentials", "updates", "advanced")
#: Pages that are lists, not settings, and the tests that cover them.
OTHER_PAGES = {
    "shortcuts": "test_shortcut_editor",
    "plugins": "test_gui_preferences_dialog",
    "command-snippets": "test_command_snippet_folders",
}

#: ``(page, title)`` -> why changing it is not "one stored value".
NOT_PLAIN: dict = {}


#: Values a row's own validation asks for.
VALUES: dict = {}


def _preferences(gui, page):
    gui.window.show_preferences(page)
    gui.pump(400)
    prefs = gui.window._preferences_window
    prefs._ensure_page_built(page)
    gui.pump(200)
    return prefs


def _rebuilt(gui, page):
    """A Settings window that has read everything from storage again."""
    old = gui.window._preferences_window
    # "destroy" comes with the last reference, and this test holds rows: until
    # then the old window would go on answering settings changes.
    old._on_destroy()
    old.destroy()
    gui.window._preferences_window = None
    gui.pump(200)
    return _preferences(gui, page)


def _walk(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from _walk(child)
        child = child.get_next_sibling()


def _controls(prefs, page):
    """``{(title, n): row}`` for every value row a user can reach on *page*."""
    from gi.repository import Adw

    found = {}
    for widget in _walk(prefs.pages[page]):
        if not isinstance(widget, (Adw.SwitchRow, Adw.ComboRow, Adw.SpinRow, Adw.EntryRow)):
            continue
        if isinstance(widget, Adw.PasswordEntryRow) or not _usable(widget, prefs.pages[page]):
            continue
        n = sum(1 for title, _n in found if title == widget.get_title())
        found[widget.get_title(), n] = widget
    return found


def _usable(widget, page):
    while widget is not None and widget is not page:
        if not (widget.get_visible() and widget.get_sensitive()):
            return False
        widget = widget.get_parent()
    return True


def _value(row):
    from gi.repository import Adw

    if isinstance(row, Adw.SwitchRow):
        return row.get_active()
    if isinstance(row, Adw.ComboRow):
        return row.get_selected()
    if isinstance(row, Adw.SpinRow):
        return round(row.get_value(), 4)
    return row.get_text()


def _set(row, value):
    from gi.repository import Adw

    if isinstance(row, Adw.SwitchRow):
        row.set_active(value)
    elif isinstance(row, Adw.ComboRow):
        row.set_selected(value)
    elif isinstance(row, Adw.SpinRow):
        row.set_value(value)
    else:
        row.set_text(value)
        row.emit("apply")


def _another(row):
    from gi.repository import Adw

    now = _value(row)
    if isinstance(row, Adw.SwitchRow):
        return not now
    if isinstance(row, Adw.ComboRow):
        count = row.get_model().get_n_items()
        # What is not installed here is listed as such and refused.
        return next((i for i in ((now + n) % count for n in range(1, count))
                     if "unavailable" not in row.get_model().get_string(i)), None)
    if isinstance(row, Adw.SpinRow):
        adjustment = row.get_adjustment()
        step = adjustment.get_step_increment() or 1
        return now + step if now + step <= adjustment.get_upper() else now - step
    return "1" if not now else now + "1"


def _stored():
    from sshpilot.platform_utils import get_config_dir

    path = Path(get_config_dir()) / "config.json"
    return json.loads(path.read_text()) if path.exists() else {}


def _wait(condition):
    """Whether it came true. The checks below go on to the next control."""
    try:
        return pump_until(condition)
    except AssertionError:
        return False


def _check(gui, page, keys):
    """Change, reopen, change back each control; what went wrong."""
    problems = []
    for key in keys:
        title = key[0]
        if (page, title) in NOT_PLAIN:
            continue
        row = _controls(gui.window._preferences_window, page).get(key)
        if row is None:
            problems.append(f"{title}: gone")
            continue
        before, stored = _value(row), copy.deepcopy(_stored())
        new = VALUES.get(title) or _another(row)
        if new is None:
            continue
        _set(row, new)
        if not _wait(lambda: _stored() != stored):
            problems.append(f"{title}: changing {before!r} to {new!r} stored nothing")
            _set(row, before)
            gui.pump(200)
            continue
        gui.pump(150)
        row = _controls(_rebuilt(gui, page), page).get(key)
        if row is None or _value(row) != new:
            problems.append(f"{title}: shows {row and _value(row)!r} after reopening, not {new!r}")
        if row is not None:
            _set(row, before)
            if not _wait(lambda: _value(row) == before
                         and not _difference(stored, _stored())):
                problems.append(f"{title}: changed back, the file still differs: "
                                + str(_difference(stored, _stored())))
                _rebuilt(gui, page)
    return problems


def test_the_window_and_its_daemon_keep_settings_in_one_place(gui):
    """Or the checks below would read a file the daemon never writes."""
    from sshpilot.platform_utils import get_config_dir

    daemon = gui.window.client.get_operation_mode().isolated_files.root_config_path
    assert Path(daemon).parent == Path(get_config_dir())


@pytest.mark.parametrize("page", PAGES)
def test_every_setting_is_stored_and_shown_again(gui, page):
    keys = list(_controls(_preferences(gui, page), page))
    assert keys
    problems = _check(gui, page, keys)
    assert not problems, f"{len(keys)} controls\n  " + "\n  ".join(problems)


#: Rows that another choice on the page brings up.
REVEALED = {
    "terminal": {"Encoding"},
    "security-&-credentials": {
        "KeePass database (.kdbx)", "Key file (optional)", "Vault lock timeout (minutes)",
        "bw data directory (account/profile)", "Custom agent socket (IdentityAgent)",
    },
}


@pytest.mark.parametrize("page", REVEALED)
def test_settings_behind_a_choice_are_stored_and_shown_again(gui, page):
    from gi.repository import Adw

    first = _controls(_preferences(gui, page), page)
    problems, seen = [], set()
    for choice in [k for k, row in first.items() if isinstance(row, Adw.ComboRow)]:
        row = _controls(gui.window._preferences_window, page)[choice]
        before = _value(row)
        for index in range(row.get_model().get_n_items()):
            row = _controls(_rebuilt(gui, page), page)[choice]
            row.set_selected(index)
            gui.pump(600)
            shown = _controls(gui.window._preferences_window, page)
            fresh = [k for k in shown if k not in first and k[0] not in seen]
            problems += _check(gui, page, fresh)
            seen |= {title for title, _n in fresh}
        _set(_controls(_rebuilt(gui, page), page)[choice], before)
        gui.pump(400)
    assert not problems, "\n  ".join(["", *problems])
    expected = set(REVEALED[page])
    if not _has_xterm(first):
        expected.discard("Encoding")  # the row of a terminal not installed here
    assert expected <= seen, f"never shown: {expected - seen}"


def _has_xterm(rows):
    row = rows.get(("Terminal Backend", 0))
    model = row.get_model() if row is not None else None
    return model is not None and any(
        model.get_string(i).startswith("xterm.js") and "unavailable" not in model.get_string(i)
        for i in range(model.get_n_items()))


def _difference(a, b, path=""):
    """What changed between two settings trees. A setting never written
    before and now written with its default is no change."""
    if isinstance(a, dict) and isinstance(b, dict):
        return [d for k in a for d in _difference(a[k], b.get(k), f"{path}.{k}")]
    return [] if a == b else [f"{path[1:]}: {a!r} -> {b!r}"]


def test_every_settings_page_is_covered_here():
    from sshpilot.settings_index import PAGE_TITLES

    assert set(PAGES) | set(OTHER_PAGES) == set(PAGE_TITLES)
