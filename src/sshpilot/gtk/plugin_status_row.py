"""The row of a connection form that says whether a plugin is ready for use.

For a protocol with a ``status_title`` (plugin API 1.19), such as a cloud
account: the plugin is asked as soon as its form is shown, and again when a
field it depends on changes or a setup alert closes.
"""

from __future__ import annotations

import logging
import threading
from gettext import gettext as _
from typing import Any, Callable, Dict, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from .setup_dialog import SetupRequiredDialog  # noqa: E402

logger = logging.getLogger(__name__)

#: Typing a profile name must not start a check for every letter.
_DELAY_MS = 700


class PluginStatusRow:
    def __init__(self, parent: Gtk.Widget, backend: Any, ctx: Any,
                 values: Callable[[], Dict[str, Any]], *, announce: bool) -> None:
        self._parent = parent
        self._backend = backend
        self._ctx = ctx
        self._values = values
        #: Whether the first answer may open its alert by itself.
        self._announce = announce
        self._generation = 0
        self._timer = 0
        self._disposed = False
        self._status: Any = None
        self._alert: Optional[SetupRequiredDialog] = None

        self.row = Adw.ActionRow(use_markup=False)
        self.row.set_title(backend.status_title)
        self.button = Gtk.Button(valign=Gtk.Align.CENTER, visible=False)
        self.button.connect("clicked", self._on_clicked)
        self.row.add_suffix(self.button)
        self.schedule(0)

    def watch(self, widgets: Dict[str, Any]) -> None:
        """Check again when one of the plugin's ``status_fields`` changes."""
        for key in getattr(self._backend, "status_fields", ()) or ():
            widget = widgets.get(key)
            row = widget[1] if widget else None
            if isinstance(row, Gtk.Editable):
                row.connect("changed", lambda _row: self.schedule())

    def schedule(self, delay: int = _DELAY_MS) -> None:
        if self._disposed:
            return
        self._generation += 1
        self.row.set_subtitle(_("Checking…"))
        self.button.set_visible(False)
        if self._timer:
            GLib.source_remove(self._timer)
        self._timer = GLib.timeout_add(delay, self._start)

    def dispose(self) -> None:
        self._disposed = True
        self._generation += 1
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0

    def _start(self) -> bool:
        self._timer = 0
        generation, values = self._generation, self._values()

        def work() -> None:
            try:
                status, error = self._backend.editor_status(values, self._ctx), ""
            except Exception as exc:  # a plugin's code
                logger.debug("editor_status() failed", exc_info=True)
                status, error = None, str(exc) or type(exc).__name__
            GLib.idle_add(self._show, generation, status, error)

        threading.Thread(target=work, name="plugin-status", daemon=True).start()
        return False

    def _show(self, generation: int, status: Any, error: str) -> bool:
        if generation != self._generation:
            return False
        self._status = status
        self.row.set_subtitle(status.text if status is not None else error)
        setup = getattr(status, "setup", None)
        self.button.set_visible(setup is not None)
        if setup is not None:
            self.button.set_label(status.button)
            if status.suggested:
                self.button.add_css_class("suggested-action")
            else:
                self.button.remove_css_class("suggested-action")
        announce, self._announce = self._announce, False
        if announce and setup is not None and status.announce and self._parent.get_mapped():
            self._on_clicked(self.button)
        return False

    def _on_clicked(self, _button: Gtk.Button) -> None:
        setup = getattr(self._status, "setup", None)
        if setup is None or self._alert is not None:
            return
        # With nothing to choose, the button pressed here is the decision.
        action = setup.action
        self._alert = SetupRequiredDialog(
            self._parent, setup, self._ctx,
            start=action is not None and not action.choices)
        self._alert.dialog.connect("closed", self._on_alert_closed)

    def _on_alert_closed(self, _dialog: Any) -> None:
        self._alert = None
        self.schedule(0)
