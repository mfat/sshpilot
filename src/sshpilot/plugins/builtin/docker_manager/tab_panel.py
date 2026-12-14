"""Docker Console: the container side panel.

Clicking a container row opens a panel to the right of the list with the
container's live CPU / memory history, its actions, and the same Overview /
Environment / Configuration pages as the details window. The panel follows
the list: it updates when the container changes state, and closes when the
container goes away or the host changes.
"""

from __future__ import annotations

import re
from collections import deque
from typing import Any, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gdk, Gtk, Pango  # noqa: E402

from .dialogs import ContainerInspectView  # noqa: E402
from . import widgets as w  # noqa: E402

from gettext import gettext as _  # noqa: E402

# Samples kept per container for the panel's sparklines (one per refresh).
HISTORY_SIZE = 40


class ContainerPanelMixin:
    _PANEL_WIDTH = 380

    # --- building ------------------------------------------------------
    def _build_container_panel(self) -> Gtk.Widget:
        self._panel_cid: Optional[str] = None
        self._panel_name = ""
        self._panel_state_key: Any = None
        self._panel_gen = 0
        self._panel_page = "overview"
        self._panel_view: Optional[ContainerInspectView] = None
        self._stats_history = getattr(self, "_stats_history", {})

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        panel.add_css_class("docker-panel")
        panel.set_size_request(self._PANEL_WIDTH, -1)
        # Fixed width: the list, not the panel, takes the spare room.
        panel.set_hexpand(False)

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10,
                       margin_top=12, margin_start=16, margin_end=8)
        self._panel_title = Gtk.Label(xalign=0)
        self._panel_title.add_css_class("title-3")
        self._panel_title.set_ellipsize(Pango.EllipsizeMode.END)
        self._panel_title.set_selectable(True)
        head.append(self._panel_title)
        status_box = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER, hexpand=True)
        self._panel_status = Gtk.Label(xalign=0, halign=Gtk.Align.START)
        self._panel_status.add_css_class("docker-pill")
        status_box.append(self._panel_status)
        head.append(status_box)
        close = Gtk.Button(icon_name="window-close-symbolic",
                           valign=Gtk.Align.CENTER)
        close.add_css_class("flat")
        close.add_css_class("circular")
        close.set_tooltip_text(_("Close"))
        close.connect("clicked", lambda _b: self._dismiss_container_panel())
        head.append(close)
        panel.append(head)

        self._panel_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                                      spacing=6, margin_start=16, margin_end=16)
        panel.append(self._panel_actions)

        self._panel_switch_slot = Gtk.Box(margin_start=12, margin_end=12)
        panel.append(self._panel_switch_slot)

        self._panel_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                   vexpand=True)
        panel.append(self._panel_body)

        # Built once and re-parented into each new Overview page.
        self._panel_stats = self._build_panel_stats()

        self._panel_revealer = Gtk.Revealer(
            transition_type=Gtk.RevealerTransitionType.SLIDE_LEFT,
            reveal_child=False, hexpand=False)
        self._panel_revealer.set_child(panel)
        return self._panel_revealer

    def _build_panel_stats(self) -> Gtk.Widget:
        card = Gtk.Grid(column_spacing=16, row_spacing=4, column_homogeneous=True)
        card.add_css_class("card")
        card.add_css_class("docker-panel-stats")
        self._panel_meters = {}
        for col, (key, title) in enumerate((("cpu", _("CPU")),
                                            ("mem", _("Memory")))):
            top = Gtk.Box(spacing=6)
            t = Gtk.Label(label=title.upper(), xalign=0, hexpand=True)
            t.add_css_class("docker-colhdr")
            top.append(t)
            value = Gtk.Label(label="—", xalign=1)
            value.add_css_class("heading")
            top.append(value)
            card.attach(top, col, 0, 1, 1)
            spark = Gtk.DrawingArea(content_height=36, hexpand=True)
            spark.add_css_class("docker-spark")
            spark.add_css_class(key)
            spark.set_draw_func(self._draw_sparkline, key)
            card.attach(spark, col, 1, 1, 1)
            self._panel_meters[key] = (value, spark)
        return card

    # --- open / close --------------------------------------------------
    def _open_container_panel(self, cid: str, name: str, *,
                              page: str = "overview") -> None:
        if not cid:
            return
        self._panel_page = page
        same = cid == self._panel_cid
        self._panel_cid = cid
        self._panel_name = name
        data = self._container_by_cid(cid)
        self._panel_state_key = (self._panel_key(data)
                                 if data is not None else None)
        self._panel_title.set_label(name)
        self._fill_panel_header(data)
        self._update_panel_stats()
        if not same or self._panel_view is None:
            self._set_panel_loading()
        elif self._panel_view is not None:
            self._panel_view.show_page(page)
        self._panel_revealer.set_reveal_child(True)
        self._set_panel_width(True)
        self._mark_panel_row()
        self._load_panel_inspect()

    def _close_container_panel(self) -> None:
        self._panel_gen += 1
        self._panel_cid = None
        self._panel_view = None
        if getattr(self, "_panel_revealer", None) is not None:
            self._panel_revealer.set_reveal_child(False)
        self._set_panel_width(False)
        lst = getattr(self, "_containers_list", None)
        if lst is not None:
            lst.remove_css_class("with-panel")

    def _dismiss_container_panel(self) -> None:
        """The user closed the panel: drop the row highlight too, and keep
        list refreshes from reopening it until a row is selected again."""
        self._close_container_panel()
        self._panel_dismissed = True
        lst = getattr(self, "_containers_list", None)
        if lst is not None:
            lst.unselect_all()

    def _mark_panel_row(self) -> None:
        """Highlight the row whose panel is open."""
        lst = getattr(self, "_containers_list", None)
        if lst is None or not self._panel_cid:
            return
        lst.add_css_class("with-panel")
        for row in w.listbox_rows(lst):
            if getattr(row.get_child(), "_docker_cid", None) == self._panel_cid:
                if lst.get_selected_row() is not row:
                    lst.select_row(row)
                return

    def _set_panel_width(self, open_: bool) -> None:
        clamp = getattr(self, "_content_clamp", None)
        if clamp is not None:
            extra = self._PANEL_WIDTH + 12 if open_ else 0
            clamp.set_maximum_size(self._CONTENT_WIDTH + extra)
            clamp.set_tightening_threshold(self._CONTENT_WIDTH + extra)

    def _panel_key(self, c: dict) -> str:
        """What reloads the panel: the row's state key plus health, which the
        row shows but its state key leaves out."""
        status = w.field(c, "Status", "State").lower()
        m = re.search(r"\((healthy|unhealthy|health: starting)\)", status)
        return f"{self._container_state_key(c)}|{m.group(1) if m else ''}"

    def watch_panel_keys(self, widget: Gtk.Widget) -> None:
        """Escape closes the panel from anywhere in *widget* (the list and
        the panel), not only when focus is inside the panel."""
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_panel_key)
        widget.add_controller(keys)

    def _on_panel_key(self, _ctrl, keyval: int, _code: int, _state) -> bool:
        if keyval == Gdk.KEY_Escape and self._panel_cid:
            self._dismiss_container_panel()
            return True
        return False

    def _container_by_cid(self, cid: str) -> Optional[dict]:
        for c in getattr(self, "_containers", []) or []:
            if self._container_cid(c) == cid:
                return c
        return None

    # --- header and actions -------------------------------------------
    def _fill_panel_header(self, c: Optional[dict]) -> None:
        cid, name = self._panel_cid, self._panel_name
        status = w.field(c, "Status", "State") if c else ""
        condition = self._container_condition(c) if c else ""
        self._set_status_dot(self._panel_status, condition, status)
        box = self._panel_actions
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt
        if c is None:
            return
        running = condition in ("running", "restarting")
        paused = condition == "paused"

        def button(icon: str, label: str, cb) -> None:
            btn = Gtk.Button()
            btn.set_child(Gtk.Box(spacing=6))
            btn.get_child().append(Gtk.Image.new_from_icon_name(icon))
            btn.get_child().append(Gtk.Label(label=label))
            btn.connect("clicked", lambda _b: cb())
            box.append(btn)

        if running or paused:
            button("media-playback-stop-symbolic", _("Stop"),
                   lambda: self._lifecycle("stop", cid, name))
            button("view-refresh-symbolic", _("Restart"),
                   lambda: self._lifecycle("restart", cid, name))
        else:
            button("media-playback-start-symbolic", _("Start"),
                   lambda: self._lifecycle("start", cid, name))
        if condition == "running":
            button("utilities-terminal-symbolic", _("Shell"),
                   lambda: self._open_shell(cid, name))
        button("view-paged-symbolic", _("Logs"),
               lambda: self._open_container_logs(cid, name,
                                                 follow=running or paused))
        more = []
        if paused:
            more.append((_("Resume"), lambda: self._lifecycle("unpause", cid, name)))
        elif condition == "running":
            more.append((_("Pause"), lambda: self._lifecycle("pause", cid, name)))
        if running or paused:
            more.append((_("Kill"), lambda: self._lifecycle("kill", cid, name)))
        more.append((_("Networks…"), lambda: self._edit_networks(cid, name)))
        more.append((_("Copy env"), lambda: self._panel_view and self._panel_view._copy_env()))
        more.append((_("Copy JSON"), lambda: self._panel_view and self._panel_view._copy_json()))
        more.append((_("Remove…"), lambda: self._remove_container(cid, name)))
        menu = Gtk.MenuButton(icon_name="view-more-symbolic")
        menu.set_tooltip_text(_("More actions"))
        w.add_row_menu_to(menu, more)
        box.append(menu)

    # --- inspect pages ---------------------------------------------------
    def _set_panel_loading(self) -> None:
        self._panel_view = None
        self._replace_panel_body(self._panel_placeholder(_("Loading details…")))
        slot = self._panel_switch_slot
        if slot.get_first_child() is not None:
            slot.remove(slot.get_first_child())

    def _panel_placeholder(self, text: str) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_start=16, margin_end=16, margin_top=12)
        self._detach_panel_stats()
        box.append(self._panel_stats)
        msg = Gtk.Label(label=text, wrap=True, margin_top=12)
        msg.add_css_class("dim-label")
        box.append(msg)
        return box

    def _detach_panel_stats(self) -> None:
        parent = self._panel_stats.get_parent()
        if parent is not None:
            parent.remove(self._panel_stats)

    def _replace_panel_body(self, widget: Gtk.Widget) -> None:
        body = self._panel_body
        child = body.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            body.remove(child)
            child = nxt
        body.append(widget)

    def _load_panel_inspect(self) -> None:
        client = self._client()
        cid = self._panel_cid
        if client is None or not cid:
            return
        self._panel_gen += 1
        gen, load_gen = self._panel_gen, self._load_gen
        self._run_async(
            lambda: client.inspect(cid),
            lambda data, err: self._on_panel_inspect(data, err, gen, load_gen))

    def _on_panel_inspect(self, data: Optional[dict], err: Optional[Exception],
                          gen: int, load_gen: int) -> None:
        if gen != self._panel_gen or load_gen != self._load_gen or not self._panel_cid:
            return
        if err is not None or not data:
            text = (_("Inspect {name} failed: {detail}").format(
                name=self._panel_name, detail=err) if err is not None
                else _("No details for {name}").format(name=self._panel_name))
            self._panel_view = None
            self._replace_panel_body(self._panel_placeholder(text))
            return
        page = self._panel_page
        if self._panel_view is not None:
            page = self._panel_view._stack.get_visible_child_name() or page
        self._detach_panel_stats()
        view = ContainerInspectView(data, initial_page=page, compact=True,
                                    top=self._panel_stats)
        self._panel_view = view
        slot = self._panel_switch_slot
        if slot.get_first_child() is not None:
            slot.remove(slot.get_first_child())
        view.switcher.set_hexpand(True)
        slot.append(view.switcher)
        self._replace_panel_body(view)

    # --- live updates ----------------------------------------------------
    def _sync_container_panel(self) -> None:
        """After a list refresh: follow the panel's container, or close it."""
        cid = getattr(self, "_panel_cid", None)
        if not cid:
            return
        c = self._container_by_cid(cid)
        if c is None:
            self._close_container_panel()
            return
        key = self._panel_key(c)
        self._panel_name = w.field(c, "Names", "Name", default=cid[:12])
        self._panel_title.set_label(self._panel_name)
        self._mark_panel_row()
        if key != self._panel_state_key:
            self._panel_state_key = key
            self._fill_panel_header(c)
            self._load_panel_inspect()

    def _record_stats_history(self) -> None:
        history = self._stats_history = getattr(self, "_stats_history", {})
        seen = set()
        for key, s in (getattr(self, "_stats_by_key", {}) or {}).items():
            if key.startswith("name:"):
                continue
            seen.add(key)
            cpu = w.parse_percent(w.field(s, "CPUPerc", "CPU"))
            mem = w.parse_percent(w.field(s, "MemPerc", "Mem"))
            history.setdefault(key, deque(maxlen=HISTORY_SIZE)).append(
                (cpu or 0.0, mem or 0.0))
        for key in list(history):
            if key not in seen:
                del history[key]
        self._update_panel_stats()

    def _panel_history(self):
        cid = getattr(self, "_panel_cid", None)
        if not cid:
            return ()
        return getattr(self, "_stats_history", {}).get(cid[:12], ())

    def _update_panel_stats(self) -> None:
        meters = getattr(self, "_panel_meters", None)
        cid = getattr(self, "_panel_cid", None)
        if not meters or not cid:
            return
        stats = self._stats_for(cid, self._panel_name)
        cpu_lbl, cpu_spark = meters["cpu"]
        mem_lbl, mem_spark = meters["mem"]
        if stats:
            cpu = w.parse_percent(w.field(stats, "CPUPerc", "CPU"))
            cpu_lbl.set_label(f"{cpu:.1f}%" if cpu is not None else "—")
            mem_lbl.set_label(w.mem_used(w.field(stats, "MemUsage")) or "—")
            mem_lbl.set_tooltip_text(w.field(stats, "MemUsage") or None)
        else:
            cpu_lbl.set_label("—")
            mem_lbl.set_label("—")
            mem_lbl.set_tooltip_text(None)
        cpu_spark.queue_draw()
        mem_spark.queue_draw()

    def _draw_sparkline(self, area: Gtk.DrawingArea, cr, width: int,
                        height: int, key: str) -> None:
        points = [p[0 if key == "cpu" else 1] for p in self._panel_history()]
        if len(points) < 2:
            # A flat baseline until there are two samples to join.
            cr.set_source_rgba(0.5, 0.5, 0.5, 0.25)
            cr.rectangle(0, height - 1, width, 1)
            cr.fill()
            return
        top = max(max(points), 1.0) * 1.15
        step = width / (HISTORY_SIZE - 1)
        x0 = width - step * (len(points) - 1)
        coords = [(x0 + i * step, height - 2 - (v / top) * (height - 4))
                  for i, v in enumerate(points)]
        color = area.get_color() if hasattr(area, "get_color") else None
        r, g, b = ((color.red, color.green, color.blue) if color is not None
                   else (0.21, 0.52, 0.89))
        cr.move_to(coords[0][0], height)
        for x, y in coords:
            cr.line_to(x, y)
        cr.line_to(coords[-1][0], height)
        cr.close_path()
        cr.set_source_rgba(r, g, b, 0.15)
        cr.fill()
        cr.set_line_width(1.5)
        cr.move_to(*coords[0])
        for x, y in coords[1:]:
            cr.line_to(x, y)
        cr.set_source_rgba(r, g, b, 0.9)
        cr.stroke()
