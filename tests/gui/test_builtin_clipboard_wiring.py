"""Real GTK: Ctrl+Shift+C and copy-on-select reach the built-in view.

The built-in view is the Windows terminal. It encodes Ctrl+Shift+C as ^C
and clears the selection, so the shortcut controllers must sit on the view
(running ahead of its key handler), not on the box around it. And
copy-on-select only runs if the view's selection changes reach
TerminalWidget, as they do on VTE and gtkghostty.

Unit tests can pin the attachment point, not GTK's dispatch order; the
dispatch was measured with real X input (xdotool on Xvfb): on the box the
shortcut never fired and ^C went to the remote, on the view it fired.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests._gui_harness import requires_gui

Gtk, _Adw, _Gio, _GLib = requires_gui()

from sshpilot.terminal import TerminalWidget  # noqa: E402
from sshpilot.terminal_backend_pyte import PyteTerminalBackend  # noqa: E402

pytestmark = pytest.mark.gui


def _backend():
    backend = PyteTerminalBackend(SimpleNamespace(config=None))
    backend.initialize()
    backend.feed(b"hello world\r\n")
    return backend


def test_shortcut_controllers_go_on_the_view_not_its_box():
    backend = _backend()
    owner = SimpleNamespace(backend=backend, terminal_widget=backend.widget)

    assert TerminalWidget.controller_host(owner) is backend.view
    backend.destroy()


def test_a_finished_mouse_selection_reaches_copy_on_select():
    backend = _backend()
    copied = []
    backend.setup_link_handling(
        None, None,
        lambda *_a: copied.append(backend.view.get_selected_text())
        if backend.get_has_selection() and backend.selection_change_is_copyable()
        else None,
    )
    # Connected once, like VTE: a second setup must not copy twice.
    backend.setup_link_handling(None, None, lambda *_a: copied.append("again"))

    backend.view._selection = ((0, 0), (0, 4))
    backend.view._selection_finished()

    assert copied == ["hello"]
    backend.destroy()
