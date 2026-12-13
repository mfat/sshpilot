"""terminal.scrollback_lines reaches the terminals (it was fixed at 10000 for
VTE and 1000 for xterm.js, whatever the setting said), and Settings offers it."""

import types

import pytest

from sshpilot.terminal_scrollback import (
    DEFAULT_SCROLLBACK_LINES,
    MAX_SCROLLBACK_LINES,
    clamp_scrollback_lines,
)


@pytest.mark.parametrize("value,lines", [
    (50000, 50000), ("20000", 20000), (0, 0), (-5, 0),
    (10**9, MAX_SCROLLBACK_LINES), (None, DEFAULT_SCROLLBACK_LINES),
    ("lots", DEFAULT_SCROLLBACK_LINES),
])
def test_clamp(value, lines):
    assert clamp_scrollback_lines(value) == lines


pytest.importorskip("gi")
from sshpilot import terminal  # noqa: E402
from sshpilot.terminal_backends import PyXtermTerminalBackend, VTETerminalBackend  # noqa: E402


def _widget(setting):
    widget = terminal.TerminalWidget.__new__(terminal.TerminalWidget)
    widget.config = types.SimpleNamespace(
        get_setting=lambda key, default=None: setting if key == "terminal.scrollback_lines"
        else default)
    return widget


def test_terminal_reads_the_setting():
    assert _widget(50000)._scrollback_lines() == 50000
    assert _widget(None)._scrollback_lines() == DEFAULT_SCROLLBACK_LINES


def test_setup_passes_the_setting_to_the_backend():
    """setup_terminal() handed every backend a literal 10000."""
    import inspect
    source = inspect.getsource(terminal.TerminalWidget.setup_terminal)
    assert '"scrollback_lines": self._scrollback_lines()' in source
    assert '"scrollback_lines": 10000' not in source


def test_a_changed_setting_reaches_an_open_terminal():
    widget = _widget(75000)
    got = []
    widget.backend = types.SimpleNamespace(set_scrollback_lines=got.append)
    widget.apply_scrollback_lines()
    assert got == [75000]
    widget.backend = types.SimpleNamespace()   # a backend without it: no error
    widget.apply_scrollback_lines()


def test_vte_applies_the_configured_length():
    backend = VTETerminalBackend.__new__(VTETerminalBackend)
    got = []
    backend.vte = types.SimpleNamespace(set_scrollback_lines=got.append)
    backend.configure({"scrollback_lines": 50000})
    assert got == [50000]


def test_xterm_applies_and_remembers_the_length():
    backend = PyXtermTerminalBackend.__new__(PyXtermTerminalBackend)
    backend.available = True
    backend._cursor_shape, backend._cursor_blink = "block", "system"
    scripts = []
    backend._run_javascript = scripts.append
    backend.configure({"scrollback_lines": 50000})
    assert any("window.term.options.scrollback = 50000;" in s for s in scripts)
    assert backend._scrollback_lines == 50000   # re-seeded on the next page load
    backend.available = False
    backend.set_scrollback_lines(20000)
    assert backend._scrollback_lines == 20000


def test_settings_offers_it():
    from sshpilot import settings_index
    titles = [e.title for e in settings_index.SETTINGS if e.page_id == "terminal"]
    assert "Scrollback Lines" in titles
