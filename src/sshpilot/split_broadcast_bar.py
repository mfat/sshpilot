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

from .accessibility import label_icon_button, set_accessible_name

logger = logging.getLogger(__name__)


def broadcast_targets(terminals) -> list:
    """The terminals a command can be typed into right now.

    The daemon refuses the whole broadcast when one session cannot take input,
    so a pane that is still connecting, has disconnected or is view-only is
    left out here rather than blocking the others.
    """
    targets = []
    for terminal in terminals:
        if not getattr(terminal, "is_daemon_backed", False):
            continue
        if not getattr(terminal, "is_connected", False):
            continue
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

        self.snippet_button = Gtk.MenuButton()
        self.snippet_button.set_child(
            icon_utils.new_image_from_icon_name("camera-flash-symbolic")
        )
        self.snippet_button.set_direction(Gtk.ArrowType.UP)
        label_icon_button(self.snippet_button, _("Insert Snippet"))
        self.snippet_button.set_popover(self._build_snippet_popover())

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
                Adw.Toast.new(_("The command did not reach every terminal"))
            )

    # -- snippets ---------------------------------------------------------

    def _build_snippet_popover(self) -> Gtk.Popover:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(6)
        box.set_size_request(300, -1)

        self._snippet_search = Gtk.SearchEntry()
        self._snippet_search.set_placeholder_text(_("Search commands…"))
        self._snippet_search.connect(
            "search-changed", lambda _e: self._fill_snippets()
        )
        self._snippet_search.connect("activate", lambda _e: self._pick_first())
        self._snippet_search.connect(
            "stop-search", lambda _e: self._snippet_popover.popdown()
        )
        box.append(self._snippet_search)

        self.snippet_list = Gtk.ListBox()
        self.snippet_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.snippet_list.add_css_class("navigation-sidebar")
        self.snippet_list.connect(
            "row-activated", lambda _lb, row: self.insert_snippet(row._cmd)
        )
        empty = Gtk.Label(label=_("No results"))
        empty.add_css_class("dim-label")
        for side in ("top", "bottom"):
            getattr(empty, f"set_margin_{side}")(12)
        self.snippet_list.set_placeholder(empty)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_propagate_natural_height(True)
        scrolled.set_max_content_height(320)
        scrolled.set_child(self.snippet_list)
        box.append(scrolled)

        self._snippet_popover = Gtk.Popover()
        self._snippet_popover.set_child(box)
        self._snippet_popover.connect("map", self._on_snippets_shown)
        return self._snippet_popover

    def _on_snippets_shown(self, _popover) -> None:
        self._snippet_search.set_text("")
        self._fill_snippets()
        self._snippet_search.grab_focus()

    def _fill_snippets(self) -> None:
        self.snippet_list.remove_all()
        store = self._window._ensure_command_block_store()
        if store is None:
            return
        commands = store.search(self._snippet_search.get_text())
        # Favorites first; the rest keep the order of the snippets panel.
        commands.sort(key=lambda cmd: not cmd.get("is_favorite"))
        for cmd in commands:
            self.snippet_list.append(self._snippet_row(cmd))

    @staticmethod
    def _snippet_row(cmd: dict) -> Gtk.ListBoxRow:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_top(4)
        box.set_margin_bottom(4)
        for text, classes in (
            (cmd.get("name", ""), ()),
            (cmd.get("command", "").split("\n")[0], ("caption", "dim-label")),
        ):
            label = Gtk.Label(label=text, xalign=0)
            label.set_ellipsize(Pango.EllipsizeMode.END)
            label.set_max_width_chars(40)
            for name in classes:
                label.add_css_class(name)
            box.append(label)
        row = Gtk.ListBoxRow()
        row.set_child(box)
        row._cmd = cmd
        return row

    def _pick_first(self) -> None:
        self._fill_snippets()  # the search field reports changes with a delay
        row = self.snippet_list.get_row_at_index(0)
        if row is not None:
            self.insert_snippet(row._cmd)

    def insert_snippet(self, cmd: dict) -> None:
        """Put the snippet in the field to be checked; nothing is sent yet."""
        self._snippet_popover.popdown()
        if not cmd.get("has_placeholders"):
            self._fill_entry(cmd.get("id"), cmd.get("command", ""))
            return
        from .command_blocks import PlaceholderDialog  # noqa: PLC0415

        dialog = PlaceholderDialog(self._window, cmd)
        dialog.send_btn.set_label(_("Insert"))
        dialog.connect(
            "send", lambda _d, filled: self._fill_entry(cmd.get("id"), filled)
        )
        dialog.present()

    def _fill_entry(self, cmd_id, text: str) -> None:
        self.entry.set_text(text)
        self._snippet = (cmd_id, self.entry.get_text()) if cmd_id else None
        self.entry.grab_focus()
        self.entry.set_position(-1)
