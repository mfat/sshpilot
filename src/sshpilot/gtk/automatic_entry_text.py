"""The value an ``Adw.EntryRow`` left empty will get, shown in it dimmed.

Real text rather than a placeholder: the row draws its title over a
placeholder. It looks and acts as the editor's inherited SSH values do:
entering the row selects it, so typing replaces it, and an edit makes the
text the user's own. Emptying the row and leaving it brings the value back.
"""
from __future__ import annotations

from gi.repository import GLib, Gtk


class AutomaticEntryText:
    def __init__(self, row, text) -> None:
        """*text* is the ``Gtk.Text`` inside *row*."""
        self._row = row
        self._text = text
        self._value = ""
        self._writing = False
        #: The row holds the automatic value, not something typed.
        self.shown = False
        row.connect("changed", self._on_changed)
        focus = Gtk.EventControllerFocus()
        # Idle: after the click that gave the focus has placed the cursor.
        focus.connect("enter", lambda *_a: GLib.idle_add(self._select))
        focus.connect("leave", lambda *_a: self._refresh())
        text.add_controller(focus)

    def set(self, value: str) -> None:
        """Use *value* while nothing is typed; empty takes it out again."""
        self._value = value
        self._refresh()

    def typed(self) -> str:
        """What the user entered: empty while the automatic value shows."""
        return "" if self.shown else self._row.get_text().strip()

    def _refresh(self) -> None:
        if self.typed() or self._row.get_text() == self._value:
            return
        self._writing = True
        try:
            self._row.set_text(self._value)
        finally:
            self._writing = False
        self._mark(bool(self._value))

    def _on_changed(self, _row) -> None:
        if not self._writing:
            self._mark(False)

    def _mark(self, shown: bool) -> None:
        self.shown = shown
        for name in ("sshpilot-inherited", "dim-label"):
            if shown:
                self._row.add_css_class(name)
            else:
                self._row.remove_css_class(name)

    def _select(self) -> bool:
        if self.shown and self._text.has_focus():
            self._text.select_region(0, -1)
        return False
