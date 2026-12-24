"""A button that puts a command snippet in a broadcast's command field."""

from __future__ import annotations

from gettext import gettext as _
from typing import Callable

from gi.repository import Gtk, Pango

from .accessibility import label_icon_button


class SnippetPicker(Gtk.MenuButton):
    """Search the snippets and pick one; ``on_insert(id, text)`` gets it."""

    __gtype_name__ = "SshPilotSnippetPicker"

    def __init__(self, window, on_insert: Callable[[str, str], None]) -> None:
        super().__init__()
        from . import icon_utils  # noqa: PLC0415

        self._window = window
        self._on_insert = on_insert
        self.set_child(icon_utils.new_image_from_icon_name("modifier-key-symbolic"))
        label_icon_button(self, _("Insert Snippet"))
        self.set_popover(self._build_popover())

    def _build_popover(self) -> Gtk.Popover:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(6)
        box.set_size_request(300, -1)

        self.search = Gtk.SearchEntry()
        self.search.set_placeholder_text(_("Search commands…"))
        self.search.connect(
            "search-changed", lambda _e: self._fill_snippets()
        )
        self.search.connect("activate", lambda _e: self._pick_first())
        self.search.connect(
            "stop-search", lambda _e: self.popover.popdown()
        )
        box.append(self.search)

        self.list = Gtk.ListBox()
        self.list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.list.add_css_class("navigation-sidebar")
        self.list.connect(
            "row-activated", lambda _lb, row: self.insert_snippet(row._cmd)
        )
        empty = Gtk.Label(label=_("No results"))
        empty.add_css_class("dim-label")
        for side in ("top", "bottom"):
            getattr(empty, f"set_margin_{side}")(12)
        self.list.set_placeholder(empty)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_propagate_natural_height(True)
        scrolled.set_max_content_height(320)
        scrolled.set_child(self.list)
        box.append(scrolled)

        self.popover = Gtk.Popover()
        self.popover.set_child(box)
        self.popover.connect("map", self._on_snippets_shown)
        return self.popover

    def _on_snippets_shown(self, _popover) -> None:
        self.search.set_text("")
        self._fill_snippets()
        self.search.grab_focus()

    def _fill_snippets(self) -> None:
        self.list.remove_all()
        store = self._window._ensure_command_block_store()
        if store is None:
            return
        commands = store.search(self.search.get_text())
        # Favorites first; the rest keep the order of the snippets panel.
        commands.sort(key=lambda cmd: not cmd.get("is_favorite"))
        for cmd in commands:
            self.list.append(self._snippet_row(cmd))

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
        row = self.list.get_row_at_index(0)
        if row is not None:
            self.insert_snippet(row._cmd)

    def insert_snippet(self, cmd: dict) -> None:
        """Hand the snippet over to be checked; nothing is sent yet."""
        self.popover.popdown()
        if not cmd.get("has_placeholders"):
            self._on_insert(cmd.get("id"), cmd.get("command", ""))
            return
        from .command_blocks import PlaceholderDialog  # noqa: PLC0415

        dialog = PlaceholderDialog(self._window, cmd)
        dialog.send_btn.set_label(_("Insert"))
        dialog.connect(
            "send", lambda _d, filled: self._on_insert(cmd.get("id"), filled)
        )
        dialog.present()
