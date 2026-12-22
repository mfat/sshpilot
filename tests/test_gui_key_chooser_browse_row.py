"""The key chooser's Browse row reaches its callback on real widgets.

The stubbed half is in test_connection_dialog_fixes.py.
"""
import types

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, _Gio, _GLib = requires_gui()
Adw.init()

pytestmark = pytest.mark.gui


def test_browse_row_activation_reaches_callback_with_real_gtk(monkeypatch):
    """End-to-end signal path on real widgets: activating the fallback row in
    its GtkListBox must invoke the browse callback."""
    from sshpilot import connection_dialog
    from sshpilot.connection_dialog import KeyChooserDialog

    class _AdwWithoutButtonRow:
        def __getattr__(self, name):
            if name == 'ButtonRow':
                raise AttributeError(name)
            return getattr(Adw, name)

    monkeypatch.setattr(connection_dialog, 'Adw', _AdwWithoutButtonRow())

    parents = []
    self = types.SimpleNamespace(
        _on_browse=lambda chosen, parent: parents.append(parent),
        _on_add=lambda path: None,
        close=lambda: None,
        _existing=set(),
        _checks=[],
    )
    for name in ('_build_disk_page', '_wrap_group', '_placeholder_row',
                 '_on_browse_clicked'):
        setattr(self, name, types.MethodType(KeyChooserDialog.__dict__[name], self))

    page = self._build_disk_page([])

    def _walk(widget):
        child = widget.get_first_child()
        while child is not None:
            yield child
            yield from _walk(child)
            child = child.get_next_sibling()

    listbox = next(w for w in _walk(page) if isinstance(w, Gtk.ListBox))
    row = next(w for w in _walk(page)
               if isinstance(w, Adw.PreferencesRow) and 'Browse' in (w.get_title() or ''))

    assert row.get_activatable()
    listbox.emit('row-activated', row)

    assert parents == [self], "Activating the Browse row must call on_browse"
