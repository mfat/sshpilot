"""Pane-level UI controls for the file manager (path entry, nav buttons, toolbar)."""

from __future__ import annotations

from gettext import gettext as _

from typing import Optional

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from .icon_levels import _DEFAULT_LIST_LEVEL, _MAX_LIST_LEVEL, _MIN_ICON_LEVEL


class PathEntry(Gtk.Entry):
    """Simple entry used for the editable pathbar."""

    def __init__(self) -> None:
        super().__init__()
        # Don't set hexpand here - we'll set it explicitly in the toolbar
        # self.set_hexpand(True)
        # Both panes use it: a remote example path misled on this computer.
        self.set_placeholder_text(_("Type a Location"))
        # Remove minimum width constraint to allow full expansion
        # self.set_size_request(200, -1)  # Commented out to allow full width


class PathBar(Gtk.Box):
    """The pane's location: clickable folder buttons, a star, and a text
    field with favorite and recent folders under it.

    Shows the path as buttons, one per folder; a click on the current
    folder's button or the free space after it, or Ctrl+L, turns it into a
    text field (another folder's button goes there). While the field is
    open a list drops down with the host's favorites, then its recent
    folders, narrowed by what is typed. Enter, a click in the list or a
    folder button goes there; Escape or leaving the field returns to the
    buttons. The star stars or unstars the folder shown.
    """

    __gsignals__ = {
        # A folder was picked: a path button, a list row or Enter.
        "location-chosen": (GObject.SignalFlags.RUN_LAST, None, (str,)),
        "favorite-toggled": (GObject.SignalFlags.RUN_LAST, None, ()),
        # A favorite's × in the list.
        "favorite-removed": (GObject.SignalFlags.RUN_LAST, None, (str,)),
    }

    def __init__(self, entry: "PathEntry") -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        from sshpilot import icon_utils

        self.add_css_class("fm-pathbar")
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.CENTER)
        self._path = "/"
        self._separator = "/"
        self._suggestion_provider = None
        self._closing = False

        self._stack = Gtk.Stack()
        self._stack.set_hexpand(True)
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_transition_duration(100)

        # Folder buttons, scrolled so the end (the current folder) stays in view.
        self._crumbs = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        self._crumb_scroller = Gtk.ScrolledWindow()
        self._crumb_scroller.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER)
        self._crumb_scroller.set_hexpand(True)
        # Keep the current folder (the last button) in view when the bar
        # grows or shrinks too (a pane turning compact), not only when the
        # path changes.
        # Deferred: "changed" comes during layout, and a scroll set then is
        # not laid out (the bar showed its start while saying it was at the
        # end).
        self._crumb_scroll_pending = False
        self._crumb_scroller.get_hadjustment().connect(
            "changed", lambda *_a: self._queue_scroll_crumbs_to_end()
        )
        self._crumb_scroller.set_propagate_natural_width(False)
        crumb_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        crumb_row.append(self._crumbs)
        # The free space after the buttons: a click there opens the field.
        edit_hit = Gtk.Button()
        edit_hit.add_css_class("flat")
        edit_hit.add_css_class("fm-pathbar-hit")
        edit_hit.set_cursor_from_name("text")
        edit_hit.set_hexpand(True)
        edit_hit.set_tooltip_text(_("Type a Location"))
        edit_hit.update_property([Gtk.AccessibleProperty.LABEL], [_("Type a Location")])
        edit_hit.connect("clicked", lambda *_a: self.begin_edit())
        crumb_row.append(edit_hit)
        self._crumb_scroller.set_child(crumb_row)
        self._stack.add_named(self._crumb_scroller, "crumbs")

        self.entry = entry
        entry.add_css_class("fm-pathbar-entry")
        self._stack.add_named(entry, "entry")
        self._stack.set_visible_child_name("crumbs")
        self.append(self._stack)

        self.star_button = Gtk.Button()
        self.star_button.add_css_class("flat")
        self.star_button.add_css_class("fm-pathbar-star")
        self.star_button.set_valign(Gtk.Align.CENTER)
        icon_utils.set_button_icon(self.star_button, "non-starred-symbolic")
        self.star_button.set_tooltip_text(_("Add to Favorites"))
        self.star_button.connect("clicked", lambda *_a: self.emit("favorite-toggled"))
        self._favorite = False
        self.append(self.star_button)

        # The list under the field. It must not take focus from the field,
        # so it neither autohides nor grabs; the field closes it.
        self._list = Gtk.ListBox()
        self._list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._list.add_css_class("fm-pathbar-list")
        # Clicks in the list must leave the focus in the field, or leaving
        # the field would close the list before the click lands.
        self._list.set_can_focus(False)
        self._list.connect("row-activated", self._on_row_activated)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_propagate_natural_height(True)
        scroller.set_max_content_height(360)
        scroller.set_child(self._list)
        self._popover = Gtk.Popover()
        self._popover.set_autohide(False)
        self._popover.set_has_arrow(False)
        self._popover.set_can_focus(False)
        self._popover.set_position(Gtk.PositionType.BOTTOM)
        self._popover.add_css_class("menu")
        self._popover.set_child(scroller)
        self._popover.set_parent(self)
        self.connect("unrealize", lambda *_a: (self._unwatch_outside(), self._popover.popdown()))
        self.connect("destroy", self._on_destroy)
        self._popover_scroller = scroller

        entry.connect("changed", self._on_entry_changed)
        entry.connect("activate", self._on_entry_activate)
        keys = Gtk.EventControllerKey.new()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_entry_key)
        entry.add_controller(keys)
        focus = Gtk.EventControllerFocus.new()
        focus.connect("leave", self._on_entry_focus_leave)
        entry.add_controller(focus)

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        Gtk.Box.do_size_allocate(self, width, height, baseline)
        # A widget that parents a popover must place it when it is placed.
        popover = getattr(self, "_popover", None)
        if popover is not None and popover.get_visible():
            popover.present()

    def _on_destroy(self, *_args) -> None:
        self._unwatch_outside()
        popover = getattr(self, "_popover", None)
        if popover is not None and popover.get_parent() is not None:
            popover.unparent()

    # -- the path ---------------------------------------------------------------

    def set_suggestion_provider(self, provider) -> None:
        """*provider(typed)* returns ``(kind, path, removable)`` tuples."""
        self._suggestion_provider = provider

    def set_path(self, path: str, *, separator: str = "/", home: Optional[str] = None) -> None:
        """Show *path* as folder buttons (the field keeps its own text)."""
        self._path = path or separator
        self._separator = separator or "/"
        while (child := self._crumbs.get_first_child()) is not None:
            self._crumbs.remove(child)
        parts = split_path(self._path, self._separator, home)
        for index, (label, target) in enumerate(parts):
            if index:
                sep = Gtk.Label(label=_SEPARATOR_GLYPH)
                sep.add_css_class("dim-label")
                sep.add_css_class("fm-pathbar-sep")
                self._crumbs.append(sep)
            button = Gtk.Button(label=label)
            button.add_css_class("flat")
            button.add_css_class("fm-pathbar-crumb")
            button.set_tooltip_text(target)
            if index == len(parts) - 1:
                # The folder shown: as in Nautilus, a click opens the field
                # for typing a location (going "there" would only reload).
                button.add_css_class("fm-pathbar-current")
                button.connect("clicked", lambda _b: self.begin_edit())
            else:
                button.connect("clicked", lambda _b, t=target: self.emit("location-chosen", t))
            self._crumbs.append(button)
        GLib.idle_add(self._scroll_crumbs_to_end)

    def _queue_scroll_crumbs_to_end(self) -> None:
        if not self._crumb_scroll_pending:
            self._crumb_scroll_pending = True
            GLib.idle_add(self._scroll_crumbs_to_end)

    def _scroll_crumbs_to_end(self) -> bool:
        self._crumb_scroll_pending = False
        adj = self._crumb_scroller.get_hadjustment()
        if adj is not None:
            adj.set_value(adj.get_upper() - adj.get_page_size())
        return False

    def set_favorite(self, favorite: bool, *, available: bool = True) -> None:
        from sshpilot import icon_utils

        self._favorite = bool(favorite)
        icon_utils.set_button_icon(
            self.star_button, "starred-symbolic" if favorite else "non-starred-symbolic"
        )
        tip = _("Remove from Favorites") if favorite else _("Add to Favorites")
        self.star_button.set_tooltip_text(tip)
        self.star_button.update_property([Gtk.AccessibleProperty.LABEL], [tip])
        if favorite:
            self.star_button.add_css_class("fm-starred")
        else:
            self.star_button.remove_css_class("fm-starred")
        self.star_button.set_sensitive(available)

    # -- the field ----------------------------------------------------------------

    def is_editing(self) -> bool:
        return self._stack.get_visible_child_name() == "entry"

    def begin_edit(self) -> None:
        if not self.is_editing():
            self._stack.set_visible_child_name("entry")
        self.entry.grab_focus()
        self.entry.select_region(0, -1)
        # The field opens with the folder shown: not typed text, nothing to
        # bold in the list until the user types.
        self._opened_text = self.entry.get_text()
        self._watch_outside()
        self._refresh_list()

    def end_edit(self) -> None:
        self._closing = True
        try:
            self._unwatch_outside()
            self._popover.popdown()
            self._stack.set_visible_child_name("crumbs")
        finally:
            self._closing = False

    # A click on a part of the window that takes no focus (the header bar,
    # empty space) leaves the focus in the field, so leaving the field alone
    # does not close it. While editing, a press anywhere in the window outside
    # the path bar closes it, and so does the window losing the focus. Clicks
    # in the list (its own surface) do not count.

    def _watch_outside(self) -> None:
        if self.__dict__.get("_outside_watch") is not None:
            return
        root = self.get_root()
        if not isinstance(root, Gtk.Window):
            return
        click = Gtk.GestureClick.new()
        click.set_button(0)
        click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._on_window_pressed)
        root.add_controller(click)
        active = root.connect("notify::is-active", self._on_window_active_changed)
        self._outside_watch = (root, click, active)

    def _unwatch_outside(self) -> None:
        watch = self.__dict__.get("_outside_watch")
        self._outside_watch = None
        if watch is None:
            return
        root, click, active = watch
        try:
            root.remove_controller(click)
            root.disconnect(active)
        except Exception:
            pass

    def _on_window_pressed(self, gesture, _n_press, x, y) -> None:
        root = gesture.get_widget()
        # The list is a popover parented to this bar, so its clicks travel
        # up through the window too; they come from the list's own surface.
        event = gesture.get_current_event()
        surface = event.get_surface() if event is not None else None
        if surface is not None and root is not None and surface != root.get_surface():
            return
        picked = root.pick(x, y, Gtk.PickFlags.DEFAULT) if root is not None else None
        if picked is not None and (picked is self or picked.is_ancestor(self)):
            return
        # Never claimed: the press goes on to what was clicked (a header-bar
        # drag, a button).
        GLib.idle_add(lambda: (self.end_edit() if self.is_editing() else None, False)[1])

    def _on_window_active_changed(self, window, _pspec) -> None:
        if not window.is_active() and self.is_editing() and not self._menu_open():
            self.end_edit()

    def _on_entry_activate(self, entry: Gtk.Entry) -> None:
        # The pane navigates from its own activate handler; close afterwards.
        GLib.idle_add(lambda: (self.end_edit(), False)[1])

    def _on_entry_changed(self, _entry) -> None:
        if self.is_editing() and self.entry.has_focus():
            self._refresh_list()

    def _on_entry_key(self, _controller, keyval, _keycode, _state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.end_edit()
            return True
        if keyval in (Gdk.KEY_Down, Gdk.KEY_Up) and self._popover.get_visible():
            self._move_selection(1 if keyval == Gdk.KEY_Down else -1)
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            row = self._list.get_selected_row()
            if row is not None and self._popover.get_visible():
                self._on_row_activated(self._list, row)
                return True
        return False

    def _move_selection(self, step: int) -> None:
        rows = []
        child = self._list.get_first_child()
        while child is not None:
            if isinstance(child, Gtk.ListBoxRow) and child.get_selectable():
                rows.append(child)
            child = child.get_next_sibling()
        if not rows:
            return
        current = self._list.get_selected_row()
        index = rows.index(current) if current in rows else -1
        index = max(0, min(len(rows) - 1, index + step)) if index >= 0 else (0 if step > 0 else len(rows) - 1)
        self._list.select_row(rows[index])
        target = getattr(rows[index], "_fm_path", None)
        if target:
            self.entry.set_text(target)
            self.entry.set_position(-1)

    def _on_entry_focus_leave(self, _controller) -> None:
        if self._closing:
            return
        # The list never takes focus; leaving the field ends the edit. Deferred
        # so a click on a list row is handled first.
        GLib.timeout_add(150, self._end_edit_if_unfocused)

    def _end_edit_if_unfocused(self) -> bool:
        if self.is_editing() and not self.entry.has_focus() and not self._menu_open():
            self.end_edit()
        return False

    def _menu_open(self) -> bool:
        """Whether the field's own context menu (Cut, Copy, Paste...) has
        the focus: it is a popover inside the field, and closing the field
        would destroy it under the pointer."""
        root = self.get_root()
        focus = root.get_focus() if isinstance(root, Gtk.Window) else None
        if focus is None or focus is self.entry:
            return False
        return focus.is_ancestor(self.entry)

    # -- the list ---------------------------------------------------------------------

    def _refresh_list(self) -> None:
        while (child := self._list.get_first_child()) is not None:
            self._list.remove(child)
        provider = self._suggestion_provider
        items = []
        if callable(provider):
            try:
                items = list(provider(self.entry.get_text()))
            except Exception:
                items = []
        if not items:
            self._popover.popdown()
            return
        self._popover.set_size_request(max(self.get_width(), 380), -1)
        typed = self.entry.get_text()
        if typed == getattr(self, "_opened_text", None):
            typed = ""
        last_kind = None
        for kind, path, removable in items:
            if kind != last_kind:
                self._list.append(self._section_row(
                    _("Favorites") if kind == "favorite" else _("Recent")
                ))
                last_kind = kind
            self._list.append(self._suggestion_row(kind, path, typed, removable))
        self._popover.popup()

    @staticmethod
    def _section_row(title: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.set_can_focus(False)
        row.set_selectable(False)
        row.set_activatable(False)
        label = Gtk.Label(label=title, xalign=0)
        label.add_css_class("caption-heading")
        label.add_css_class("dim-label")
        label.set_margin_start(8)
        label.set_margin_top(6)
        label.set_margin_bottom(2)
        row.set_child(label)
        return row

    def _suggestion_row(self, kind: str, path: str, typed: str, removable: bool) -> Gtk.ListBoxRow:
        from sshpilot import icon_utils
        from .locations import matched_prefix

        row = Gtk.ListBoxRow()
        row.set_can_focus(False)
        row._fm_path = path
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        box.set_margin_start(6)
        box.set_margin_end(2)
        icon = icon_utils.new_image_from_icon_name(
            "starred-symbolic" if kind == "favorite" else "document-open-recent-symbolic"
        )
        if kind == "favorite":
            icon.add_css_class("fm-starred")
        else:
            icon.add_css_class("dim-label")
        box.append(icon)
        label = Gtk.Label(xalign=0)
        label.set_hexpand(True)
        label.set_ellipsize(Pango.EllipsizeMode.START)
        label.add_css_class("monospace")
        shown = len(typed) and matched_prefix(path, typed)
        escaped = GLib.markup_escape_text
        if shown:
            label.set_markup(f"<b>{escaped(path[:shown])}</b>{escaped(path[shown:])}")
        else:
            label.set_text(path)
        label.set_tooltip_text(path)
        box.append(label)
        if removable:
            remove = Gtk.Button()
            remove.add_css_class("flat")
            remove.add_css_class("circular")
            remove.set_focus_on_click(False)
            icon_utils.set_button_icon(remove, "sshpilot-close-symbolic")
            remove.set_tooltip_text(_("Remove from Favorites"))
            remove.connect("clicked", lambda _b, p=path: self._remove_favorite(p))
            box.append(remove)
        row.set_child(box)
        return row

    def _remove_favorite(self, path: str) -> None:
        self.emit("favorite-removed", path)
        self.entry.grab_focus()
        self._refresh_list()

    def _on_row_activated(self, _list, row) -> None:
        path = getattr(row, "_fm_path", None)
        if not path:
            return
        self.end_edit()
        self.emit("location-chosen", path)


_SEPARATOR_GLYPH = "›"


def split_path(path: str, separator: str = "/", home: Optional[str] = None):
    """``(label, full path)`` for each folder button of *path*.

    POSIX paths start with a ``/`` button; a path inside *home* starts with
    the home folder's own name. Windows paths start with their drive.
    """
    path = path or separator
    if separator == "\\":
        parts = [p for p in path.replace("/", "\\").split("\\") if p]
        out = []
        for index in range(len(parts)):
            target = "\\".join(parts[: index + 1])
            if index == 0:
                target += "\\"
            out.append((parts[index], target))
        return out or [(path, path)]
    out = [("/", "/")]
    start = 0
    parts = [p for p in path.split("/") if p]
    if home and home != "/":
        home = home.rstrip("/")
        if path == home or path.startswith(home + "/"):
            home_parts = [p for p in home.split("/") if p]
            out = [(home_parts[-1] if home_parts else "/", home)]
            start = len(home_parts)
    for index in range(start, len(parts)):
        out.append((parts[index], "/" + "/".join(parts[: index + 1])))
    return out


class PaneControls(Gtk.Box):
    def __init__(self) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.set_valign(Gtk.Align.CENTER)
        from sshpilot import icon_utils
        self.back_button = icon_utils.new_button_from_icon_name("go-previous-symbolic")
        self.back_button.set_tooltip_text(_("Back"))
        self.forward_button = icon_utils.new_button_from_icon_name("go-next-symbolic")
        self.forward_button.set_tooltip_text(_("Forward"))
        self.up_button = icon_utils.new_button_from_icon_name("go-up-symbolic")
        self.refresh_button = icon_utils.new_button_from_icon_name("view-refresh-symbolic")
        self.refresh_button.set_tooltip_text(_("Reload"))
        self.up_button.set_tooltip_text(_("Parent Folder"))
        self.new_folder_button = icon_utils.new_button_from_icon_name("folder-new-symbolic")
        self.new_folder_button.set_tooltip_text(_("New Folder"))
        for widget in (
            self.back_button,
            self.forward_button,
            self.up_button,
            self.refresh_button,
            self.new_folder_button,
        ):
            widget.set_valign(Gtk.Align.CENTER)
        for widget in (
            self.back_button,
            self.forward_button,
            self.up_button,
            self.refresh_button,
            self.new_folder_button,
        ):
            widget.add_css_class("flat")
        # Only back/forward/up live here (left of the address bar); refresh
        # and new_folder are packed right of the entry by PaneToolbar.
        self.append(self.back_button)
        self.append(self.forward_button)
        self.append(self.up_button)


# Below this toolbar width the toolbar turns compact, and above the second
# it turns back (the gap keeps it from flipping at one width). With the
# sidebar open a pane is often ~580 px wide: the full toolbar left the path
# bar about 80 px.
COMPACT_BELOW = 720
COMPACT_ABOVE = 760


class PaneToolbar(Gtk.Box):
    """The pane's top bar.

    Compact when the pane is narrow: the widgets given to hide_when_compact
    (the location button's name, Search, Reload) leave, and Forward shows
    only while there is somewhere to go forward to; Up stays. "compact-
    changed" tells the pane (it hides the Access column too). Search and
    Reload stay in the view menu and on their shortcuts.
    """

    __gsignals__ = {
        "view-changed": (GObject.SignalFlags.RUN_LAST, None, (str,)),
        "zoom-changed": (GObject.SignalFlags.RUN_LAST, None, (int,)),
        "compact-changed": (GObject.SignalFlags.RUN_LAST, None, (bool,)),
    }

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        # Compact until the first layout says there is room. Starting full,
        # two new panes asked for ~300 px more than they needed a moment
        # later, and a docked sidebar left and came back as the tab opened.
        self._compact = True
        self._width_known = False
        self._compact_pending = None
        self._compact_widgets: list = []

        # The pane's top bar: Box [ left | path bar (expands) | right ]. A
        # plain box, not a Gtk.WindowHandle: the bar sits inside the pane, so
        # it must not drag the window or open the desktop's window menu on a
        # right-click (which also closed the path field's context menu).
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        # Left side (compact)
        self._pane_label = Gtk.Label()
        self._pane_label.set_css_classes(["title"])
        self.controls = PaneControls()
        left = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        left.set_margin_start(12)  # Add margin before Remote/Local labels
        left.append(self._pane_label)
        left.append(self.controls)
        bar.append(left)

        # Path bar (fills all remaining space): folder buttons, a text field
        # on demand, and the favorite star.
        self.path_entry = PathEntry()
        self.path_entry.set_hexpand(True)
        self.path_entry.set_halign(Gtk.Align.FILL)
        self.path_entry.set_width_chars(0)
        self.path_entry.set_max_width_chars(0)
        self.path_bar = PathBar(self.path_entry)
        # Search in Folder swaps the path bar for a search field, as in
        # Nautilus; the field narrows the listing by name.
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_hexpand(True)
        self.search_entry.set_valign(Gtk.Align.CENTER)
        self.search_entry.set_placeholder_text(_("Search in Folder"))
        self._location_stack = Gtk.Stack()
        self._location_stack.set_hexpand(True)
        self._location_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._location_stack.set_transition_duration(100)
        self._location_stack.add_named(self.path_bar, "path")
        self._location_stack.add_named(self.search_entry, "search")
        self._location_stack.set_visible_child_name("path")
        bar.append(self._location_stack)

        # Right side (compact, flush-right): search, reload, then the view
        # controls. New Folder lives in the pane's bottom bar and the view menu.
        right = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        from sshpilot import icon_utils
        self.search_button = Gtk.ToggleButton()
        icon_utils.set_button_icon(self.search_button, "system-search-symbolic")
        self.search_button.add_css_class("flat")
        self.search_button.set_valign(Gtk.Align.CENTER)
        self.search_button.set_tooltip_text(_("Search in Folder"))
        self.search_button.connect("toggled", self._on_search_toggled)
        right.append(self.search_button)
        right.append(self.controls.refresh_button)
        self._current_view = "list"
        # Show Hidden Files lives in the view menu below (pane.show-hidden).

        self.sort_split_button = self._create_sort_split_button()
        right.append(self.sort_split_button)
        bar.append(right)

        # Don't wrap in ToolbarView to avoid nested ToolbarView theme issues
        # Instead, add toolbar styling via CSS class and append the bar directly.
        # The toolbar is the top row of the pane's card (FilePane frames the
        # toolbar and the file list together), so it draws no card of its own.
        bar.add_css_class('toolbar')
        self.append(bar)

        # The toolbar's width, as it changes: a box allocates through its
        # layout manager, so overriding do_size_allocate on it is never
        # called; a zero-height drawing area across the bar says "resize".
        self._width_probe = Gtk.DrawingArea()
        self._width_probe.set_hexpand(True)
        self._width_probe.set_content_height(0)
        self._width_probe.set_can_target(False)
        self._width_probe.connect("resize", lambda _a, width, _h: self._on_width(width))
        self.append(self._width_probe)

        self.hide_when_compact(self.search_button)
        self.hide_when_compact(self.controls.refresh_button)
        self.controls.forward_button.connect(
            "notify::sensitive", lambda *_a: self._sync_forward()
        )
        self._sync_forward()

    # -- compact when narrow ------------------------------------------------

    def is_compact(self) -> bool:
        return self._compact

    def hide_when_compact(self, widget: Gtk.Widget) -> None:
        """Hide *widget* while the toolbar is compact."""
        if widget not in self._compact_widgets:
            self._compact_widgets.append(widget)
        if self._compact:
            widget.set_visible(False)

    def _on_width(self, width: int) -> None:
        if width <= 0:
            return
        # The gap between the two limits is for a toolbar already laid out.
        hold = self._compact and self._width_known
        self._width_known = True
        want = width < (COMPACT_ABOVE if hold else COMPACT_BELOW)
        if want != self._compact and self._compact_pending != want:
            # Not while allocating: changing what is shown queues a resize.
            self._compact_pending = want
            GLib.idle_add(self._apply_compact_idle)

    def _apply_compact_idle(self) -> bool:
        want, self._compact_pending = self._compact_pending, None
        if want is not None:
            self.set_compact(want)
        return False

    def set_compact(self, compact: bool) -> None:
        compact = bool(compact)
        if compact == self._compact:
            return
        self._compact = compact
        for widget in self._compact_widgets:
            widget.set_visible(not compact)
        self._sync_forward()
        self.emit("compact-changed", compact)

    def _sync_forward(self) -> None:
        forward = self.controls.forward_button
        forward.set_visible(not self._compact or forward.get_sensitive())

    def _on_search_toggled(self, button: Gtk.ToggleButton) -> None:
        if button.get_active():
            self._location_stack.set_visible_child_name("search")
            self.search_entry.grab_focus()
        else:
            self._location_stack.set_visible_child_name("path")
            if self.search_entry.get_text():
                self.search_entry.set_text("")

    def is_searching(self) -> bool:
        return self.search_button.get_active()

    def set_searching(self, searching: bool) -> None:
        self.search_button.set_active(bool(searching))

    # Keep your factory
    def _create_sort_split_button(self) -> Adw.SplitButton:
        menu_model = Gio.Menu()

        # Custom widget slot: the icon-size slider lives at the top of the
        # dropdown. The "custom" attribute names a slot that PopoverMenu
        # fills with whatever widget we add_child() under the same id.
        size_section = Gio.Menu()
        zoom_item = Gio.MenuItem.new(_("Icon Size"), None)
        zoom_item.set_attribute_value("custom", GLib.Variant.new_string("zoom_slider"))
        size_section.append_item(zoom_item)
        menu_model.append_section(None, size_section)

        # Ctrl+H (Shift+Cmd+. on macOS) toggles it too; the accel attribute
        # only labels the item.
        from ..platform_utils import is_macos
        hidden_section = Gio.Menu()
        hidden_item = Gio.MenuItem.new(_("Show Hidden Files"), "pane.show-hidden")
        hidden_item.set_attribute_value(
            "accel",
            GLib.Variant.new_string("<Shift><Primary>period" if is_macos() else "<Primary>h"),
        )
        hidden_section.append_item(hidden_item)
        menu_model.append_section(None, hidden_section)

        folder_section = Gio.Menu()
        # Also on the toolbar, until a narrow pane makes it compact.
        search_item = Gio.MenuItem.new(_("Search in Folder"), "pane.search")
        search_item.set_attribute_value("accel", GLib.Variant.new_string("<Primary>f"))
        folder_section.append_item(search_item)
        reload_item = Gio.MenuItem.new(_("Reload"), "pane.reload")
        reload_item.set_attribute_value("accel", GLib.Variant.new_string("F5"))
        folder_section.append_item(reload_item)
        folder_section.append(_("New Folder"), "pane.new_folder")
        two_panes = Gio.MenuItem.new(_("Two Panes"), "pane.two-panes")
        two_panes.set_attribute_value("accel", GLib.Variant.new_string("F3"))
        folder_section.append_item(two_panes)
        menu_model.append_section(None, folder_section)

        sort_section = Gio.Menu()
        sort_section.append(_("Name"), "pane.sort-by-name")
        sort_section.append(_("Size"), "pane.sort-by-size")
        sort_section.append(_("Modified"), "pane.sort-by-modified")
        sort_section.append(_("Type"), "pane.sort-by-type")
        menu_model.append_section(_("Sort by"), sort_section)
        direction_section = Gio.Menu()
        direction_section.append(_("Ascending"), "pane.sort-direction-asc")
        direction_section.append(_("Descending"), "pane.sort-direction-desc")
        menu_model.append_section(_("Order"), direction_section)

        # Build a PopoverMenu from the model so we can inject the slider widget
        # into the named custom slot.
        popover = Gtk.PopoverMenu.new_from_model(menu_model)
        popover.add_child(self._build_zoom_slider_widget(), "zoom_slider")

        split_button = Adw.SplitButton()
        split_button.set_popover(popover)
        # Tooltip text is parsed as Pango markup; escape the ampersand or
        # use a plain word to avoid "entity did not end with a semicolon".
        split_button.set_dropdown_tooltip(_("View options"))
        # Icon/tooltip show the destination layout (Nautilus), not the current one.
        icon_name, tooltip = self.view_toggle_appearance(self._current_view)
        split_button.set_icon_name(icon_name)
        split_button.set_tooltip_text(tooltip)
        split_button.connect("clicked", self._on_view_toggle_clicked)
        return split_button

    def _build_zoom_slider_widget(self) -> Gtk.Widget:
        """Build the icon-size slider that sits inside the view-toggle dropdown."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_top(6)
        box.set_margin_bottom(2)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.set_size_request(220, -1)

        header = Gtk.Label(label=_("Icon Size"), xalign=0)
        header.add_css_class("caption-heading")
        header.add_css_class("dim-label")
        box.append(header)

        # Starts on the list view's range; set_zoom_level() re-ranges it
        # when the pane switches views, since each view zooms separately.
        scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL,
            float(_MIN_ICON_LEVEL),
            float(_MAX_LIST_LEVEL),
            1.0,
        )
        scale.set_digits(0)
        scale.set_draw_value(False)
        scale.set_hexpand(True)
        scale.set_round_digits(0)
        self._zoom_max_level = _MAX_LIST_LEVEL
        self._add_zoom_marks(scale, _MAX_LIST_LEVEL)
        scale.set_value(float(_DEFAULT_LIST_LEVEL))
        self._zoom_scale = scale
        self._zoom_scale_handler_id = scale.connect(
            "value-changed", self._on_zoom_scale_changed
        )
        box.append(scale)
        return box

    @staticmethod
    def _add_zoom_marks(scale: Gtk.Scale, max_level: int) -> None:
        scale.clear_marks()
        for lvl in range(_MIN_ICON_LEVEL, max_level + 1):
            scale.add_mark(float(lvl), Gtk.PositionType.BOTTOM, None)

    def _on_zoom_scale_changed(self, scale: Gtk.Scale) -> None:
        level = int(round(scale.get_value()))
        level = max(_MIN_ICON_LEVEL, min(self._zoom_max_level, level))
        self.emit("zoom-changed", level)

    def set_zoom_level(self, level: int, max_level: int) -> None:
        """Show *level* out of *max_level* on the slider without firing zoom-changed."""
        scale = getattr(self, "_zoom_scale", None)
        if scale is None:
            return
        clamped = float(max(_MIN_ICON_LEVEL, min(max_level, level)))
        handler_id = getattr(self, "_zoom_scale_handler_id", None)
        if handler_id is not None:
            scale.handler_block(handler_id)
        try:
            if max_level != self._zoom_max_level:
                self._zoom_max_level = max_level
                scale.set_range(float(_MIN_ICON_LEVEL), float(max_level))
                self._add_zoom_marks(scale, max_level)
            if abs(scale.get_value() - clamped) >= 0.5:
                scale.set_value(clamped)
        finally:
            if handler_id is not None:
                scale.handler_unblock(handler_id)

    @staticmethod
    def view_toggle_appearance(current_view: str) -> tuple[str, str]:
        """Icon and tooltip for switching away from *current_view*.

        Matches Nautilus: the control advertises the other layout, not the
        one currently shown.
        """
        if current_view == "list":
            return "view-grid-symbolic", _("Grid View")
        return "view-list-symbolic", _("List View")

    def _sync_view_toggle_appearance(self) -> None:
        icon_name, tooltip = self.view_toggle_appearance(self._current_view)
        self.sort_split_button.set_icon_name(icon_name)
        self.sort_split_button.set_tooltip_text(tooltip)

    def _on_view_toggle_clicked(self, *_):
        self._current_view = "grid" if self._current_view == "list" else "list"
        self._sync_view_toggle_appearance()
        self.emit("view-changed", self._current_view)

    def get_header_bar(self):
        """Get the actual header bar for toolbar view."""
        return None  # No longer using Adw.HeaderBar


