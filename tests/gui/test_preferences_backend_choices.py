"""Real-GTK check of the Terminal Backend picker's built-in emulator entries.

Each emulator (the pyte package, the libvterm library) is checked only where
it is installed (on a system with VTE, libvterm is listed only alongside
pyte); one this system lacks skips, unless ``SSHPILOT_EXPECT_BACKENDS``
names it, as in CI, where a missing one fails.
"""

import importlib.util
import os

import pytest

from tests._gui_harness import requires_gui

requires_gui()

pytestmark = pytest.mark.gui


def _expected() -> set[str]:
    raw = os.environ.get("SSHPILOT_EXPECT_BACKENDS", "")
    return {name.strip() for name in raw.split(",") if name.strip()}


def _libvterm_installed() -> bool:
    from sshpilot.vterm_terminal_model import load_libvterm

    try:
        load_libvterm()
    except Exception:  # noqa: BLE001 - any load failure means "not here"
        return False
    return True


@pytest.mark.parametrize("name", ["pyte", "libvterm"])
def test_backend_picker_lists_builtin_emulator(gui, name):
    from sshpilot import preferences
    from sshpilot.terminal_backends import VTE_AVAILABLE

    pyte_installed = importlib.util.find_spec("pyte") is not None
    if name == "pyte":
        installed = pyte_installed
    else:
        # Where VTE exists the built-in emulators are listed only once pyte is
        # installed (see PreferencesWindow._build_backend_choices).
        installed = _libvterm_installed() and (
            pyte_installed or not VTE_AVAILABLE
        )
    if not installed and name not in _expected():
        pytest.skip(f"{name} is not installed here")

    prefs = preferences.PreferencesWindow(gui.window, gui.window.config)
    prefs._ensure_page_built(prefs._page_id("Terminal"))
    try:
        model = prefs.backend_row.get_model()
        labels = [model.get_string(i) for i in range(model.get_n_items())]
        assert any(label.startswith(name) for label in labels), labels
    finally:
        prefs.close()
