"""The split view's command field: one command, typed into this tab's panes.

It takes the place of the buttons in the bottom strip while it is open. Unlike
the window's Broadcast Command banner, which reaches every SSH terminal in
every tab, it only ever reaches the panes of the tab it belongs to.
"""

from __future__ import annotations

import logging
from gettext import gettext as _, ngettext
from typing import Callable, Optional

from gi.repository import Adw, Gdk, Gtk, Pango

from .api.errors import ErrorCode
from .accessibility import label_icon_button, set_accessible_name
from .snippet_picker import SnippetPicker

logger = logging.getLogger(__name__)


def broadcast_targets(terminals) -> list:
    """The terminals a command can be typed into right now.

    The daemon refuses the whole broadcast when one session cannot take input,
    so a pane that is still connecting or logging in, has disconnected or is
    view-only is left out here rather than blocking the others.
    """
    targets = []
    for terminal in terminals:
        if not getattr(terminal, "is_daemon_backed", False):
            continue
        if not getattr(terminal, "is_connected", False):
            continue
        if not getattr(terminal, "session_is_running", False):
            continue  # maybe at a password prompt
        if not getattr(terminal, "has_input_ownership", False):
            continue
        try:
            if terminal._is_local_terminal() or terminal.is_forwarding_only_session():
                continue
        except Exception:
            logger.debug("Could not tell the terminal's kind", exc_info=True)
            continue
        targets.append(terminal)
    return targets


#: The daemon turned the broadcast down before sending it to anyone.
_NOT_SENT = frozenset({
    ErrorCode.TERMINAL_INPUT_BACKPRESSURE,
    ErrorCode.SESSION_INVALID_STATE,
    ErrorCode.TERMINAL_INPUT_OWNER_REQUIRED,
    ErrorCode.TERMINAL_ATTACHMENT_REQUIRED,
    ErrorCode.TERMINAL_UNAVAILABLE,
})


def broadcast_failure_message(error) -> str:
    """What to tell the user; "not sent" only when that is certain."""
    if getattr(error, "code", None) in _NOT_SENT:
        return _("The command was not sent")
    return _("The command did not reach every terminal")


class SplitBroadcastBar(Gtk.ActionBar):
    """Command field, snippet picker, Send and Close."""

    __gtype_name__ = "SshPilotSplitBroadcastBar"

    def __init__(
        self,
        window,
        get_terminals: Callable[[], list],
        on_close: Callable[[], None],
    ) -> None:
        super().__init__()
        self._window = window
        self._get_terminals = get_terminals
        self._on_close = on_close
        self._pending = False
        # The snippet the field was filled from: (id, text).
        self._snippet: Optional[tuple] = None
        self.add_css_class("split-broadcast-bar")

        from . import icon_utils  # noqa: PLC0415

        self.entry = Gtk.Entry()
        self.entry.set_hexpand(True)
        self.entry.set_width_chars(8)
        self.entry.set_placeholder_text(_("Broadcast Command"))
        set_accessible_name(self.entry, _("Broadcast Command"))
        self.entry.connect("activate", lambda _e: self.send())
        self.entry.connect("changed", lambda _e: self.refresh())

        self.snippet_button = SnippetPicker(window, self._fill_entry)
        self.snippet_button.set_direction(Gtk.ArrowType.UP)

        # The label shortens on a narrow window instead of widening the bar.
        self._send_label = Gtk.Label()
        self._send_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._send_label.set_width_chars(6)
        self.send_button = Gtk.Button()
        self.send_button.set_child(self._send_label)
        self.send_button.add_css_class("suggested-action")
        self.send_button.connect("clicked", lambda _b: self.send())

        self.close_button = Gtk.Button()
        icon_utils.set_button_icon(self.close_button, "sshpilot-close-symbolic")
        self.close_button.add_css_class("flat")
        label_icon_button(self.close_button, _("Close"))
        self.close_button.connect("clicked", lambda _b: self._on_close())

        # One row, so that the field takes all the room the buttons leave.
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.set_hexpand(True)
        for widget in (
            self.entry, self.snippet_button, self.send_button, self.close_button,
        ):
            widget.set_valign(Gtk.Align.CENTER)
            row.append(widget)
        self.pack_start(row)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key_pressed)
        self.add_controller(keys)
        self.refresh()

    # -- state ------------------------------------------------------------

    def refresh(self) -> None:
        """Match the Send button to the panes that can take a command now."""
        count = len(broadcast_targets(self._get_terminals()))
        text = ngettext(
            "Send to {n} terminal", "Send to {n} terminals", count
        ).format(n=count)
        if self._send_label.get_text() != text:
            self._send_label.set_text(text)
            self.send_button.set_tooltip_text(text)
        self.send_button.set_sensitive(
            count > 0 and not self._pending and bool(self.entry.get_text().strip())
        )

    def _on_key_pressed(self, _controller, keyval, _keycode, _state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self._on_close()
            return True
        return False

    # -- sending ----------------------------------------------------------

    def send(self) -> None:
        """Type the command into every connected pane; the field stays open."""
        text = self.entry.get_text()
        targets = broadcast_targets(self._get_terminals())
        if self._pending or not text.strip() or not targets:
            self.refresh()
            return
        self._pending = True
        self.refresh()
        try:
            submitted = self._window.terminal_manager.broadcast_command(
                text.strip(),
                terminals=targets,
                on_success=lambda _result: self._on_sent(text),
                on_error=self._on_failed,
            )
        except Exception as error:
            self._on_failed(error)
            return
        if submitted is None and self._pending:
            self._pending = False
            self.refresh()

    def _on_sent(self, text: str) -> None:
        self._pending = False
        if self._snippet is not None and self._snippet[1] == text:
            store = self._window._ensure_command_block_store()
            if store is not None:
                store.record_use(self._snippet[0])
        # Emptied, so a second Enter cannot run the command again. Anything
        # typed while it was being sent stays.
        if self.entry.get_text() == text:
            self._snippet = None
            self.entry.set_text("")
        self.refresh()

    def _on_failed(self, error) -> None:
        self._pending = False
        self.refresh()
        logger.warning("Split view broadcast was not accepted: %s", error)
        overlay = getattr(self._window, "toast_overlay", None)
        if overlay is not None:
            overlay.add_toast(
                Adw.Toast.new(broadcast_failure_message(error))
            )

    def _fill_entry(self, cmd_id, text: str) -> None:
        self.entry.set_text(text)
        self._snippet = (cmd_id, self.entry.get_text()) if cmd_id else None
        self.entry.grab_focus()
        self.entry.set_position(-1)
