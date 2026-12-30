"""Docker Console tab: Containers."""

from __future__ import annotations

from typing import Any, List, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gdk, Gio, GLib, Gtk, Adw, Pango  # noqa: E402

from ....i18n import N_  # noqa: E402
from .client import (  # noqa: E402
    ENVIRONMENT_NAMES, environment_kind, parse_published_ports)
from .dialogs import (
    ContainerDetailsDialog, ContainerNetworksDialog, CreateContainerDialog,
)  # noqa: E402
from . import registry  # noqa: E402
from .tab_images import image_key  # noqa: E402
from . import widgets as w  # noqa: E402

from gettext import gettext as _, ngettext  # noqa: E402


class ContainersTabMixin:
    # Column widths shared by the header row and every container row, so the
    # columns line up (a Box per row has no shared column sizing).
    _COL_STATUS = 112
    _COL_PORTS = 128
    _COL_CPU = 92
    _COL_MEM = 108
    _COL_ACTIONS = 5 * 34
    # Filter pills: (key, label).
    _FILTERS = (("all", N_("All")), ("running", N_("Running")),
                ("problem", N_("Problems")), ("stopped", N_("Stopped")))

    def _build_containers_section(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._filter_buttons = {}
        self._container_filter = self.ctx.settings.get("container_filter", "all")
        if self._container_filter not in {k for k, _l in self._FILTERS}:
            self._container_filter = "all"
        group = None
        for key, label in self._FILTERS:
            btn = Gtk.ToggleButton()
            btn._docker_label = _(label)
            btn.set_label(_(label))
            if group is None:
                group = btn
            else:
                btn.set_group(group)
            btn.set_active(key == self._container_filter)
            btn.connect("toggled", self._on_filter_toggled, key)
            self._filter_buttons[key] = btn
        self._filter_menu = w.filter_dropdown(self._filter_buttons, alert_key="problem")
        toolbar.append(self._filter_menu)
        self._add_stack_view_buttons(self._filter_menu)
        toolbar.append(self._build_stack_filter())

        self._container_search = Gtk.SearchEntry()
        self._container_search.set_placeholder_text(_("Filter containers"))
        self._container_search.set_hexpand(True)
        self._container_search.connect("search-changed", self._on_container_search)
        toolbar.append(self._container_search)
        # A click creates a container; the arrow offers a whole stack.
        new_actions = Gio.SimpleActionGroup()
        new_stack = Gio.SimpleAction.new("stack", None)
        new_stack.connect("activate", lambda *_a: self._new_stack())
        new_actions.add_action(new_stack)
        new_menu = Gio.Menu()
        new_menu.append(_("New Stack"), "new.stack")
        create = Adw.SplitButton(menu_model=new_menu)
        create.insert_action_group("new", new_actions)
        create.set_child(Adw.ButtonContent(icon_name="list-add-symbolic",
                                           label=_("New")))
        create.set_tooltip_text(_("New container"))
        create.add_css_class("suggested-action")
        create.connect("clicked", lambda _b: self._create_container())
        self._containers_bulk = w.BulkSelection([
            (_("Start"), lambda ids: self._bulk_lifecycle("start", ids), False),
            (_("Stop"), lambda ids: self._bulk_lifecycle("stop", ids), False),
            (_("Restart"), lambda ids: self._bulk_lifecycle("restart", ids), False),
            (_("Remove"), self._bulk_remove_containers, True),
        ])
        toolbar.append(self._containers_bulk.toggle)
        toolbar.append(create)
        box.append(toolbar)

        # A crash loop or a failed container gets a banner, so it is noticed
        # even when the list is long.
        self._problem_banner = Adw.Banner()
        self._problem_banner.add_css_class("docker-warning")
        self._problem_banner.connect("button-clicked", self._on_problem_banner)
        self._problem_cid = None
        box.append(self._problem_banner)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("card")
        card.set_overflow(Gtk.Overflow.HIDDEN)
        card.set_vexpand(True)
        card.append(self._container_column_header())
        card.append(Gtk.Separator())

        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._containers_list = Gtk.ListBox()
        self._containers_list.add_css_class("docker-containers")
        self._containers_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._containers_list.connect("row-selected", self._on_container_row_selected)
        self._containers_list.set_header_func(self._container_group_header)
        scroller.set_child(self._containers_list)
        self._containers_placeholder = self._make_loading_placeholder(
            _("Loading containers…")
        )
        card.append(w.wrap_with_overlay(scroller, self._containers_placeholder))
        box.append(card)
        box.append(self._containers_bulk.bar)
        # A click selects a row; a double-click (or Enter) opens its side
        # panel to the right of the list, like the row's info button.
        self._containers_list.set_activate_on_single_click(False)
        self._containers_list.connect("row-activated", self._on_container_row_activated)
        box.set_hexpand(True)
        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        outer.append(box)
        outer.append(self._build_container_panel())
        self.watch_panel_keys(outer)
        return outer

    def _on_container_row_activated(self, _lb: Gtk.ListBox,
                                    row: Gtk.ListBoxRow) -> None:
        box = row.get_child()
        cid = getattr(box, "_docker_cid", None)
        if cid:
            self._open_container_panel(
                cid, getattr(box, "_docker_name", None) or cid[:12])

    def _container_column_header(self) -> Gtk.Widget:
        # One size group per column: the header cell and the matching cell of
        # every row are always the same width, so the columns line up.
        self._col_groups = {key: Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
                            for key in ("status", "ports", "cpu", "mem", "actions")}
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.set_margin_top(8)
        row.set_margin_bottom(6)
        row.set_margin_start(12)
        row.set_margin_end(8)
        for title, key in ((_("Status"), "status"), (_("Name"), None),
                           (_("Ports"), "ports"), (_("CPU"), "cpu"),
                           (_("Memory"), "mem"), ("", "actions")):
            lbl = Gtk.Label(label=title.upper(), xalign=0)
            lbl.add_css_class("docker-colhdr")
            if key is None:
                lbl.set_hexpand(True)
            else:
                self._col_groups[key].add_widget(lbl)
            row.append(lbl)
        return row

    # Shown in the side panel for the open container, so hidden from the
    # rows while it is open: the fixed columns otherwise left the names no room.
    _PANEL_HIDDEN_COLS = ("cpu", "mem")
    # Narrowest the name column gets, so names never shrink to just "…".
    _NAME_MIN_WIDTH = 150

    def _col(self, key: str, widget: Gtk.Widget) -> Gtk.Widget:
        groups = getattr(self, "_col_groups", None)
        if groups:
            groups[key].add_widget(widget)
        if key in self._PANEL_HIDDEN_COLS and getattr(self, "_panel_columns", False):
            widget.set_visible(False)
        return widget

    def _set_panel_columns(self, panel_open: bool) -> None:
        """Hide (or show again) the columns the side panel duplicates."""
        self._panel_columns = panel_open
        groups = getattr(self, "_col_groups", None) or {}
        for key in self._PANEL_HIDDEN_COLS:
            group = groups.get(key)
            for widget in (group.get_widgets() if group is not None else []):
                widget.set_visible(not panel_open)

    def _on_filter_toggled(self, btn: Gtk.ToggleButton, key: str) -> None:
        if not btn.get_active():
            return
        self._container_filter = key
        try:
            self.ctx.settings.set("container_filter", key)
        except Exception:  # noqa: BLE001 - settings are best-effort here
            pass
        self._apply_container_filter()

    def _container_category(self, c: dict) -> str:
        return w.container_category(self._container_condition(c),
                                    w.field(c, "Status", "State"))

    # --- stack filter and collapsed stacks ---------------------------------

    def _build_stack_filter(self) -> Gtk.Widget:
        """A drop-down that limits the list to one stack. Shown only when the
        host runs Compose stacks; not remembered across hosts."""
        self._stack_filter = None  # None: all stacks; "": standalone
        self._stack_filter_keys: List[Optional[str]] = [None]
        self._stack_filter_model = Gtk.StringList.new([_("All Stacks")])
        drop = Gtk.DropDown(model=self._stack_filter_model)
        drop.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
        drop.set_enable_search(True)
        drop.set_tooltip_text(_("Show one stack"))
        drop.set_visible(False)
        drop.connect("notify::selected", self._on_stack_filter_selected)
        self._stack_filter_drop = drop
        self._stack_filter_syncing = False
        return drop

    def _on_stack_filter_selected(self, drop: Gtk.DropDown, _pspec) -> None:
        if self._stack_filter_syncing:
            return
        index = drop.get_selected()
        keys = self._stack_filter_keys
        self._stack_filter = keys[index] if 0 <= index < len(keys) else None
        self._apply_container_filter()

    def _sync_stack_filter(self) -> None:
        """Offer the stacks on the host now, keeping the chosen one while it
        exists."""
        drop = getattr(self, "_stack_filter_drop", None)
        if drop is None:
            return
        projects = {self._container_project(c) for c in self._containers}
        named = sorted((p for p in projects if p), key=str.lower)
        keys: List[Optional[str]] = [None, *named]
        if named and "" in projects:
            keys.append("")
        if self._stack_filter not in keys:
            self._stack_filter = None
        drop.set_visible(bool(named))
        if keys != self._stack_filter_keys:
            self._stack_filter_syncing = True
            try:
                self._stack_filter_keys = keys
                labels = [_("All Stacks")] + named + ([_("Standalone")] if "" in keys else [])
                self._stack_filter_model.splice(
                    0, self._stack_filter_model.get_n_items(), labels)
                drop.set_selected(keys.index(self._stack_filter))
            finally:
                self._stack_filter_syncing = False
        elif drop.get_selected() != keys.index(self._stack_filter):
            self._stack_filter_syncing = True
            try:
                drop.set_selected(keys.index(self._stack_filter))
            finally:
                self._stack_filter_syncing = False

    def _reset_stack_view(self) -> None:
        """Forget the previous host's stack choice and collapsed stacks."""
        self._stack_filter = None
        self._collapsed_stacks_host = None

    def _in_stack_filter(self, c: dict) -> bool:
        flt = getattr(self, "_stack_filter", None)
        return flt is None or self._container_project(c) == flt

    def _collapsed_stacks(self) -> set:
        """Stacks folded on the current host, read from settings once per
        host. The standalone group is ``""``."""
        nick = self._current_nickname()
        if getattr(self, "_collapsed_stacks_host", None) != nick or not hasattr(
                self, "_collapsed_stacks_set"):
            stored: Any = None
            if nick:
                try:
                    stored = self.ctx.settings.get(f"collapsed_stacks:{nick}", None)
                except Exception:  # noqa: BLE001 - settings are best-effort here
                    stored = None
            self._collapsed_stacks_set = (
                {p for p in stored if isinstance(p, str)}
                if isinstance(stored, list) else set())
            self._collapsed_stacks_host = nick
        return self._collapsed_stacks_set

    def _set_stacks_collapsed(self, projects, collapsed: bool) -> None:
        folded = self._collapsed_stacks()
        if collapsed:
            folded.update(projects)
        else:
            folded.difference_update(projects)
        nick = self._current_nickname()
        if nick:
            try:
                self.ctx.settings.set(f"collapsed_stacks:{nick}", sorted(folded))
            except Exception:  # noqa: BLE001 - settings are best-effort here
                pass
        self._apply_container_filter()

    def _set_all_stacks_collapsed(self, collapsed: bool) -> None:
        if collapsed:
            projects = {self._container_project(c) for c in self._containers}
        else:
            projects = set(self._collapsed_stacks())
        self._set_stacks_collapsed(projects, collapsed)

    def _add_stack_view_buttons(self, menu: Gtk.MenuButton) -> None:
        """Expand All / Collapse All under the filter pills."""
        pop = menu.get_popover()
        col = pop.get_child()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.append(Gtk.Separator(margin_top=4, margin_bottom=4))
        for label, collapsed in ((_("Expand All"), False), (_("Collapse All"), True)):
            btn = Gtk.Button()
            btn.set_child(Gtk.Label(label=label, xalign=0))
            btn.add_css_class("flat")

            def clicked(_b, folded=collapsed) -> None:
                pop.popdown()
                self._set_all_stacks_collapsed(folded)
            btn.connect("clicked", clicked)
            box.append(btn)
        box.set_visible(False)
        col.append(box)
        self._stack_view_buttons = box

    @staticmethod
    def _set_row_folded(row: Gtk.ListBoxRow, folded: bool) -> None:
        """The first row of a collapsed stack stays in the list, empty, so it
        can carry the stack's heading; it takes no focus or selection."""
        if row.has_css_class("docker-folded") == folded:
            return
        box = row.get_child()
        if box is not None:
            box.set_visible(not folded)
        row.set_selectable(not folded)
        row.set_activatable(not folded)
        row.set_can_focus(not folded)
        if folded:
            row.add_css_class("docker-folded")
        else:
            row.remove_css_class("docker-folded")

    def _update_filter_counts(self) -> None:
        shown = [c for c in self._containers if self._in_stack_filter(c)]
        counts = {"all": len(shown), "running": 0, "problem": 0, "stopped": 0}
        for c in shown:
            counts[self._container_category(c)] += 1
        for key, btn in getattr(self, "_filter_buttons", {}).items():
            w.set_pill_count(btn, counts.get(key, 0) if self._containers else None)
        self._update_problem_banner()

    def _update_problem_banner(self) -> None:
        banner = getattr(self, "_problem_banner", None)
        if banner is None:
            return
        if not self._containers:
            self._problem_cid = None
            banner.set_revealed(False)
            return
        problems = [c for c in self._containers
                    if self._container_category(c) == "problem"]
        # A container that stopped with an error some time ago is listed
        # under Problems, but only something still failing gets the banner.
        urgent = [c for c in problems
                  if self._container_condition(c) == "restarting"
                  or w.health_of(w.field(c, "Status", "State")) == "unhealthy"]
        if not urgent:
            self._problem_cid = None
            banner.set_revealed(False)
            return
        c = urgent[0]
        name = w.field(c, "Names", "Name", default=self._container_cid(c)[:12])
        status = w.field(c, "Status", "State")
        if len(urgent) > 1:
            title = ngettext("{count} container needs attention",
                             "{count} containers need attention",
                             len(urgent)).format(count=len(urgent))
            self._problem_cid = None
            banner.set_button_label(_("Show"))
        else:
            _kind, code = w.exit_status(status)
            if self._container_condition(c) == "restarting":
                title = (_("{name} keeps restarting (exit code {code})").format(
                    name=name, code=code) if code is not None
                    else _("{name} keeps restarting").format(name=name))
            else:
                title = _("{name} is failing its health check").format(name=name)
            self._problem_cid = (self._container_cid(c), name)
            banner.set_button_label(_("View logs"))
        banner.set_title(title)
        banner.set_revealed(True)

    def _on_problem_banner(self, _banner: Adw.Banner) -> None:
        target = getattr(self, "_problem_cid", None)
        if target:
            self._open_container_logs(target[0], target[1])
        else:
            self._filter_buttons["problem"].set_active(True)

    def _refresh_containers(self) -> None:
        client = self._client()
        if client is None:
            return
        if self._containers_busy:
            # A poll is already in flight, and may have read the list before an
            # action finished: run once more when it lands, so the action's
            # result shows now and not one auto-refresh later.
            self._containers_refresh_again = True
            return
        self._containers_busy = True
        self._containers_refresh_again = False
        # Only show the loading logo on the first load after a host switch;
        # auto-refresh of an already-loaded view (even an empty or errored one)
        # updates silently (no flashing).
        if not self._containers_loaded:
            self._set_placeholder_loading(
                self._containers_placeholder, _("Loading containers…")
            )
        gen = self._load_gen
        # Always list stopped containers too: the filter pills choose what
        # is shown, and their counts need the whole picture.
        self._run_async(lambda: client.ps(all=True),
                        lambda r, e, g=gen: self._on_containers(r, e, g))

    def _refresh_containers_again(self) -> bool:
        if not self._is_shutting_down():
            self._refresh_containers()
        return False

    def _on_container_row_selected(self, _lb: Gtk.ListBox,
                                   row: Optional[Gtk.ListBoxRow]) -> None:
        if row is None:
            return
        box = row.get_child()
        cid = getattr(box, "_docker_cid", None)
        if not cid:
            return
        name = None
        for c in self._containers:
            if self._container_cid(c) == cid:
                name = w.field(c, "Names", "Name", default=cid[:12])
                break
        self._set_selected_container(cid, name or cid[:12], source="containers")

    def _on_containers(self, rows: Optional[List[dict]], err: Optional[Exception],
                       gen: int = 0) -> None:
        if gen != self._load_gen:
            return  # stale result for a previous host — drop it
        self._containers_busy = False
        self._containers_loaded = True
        if self._containers_refresh_again:
            self._containers_refresh_again = False
            GLib.idle_add(self._refresh_containers_again)
        set_state = getattr(self, "_set_host_state", None)
        if callable(set_state):
            set_state("bad" if err is not None else "ok")
        if err is not None:
            w.clear_listbox(self._containers_list)
            self._containers = []
            self._update_filter_counts()
            self._set_placeholder_idle(self._containers_placeholder, w.error_text(err),
                                       error=True)
            self._refresh_logs_targets()
            self._close_container_panel()
            return
        self._containers = self._sorted_containers(rows or [])
        self._containers_bulk.retain(self._container_cid(c) for c in self._containers)
        self._sync_containers_list()
        self._refresh_logs_targets()
        self._restore_container_selection()
        self._sync_container_panel()

    def _restore_container_selection(self) -> None:
        """Re-select the shared selection after a list sync, if still present."""
        cid = getattr(self, "_selected_cid", None)
        if not cid:
            if self._containers:
                first = self._containers[0]
                self._set_selected_container(
                    self._container_cid(first),
                    w.field(first, "Names", "Name", default=_("container")),
                    source="auto")
            return
        for child in w.listbox_rows(self._containers_list):
            if getattr(child.get_child(), "_docker_cid", None) == cid:
                self._containers_list.select_row(child)
                return
        # Selected container vanished — clear or pick first.
        if self._containers:
            first = self._containers[0]
            self._set_selected_container(
                self._container_cid(first),
                w.field(first, "Names", "Name", default=_("container")),
                source="auto")
        else:
            self._set_selected_container(None, None, source="auto")

    def _on_container_search(self, entry: Gtk.SearchEntry) -> None:
        self._container_query = entry.get_text().strip().lower()
        self._apply_container_filter()

    def _container_matches(self, c: dict) -> bool:
        flt = getattr(self, "_container_filter", "all")
        if flt != "all" and self._container_category(c) != flt:
            return False
        if not self._in_stack_filter(c):
            return False
        if not self._container_query:
            return True
        hay = " ".join((
            w.field(c, "Names", "Name"), w.field(c, "Image"),
            w.field(c, "ID", "Id", "ContainerID"), w.field(c, "Ports"),
            self._container_project(c),
            ENVIRONMENT_NAMES.get(environment_kind(c), ""))).lower()
        return self._container_query in hay

    @staticmethod
    def _container_cid(c: dict) -> str:
        return w.field(c, "ID", "Id", "ContainerID")

    @staticmethod
    def _container_condition(c: dict) -> str:
        """running | paused | restarting | failed | stopped."""
        status = w.field(c, "Status", "State")
        kind, code = w.exit_status(status)
        if kind == "restarting":
            return "restarting"
        if kind == "exited":
            return "failed" if w.is_failed_exit(code) else "stopped"
        state = w.field(c, "State", "Status").lower()
        if "paused" in state:
            return "paused"
        if "up" in state or "running" in state:
            return "running"
        return "stopped"

    def _container_has_update(self, c: dict) -> bool:
        key = image_key(w.field(c, "Image"))
        return key is not None and (
            getattr(self, "_image_updates", None) or {}).get(key) == registry.UPDATE

    def _container_state_key(self, c: dict) -> str:
        # Ports participate so a gained/lost published port rebuilds the row
        # (the web-UI menu is only built in _fill_container_row); so does the
        # update badge.
        return (f"{self._container_condition(c)}|{w.field(c, 'Ports')}|"
                f"{self._container_has_update(c)}")

    @staticmethod
    def _container_project(c: dict) -> str:
        return w.field(c, "Project")

    @classmethod
    def _sorted_containers(cls, rows: List[dict]) -> List[dict]:
        """Groups with something running come first, so live containers are
        never buried under stopped stacks; then Compose projects by name, with
        standalone containers after them. Inside each group: running
        containers first, then by name."""
        def live(c: dict) -> bool:
            return cls._container_condition(c) in ("running", "paused", "restarting")

        live_projects = {cls._container_project(c) for c in rows if live(c)}

        def key(c: dict):
            project = cls._container_project(c)
            return (project not in live_projects, project == "", project.lower(),
                    not live(c), w.field(c, "Names", "Name").lower())
        return sorted(rows, key=key)

    def _container_group_header(self, row: Gtk.ListBoxRow,
                                _before: Optional[Gtk.ListBoxRow]) -> None:
        """A stack heading above the first visible row of each group. Rows
        are hidden by the filter with set_visible, so the previous *visible*
        row decides (GTK passes the previous row, visible or not)."""
        project = getattr(row.get_child(), "_docker_project", None)
        has_projects = getattr(self, "_containers_have_projects", None)
        if has_projects is None:
            has_projects = any(self._container_project(c) for c in self._containers)
        if project is None or not has_projects:
            row.set_header(None)
            return
        index = row.get_index() - 1
        prev = self._containers_list.get_row_at_index(index) if index >= 0 else None
        while prev is not None and not prev.get_visible():
            index -= 1
            prev = self._containers_list.get_row_at_index(index) if index >= 0 else None
        if prev is not None and getattr(
                prev.get_child(), "_docker_project", None) == project:
            row.set_header(None)
            return
        has_files = bool(self._project_files(project)) if project else False
        current = row.get_header()
        if (current is not None and getattr(current, "_project", None) == project
                and getattr(current, "_has_files", None) == has_files):
            self._update_group_summary(current)
            self._sync_group_expander(current)
            return
        # Each row gets its own header widget (a widget has one parent); it is
        # rebuilt when the stack's compose files appear or go away.
        row.set_header(self._make_group_header(project, has_files))

    def _make_group_header(self, project: str, has_files: bool) -> Gtk.Widget:
        """The header of a stack: name, how many of its containers run, and
        Restart / Logs / more for the whole stack."""
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header.add_css_class("docker-group-header")
        header._project = project
        expander = Gtk.ToggleButton(icon_name="pan-end-symbolic",
                                    valign=Gtk.Align.CENTER)
        expander.add_css_class("flat")
        expander.add_css_class("circular")
        expander.add_css_class("docker-group-expander")
        header._expander = expander
        header._syncing = False
        self._sync_group_expander(header)

        def on_toggled(btn: Gtk.ToggleButton) -> None:
            if not header._syncing:
                self._set_stacks_collapsed({project}, not btn.get_active())
        expander.connect("toggled", on_toggled)
        header.append(expander)

        # A click on the heading's empty space toggles too; the buttons in it
        # claim their own clicks.
        click = Gtk.GestureClick()

        def on_released(gesture, n_press, _x, _y) -> None:
            if n_press == 1 and expander.get_sensitive():
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
                expander.set_active(not expander.get_active())
        click.connect("released", on_released)
        header.add_controller(click)

        keys = Gtk.EventControllerKey()

        def on_key(_c, keyval, _code, state) -> bool:
            if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
                return False
            rtl = header.get_direction() == Gtk.TextDirection.RTL
            opens = {Gdk.KEY_Right: not rtl, Gdk.KEY_Left: rtl}.get(keyval)
            if opens is None or not expander.get_sensitive():
                return False
            expander.set_active(opens)
            return True
        keys.connect("key-pressed", on_key)
        header.add_controller(keys)

        icon = Gtk.Image.new_from_icon_name(
            "view-dual-symbolic" if project else "application-x-executable-symbolic")
        icon.add_css_class("dim-label")
        header.append(icon)
        title = Gtk.Label(label=project or _("Standalone"), xalign=0)
        title.add_css_class("heading")
        header.append(title)
        summary = Gtk.Label(xalign=0, hexpand=True)
        summary.add_css_class("dim-label")
        summary.add_css_class("caption")
        header.append(summary)
        header._summary = summary
        header._project = project
        header._has_files = has_files
        if project:
            more = Gtk.MenuButton(icon_name="view-more-symbolic")
            more.add_css_class("flat")
            more.set_tooltip_text(_("Stack actions"))
            items = [
                (_("Restart"), lambda p=project: self._stack_action(p, "restart")),
                (_("Logs"), lambda p=project: self._open_stack_logs(p)),
                (_("Start all"), lambda p=project: self._stack_action(p, "start")),
                (_("Stop all"), lambda p=project: self._stack_action(p, "stop")),
            ]
            if has_files:
                items.append((_("Redeploy (compose up)"),
                              lambda p=project: self._compose_up(
                                  p, self._project_files(p))))
            items.append((_("Down (stop & remove)…"),
                          lambda p=project: self._compose_down(p)))
            w.add_row_menu_to(more, items)
            header.append(more)
        self._update_group_summary(header)
        return header

    def _sync_group_expander(self, header: Gtk.Widget) -> None:
        """Point the heading's arrow at the stack's state. While a search is
        typed every stack is open, so the arrow cannot fold one away."""
        expander = getattr(header, "_expander", None)
        if expander is None:
            return
        searching = bool(getattr(self, "_container_query", ""))
        expanded = searching or header._project not in self._collapsed_stacks()
        header._syncing = True
        try:
            expander.set_active(expanded)
        finally:
            header._syncing = False
        expander.set_sensitive(not searching)
        expander.set_tooltip_text(_("Collapse") if expanded else _("Expand"))

    def _build_project_index(self) -> dict:
        """``{project: [live, total, compose_files]}`` in one pass."""
        from .client import DockerClient  # noqa: PLC0415
        index: dict = {}
        rows: dict = {}
        for c in self._containers:
            # "" (standalone containers) gets an entry too: its header shows
            # how many of them run.
            entry = index.setdefault(self._container_project(c) or "", [0, 0, []])
            entry[1] += 1
            if self._container_condition(c) in ("running", "paused"):
                entry[0] += 1
            if w.field(c, "ComposeFiles"):
                rows.setdefault(self._container_project(c), []).append(c)
        for project, containers in rows.items():
            index[project or ""][2] = DockerClient.project_config_files(containers)
        return index

    def _project_entry(self, project: str) -> list:
        index = getattr(self, "_project_index", None)
        if index is None or getattr(self, "_project_index_src", None) is not self._containers:
            index = self._project_index = self._build_project_index()
            self._project_index_src = self._containers
        return index.get(project or "", [0, 0, []])

    def _update_group_summary(self, header: Gtk.Widget) -> None:
        live, total, _files = self._project_entry(header._project)
        header._summary.set_label(
            _("{live} of {total} running").format(live=live, total=total))

    def _stack_action(self, project: str, action: str) -> None:
        """Start / stop / restart a whole stack from its header, then refresh
        both the container rows and the Stacks list (also after a failure,
        which may have changed some of the containers)."""
        client = self._client()
        if client is None:
            return
        files = self._project_files(project)
        label = {
            "start": _("Start {name}"),
            "stop": _("Stop {name}"),
            "restart": _("Restart {name}"),
        }[action].format(name=project)

        def refresh() -> None:
            self._refresh_containers()
            self._refresh_compose()

        self._run_async(lambda: client.compose(project, action, files),
                        lambda res, err: self._on_action(label, res, err, refresh))

    def _project_files(self, project: str) -> List[str]:
        return list(self._project_entry(project)[2])

    def _render_containers(self) -> None:
        """Full rebuild — used by tests; polling uses ``_sync_containers_list``."""
        w.clear_listbox(self._containers_list)
        if not self._containers:
            self._set_placeholder_idle(
                self._containers_placeholder, _("No containers")
            )
            return
        for c in self._containers:
            self._containers_list.append(self._container_row(c))
        self._apply_container_filter()

    def _sync_containers_list(self) -> None:
        """Merge polled container data into the list without a full clear."""
        if not self._containers:
            w.clear_listbox(self._containers_list)
            self._update_filter_counts()
            self._set_placeholder_idle(
                self._containers_placeholder, _("No containers")
            )
            return

        existing: dict[str, Gtk.ListBoxRow] = {}
        for child in w.listbox_rows(self._containers_list):
            cid = getattr(child.get_child(), "_docker_cid", None)
            if cid:
                existing[cid] = child

        desired = [self._container_cid(c) for c in self._containers]
        desired_set = set(desired)
        for cid, lb_row in list(existing.items()):
            if cid not in desired_set:
                self._containers_list.remove(lb_row)
                existing.pop(cid, None)

        for index, c in enumerate(self._containers):
            cid = self._container_cid(c)
            lb_row = existing.get(cid)
            if lb_row is not None:
                box = lb_row.get_child()
                if not self._update_container_row_box(box, c):
                    new_row = self._container_row(c)
                    self._containers_list.remove(lb_row)
                    self._containers_list.insert(new_row, index)
                elif lb_row.get_index() != index:
                    # GTK4 ListBox has no reorder API — re-insert the same row.
                    self._containers_list.remove(lb_row)
                    self._containers_list.insert(lb_row, index)
            else:
                self._containers_list.insert(self._container_row(c), index)

        self._apply_container_filter()

    def _apply_container_filter(self) -> None:
        self._update_filter_counts()
        if not self._containers:
            return
        visible = 0
        # Looked up once, not by scanning the list per row: a host listing
        # thousands of containers made every 10 s refresh quadratic and the
        # window never caught up.
        by_cid = {self._container_cid(c): c for c in self._containers}
        self._containers_have_projects = any(
            self._container_project(c) for c in self._containers)
        # Stack headers read their counts and compose files from this, built
        # in one pass, instead of each header rescanning every container.
        self._project_index = self._build_project_index()
        self._project_index_src = self._containers
        self._sync_stack_filter()
        buttons = getattr(self, "_stack_view_buttons", None)
        if buttons is not None:
            buttons.set_visible(self._containers_have_projects)
        # A collapsed stack keeps its first matching row, emptied, to carry
        # its heading. A search opens every stack.
        folded = (set() if self._container_query or not self._containers_have_projects
                  else self._collapsed_stacks())
        anchored: set = set()
        for child in w.listbox_rows(self._containers_list):
            box = child.get_child()
            data = by_cid.get(getattr(box, "_docker_cid", None))
            show = data is not None and self._container_matches(data)
            fold = False
            project = getattr(box, "_docker_project", None)
            if show and project in folded:
                if project in anchored:
                    show = False
                else:
                    anchored.add(project)
                    fold = True
            child.set_visible(show)
            self._set_row_folded(child, fold)
            if show:
                visible += 1
        self._containers_list.invalidate_headers()
        if visible == 0:
            self._set_placeholder_idle(
                self._containers_placeholder,
                _("No matching containers")
                if (self._container_query
                    or getattr(self, "_stack_filter", None) is not None
                    or getattr(self, "_container_filter", "all") != "all")
                else _("No containers"),
            )
        else:
            self._hide_placeholder(self._containers_placeholder)

    @staticmethod
    def _health_of(status: str) -> Optional[str]:
        return w.health_of(status)

    @staticmethod
    def _set_status_dot(pill: Gtk.Label, condition: str, status: str = "") -> None:
        """Status pill for a row. A crashed or crash-looping container must not
        look like one that was stopped on purpose: it gets the error/warning
        colour and its exit code in the tooltip."""
        _kind, code = w.exit_status(status)
        text, css = w.status_pill(condition, status)
        tip = {
            "restarting": _("Restarting after exiting with code {code}"),
            "failed": _("Exited with code {code}"),
        }.get(condition)
        pill.set_label(text)
        for cls in ("running", "warning", "error", "stopped"):
            pill.remove_css_class(cls)
        pill.add_css_class(css)
        pill.set_tooltip_text(tip.format(code=code) if tip and code is not None else None)

    def _set_health_badge(self, row: Gtk.Box, status: str) -> None:
        """A small heart next to the name of a container whose health check
        passes (or is still starting). Failing checks show in the pill."""
        health = w.health_of(status)
        badge = row._health_badge
        if health not in ("healthy", "starting"):
            badge.set_visible(False)
            return
        badge.set_visible(True)
        for cls in ("success", "warning"):
            badge.remove_css_class(cls)
        badge.add_css_class("success" if health == "healthy" else "warning")
        badge.set_tooltip_text(_("Healthy") if health == "healthy"
                               else _("Health check starting"))

    @staticmethod
    def _sub_text(image: str, status: str) -> str:
        return " · ".join(p for p in (image, w.uptime_text(status)) if p)

    def _fill_ports(self, row: Gtk.Box, name: str, ports: str, live: bool) -> None:
        box = row._ports_box
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt
        published = parse_published_ports(ports)
        chips = 0
        for host_port, container_port, scheme in published[:2]:
            box.append(self._port_chip(name, host_port, container_port, scheme, live))
            chips += 1
        # Unpublished ports and non-TCP mappings (e.g. UDP) stay visible as
        # plain text; only single published TCP ports get web shortcuts.
        exposed = w.other_ports(ports)
        shown_exposed = 0
        if chips < 2:
            shown_exposed = min(len(exposed), 2 - chips)
            for port, is_published in exposed[:shown_exposed]:
                lbl = Gtk.Label(label=port, valign=Gtk.Align.CENTER)
                lbl.add_css_class("docker-port")
                lbl.add_css_class("static")
                if not is_published:
                    lbl.set_tooltip_text(_("Exposed inside the container only"))
                box.append(lbl)
                chips += 1
        extra = len(published) + len(exposed) - chips
        if extra > 0:
            more = Gtk.MenuButton(label=f"+{extra}", valign=Gtk.Align.CENTER)
            more.add_css_class("flat")
            more.add_css_class("docker-port")
            more.set_tooltip_text(_("More ports"))
            items = []
            for host_port, container_port, scheme in published[2:]:
                items.append((_("Open {host} → {container} in tab").format(
                    host=host_port, container=container_port),
                    lambda hp=host_port, sc=scheme: self._open_service(
                        name, hp, sc, True)))
                items.append((_("Open {host} → {container} in browser").format(
                    host=host_port, container=container_port),
                    lambda hp=host_port, sc=scheme: self._open_service(
                        name, hp, sc, False)))
            if items and live:
                # Ports exposed only inside the container can't be opened, but
                # they are still listed so the overflow accounts for every port.
                for port, _published in exposed[shown_exposed:]:
                    items.append((port, None))
                w.add_row_menu_to(more, items)
            else:
                pop = Gtk.Popover()
                pop.set_child(Gtk.Label(label=ports, margin_top=6, margin_bottom=6,
                                        margin_start=8, margin_end=8))
                more.set_popover(pop)
            box.append(more)
        if chips == 0:
            dash = Gtk.Label(label="—", valign=Gtk.Align.CENTER)
            dash.add_css_class("dim-label")
            box.append(dash)

    def _port_chip(self, name: str, host_port: int, container_port: int,
                   scheme: str, live: bool) -> Gtk.Widget:
        """A published port: click to open its web UI in a tab or browser."""
        btn = Gtk.MenuButton(valign=Gtk.Align.CENTER)
        btn.add_css_class("flat")
        btn.add_css_class("docker-port")
        btn.add_css_class("link")
        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
        content.append(Gtk.Label(label=str(host_port)))
        icon = Gtk.Image.new_from_icon_name("adw-external-link-symbolic")
        icon.set_pixel_size(12)
        content.append(icon)
        btn.set_child(content)
        btn.set_tooltip_text(_("Port {host} → {container}: open web UI").format(
            host=host_port, container=container_port))
        btn.set_sensitive(live)
        w.add_row_menu_to(btn, [
            (_("Open in tab"), lambda: self._open_service(name, host_port, scheme, True)),
            (_("Open in browser"),
             lambda: self._open_service(name, host_port, scheme, False)),
        ])
        return btn

    @staticmethod
    def _meter(width: int) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                      valign=Gtk.Align.CENTER)
        box.set_size_request(width, -1)
        value = Gtk.Label(label="—", xalign=0)
        value.add_css_class("docker-meter-value")
        box.append(value)
        bar = Gtk.ProgressBar()
        bar.add_css_class("docker-meter")
        bar.set_margin_end(14)
        box.append(bar)
        box._value = value
        box._bar = bar
        return box

    @staticmethod
    def _set_meter(meter: Gtk.Box, text: Optional[str], percent: Optional[float],
                   hot: bool = False) -> None:
        if text is None or percent is None:
            meter._value.set_label("—")
            meter._value.add_css_class("dim-label")
            meter._bar.set_visible(False)
            return
        meter._value.set_label(text)
        meter._value.remove_css_class("dim-label")
        meter._bar.set_visible(True)
        meter._bar.set_fraction(max(0.0, min(1.0, percent / 100.0)))
        if hot:
            meter._bar.add_css_class("hot")
        else:
            meter._bar.remove_css_class("hot")

    def _set_row_meters(self, row: Gtk.Box) -> None:
        stats = None
        if getattr(row, "_live", False):
            stats = self._stats_for(row._docker_cid, row._docker_name)
        if not stats:
            self._set_meter(row._cpu_meter, None, None)
            self._set_meter(row._mem_meter, None, None)
            return
        cpu = w.parse_percent(w.field(stats, "CPUPerc", "CPU"))
        mem = w.parse_percent(w.field(stats, "MemPerc", "Mem"))
        # docker stats reports CPU per core: 250% is 2.5 cores busy. The bar
        # shows it against one core and turns amber past 80%.
        self._set_meter(row._cpu_meter,
                        f"{cpu:.1f}%" if cpu is not None else None, cpu,
                        hot=cpu is not None and cpu >= 80)
        used = w.mem_used(w.field(stats, "MemUsage", "MemUsageLimit"))
        self._set_meter(row._mem_meter, used or None, mem,
                        hot=mem is not None and mem >= 85)
        row._mem_meter.set_tooltip_text(w.field(stats, "MemUsage") or None)

    def _refresh_row_meters(self) -> None:
        for child in w.listbox_rows(self._containers_list):
            box = child.get_child()
            if getattr(box, "_cpu_meter", None) is not None:
                self._set_row_meters(box)

    def _fill_container_row(self, row: Gtk.Box, c: dict) -> None:
        cid = self._container_cid(c)
        name = w.field(c, "Names", "Name", default=cid[:12])
        image = w.field(c, "Image")
        status = w.field(c, "Status", "State")
        ports = w.field(c, "Ports")
        condition = self._container_condition(c)
        # A crash-looping container is stoppable like a running one.
        running = condition in ("running", "restarting")
        paused = condition == "paused"

        row._docker_cid = cid
        row._docker_name = name
        row._docker_project = self._container_project(c)
        row._state_key = self._container_state_key(c)
        row._live = condition in ("running", "paused")

        row.append(self._containers_bulk.check_for(cid))
        pill_box = Gtk.Box(valign=Gtk.Align.CENTER)
        pill_box.set_size_request(self._COL_STATUS, -1)
        pill = Gtk.Label()
        pill.add_css_class("docker-pill")
        self._set_status_dot(pill, condition, status)
        pill_box.append(pill)
        row.append(self._col("status", pill_box))
        row._status_dot = pill

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True,
                       valign=Gtk.Align.CENTER)
        info.set_size_request(self._NAME_MIN_WIDTH, -1)
        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        title = Gtk.Label(label=name, xalign=0)
        title.add_css_class("heading")
        title.set_ellipsize(Pango.EllipsizeMode.END)
        title_box.append(title)
        heart = Gtk.Image.new_from_icon_name("emblem-ok-symbolic")
        heart.set_pixel_size(14)
        title_box.append(heart)
        row._health_badge = heart
        self._set_health_badge(row, status)
        if self._container_has_update(c):
            title_box.append(w.update_badge())
        environment = environment_kind(c)
        if environment:
            title_box.append(w.environment_badge(ENVIRONMENT_NAMES[environment]))
        info.append(title_box)
        sub = Gtk.Label(xalign=0)
        sub.add_css_class("dim-label")
        sub.add_css_class("caption")
        sub.set_text(self._sub_text(image, status))
        sub.set_tooltip_text(w.readable_status(status))
        sub.set_ellipsize(Pango.EllipsizeMode.END)
        info.append(sub)
        row.append(info)
        row._title_lbl = title
        row._sub_lbl = sub

        ports_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4,
                            valign=Gtk.Align.CENTER)
        ports_box.set_size_request(self._COL_PORTS, -1)
        row._ports_box = ports_box
        self._fill_ports(row, name, ports, running or paused)
        row.append(self._col("ports", ports_box))

        row._cpu_meter = self._meter(self._COL_CPU)
        row._mem_meter = self._meter(self._COL_MEM)
        row.append(self._col("cpu", row._cpu_meter))
        row.append(self._col("mem", row._mem_meter))
        self._set_row_meters(row)

        # Fixed slots: main action, logs, shell, details, more. A slot that does not
        # apply stays as empty space so the columns keep lining up.
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2,
                          halign=Gtk.Align.END, valign=Gtk.Align.CENTER)
        actions.set_size_request(self._COL_ACTIONS, -1)
        actions._refreshing_actions = []
        more: List[tuple] = []
        if running or paused:
            w.add_row_action(actions, "media-playback-stop-symbolic", _("Stop"),
                             lambda: self._lifecycle("stop", cid, name))
        else:
            w.add_row_action(actions, "media-playback-start-symbolic", _("Start"),
                             lambda: self._lifecycle("start", cid, name))
        w.add_row_action(actions, "view-paged-symbolic", _("Logs"),
                         lambda: self._open_container_logs(
                             cid, name, follow=running or paused),
                         refreshes=False)
        if condition == "running":
            w.add_row_action(actions, "utilities-terminal-symbolic", _("Open shell"),
                             lambda: self._open_shell(cid, name, environment),
                             refreshes=False)
        else:
            slot = Gtk.Box()
            slot.set_size_request(34, -1)
            actions.append(slot)
        w.add_row_action(actions, "info-outline-symbolic", _("Details"),
                         lambda: self._show_details(cid, name), refreshes=False)
        if running or paused:
            more.append((_("Restart"), lambda: self._lifecycle("restart", cid, name)))
            if paused:
                more.append((_("Resume"), lambda: self._lifecycle("unpause", cid, name)))
            elif condition == "running":
                more.append((_("Pause"), lambda: self._lifecycle("pause", cid, name)))
            more.append((_("Kill"), lambda: self._lifecycle("kill", cid, name)))
        more.append((_("Details"), lambda: self._show_details(cid, name)))
        more.append((_("Environment"),
                     lambda: self._show_details(cid, name, page="env")))
        more.append((_("Inspect configuration"),
                     lambda: self._show_details(cid, name, page="raw")))
        more.append((_("Networks…"), lambda: self._edit_networks(cid, name)))
        more.append((_("Remove…"), lambda: self._remove_container(cid, name)))
        w.add_row_menu(actions, _("More actions"), more)
        row._more_menu = actions._more_menu
        row._refreshing_actions = actions._refreshing_actions
        row.append(self._col("actions", actions))

    def _update_container_row_box(self, row: Gtk.Box, c: dict) -> bool:
        """Update labels/icons in place. Return False when action buttons must change."""
        if getattr(row, "_state_key", None) != self._container_state_key(c):
            return False
        cid = self._container_cid(c)
        name = w.field(c, "Names", "Name", default=cid[:12])
        image = w.field(c, "Image")
        status = w.field(c, "Status", "State")
        condition = self._container_condition(c)

        row._docker_cid = cid
        row._docker_name = name
        row._docker_project = self._container_project(c)
        # The row is kept, so the button pressed for an action that left the
        # state as it was (Restart, a failed Stop, …) is still the disabled one:
        # enable it again unless an action on this container is still running.
        w.enable_row_actions(row, cid not in self._busy_cids)
        self._set_status_dot(row._status_dot, condition, status)
        self._set_health_badge(row, status)
        row._title_lbl.set_label(name)
        row._sub_lbl.set_text(self._sub_text(image, status))
        row._sub_lbl.set_tooltip_text(w.readable_status(status))
        self._set_row_meters(row)
        return True

    def _container_row(self, c: dict) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.set_margin_top(7)
        row.set_margin_bottom(7)
        row.set_margin_start(12)
        row.set_margin_end(8)
        self._fill_container_row(row, c)
        wrapped = w.listbox_wrap(row)
        # Double-click / Enter open the details panel ("row-activated").
        wrapped.set_activatable(True)
        return wrapped

    # --- networks --------------------------------------------------------
    def _edit_networks(self, cid: str, name: str) -> None:
        client = self._client()
        if client is None:
            return

        def fetch():
            return client.networks(), client.inspect(cid)

        def opened(result, err: Optional[Exception]) -> None:
            if err is not None:
                self._toast(_("Inspect {name} failed: {detail}").format(
                    name=name, detail=err))
                return
            networks, data = result
            names = [w.field(n, "Name") for n in networks if w.field(n, "Name")]
            attached = list(((data or {}).get("NetworkSettings") or {})
                            .get("Networks") or {})

            def toggle(net: str, attach: bool, done) -> None:
                call = client.network_connect if attach else client.network_disconnect

                def finished(_res, error: Optional[Exception]) -> None:
                    if error is not None:
                        self._toast(w.truncate_toast(
                            w.describe_docker_failure(str(error))))
                    done(None if error is None else str(error))
                    self._refresh_containers()

                self._run_async(lambda: call(net, cid), finished)

            ContainerNetworksDialog(self._window(), name, names, attached,
                                    toggle).present()

        self._run_async(fetch, opened)

    # --- several containers at once ------------------------------------------
    def _bulk_lifecycle(self, action: str, cids: List[str]) -> None:
        client = self._client()
        if client is None or not cids:
            return
        self._bulk_run(cids, lambda cid: client.lifecycle(action, cid),
                       self._refresh_containers, self._containers_bulk)

    def _bulk_remove_containers(self, cids: List[str]) -> None:
        client = self._client()
        if client is None or not cids:
            return
        count = len(cids)
        self._confirm(
            heading=ngettext("Remove {count} container?", "Remove {count} containers?",
                             count).format(count=count),
            body=_("Running containers are kept unless you force it."),
            destructive_label=_("Remove"),
            on_confirm=lambda force: self._bulk_run(
                cids, lambda cid: client.lifecycle("rm", cid, force=force),
                self._refresh_containers, self._containers_bulk),
            force_label=_("Force (-f) — remove even if running"),
        )

    def _show_details(self, cid: str, name: str, *, page: str = "overview") -> None:
        """Details, Environment and Inspect open the side panel on that page."""
        if hasattr(self, "_open_container_panel"):
            self._open_container_panel(cid, name, page=page)
            return
        client = self._client()
        if client is None:
            return
        self._run_async(
            lambda: client.inspect(cid),
            lambda data, err: self._on_details(name, data, err, page=page),
        )

    def _on_details(self, name: str, data: Optional[dict], err: Optional[Exception],
                    *, page: str = "overview") -> None:
        if err is not None:
            self._toast(
                _("Inspect {name} failed: {detail}").format(
                    name=name, detail=err
                )
            )
            return
        if not data:
            self._toast(_("No details for {name}").format(name=name))
            return
        ContainerDetailsDialog(
            self._window(), name, data, initial_page=page).present()

    # --- container creation -------------------------------------------
    def _create_container(self) -> None:
        client = self._client()
        if client is None:
            self._toast(_("Select a host first"))
            return
        images = [f"{w.field(i, 'Repository')}:{w.field(i, 'Tag')}"
                  for i in self._cached_images
                  if w.field(i, "Repository") not in ("", "<none>")]

        def on_create(spec: dict) -> None:
            self._run_async(
                lambda: client.create_container(spec.pop("image"), **spec),
                lambda res, err: self._on_action(
                    _("Create container"), res, err, self._refresh_containers),
            )

        # Fetch the host's networks first so the dialog's Network picker is
        # populated; fall back to the built-in names if the probe fails.
        def open_dialog(rows: Optional[List[dict]], _err: Optional[Exception]) -> None:
            names = [w.field(n, "Name") for n in (rows or []) if w.field(n, "Name")]
            if not names:
                names = ["bridge", "host", "none"]
            CreateContainerDialog(self._window(), images, names, on_create).present()

        self._run_async(client.networks, open_dialog)

    def _lifecycle(self, action: str, cid: str, name: str) -> None:
        client = self._client()
        if client is None or cid in self._busy_cids:
            return  # an op is already in flight for this container — drop re-entrant
        self._busy_cids.add(cid)

        def done(res: Any, err: Optional[Exception]) -> None:
            self._busy_cids.discard(cid)
            action_label = {
                "start": _("Start {name}"),
                "stop": _("Stop {name}"),
                "restart": _("Restart {name}"),
                "unpause": _("Resume {name}"),
                "pause": _("Pause {name}"),
                "kill": _("Kill {name}"),
            }.get(action, _("Run {action} on {name}")).format(
                action=action, name=name
            )
            self._on_action(action_label, res, err, self._refresh_containers)

        self._run_async(lambda: client.lifecycle(action, cid), done)

    def _remove_container(self, cid: str, name: str) -> None:
        client = self._client()
        if client is None:
            return

        def do(force: bool) -> None:
            if cid in self._busy_cids:
                return
            self._busy_cids.add(cid)

            def done(res: Any, err: Optional[Exception]) -> None:
                self._busy_cids.discard(cid)
                self._on_action(
                    _("Remove {name}").format(name=name),
                    res,
                    err,
                    self._refresh_containers,
                )

            self._run_async(lambda: client.lifecycle("rm", cid, force=force), done)

        self._confirm(
            heading=_("Remove container?"),
            body=_("This will remove “{name}”.").format(name=name),
            destructive_label=_("Remove"),
            on_confirm=do,
            force_label=_("Force (-f) — remove even if running"),
        )

    # --- discovered web UIs (published TCP ports) ----------------------
    def _open_service(self, name: str, host_port: int, scheme: str,
                      in_tab: bool) -> None:
        nick = self._current_nickname()
        if not nick:
            return
        if self._is_local(nick):  # local docker host — no tunnel needed
            self._present_service(name, f"{scheme}://localhost:{host_port}",
                                  in_tab)
            return

        def done(lp: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._toast(
                    _("Port forward failed: {detail}").format(detail=err)
                )
            else:
                # The forward listens on 127.0.0.1 only; "localhost" can
                # resolve to [::1], where another local user could listen.
                self._present_service(name, f"{scheme}://127.0.0.1:{lp}",
                                      in_tab)

        self._run_async(
            lambda: self.ctx.ensure_local_forward(nick, host_port), done)

    def _present_service(self, name: str, url: str, in_tab: bool) -> None:
        if in_tab and callable(getattr(self.ctx.ui, "open_web_tab", None)):
            if self.ctx.ui.open_web_tab(url, title=name):
                return
        from ....web_tab import open_url_in_browser  # noqa: PLC0415
        if not open_url_in_browser(url):
            self._toast(_("Could not open browser"))

    def _open_shell(self, cid: str, name: str, environment: str = "") -> None:
        """A shell in the container; a Toolbox or Distrobox container is
        entered with its own tool, as the user (see exec_shell_command)."""
        client = self._client()
        nick = self._current_nickname()
        if client is None or not nick:
            return

        ok = self._open_command_terminal(
            nick,
            client.exec_shell_command(cid, environment=environment, name=name),
            title=_("sh: {name}").format(name=name),
        )
        if not ok:
            self._toast(_("Could not open shell"))

    def _follow_logs(self, cid: str, name: str) -> None:
        client = self._client()
        nick = self._current_nickname()
        if client is None or not nick:
            return
        cmd = client.logs_follow_command(
            cid, tail=int(self._tail_spin.get_value()),
            timestamps=self._ts_switch.get_active(),
        )
        ok = self._open_command_terminal(
            nick, cmd, title=_("logs: {name}").format(name=name)
        )
        if not ok:
            self._toast(_("Could not open logs"))

    # ================================================================
