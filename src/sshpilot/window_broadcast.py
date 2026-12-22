"""Broadcast banner behavior for MainWindow.

Extracted from window.py as a mixin (matching the existing WindowActions
pattern) to keep banner presentation separate from daemon session behavior.
MainWindow inherits this; the banner submits typed input to existing daemon
terminal sessions and does not own a backend operation.
"""

import logging

from gi.repository import Adw, GLib, Gdk, Gtk
from gettext import gettext as _, ngettext

from .split_broadcast_bar import broadcast_failure_message, broadcast_targets

logger = logging.getLogger(__name__)

#: How often the open banner recounts the terminals it would reach.
BROADCAST_REFRESH_MS = 1000


class WindowBroadcastMixin:
    """Broadcast-command banner: show/hide, entry handling, send.

    The banner stays open until the user dismisses it (Cancel or Escape); it
    never hides itself on a timer, after sending, or on focus loss.
    """

    def _on_broadcast_toggle(self, button):
        """The header bar button: open the banner, or close it again."""
        if getattr(self, "_syncing_broadcast_toggle", False):
            return
        if button.get_active():
            self.on_broadcast_command_action(None)
        else:
            self.hide_broadcast_banner()
        self._sync_broadcast_toggle()

    def _sync_broadcast_toggle(self):
        """Pressed while the banner is open, however it was opened."""
        button = getattr(self, "_broadcast_toggle_btn", None)
        if button is None:
            return
        self._syncing_broadcast_toggle = True
        try:
            button.set_active(self.broadcast_banner.get_visible())
        finally:
            self._syncing_broadcast_toggle = False

    def _insert_broadcast_snippet(self, cmd_id, text):
        """Put a snippet in the field to be checked; nothing is sent yet."""
        self.broadcast_entry.set_text(text)
        self._broadcast_snippet = (cmd_id, self.broadcast_entry.get_text())
        self.broadcast_entry.grab_focus()
        self.broadcast_entry.set_position(-1)

    def broadcast_snippet(self, cmd):
        """Open the banner with a snippet from the snippets panel."""
        # Hidden directly: the toggle would hand the focus to the terminal, a
        # moment after the banner's field took it.
        if self._command_popup is not None and self._command_popup.visible:
            self._command_popup.hide()
        self.on_broadcast_command_action(None)
        if self.broadcast_banner.get_visible():  # not without an SSH terminal
            self.broadcast_snippet_button.insert_snippet(cmd)

    def broadcast_snippet_now(self, cmd_id, text):
        """Send a snippet without the banner; a toast says how far it went."""
        self._toggle_command_blocks_panel(False)
        command = text.strip()
        targets = self._broadcast_banner_targets()
        if not targets:
            self.toast_overlay.add_toast(
                Adw.Toast.new(_("No SSH terminals open — connect to a server first"))
            )
            return
        if not command:
            return

        def sent(_result):
            count = len(targets)
            self.toast_overlay.add_toast(Adw.Toast.new(
                ngettext(
                    "Command sent to {n} terminal", "Command sent to {n} terminals", count
                ).format(n=count)
            ))
            store = self._ensure_command_block_store()
            if cmd_id and store is not None:
                store.record_use(cmd_id)

        try:
            self.terminal_manager.broadcast_command(
                command, terminals=targets, on_success=sent, on_error=self._on_broadcast_failed
            )
        except Exception as error:
            self._on_broadcast_failed(error)

    def _record_broadcast_snippet(self, command):
        """Count the snippet as used once it was sent unchanged."""
        cmd_id, text = getattr(self, "_broadcast_snippet", None) or (None, "")
        if cmd_id and text.strip() == command:
            store = self._ensure_command_block_store()
            if store is not None:
                store.record_use(cmd_id)

    def _broadcast_banner_targets(self):
        """Every tab's SSH terminals that can take a command right now, less
        those left out in the list beside Send.

        One that has disconnected must be left out: the daemon refuses the
        whole broadcast when any session in it cannot take input.
        """
        return self.broadcast_target_list.included(
            broadcast_targets(self.terminal_manager.iter_ssh_terminals())
        )

    def _refresh_broadcast_send_button(self):
        """Say how many terminals Send reaches; off when it would do nothing."""
        count = len(self._broadcast_banner_targets())
        self.broadcast_send_button.set_label(
            ngettext(
                "Send to {n} terminal", "Send to {n} terminals", count
            ).format(n=count)
        )
        self.broadcast_send_button.set_sensitive(
            count > 0
            and not getattr(self, "_broadcast_submission_pending", False)
            and bool(self.broadcast_entry.get_text().strip())
        )

    def _on_broadcast_refresh(self):
        if not self.broadcast_banner.get_visible():
            self._broadcast_refresh_id = 0
            return GLib.SOURCE_REMOVE
        self.broadcast_target_list.refresh()
        self._refresh_broadcast_send_button()
        return GLib.SOURCE_CONTINUE

    def on_broadcast_send_clicked(self, button):
        """Handle broadcast banner send button click"""
        if getattr(self, "_broadcast_submission_pending", False):
            logger.info("Ignored overlapping broadcast submission")
            return
        command = self.broadcast_entry.get_text().strip()
        targets = self._broadcast_banner_targets()
        if not targets:
            self._refresh_broadcast_send_button()
        elif command:
            self._broadcast_submission_pending = True
            self.broadcast_send_button.set_sensitive(False)
            try:
                submitted = self.terminal_manager.broadcast_command(
                    command,
                    terminals=targets,
                    on_success=lambda result: self._on_broadcast_sent(result, command),
                    on_error=self._on_broadcast_failed,
                )
            except Exception as error:
                self._on_broadcast_failed(error)
                return
            if submitted is None:
                self._broadcast_submission_pending = False
                self._refresh_broadcast_send_button()

    def _on_broadcast_sent(self, _result, command=""):
        """Handle the immediate session-input mutation acknowledgement."""
        self._broadcast_submission_pending = False
        self._refresh_broadcast_send_button()
        self._record_broadcast_snippet(command)
        logger.info("Broadcast command sent to existing terminal sessions")

    def _on_broadcast_failed(self, error):
        self._broadcast_submission_pending = False
        self._refresh_broadcast_send_button()
        logger.warning("Terminal broadcast command was not accepted: %s", error)
        self.toast_overlay.add_toast(
            Adw.Toast.new(broadcast_failure_message(error))
        )

    def on_broadcast_cancel_clicked(self, button):
        """Handle broadcast banner cancel button click"""
        self.hide_broadcast_banner()

    def on_broadcast_entry_activate(self, entry):
        """Handle Enter key press in broadcast entry"""
        self.on_broadcast_send_clicked(self.broadcast_send_button)

    def on_broadcast_entry_changed(self, entry):
        """Clear icon and Send only while there is text to clear or send"""
        self._update_broadcast_clear_icon()
        self._refresh_broadcast_send_button()

    def _update_broadcast_clear_icon(self):
        pos = Gtk.EntryIconPosition.SECONDARY
        if not self.broadcast_entry.get_text():
            self.broadcast_entry.set_icon_from_icon_name(pos, None)
            return
        self.broadcast_entry.set_icon_from_icon_name(pos, 'edit-clear-symbolic')
        self.broadcast_entry.set_icon_tooltip_text(pos, _("Clear"))
        self.broadcast_entry.set_icon_activatable(pos, True)

    def on_broadcast_entry_icon_release(self, entry, icon_pos):
        """Clear the command and keep typing in the entry"""
        if icon_pos != Gtk.EntryIconPosition.SECONDARY:
            return
        self.broadcast_entry.set_text("")
        self.broadcast_entry.grab_focus()

    def on_broadcast_entry_key_pressed(self, controller, keyval, keycode, state):
        """Handle key presses in broadcast entry"""
        if keyval == Gdk.KEY_Escape:
            self.hide_broadcast_banner()
            return True  # Consume the key event
        return False  # Let other keys pass through

    def on_broadcast_banner_key_pressed(self, controller, keyval, keycode, state):
        """Handle key presses on the entire broadcast banner"""
        if keyval == Gdk.KEY_Escape:
            self.hide_broadcast_banner()
            return True  # Consume the key event
        return False  # Let other keys pass through

    def hide_broadcast_banner(self):
        """Hide the broadcast banner"""
        self.broadcast_banner.set_reveal_child(False)
        self.broadcast_banner.set_visible(False)
        self.broadcast_entry.set_text("")
        self._broadcast_snippet = None
        self.broadcast_target_list.reset()
        self._sync_broadcast_toggle()

        # Focus the active terminal tab after hiding the banner
        self._focus_active_terminal_tab()

    def _focus_active_terminal_tab(self):
        """Focus the currently active terminal tab"""
        try:
            terminal_widget = self._get_active_terminal_widget()
            if terminal_widget is not None:
                terminal_widget.grab_terminal_focus()
        except Exception as e:
            logger.debug(f"Failed to focus active terminal tab: {e}")

    def show_broadcast_banner(self):
        """Show the broadcast banner"""
        self._refresh_broadcast_send_button()
        if not getattr(self, "_broadcast_refresh_id", 0):
            self._broadcast_refresh_id = GLib.timeout_add(
                BROADCAST_REFRESH_MS, self._on_broadcast_refresh
            )
        self.broadcast_banner.set_visible(True)
        self.broadcast_banner.set_reveal_child(True)
        self._sync_broadcast_toggle()

        # Focus the entry after a short delay to ensure banner is visible
        def focus_entry():
            self.broadcast_entry.grab_focus()
            return False

        GLib.idle_add(focus_entry)

    def on_broadcast_command_action(self, action, param=None):
        """Handle broadcast command action - shows banner to input command"""
        try:
            # Check if there are any SSH terminals open
            ssh_terminals_count = sum(1 for _ in self.terminal_manager.iter_ssh_terminals())

            if ssh_terminals_count == 0:
                # Show message dialog
                try:
                    error_dialog = Adw.MessageDialog(
                        transient_for=self,
                        modal=True,
                        heading=_("No SSH Terminals Open"),
                        body=_("Connect to your server first!"),
                    )
                    error_dialog.add_response("ok", _("OK"))
                    error_dialog.present()
                except Exception as e:
                    logger.error(f"Failed to show error dialog: {e}")
                return

            # Show the broadcast banner instead of a dialog
            self.show_broadcast_banner()

        except Exception as e:
            logger.error(f"Failed to show broadcast command dialog: {e}")
            # Show error dialog
            try:
                error_dialog = Adw.MessageDialog(
                    transient_for=self,
                    modal=True,
                    heading=_("Error"),
                    body=_("Failed to open broadcast command dialog: {error}").format(error=str(e)),
                )
                error_dialog.add_response("ok", _("OK"))
                error_dialog.present()
            except Exception:
                pass
