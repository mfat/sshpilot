"""Docker Console tab: Containers."""

from __future__ import annotations

from typing import Any, List, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk, Adw, Pango  # noqa: E402

from .client import parse_published_ports  # noqa: E402
from .dialogs import (
    ContainerDetailsDialog, ContainerNetworksDialog, CreateContainerDialog,
)  # noqa: E402
from . import registry  # noqa: E402
from .tab_images import image_key  # noqa: E402
from . import widgets as w  # noqa: E402

from gettext import gettext as _, ngettext  # noqa: E402


class ContainersTabMixin:
    def _build_containers_section(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._container_search = Gtk.SearchEntry()
        self._container_search.set_placeholder_text(_("Filter by name / image / id…"))
        self._container_search.set_hexpand(True)
        self._container_search.connect("search-changed", self._on_container_search)
        toolbar.append(self._container_search)
        # Label + switch pair, same pattern as the Logs dialog timestamps switch.
        toolbar.append(Gtk.Label(label=_("Show stopped")))
        self._show_all_check = Gtk.Switch()
        self._show_all_check.set_active(
            bool(self.ctx.settings.get("show_all_containers", True)))
        self._show_all_check.set_valign(Gtk.Align.CENTER)
        self._show_all_check.connect("notify::active", self._on_show_all_toggled)
        toolbar.append(self._show_all_check)
        create = Gtk.Button()
        create.set_child(Adw.ButtonContent(icon_name="list-add-symbolic",
                                           label=_("New Container")))
        create.add_css_class("suggested-action")
        create.set_halign(Gtk.Align.END)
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

        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        self._containers_list = Gtk.ListBox()
        self._containers_list.add_css_class("boxed-list")
        self._containers_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._containers_list.connect("row-selected", self._on_container_row_selected)
        self._containers_list.set_header_func(self._container_group_header)
        scroller.set_child(self._containers_list)
        self._containers_placeholder = self._make_loading_placeholder(
            _("Loading containers…")
        )
        box.append(w.wrap_with_overlay(scroller, self._containers_placeholder))
        box.append(self._containers_bulk.bar)
        return box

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
        show_all = self._show_all_check.get_active()
        gen = self._load_gen
        self._run_async(lambda: client.ps(all=show_all),
                        lambda r, e, g=gen: self._on_containers(r, e, g))

    def _refresh_containers_again(self) -> bool:
        if not self._is_shutting_down():
            self._refresh_containers()
        return False

    def _on_show_all_toggled(self, *_a) -> None:
        self.ctx.settings.set(
            "show_all_containers", bool(self._show_all_check.get_active()))
        self._refresh_containers()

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
        if err is not None:
            w.clear_listbox(self._containers_list)
            self._containers = []
            self._set_placeholder_idle(self._containers_placeholder, w.error_text(err),
                                       error=True)
            self._refresh_logs_targets()
            return
        self._containers = self._sorted_containers(rows or [])
        self._containers_bulk.retain(self._container_cid(c) for c in self._containers)
        self._sync_containers_list()
        self._refresh_logs_targets()
        self._restore_container_selection()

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
        if not self._container_query:
            return True
        hay = " ".join((
            w.field(c, "Names", "Name"), w.field(c, "Image"),
            w.field(c, "ID", "Id", "ContainerID"))).lower()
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
        """A project heading above the first visible row of each group. Rows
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
        current = row.get_header()
        text = project or _("Other containers")
        if isinstance(current, Gtk.Label) and current.get_label() == text:
            return
        label = Gtk.Label(label=text, xalign=0)
        label.add_css_class("heading")
        label.set_margin_top(12)
        label.set_margin_bottom(6)
        label.set_margin_start(12)
        row.set_header(label)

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
        if not self._containers:
            return
        visible = 0
        # Looked up once, not by scanning the list per row: a host listing
        # thousands of containers made every 10 s refresh quadratic and the
        # window never caught up.
        by_cid = {self._container_cid(c): c for c in self._containers}
        self._containers_have_projects = any(
            self._container_project(c) for c in self._containers)
        for child in w.listbox_rows(self._containers_list):
            cid = getattr(child.get_child(), "_docker_cid", None)
            data = by_cid.get(cid)
            show = data is not None and self._container_matches(data)
            child.set_visible(show)
            if show:
                visible += 1
        self._containers_list.invalidate_headers()
        if visible == 0:
            self._set_placeholder_idle(
                self._containers_placeholder,
                _("No matching containers")
                if self._container_query
                else _("No containers"),
            )
        else:
            self._hide_placeholder(self._containers_placeholder)

    @staticmethod
    def _health_of(status: str) -> Optional[str]:
        return w.health_of(status)

    @staticmethod
    def _set_status_dot(dot: Gtk.Image, condition: str, status: str = "") -> None:
        """Status icon for a row. A crashed or crash-looping container must not
        look like one that was stopped on purpose: it gets the error/warning
        icon and its exit code in the tooltip."""
        _kind, code = w.exit_status(status)
        icon, css, tip = {
            "running": ("media-record-symbolic", "success", None),
            "paused": ("media-record-symbolic", "warning", None),
            "restarting": ("dialog-warning-symbolic", "warning",
                           _("Restarting after exiting with code {code}")),
            "failed": ("dialog-error-symbolic", "error",
                       _("Exited with code {code}")),
        }.get(condition, ("media-playback-stop-symbolic", "dim-label", None))
        dot.set_from_icon_name(icon)
        for cls in ("success", "warning", "error", "dim-label"):
            dot.remove_css_class(cls)
        dot.add_css_class(css)
        dot.set_tooltip_text(tip.format(code=code) if tip and code is not None else None)

    def _set_health_badge(self, row: Gtk.Box, status: str) -> None:
        health = w.health_of(status)
        badge = getattr(row, "_health_badge", None)
        if not health:
            if badge is not None:
                row.remove(badge)
                row._health_badge = None
            return
        hicon, hcls, htip = {
            "healthy": ("emblem-ok-symbolic", "success", _("Healthy")),
            "unhealthy": ("dialog-warning-symbolic", "error", _("Unhealthy")),
            "starting": (
                "content-loading-symbolic",
                "warning",
                _("Health check starting"),
            ),
        }[health]
        if badge is None:
            badge = Gtk.Image.new_from_icon_name(hicon)
            row.insert_child_after(badge, row._status_dot)
            row._health_badge = badge
        else:
            badge.set_from_icon_name(hicon)
            for cls in ("success", "error", "warning"):
                badge.remove_css_class(cls)
        badge.add_css_class(hcls)
        badge.set_tooltip_text(htip)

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
        row._docker_project = self._container_project(c)
        row._state_key = self._container_state_key(c)

        row.append(self._containers_bulk.check_for(cid))
        dot = Gtk.Image()
        self._set_status_dot(dot, condition, status)
        row.append(dot)
        row._status_dot = dot
        self._set_health_badge(row, status)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        title = Gtk.Label(label=name, xalign=0)
        title.add_css_class("heading")
        info.append(title)
        sub = Gtk.Label(xalign=0)
        sub.add_css_class("dim-label")
        sub.add_css_class("caption")
        sub.set_text(" · ".join(p for p in (image, w.readable_status(status), ports) if p))
        sub.set_ellipsize(Pango.EllipsizeMode.END)
        info.append(sub)
        row.append(info)
        row._title_lbl = title
        row._sub_lbl = sub
        if self._container_has_update(c):
            row.append(w.update_badge())

        published = parse_published_ports(ports)
        if published and (running or paused):
            self._add_web_menu(row, name, published)

        # The everyday actions stay as icon buttons whose icons read on their
        # own; the rest are named items in the "More actions" menu.
        more: List[tuple] = []
        if running or paused:
            w.add_row_action(row, "media-playback-stop-symbolic", _("Stop"),
                             lambda: self._lifecycle("stop", cid, name))
            w.add_row_action(row, "view-refresh-symbolic", _("Restart"),
                             lambda: self._lifecycle("restart", cid, name))
            if paused:
                more.append((_("Resume"), lambda: self._lifecycle("unpause", cid, name)))
            elif condition == "running":
                more.append((_("Pause"), lambda: self._lifecycle("pause", cid, name)))
            more.append((_("Kill"), lambda: self._lifecycle("kill", cid, name)))
            if condition == "running":
                w.add_row_action(row, "utilities-terminal-symbolic", _("Open shell"),
                                 lambda: self._open_shell(cid, name), refreshes=False)
            w.add_row_action(row, "view-paged-symbolic", _("Logs"),
                             lambda: self._open_container_logs(cid, name, follow=True),
                             refreshes=False)
        else:
            w.add_row_action(row, "media-playback-start-symbolic", _("Start"),
                             lambda: self._lifecycle("start", cid, name))
            w.add_row_action(row, "view-paged-symbolic", _("Logs"),
                             lambda: self._open_container_logs(cid, name),
                             refreshes=False)
        w.add_row_action(row, "user-trash-symbolic", _("Remove"),
                         lambda: self._remove_container(cid, name))
        more.append((_("Networks…"), lambda: self._edit_networks(cid, name)))
        more.append((_("Details"), lambda: self._show_details(cid, name)))
        more.append((_("Environment"),
                     lambda: self._show_details(cid, name, page="env")))
        w.add_row_menu(row, _("More actions"), more)

    def _update_container_row_box(self, row: Gtk.Box, c: dict) -> bool:
        """Update labels/icons in place. Return False when action buttons must change."""
        if getattr(row, "_state_key", None) != self._container_state_key(c):
            return False
        cid = self._container_cid(c)
        name = w.field(c, "Names", "Name", default=cid[:12])
        image = w.field(c, "Image")
        status = w.field(c, "Status", "State")
        ports = w.field(c, "Ports")
        condition = self._container_condition(c)

        row._docker_cid = cid
        row._docker_project = self._container_project(c)
        # The row is kept, so the button pressed for an action that left the
        # state as it was (Restart, a failed Stop, …) is still the disabled one:
        # enable it again unless an action on this container is still running.
        w.enable_row_actions(row, cid not in self._busy_cids)
        self._set_status_dot(row._status_dot, condition, status)
        self._set_health_badge(row, status)
        row._title_lbl.set_label(name)
        row._sub_lbl.set_text(
            " · ".join(p for p in (image, w.readable_status(status), ports) if p))
        return True

    def _container_row(self, c: dict) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        row.set_margin_top(6)
        row.set_margin_bottom(6)
        row.set_margin_start(8)
        row.set_margin_end(8)
        self._fill_container_row(row, c)
        return w.listbox_wrap(row)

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
    def _add_web_menu(self, row: Gtk.Box, name: str,
                      ports: List[tuple]) -> None:
        btn = Gtk.MenuButton()
        btn.set_icon_name("web-browser-symbolic")
        btn.set_tooltip_text(_("Open web UI"))
        btn.add_css_class("flat")
        btn.set_valign(Gtk.Align.CENTER)
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for host_port, container_port, scheme in ports:
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            lbl = Gtk.Label(label=f"{host_port} → {container_port}",
                            xalign=0, hexpand=True)
            line.append(lbl)
            for icon, tip, in_tab in (
                    ("tab-new-symbolic", _("Open in tab"), True),
                    ("adw-external-link-symbolic", _("Open in browser"), False)):
                b = Gtk.Button.new_from_icon_name(icon)
                b.add_css_class("flat")
                b.set_tooltip_text(tip)
                b.connect(
                    "clicked",
                    lambda _b, hp=host_port, s=scheme, t=in_tab: (
                        pop.popdown(), self._open_service(name, hp, s, t)))
                line.append(b)
            box.append(line)
        pop.set_child(box)
        btn.set_popover(pop)
        row.append(btn)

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

    def _open_shell(self, cid: str, name: str) -> None:
        client = self._client()
        nick = self._current_nickname()
        if client is None or not nick:
            return

        ok = self._open_command_terminal(
            nick,
            client.exec_shell_command(cid),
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
