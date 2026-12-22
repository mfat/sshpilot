"""The alert for something a plugin's connections need first.

A plugin raises ``SetupRequired`` (plugin API 1.19): a program to download, or
a sign-in its own tool does. The plugin owns every sentence; this module owns
the dialog, the running of the command and stopping it.
"""

from __future__ import annotations

import logging
import threading
from gettext import gettext as _
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango  # noqa: E402

from ..platform.detect import is_windows  # noqa: E402

logger = logging.getLogger(__name__)

#: A tool's last lines say what went wrong; the ones before are its banner.
_ERROR_LINES = 8


class SetupRequiredDialog:
    """One open alert. ``on_ready`` runs once its action has succeeded."""

    def __init__(self, parent: Gtk.Widget, error: Any, ctx: Any,
                 on_ready: Optional[Callable[[], None]] = None,
                 *, start: bool = False) -> None:
        self._action = getattr(error, "action", None)
        self._ctx = ctx
        self._on_ready = on_ready
        self._closed = False
        self._handle: Any = None
        self._commands: list = []
        self._output: list = []

        self.dialog = Adw.AlertDialog(heading=error.title, body=error.text)
        self.dialog.add_response("close", _("Cancel") if self._action else _("Close"))
        self.dialog.set_close_response("close")
        self.dialog.connect("closed", self._on_closed)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for label, url in error.links:
            button = Gtk.Button(label=label)
            button.set_tooltip_text(url)
            button.connect("clicked", self._on_link, url)
            box.append(button)
        if self._action is not None:
            self._build_action(box)
        if box.get_first_child() is not None:
            self.dialog.set_extra_child(box)
        self.dialog.present(parent)
        if start and self._action is not None:
            self.start()

    # -- the action ----------------------------------------------------------

    def _build_action(self, box: Gtk.Box) -> None:
        action = self._action
        self.choice_row = None
        if action.choices:
            names = Gtk.StringList()
            for _value, label in action.choices:
                names.append(label)
            self.choice_row = Adw.ComboRow(title=action.choice_label, model=names)
            self.choice_row.set_enable_search(True)
            self.choice_row.set_expression(
                Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
            values = [value for value, _label in action.choices]
            if action.default in values:
                self.choice_row.set_selected(values.index(action.default))
            rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            rows.add_css_class("boxed-list")
            rows.append(self.choice_row)
            box.append(rows)

        self.button = Gtk.Button(label=action.label)
        self.button.add_css_class("suggested-action")
        self.button.connect("clicked", lambda _b: self.start())
        box.append(self.button)

        self.waiting = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER, visible=False)
        self._spinner = Gtk.Spinner()
        self.waiting.append(self._spinner)
        self.waiting.append(Gtk.Label(label=action.waiting))
        box.append(self.waiting)

        self.failure = Gtk.Label(xalign=0, wrap=True, selectable=True, visible=False)
        self.failure.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.failure.set_max_width_chars(48)
        self.failure.add_css_class("error")
        box.append(self.failure)

    def start(self) -> None:
        """Run the action's commands one after the other."""
        choice = None
        if self.choice_row is not None:
            choice = self._action.choices[int(self.choice_row.get_selected())][0]
        try:
            self._commands = list(self._action.commands(choice))
        except Exception as exc:  # a plugin's code
            logger.exception("A plugin's setup action failed")
            self._fail(str(exc))
            return
        self._output = []
        self._set_waiting(True)
        self.failure.set_visible(False)
        self._run_next()

    def _set_waiting(self, waiting: bool) -> None:
        self.waiting.set_visible(waiting)
        self._spinner.set_spinning(waiting)
        self.button.set_visible(not waiting)
        if self.choice_row is not None:
            self.choice_row.set_sensitive(not waiting)

    def _run_next(self) -> None:
        if not self._commands:
            from ..window_dialogs import force_close_dialog

            self._closed = True
            force_close_dialog(self.dialog)
            if self._on_ready is not None:
                self._on_ready()
            return
        command = self._commands.pop(0)
        if not is_windows():
            # Stopping ends the shell; without exec the program it started
            # (a sign-in waiting for the browser) would stay behind.
            command = f"exec {command}"
        # Both callbacks come from the reader thread.
        self._handle = self._ctx.run_local_command_stream(
            command,
            on_line=self._output.append,
            on_done=lambda code: GLib.idle_add(self._on_command_done, code),
            input=self._action.input or None,
        )

    def _on_command_done(self, code: int) -> bool:
        if not self._closed:
            if code == 0:
                self._run_next()
            else:
                lines = [line for line in self._output if line.strip()]
                self._fail("\n".join(lines[-_ERROR_LINES:]))
        return False

    def _fail(self, text: str) -> None:
        self._set_waiting(False)
        self.failure.set_text(text)
        self.failure.set_visible(bool(text))

    # -- signals -------------------------------------------------------------

    @staticmethod
    def _on_link(_button: Gtk.Button, url: str) -> None:
        from ..web_tab import open_url_in_browser

        open_url_in_browser(url)

    def _on_closed(self, _dialog: Adw.AlertDialog) -> None:
        self._closed = True
        handle = self._handle
        if handle is not None and handle.running:
            # stop() waits for the program to go.
            threading.Thread(target=handle.stop, name="setup-stop", daemon=True).start()


def check_setup_async(backend: Any, plugin_id: str, data: dict,
                      on_required: Callable[[Any, Any], None],
                      on_nothing: Callable[[], None]) -> None:
    """Ask ``backend`` what is missing, off the UI thread.

    On the UI thread, ``on_required(error, ctx)`` follows when the plugin
    names something, ``on_nothing()`` otherwise.
    """
    from ..plugins.api import PluginContext, SetupRequired
    from ..plugins.registry import protocol_registry

    ctx = PluginContext.for_editor(
        plugin_id=plugin_id, protocol_registry=protocol_registry())

    def work() -> None:
        try:
            required = backend.check_setup(dict(data), ctx)
        except SetupRequired as error:
            required = error
        except Exception:
            logger.debug("check_setup() failed for %r", plugin_id, exc_info=True)
            required = None
        if isinstance(required, SetupRequired):
            GLib.idle_add(lambda: (on_required(required, ctx), False)[1])
        else:
            GLib.idle_add(lambda: (on_nothing(), False)[1])

    threading.Thread(target=work, name="plugin-setup-check", daemon=True).start()
