"""GTK dialogs for the Docker Console plugin.

Kept separate from page.py to avoid bloating it. Dialogs:

* ``ContainerDetailsDialog`` — Overview / Environment / Raw inspect view with
  copy actions.
* ``TextViewDialog`` — a monospace read-only text viewer (image history,
  compose file).
* ``CreateContainerDialog`` — a form to create + run a container.
* ``ComposeUpDialog`` — ``compose up -d`` with Pull / Force recreate / extra options.
* ``NewStackDialog`` — start a stack from a project folder or compose file.
* ``ComposeFolderDialog`` — pick that folder or file on the host.
* ``ComposeFileDialog`` — view and edit a compose file (checked before saving).
* ``ContainerNetworksDialog`` — attach a container to networks or detach it.
* ``VolumeBrowserDialog`` — browse a volume's files through a helper container.
* ``DockerConsoleSettingsDialog`` — plugin settings (SSH reuse, polling, logs).
* ``prompt_text`` — a tiny one-line input dialog (e.g. the image to pull).
"""

from __future__ import annotations

import shlex
from gettext import gettext as _, ngettext
from typing import Any, Callable, List, Optional, Tuple

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio, GLib, Gtk, Adw, Gdk, Pango  # noqa: E402

from . import widgets as w  # noqa: E402
from .client import DockerClient, FolderError  # noqa: E402
from ....shortcut_utils import install_esc_to_close  # noqa: E402


# --------------------------------------------------------------------------
# helpers to read inspect JSON defensively (docker/podman differ slightly)
# --------------------------------------------------------------------------
def _dig(d: Any, *path: str, default: Any = None) -> Any:
    cur = d
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur


def _local_time(value: Any) -> str:
    """An inspect timestamp (RFC 3339, nanoseconds, any zone) as local
    ``YYYY-MM-DD HH:MM:SS``. The zero time Docker and Podman use for "never"
    becomes empty; anything unparseable is shown as it came."""
    text = str(value or "").strip()
    if not text or text.startswith("0001-01-01"):
        return ""
    try:
        dt = GLib.DateTime.new_from_iso8601(text, GLib.TimeZone.new_utc())
    except Exception:  # noqa: BLE001
        dt = None
    if dt is None:
        return text
    return dt.to_local().format("%Y-%m-%d %H:%M:%S")


def _age(value: Any) -> str:
    """How long ago an inspect timestamp was: "3 days ago", "just now"."""
    text = str(value or "").strip()
    if not text or text.startswith("0001-01-01"):
        return ""
    try:
        dt = GLib.DateTime.new_from_iso8601(text, GLib.TimeZone.new_utc())
    except Exception:  # noqa: BLE001
        dt = None
    if dt is None:
        return ""
    secs = int(GLib.DateTime.new_now_utc().difference(dt) / 1_000_000)
    if secs < 60:
        return _("just now")
    if secs >= 86400 * 365:
        n = secs // (86400 * 365)
        return ngettext("{n} year ago", "{n} years ago", n).format(n=n)
    if secs >= 86400 * 30:
        n = secs // (86400 * 30)
        return ngettext("{n} month ago", "{n} months ago", n).format(n=n)
    if secs >= 86400:
        n = secs // 86400
        return ngettext("{n} day ago", "{n} days ago", n).format(n=n)
    if secs >= 3600:
        n = secs // 3600
        return ngettext("{n} hour ago", "{n} hours ago", n).format(n=n)
    n = secs // 60
    return ngettext("{n} minute ago", "{n} minutes ago", n).format(n=n)


def health_summary(d: dict) -> Tuple[str, str]:
    """``(text, css)`` for a container's health check from inspect data:
    ("Healthy", "success"), ("Unhealthy · 3 failures in a row", "error"),
    ("Starting", "warning") or ("No health check", "dim-label")."""
    health = _dig(d, "State", "Health", default=None) or _dig(
        d, "State", "Healthcheck", default=None) or {}
    status = str(health.get("Status") or "").lower()
    if not status or status == "none":
        # Configured but not run yet (e.g. Podman before the first check)
        # is not the same as having no check at all.
        test = _dig(d, "Config", "Healthcheck", "Test", default=None) or []
        if isinstance(test, list) and test and str(test[0]).upper() != "NONE":
            return _("Waiting for first check"), "dim-label"
        return _("No health check"), "dim-label"
    if status == "healthy":
        return _("Healthy"), "success"
    if status == "unhealthy":
        streak = int(health.get("FailingStreak") or 0)
        if streak:
            return ngettext("Unhealthy · {n} failure in a row",
                            "Unhealthy · {n} failures in a row",
                            streak).format(n=streak), "error"
        return _("Unhealthy"), "error"
    if status == "stopped":  # Podman: the container stopped mid-check
        return _("Stopped"), "dim-label"
    return _("Starting"), "warning"


def _health_rows(d: dict) -> List[Tuple[str, str]]:
    health = _dig(d, "State", "Health", default=None) or _dig(
        d, "State", "Healthcheck", default=None) or {}
    test = _dig(d, "Config", "Healthcheck", "Test", default=None) or []
    if not health and not test:
        return []
    rows = [(_("Status"), health_summary(d)[0])]
    if isinstance(test, list) and test:
        cmd = test[1:] if test[0] in ("CMD", "CMD-SHELL") else test
        rows.append((_("Check"), " ".join(str(t) for t in cmd)))
    log = health.get("Log") or []
    if log:
        last = log[-1] or {}
        out = str(last.get("Output") or "").strip().splitlines()
        rows.append((_("Last check"), " · ".join(p for p in (
            _local_time(last.get("End") or last.get("Start")),
            _("exit {code}").format(code=last.get("ExitCode", "?")),
            out[-1][:200] if out else "") if p)))
    return rows


def _summary_cell(title: str, value: str, css: str = "") -> Gtk.Widget:
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
    t = Gtk.Label(label=title.upper(), xalign=0)
    t.add_css_class("docker-colhdr")
    box.append(t)
    v = Gtk.Label(label=value or "—", xalign=0, wrap=True)
    v.add_css_class("heading")
    if css:
        v.add_css_class(css)
    box.append(v)
    return box


def _restart_policy(d: dict) -> str:
    policy = _dig(d, "HostConfig", "RestartPolicy", default={}) or {}
    name = policy.get("Name") or "no"
    retries = policy.get("MaximumRetryCount") or 0
    if name == "on-failure" and retries:
        return ngettext("{policy}, at most {count} retry",
                        "{policy}, at most {count} retries",
                        retries).format(policy=name, count=retries)
    return name


def _network_addresses(net: Any) -> str:
    """``10.0.0.2/24, fd00::2/64`` for one entry of ``NetworkSettings.Networks``
    (same keys on Docker and Podman); empty when it has no address (stopped,
    ``host`` or ``none`` network)."""
    if not isinstance(net, dict):
        return ""
    out = []
    for addr, prefix in (("IPAddress", "IPPrefixLen"),
                         ("GlobalIPv6Address", "GlobalIPv6PrefixLen")):
        ip = str(net.get(addr) or "").strip()
        if ip:
            out.append(f"{ip}/{net[prefix]}" if net.get(prefix) else ip)
    return ", ".join(out)


def _plain_row(title: str, subtitle: str = "", **props: Any) -> Adw.ActionRow:
    """An ActionRow showing *title* and *subtitle* as plain text.

    Values are container data (labels such as "Maintainers <a@b.org>",
    commands with "&&"), not Pango markup. Markup is switched off before the
    text is set, so it is never parsed as markup at all."""
    row = Adw.ActionRow(use_markup=False, **props)
    row.set_title(title)
    if subtitle:
        row.set_subtitle(subtitle)
    return row


def _info_group(title: str, rows: List[Tuple[str, str]]) -> Adw.PreferencesGroup:
    group = Adw.PreferencesGroup(title=title)
    if not rows:
        empty = Adw.ActionRow(title="—")
        empty.add_css_class("dim-label")
        group.add(empty)
        return group
    for key, value in rows:
        row = _plain_row(key, str(value) if value else "—")
        if hasattr(row, "set_subtitle_selectable"):
            row.set_subtitle_selectable(True)  # libadwaita >= 1.3
        group.add(row)
    return group


class _DialogBase(Adw.Window):
    def __init__(self, parent: Optional[Gtk.Window], title: str,
                 width: int = 560, height: int = 640) -> None:
        super().__init__()
        self.set_title(title)
        self.set_default_size(width, height)
        self.set_modal(True)
        if parent is not None:
            self.set_transient_for(parent)
        install_esc_to_close(self)
        self._toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Gtk.Label(label=title))
        self._toolbar.add_top_bar(header)
        self._header = header
        self.set_content(self._toolbar)


class ContainerInspectView(Gtk.Box):
    """A container's inspect data as Overview / Environment / Configuration
    pages. Used by the details window and by the Containers side panel;
    ``switcher`` is left for the owner to place."""

    def __init__(self, data: dict, *, initial_page: str = "overview",
                 compact: bool = False, top: Optional[Gtk.Widget] = None) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, vexpand=True)
        self._data = data
        self._compact = compact

        stack = Gtk.Stack(vexpand=True)
        self._stack = stack
        switcher = Gtk.StackSwitcher(stack=stack)
        self.switcher = switcher
        self.append(stack)

        overview = Gtk.ScrolledWindow(vexpand=True)
        overview_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                                margin_top=16, margin_bottom=16,
                                margin_start=16, margin_end=16)
        overview.set_child(overview_body)
        if top is not None:
            overview_body.append(top)
        overview_body.append(self._build_summary(data))
        for group in self._build_overview_groups(data):
            overview_body.append(group)
        stack.add_titled(overview, "overview", _("Overview"))

        env_scroller = Gtk.ScrolledWindow(vexpand=True)
        env_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                           margin_top=16, margin_bottom=16,
                           margin_start=16, margin_end=16)
        env_scroller.set_child(env_body)
        env_group = Adw.PreferencesGroup(title=_("Environment"))
        env_rows = self._env_pairs(data)
        if not env_rows:
            empty = Adw.ActionRow(title="—")
            empty.add_css_class("dim-label")
            env_group.add(empty)
        else:
            for key, value in env_rows:
                row = _plain_row(key, value or "—")
                if hasattr(row, "set_subtitle_selectable"):
                    row.set_subtitle_selectable(True)
                env_group.add(row)
        env_body.append(env_group)
        stack.add_titled(env_scroller, "env", _("Environment"))

        # The whole container configuration as Docker / Podman report it
        # (``inspect``), searchable and copyable.
        raw_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        search = Gtk.SearchEntry(placeholder_text=_("Find in configuration"))
        search.set_margin_top(8)
        search.set_margin_bottom(8)
        search.set_margin_start(12)
        search.set_margin_end(12)
        raw_box.append(search)
        raw_scroller = Gtk.ScrolledWindow(vexpand=True)
        raw_view = Gtk.TextView()
        raw_view.set_editable(False)
        raw_view.set_monospace(True)
        raw_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        raw_view.set_top_margin(8)
        raw_view.set_bottom_margin(8)
        raw_view.set_left_margin(12)
        raw_view.set_right_margin(12)
        import json as _json
        try:
            raw_text = _json.dumps(data, indent=2, default=str)
        except Exception:  # noqa: BLE001
            raw_text = str(data)
        buf = raw_view.get_buffer()
        buf.set_text(raw_text)
        buf.create_tag("match", background="yellow", foreground="black")
        self._raw_view = raw_view
        search.connect("search-changed", self._on_raw_search)
        search.connect("activate", self._on_raw_search)
        raw_scroller.set_child(raw_view)
        raw_box.append(raw_scroller)
        stack.add_titled(raw_box, "raw", _("Configuration"))

        page = _PAGE_ALIASES.get((initial_page or "overview").lower(), "overview")
        stack.set_visible_child_name(page)

    def show_page(self, page: str) -> None:
        self._stack.set_visible_child_name(_PAGE_ALIASES.get(page, "overview"))

    def _build_summary(self, d: dict) -> Gtk.Widget:
        """The few facts people open this for, at a glance: state, health,
        restarts, age and networks."""
        state = _dig(d, "State", default={}) or {}
        # A canonical key picks the style; only the shown label is translated.
        key = str(state.get("Status") or "").lower()
        if state.get("Restarting"):
            key = "restarting"
        labels = {"running": _("Running"), "restarting": _("Restarting"),
                  "paused": _("Paused"), "exited": _("Exited")}
        status = labels.get(key, key.capitalize())
        status_css = {"running": "success", "restarting": "warning",
                      "paused": "warning"}.get(key, "")
        if key == "exited" and state.get("ExitCode") not in (None, 0):
            status = _("Exited {code}").format(code=state.get("ExitCode"))
            status_css = "error"
        health, health_css = health_summary(d)
        restarts = int(_dig(d, "RestartCount", default=0) or 0)
        created = _dig(d, "Created", default="")
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        card.add_css_class("card")
        for side in ("top", "bottom", "start", "end"):
            getattr(card, f"set_margin_{side}")(0)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                        margin_top=12, margin_bottom=12,
                        margin_start=14, margin_end=14)
        card.append(inner)
        created_cell = _summary_cell(_("Created"), _age(created) or "—")
        created_cell.set_tooltip_text(_local_time(created) or None)
        items = [
            _summary_cell(_("State"), status or "—", status_css),
            _summary_cell(_("Health"), health, health_css),
            _summary_cell(_("Restarts"), str(restarts),
                          "warning" if restarts else ""),
            created_cell,
        ]
        # One row of four in the window; two by two in the narrow panel.
        cells = Gtk.Grid(column_spacing=12, row_spacing=10,
                         column_homogeneous=True)
        per_row = 2 if getattr(self, "_compact", False) else 4
        for i, item in enumerate(items):
            cells.attach(item, i % per_row, i // per_row, 1, 1)
        inner.append(cells)

        nets = _dig(d, "NetworkSettings", "Networks", default={}) or {}
        if nets:
            # The label, then the chips three to a line (no wrapping box in
            # GTK 4 / older libadwaita, and a FlowBox mis-sizes in a card).
            row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            lbl = Gtk.Label(label=_("Networks").upper(), xalign=0)
            lbl.add_css_class("docker-colhdr")
            row.append(lbl)
            line = None
            for i, (net_name, net) in enumerate(sorted(nets.items())):
                if i % 3 == 0:
                    line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                                   spacing=6)
                    row.append(line)
                chip = Gtk.Label(label=net_name)
                chip.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
                chip.set_max_width_chars(22)
                chip.add_css_class("docker-port")
                chip.add_css_class("static")
                addr = _network_addresses(net)
                chip.set_tooltip_text(addr or None)
                line.append(chip)
            inner.append(row)
        return card

    def _on_raw_search(self, entry: Gtk.SearchEntry) -> None:
        buf = self._raw_view.get_buffer()
        start, end = buf.get_bounds()
        buf.remove_tag_by_name("match", start, end)
        needle = entry.get_text()
        if not needle:
            return
        first = None
        it = start
        while True:
            found = it.forward_search(needle, Gtk.TextSearchFlags.CASE_INSENSITIVE, None)
            if not found:
                break
            m_start, m_end = found
            buf.apply_tag_by_name("match", m_start, m_end)
            if first is None:
                first = m_start.copy()
            it = m_end
        if first is not None:
            self._raw_view.scroll_to_iter(first, 0.1, False, 0, 0)

    def _copy_env(self) -> None:
        lines = [f"{k}={v}" for k, v in self._env_pairs(self._data)]
        text = "\n".join(lines)
        display = Gdk.Display.get_default()
        if display is not None and text:
            display.get_clipboard().set(text)

    def _copy_json(self) -> None:
        import json as _json
        try:
            text = _json.dumps(self._data, indent=2, default=str)
        except Exception:  # noqa: BLE001
            text = str(self._data)
        display = Gdk.Display.get_default()
        if display is not None and text:
            display.get_clipboard().set(text)

    @staticmethod
    def _env_pairs(d: dict) -> List[Tuple[str, str]]:
        rows = []
        for entry in (_dig(d, "Config", "Env", default=[]) or []):
            k, _unused, v = str(entry).partition("=")
            rows.append((k, v))
        return rows

    @staticmethod
    def _build_overview_groups(d: dict) -> List[Adw.PreferencesGroup]:
        name = (_dig(d, "Name", default="") or "").lstrip("/")
        general = _info_group(_("General"), [
            (_("Name"), name),
            (_("ID"), (_dig(d, "Id", default="") or "")[:12]),
            (_("Image"), _dig(d, "Config", "Image", default="")),
            (_("Created"), _local_time(_dig(d, "Created", default=""))),
            (_("Restart policy"), _restart_policy(d)),
            (_("Command"), " ".join(_dig(d, "Config", "Cmd", default=[]) or [])),
        ])
        state = _dig(d, "State", default={}) or {}
        state_rows = [
            (_("Status"), state.get("Status", "")),
            (_("Started"), _local_time(state.get("StartedAt", ""))),
        ]
        running = bool(state.get("Running")) or state.get("Status") == "running"
        finished = _local_time(state.get("FinishedAt", ""))
        if finished and not running:
            state_rows.append((_("Finished"), finished))
        state_rows.append((_("Exit code"), str(state.get("ExitCode", ""))))
        # Docker and Podman both keep the count at the top level.
        state_rows.append((_("Restarts"), str(_dig(d, "RestartCount", default=0) or 0)))
        if state.get("OOMKilled"):
            state_rows.append((_("Stopped by"), _("Out of memory")))
        if state.get("Error"):
            state_rows.append((_("Error"), state.get("Error")))
        state_group = _info_group(_("State"), state_rows)

        port_rows: List[Tuple[str, str]] = []
        for cport, binds in (_dig(d, "HostConfig", "PortBindings", default={}) or {}).items():
            hosts = ", ".join(
                f"{b.get('HostIp') or '0.0.0.0'}:{b.get('HostPort', '')}" for b in (binds or []))
            port_rows.append((cport, hosts or _("(published)")))
        ports = _info_group(_("Ports"), port_rows)

        nets = _dig(d, "NetworkSettings", "Networks", default={}) or {}
        networks = _info_group(_("Networks"), [
            (name, _network_addresses(net)) for name, net in nets.items()])

        mount_rows = [(m.get("Source", ""), m.get("Destination", ""))
                      for m in (_dig(d, "Mounts", default=[]) or [])]
        mounts = _info_group(_("Mounts / volumes"), mount_rows)

        labels = _dig(d, "Config", "Labels", default={}) or {}
        labels_group = _info_group(_("Labels"), sorted(labels.items()))

        groups = [general, state_group]
        health_rows = _health_rows(d)
        if health_rows:
            groups.append(_info_group(_("Health check"), health_rows))
        return groups + [ports, networks, mounts, labels_group]

_PAGE_ALIASES = {"overview": "overview", "env": "env", "environment": "env",
                 "raw": "raw", "config": "raw", "inspect": "raw"}


class ContainerDetailsDialog(_DialogBase):
    """Read-only inspect window for a container (Overview / Environment /
    Configuration)."""

    # Kept on the window class for callers and tests.
    _env_pairs = staticmethod(ContainerInspectView._env_pairs)
    _build_overview_groups = staticmethod(ContainerInspectView._build_overview_groups)

    def __init__(self, parent: Optional[Gtk.Window], name: str, data: dict,
                 *, initial_page: str = "overview") -> None:
        super().__init__(
            parent,
            _("{name} — details").format(name=name),
            width=640,
            height=700,
        )
        self._data = data
        self._name = name
        view = ContainerInspectView(data, initial_page=initial_page)
        self._view = view
        self._stack = view._stack
        self._raw_view = view._raw_view

        copy_env = Gtk.Button(label=_("Copy env"))
        copy_env.add_css_class("flat")
        copy_env.set_tooltip_text(_("Copy environment variables"))
        copy_env.connect("clicked", lambda _b: view._copy_env())
        self._header.pack_end(copy_env)
        copy_json = Gtk.Button(label=_("Copy JSON"))
        copy_json.add_css_class("flat")
        copy_json.set_tooltip_text(_("Copy full inspect JSON"))
        copy_json.connect("clicked", lambda _b: view._copy_json())
        self._header.pack_end(copy_json)
        self._header.set_title_widget(view.switcher)
        self._toolbar.set_content(view)


class TextViewDialog(_DialogBase):
    """A monospace, read-only text viewer (image history, compose file).

    Text is mouse-selectable and copyable (Ctrl+C / context menu)."""

    def __init__(self, parent: Optional[Gtk.Window], title: str, text: str) -> None:
        super().__init__(parent, title, width=680, height=560)
        scroller = Gtk.ScrolledWindow(vexpand=True)
        view = Gtk.TextView()
        view.set_editable(False)
        view.set_cursor_visible(True)
        view.set_monospace(True)
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.set_top_margin(8)
        view.set_bottom_margin(8)
        view.set_left_margin(12)
        view.set_right_margin(12)
        view.get_buffer().set_text(text or _("(empty)"))
        scroller.set_child(view)
        self._toolbar.set_content(scroller)
        self._view = view
        # Focus the view so Ctrl+A / Ctrl+C work immediately.
        def _focus_view() -> bool:
            view.grab_focus()
            return False

        GLib.idle_add(_focus_view)



class ComposeFileDialog(_DialogBase):
    """View and edit a compose file. ``on_save(text, deploy, done)`` saves
    (and with *deploy* runs ``compose up``); the dialog stays open until
    ``done(error)`` reports success (``None``) or shows the error inline, so
    a draft Compose rejects is never lost. Read-only when ``on_save`` is None."""

    def __init__(self, parent: Optional[Gtk.Window], path: str, text: str,
                 on_save: Optional[Callable[[str, bool, Callable[[Optional[str]], None]], None]]
                 ) -> None:
        super().__init__(parent, path, width=760, height=640)
        self._on_save = on_save
        self._original = text or ""

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._banner = Adw.Banner()
        box.append(self._banner)
        scroller = Gtk.ScrolledWindow(vexpand=True)
        view = Gtk.TextView()
        view.set_editable(on_save is not None)
        view.set_monospace(True)
        view.set_wrap_mode(Gtk.WrapMode.NONE)
        for side in ("top", "bottom"):
            getattr(view, f"set_{side}_margin")(8)
        for side in ("left", "right"):
            getattr(view, f"set_{side}_margin")(12)
        view.get_buffer().set_text(self._original)
        scroller.set_child(view)
        box.append(scroller)
        self._toolbar.set_content(box)
        self._view = view

        if on_save is not None:
            group = Gio.SimpleActionGroup()
            deploy = Gio.SimpleAction.new("save-deploy", None)
            deploy.connect("activate", lambda *_a: self._save(True))
            group.add_action(deploy)
            self.insert_action_group("compose-file", group)
            menu = Gio.Menu()
            menu.append(_("Save and deploy"), "compose-file.save-deploy")
            self._save_btn = Adw.SplitButton(label=_("Save"), menu_model=menu)
            self._save_btn.add_css_class("suggested-action")
            self._save_btn.set_dropdown_tooltip(_("More save options"))
            self._save_btn.connect("clicked", lambda _b: self._save(False))
            self._header.pack_end(self._save_btn)
            cancel = Gtk.Button(label=_("Cancel"))
            cancel.connect("clicked", lambda _b: self.close())
            self._header.pack_start(cancel)
            self._header.set_show_end_title_buttons(False)  # Cancel closes
        GLib.idle_add(lambda: view.grab_focus() and False)

    def text(self) -> str:
        buf = self._view.get_buffer()
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)

    def _save(self, deploy: bool) -> None:
        if self._on_save is None:
            return
        self._save_btn.set_sensitive(False)
        self._banner.set_revealed(False)

        def done(error: Optional[str]) -> None:
            self._save_btn.set_sensitive(True)
            if error is None:
                self.close()
                return
            # The draft stays in the editor; Compose's own message says what
            # is wrong with it.
            self._banner.set_title(GLib.markup_escape_text(error))
            self._banner.set_revealed(True)

        self._on_save(self.text(), deploy, done)


class ContainerNetworksDialog(_DialogBase):
    """Attach a container to networks or detach it: one switch per network.
    ``on_toggle(network, attach, done)`` runs the change; ``done(error)``
    puts the switch back when it failed."""

    def __init__(self, parent: Optional[Gtk.Window], name: str,
                 networks: List[str], attached: List[str],
                 on_toggle: Callable[[str, bool, Callable[[Optional[str]], None]], None]
                 ) -> None:
        super().__init__(parent, _("{name} — networks").format(name=name),
                         width=480, height=480)
        self._on_toggle = on_toggle
        self._busy = False
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            description=_("Changes apply to the running container at once."))
        self.switches: dict = {}
        for net in networks:
            row = _plain_row(net)
            switch = Gtk.Switch(valign=Gtk.Align.CENTER, active=net in attached)
            switch.connect("notify::active", self._on_switch, net)
            row.add_suffix(switch)
            row.set_activatable_widget(switch)
            group.add(row)
            self.switches[net] = switch
        page.add(group)
        self._toolbar.set_content(page)

    def _on_switch(self, switch: Gtk.Switch, _pspec, net: str) -> None:
        if self._busy:
            return
        attach = switch.get_active()
        switch.set_sensitive(False)

        def apply(error: Optional[str]) -> bool:
            switch.set_sensitive(True)
            if error is not None:
                self._busy = True  # put it back without re-running the change
                switch.set_active(not attach)
                self._busy = False
            return False

        # Never change the switch from inside its own notify handler: GTK's
        # switch spins when its state is set back during the emission.
        self._on_toggle(net, attach, lambda error: GLib.idle_add(apply, error))


def _human_size(size: int) -> str:
    return GLib.format_size(int(size or 0))


class VolumeBrowserDialog(_DialogBase):
    """Browse a volume's files: folders open in place, files open read-only
    (first megabyte). ``list_dir(path, done)`` and ``read_file(path, done)``
    deliver ``(result, error)``; ``open_shell()`` opens a terminal with the
    volume mounted read-write."""

    def __init__(self, parent: Optional[Gtk.Window], volume: str, *,
                 list_dir: Callable[[str, Callable], None],
                 read_file: Callable[[str, Callable], None],
                 open_shell: Callable[[], None]) -> None:
        super().__init__(parent, volume, width=640, height=560)
        self._list_dir = list_dir
        self._read_file = read_file
        self._path = "/"

        self._up_btn = Gtk.Button(icon_name="go-up-symbolic")
        self._up_btn.set_tooltip_text(_("Parent folder"))
        self._up_btn.connect("clicked", lambda _b: self._open(self._parent(self._path)))
        self._header.pack_start(self._up_btn)
        shell = Gtk.Button(icon_name="utilities-terminal-symbolic")
        shell.set_tooltip_text(_("Open shell in volume"))
        shell.connect("clicked", lambda _b: open_shell())
        self._header.pack_end(shell)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        # Selectable with the mouse, but not focusable: the first focusable
        # widget gets focus when the window opens, which selected the path.
        self._path_label = Gtk.Label(xalign=0, selectable=True, focusable=False)
        self._path_label.add_css_class("monospace")
        box.append(self._path_label)
        self._status = Gtk.Label(xalign=0, wrap=True, selectable=True,
                                 focusable=False)
        self._status.add_css_class("dim-label")
        box.append(self._status)
        scroller = Gtk.ScrolledWindow(vexpand=True)
        self.listbox = Gtk.ListBox()
        self.listbox.add_css_class("boxed-list")
        self.listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.listbox.connect("row-activated", self._on_row_activated)
        scroller.set_child(self.listbox)
        box.append(scroller)
        self._toolbar.set_content(box)
        self._open("/")
        # The first listing on a host also downloads the helper image.
        if self._status.get_label() == _("Loading…"):
            self._status.set_label(_("Loading… The first time, a small helper "
                                     "image (busybox) is downloaded."))

    @staticmethod
    def _parent(path: str) -> str:
        parent = path.rstrip("/").rsplit("/", 1)[0]
        return parent or "/"

    @staticmethod
    def _join(path: str, name: str) -> str:
        return path.rstrip("/") + "/" + name

    def _open(self, path: str) -> None:
        self._path = path
        self._path_label.set_label(path)
        self._up_btn.set_sensitive(path != "/")
        self._status.set_label(_("Loading…"))
        self._status.set_visible(True)
        self._list_dir(path, lambda rows, err, p=path: self._on_listed(p, rows, err))

    def _on_listed(self, path: str, rows: Optional[List[dict]],
                   err: Optional[Exception]) -> None:
        if path != self._path:
            return  # the user moved on
        w.clear_listbox(self.listbox)
        if err is not None:
            self._status.set_label(w.describe_docker_failure(str(err)))
            return
        if not rows:
            self._status.set_label(_("This folder is empty"))
            return
        self._status.set_visible(False)
        for entry in rows:
            icon = {"dir": "folder-symbolic", "link": "adw-external-link-symbolic"
                    }.get(entry["type"], "text-x-generic-symbolic")
            subtitle = "" if entry["type"] == "dir" else _human_size(entry["size"])
            row = _plain_row(entry["name"], subtitle,
                             activatable=entry["type"] in ("dir", "file", "link"))
            row.add_prefix(Gtk.Image.new_from_icon_name(icon))
            if entry["type"] == "dir":
                row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row._entry = entry
            self.listbox.append(row)

    def _on_row_activated(self, _lb: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        entry = getattr(row, "_entry", None)
        if entry is None:
            return
        path = self._join(self._path, entry["name"])
        if entry["type"] == "dir":
            self._open(path)
            return

        def shown(text: Optional[str], err: Optional[Exception]) -> None:
            if err is not None:
                self._status.set_label(w.describe_docker_failure(str(err)))
                self._status.set_visible(True)
                return
            TextViewDialog(self, path, text or "").present()

        self._read_file(path, shown)


class _PairList(Gtk.Box):
    """A small add/remove editor for two-field rows (port:port, src:dst, K=V)."""

    def __init__(self, left_ph: str, right_ph: str, sep_label: str) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._left_ph = left_ph
        self._right_ph = right_ph
        self._sep = sep_label
        self._rows: List[Tuple[Gtk.Entry, Gtk.Entry]] = []
        self._rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.append(self._rows_box)
        # Standard Adwaita: a flat, circular "+" rather than a text label.
        add = Gtk.Button(icon_name="list-add-symbolic")
        add.set_halign(Gtk.Align.START)
        add.set_tooltip_text(_("Add"))
        add.add_css_class("flat")
        add.add_css_class("circular")
        add.connect("clicked", lambda _b: self.add_row())
        self.append(add)

    def add_row(self, left: str = "", right: str = "") -> None:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        le = Gtk.Entry(hexpand=True, placeholder_text=self._left_ph, text=left)
        re = Gtk.Entry(hexpand=True, placeholder_text=self._right_ph, text=right)
        row.append(le)
        row.append(Gtk.Label(label=self._sep))
        row.append(re)
        rm = Gtk.Button(icon_name="user-trash-symbolic")
        rm.add_css_class("flat")
        row.append(rm)
        pair = (le, re)

        def _remove(_b):
            self._rows_box.remove(row)
            if pair in self._rows:
                self._rows.remove(pair)

        rm.connect("clicked", _remove)
        self._rows.append(pair)
        self._rows_box.append(row)

    def values(self) -> List[Tuple[str, str]]:
        out = []
        for le, re in self._rows:
            a, b = le.get_text().strip(), re.get_text().strip()
            if a or b:
                out.append((a, b))
        return out


_RESTART_POLICIES = ("no", "on-failure", "always", "unless-stopped")


class CreateContainerDialog(_DialogBase):
    """Form to create + run a container. Calls ``on_create(spec)`` where ``spec``
    is a dict (image, name, ports, volumes, envs, restart, command, network,
    interactive, tty, user, memory, cpus) — the keys match ``create_run_args``."""

    def __init__(self, parent: Optional[Gtk.Window], images: List[str],
                 networks: Optional[List[str]] = None,
                 on_create: Optional[Callable[[dict], None]] = None) -> None:
        super().__init__(parent, _("Create container"), width=560, height=680)
        self._on_create = on_create
        self._networks = networks or ["bridge", "host", "none"]

        create_btn = Gtk.Button(label=_("Create"))
        create_btn.add_css_class("suggested-action")
        create_btn.connect("clicked", self._on_create_clicked)
        self._header.pack_end(create_btn)
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.connect("clicked", lambda _b: self.close())
        self._header.pack_start(cancel_btn)
        self._header.set_show_end_title_buttons(False)  # Cancel closes

        scroller = Gtk.ScrolledWindow(vexpand=True)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16,
                       margin_top=12, margin_bottom=16, margin_start=16, margin_end=16)
        scroller.set_child(body)
        self._toolbar.set_content(scroller)

        basics = Adw.PreferencesGroup(title=_("Container"))
        self._image_row = Adw.EntryRow(title=_("Image *"))
        if images:
            self._image_row.set_text(images[0])
        basics.add(self._image_row)
        self._name_row = Adw.EntryRow(title=_("Name"))
        basics.add(self._name_row)
        self._restart_row = Adw.ComboRow(title=_("Restart policy"))
        self._restart_row.set_model(Gtk.StringList.new(list(_RESTART_POLICIES)))
        basics.add(self._restart_row)
        self._command_row = Adw.EntryRow(title=_("Command (optional)"))
        self._command_row.set_tooltip_text(_(
            "Parsed like a shell line; quotes are respected and each argument is "
            "passed safely (not run through a remote shell)"))
        basics.add(self._command_row)
        body.append(basics)

        body.append(self._section(_("Ports (host : container)"), "_ports",
                                  _PairList("8080", "80", ":")))
        body.append(self._section(_("Volumes (host path : container path)"), "_volumes",
                                  _PairList("/host/path", "/container/path", ":")))
        body.append(self._section(_("Environment (KEY = value)"), "_envs",
                                  _PairList("KEY", _("value"), "=")))
        body.append(self._build_advanced())

    def _build_advanced(self) -> Adw.PreferencesGroup:
        """Collapsed 'Advanced options': network, -i/-t, user, memory, cpu."""
        group = Adw.PreferencesGroup()
        expander = Adw.ExpanderRow(title=_("Advanced options"))
        group.add(expander)

        self._network_row = Adw.ComboRow(title=_("Network"))
        self._network_row.set_model(Gtk.StringList.new(self._networks))
        if "bridge" in self._networks:
            self._network_row.set_selected(self._networks.index("bridge"))
        expander.add_row(self._network_row)

        self._interactive_switch = self._switch_row(
            expander, _("Keep STDIN open (-i)"), _("Required for interactive containers"))
        self._tty_switch = self._switch_row(
            expander, _("Allocate a pseudo-TTY (-t)"),
            _("Together with -i, keeps a shell container (e.g. alpine) alive"))

        self._user_row = Adw.EntryRow(title=_("Run as user"))
        self._user_row.set_tooltip_text(_("UID:GID or a username (--user)"))
        expander.add_row(self._user_row)
        self._memory_row = Adw.EntryRow(title=_("Memory limit"))
        self._memory_row.set_tooltip_text(_("e.g. 512m, 2g (--memory)"))
        expander.add_row(self._memory_row)
        self._cpus_row = Adw.EntryRow(title=_("CPU limit"))
        self._cpus_row.set_tooltip_text(_("number of cores, e.g. 1.5 (--cpus)"))
        expander.add_row(self._cpus_row)
        return group

    @staticmethod
    def _switch_row(expander: Adw.ExpanderRow, title: str, subtitle: str) -> Gtk.Switch:
        """An Adw.ActionRow carrying a trailing Gtk.Switch (works on libadwaita
        1.0+, unlike Adw.SwitchRow which needs 1.4). Returns the switch."""
        row = Adw.ActionRow(title=title, subtitle=subtitle)
        switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        row.add_suffix(switch)
        row.set_activatable_widget(switch)
        expander.add_row(row)
        return switch

    def _section(self, title: str, attr: str, widget: _PairList) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=title)
        widget.add_row()  # start with one empty row
        setattr(self, attr, widget)
        group.add(widget)
        return group

    def _on_create_clicked(self, _b) -> None:
        image = self._image_row.get_text().strip()
        if not image:
            self._image_row.add_css_class("error")
            return
        restart = _RESTART_POLICIES[self._restart_row.get_selected()] \
            if self._restart_row.get_selected() < len(_RESTART_POLICIES) else "no"
        net_idx = self._network_row.get_selected()
        network = self._networks[net_idx] if 0 <= net_idx < len(self._networks) else None
        # Parse the command field into an argv now so a malformed line is caught
        # here (and never reaches the host). The client quotes each token.
        self._command_row.remove_css_class("error")
        command_text = self._command_row.get_text().strip()
        try:
            command = shlex.split(command_text) if command_text else None
        except ValueError:
            self._command_row.add_css_class("error")
            return  # unbalanced quotes — keep the dialog open for a fix
        spec = {
            "image": image,
            "name": self._name_row.get_text().strip() or None,
            "ports": self._ports.values(),
            "volumes": self._volumes.values(),
            "envs": self._envs.values(),
            "restart": restart,
            "command": command,
            "network": network,
            "interactive": self._interactive_switch.get_active(),
            "tty": self._tty_switch.get_active(),
            "user": self._user_row.get_text().strip() or None,
            "memory": self._memory_row.get_text().strip() or None,
            "cpus": self._cpus_row.get_text().strip() or None,
        }
        self.close()
        if self._on_create:
            self._on_create(spec)


class ComposeUpDialog(_DialogBase):
    """``compose up -d`` with options (#1457): Pull newer images, Force
    recreate, plus free-text arguments such as ``--scale web=2``. Calls
    ``on_up(force_recreate, argv, pull)``;
    the argv is parsed here (quotes respected) and quoted by the client."""

    EXAMPLE = "--scale web=2"

    def __init__(self, parent: Optional[Gtk.Window], project: str,
                 on_up: Callable[[bool, List[str], bool], None], *,
                 pull: bool = False) -> None:
        super().__init__(parent, _("Up with options"), width=480, height=360)
        self._on_up = on_up

        up_btn = Gtk.Button(label=_("Run"))
        up_btn.add_css_class("suggested-action")
        up_btn.connect("clicked", self._on_up_clicked)
        self._header.pack_end(up_btn)
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.connect("clicked", lambda _b: self.close())
        self._header.pack_start(cancel_btn)
        self._header.set_show_end_title_buttons(False)  # Cancel closes

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16,
                       margin_top=12, margin_bottom=16, margin_start=16, margin_end=16)
        self._toolbar.set_content(body)

        group = Adw.PreferencesGroup(
            title=project,
            description=_("Added to compose up -d, for example {example}").format(
                example=self.EXAMPLE))
        row = Adw.ActionRow(title=_("Pull newer images"), subtitle="--pull always")
        self._pull_switch = Gtk.Switch(valign=Gtk.Align.CENTER, active=pull)
        row.add_suffix(self._pull_switch)
        row.set_activatable_widget(self._pull_switch)
        group.add(row)
        row = Adw.ActionRow(title=_("Force recreate"), subtitle="--force-recreate")
        self._force_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        row.add_suffix(self._force_switch)
        row.set_activatable_widget(self._force_switch)
        group.add(row)
        self._options_row = Adw.EntryRow(title=_("Options"))
        self._options_row.connect("entry-activated", self._on_up_clicked)
        group.add(self._options_row)
        body.append(group)

    def _on_up_clicked(self, *_a) -> None:
        self._options_row.remove_css_class("error")
        try:
            argv = shlex.split(self._options_row.get_text().strip())
        except ValueError:
            self._options_row.add_css_class("error")
            return  # unbalanced quotes — keep the dialog open for a fix
        force = self._force_switch.get_active()
        pull = self._pull_switch.get_active()
        self.close()
        self._on_up(force, argv, pull)


def _folder_error(path: str, err: Optional[Exception]) -> str:
    if err is None or isinstance(err, FolderError):
        return _("Could not open {path}").format(path=path)
    return w.error_text(err)


class ComposeFolderDialog(_DialogBase):
    """Pick a project folder or a compose file on the host. ``list_dir(path,
    done)`` delivers ``(DockerClient.compose_folder(path), error)``;
    ``on_pick(path)`` gets the folder or file."""

    def __init__(self, parent: Optional[Gtk.Window], *, start: str,
                 list_dir: Callable[[str, Callable], None],
                 on_pick: Callable[[str], None]) -> None:
        super().__init__(parent, _("Choose Project Folder"), width=520, height=520)
        self._list_dir = list_dir
        self._on_pick = on_pick
        self._requested = ""
        self._folder = ""
        self._parent_path = ""

        self._up_btn = Gtk.Button(icon_name="go-up-symbolic", sensitive=False)
        self._up_btn.set_tooltip_text(_("Parent folder"))
        self._up_btn.connect("clicked", lambda _b: self._open(self._parent_path))
        self._header.pack_start(self._up_btn)
        self._choose_btn = Gtk.Button(label=_("Choose"), sensitive=False)
        self._choose_btn.add_css_class("suggested-action")
        self._choose_btn.connect("clicked", lambda _b: self._pick(self._folder))
        self._header.pack_end(self._choose_btn)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        self._path_label = Gtk.Label(xalign=0, focusable=False,
                                     ellipsize=Pango.EllipsizeMode.START)
        self._path_label.add_css_class("monospace")
        box.append(self._path_label)
        self._status = Gtk.Label(xalign=0, wrap=True, focusable=False)
        self._status.add_css_class("dim-label")
        box.append(self._status)
        scroller = Gtk.ScrolledWindow(vexpand=True)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                   valign=Gtk.Align.START)
        self.listbox.add_css_class("boxed-list")
        self.listbox.connect("row-activated", self._on_row_activated)
        scroller.set_child(self.listbox)
        box.append(scroller)
        self._toolbar.set_content(box)
        self._open(start)

    def _open(self, path: str) -> None:
        self._requested = path
        self._choose_btn.set_sensitive(False)
        self._status.set_label(_("Loading…"))
        self._status.set_visible(True)
        self._list_dir(path, lambda info, err, p=path: self._on_listed(p, info, err))

    def _on_listed(self, path: str, info: Optional[dict],
                   err: Optional[Exception]) -> None:
        if path != self._requested:
            return  # the user moved on
        if err is not None or info is None:
            if not self._folder and path:
                # The remembered folder is gone: begin at the home folder.
                self._open("")
                return
            self._status.set_label(_folder_error(path, err))
            return
        self._folder = info["path"]
        self._parent_path = info["parent"]
        self._path_label.set_label(self._folder)
        self._up_btn.set_sensitive(bool(self._parent_path))
        self._choose_btn.set_sensitive(bool(info["files"]) and not info["is_file"])
        w.clear_listbox(self.listbox)
        self.listbox.set_visible(bool(info["entries"]))
        self._status.set_visible(not info["entries"])
        self._status.set_label(_("No folders or compose files here"))
        for entry in info["entries"]:
            is_file = entry["type"] == "file"
            row = _plain_row(
                entry["name"],
                _("Has a compose file") if entry["type"] == "stack" else "",
                activatable=True)
            row.add_prefix(Gtk.Image.new_from_icon_name(
                "text-x-generic-symbolic" if is_file else "folder-symbolic"))
            if not is_file:
                row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row._entry = entry
            self.listbox.append(row)

    def _on_row_activated(self, _lb: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        entry = getattr(row, "_entry", None)
        if entry is None:
            return
        if entry["type"] == "file":
            self._pick(entry["path"])
        else:
            self._open(entry["path"])

    def _pick(self, path: str) -> None:
        self.close()
        self._on_pick(path)


class NewStackDialog(_DialogBase):
    """Start a stack from a project folder or a compose file on the host
    (#1489): the first page names it, the second has a switch for each of its
    services. ``list_dir`` is as for :class:`ComposeFolderDialog` and
    ``list_services(files, done)`` delivers ``(compose_services(files),
    error)``; ``recent`` are the paths used before on this host and
    ``browse_from`` the folder that holds the projects. Calls
    ``on_deploy(info, argv, pull)`` with the ``compose_folder`` answer for the
    chosen path."""

    def __init__(self, parent: Optional[Gtk.Window], *,
                 list_dir: Callable[[str, Callable], None],
                 list_services: Callable[[List[str], Callable], None],
                 on_deploy: Callable[[dict, List[str], bool], None],
                 recent: Tuple[str, ...] = (), browse_from: str = "") -> None:
        super().__init__(parent, _("New Stack"), width=520, height=560)
        self._list_dir = list_dir
        self._list_services = list_services
        self._on_deploy = on_deploy
        self._browse_from = browse_from
        self._closed = False
        self._info: dict = {}
        self._argv: List[str] = []
        self._services: List[dict] = []
        self.service_switches: dict = {}
        self.connect("close-request", self._on_close_request)

        self._next_btn = Gtk.Button(label=_("Next"), sensitive=False)
        self._next_btn.add_css_class("suggested-action")
        self._next_btn.connect("clicked", self._on_next_clicked)
        self._header.pack_end(self._next_btn)
        self._deploy_btn = Gtk.Button(label=_("Deploy"), visible=False)
        self._deploy_btn.add_css_class("suggested-action")
        self._deploy_btn.connect("clicked", self._on_deploy_clicked)
        self._header.pack_end(self._deploy_btn)
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.connect("clicked", lambda _b: self.close())
        self._header.pack_start(cancel_btn)
        self._back_btn = Gtk.Button(label=_("Back"), visible=False)
        self._back_btn.connect("clicked", lambda _b: self._show_page("path"))
        self._header.pack_start(self._back_btn)
        self._header.set_show_end_title_buttons(False)  # Cancel closes

        body, self._services_box = (
            Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16,
                    margin_top=12, margin_bottom=16, margin_start=16, margin_end=16)
            for _i in range(2))
        self._pages = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        for name, page in (("path", body), ("services", self._services_box)):
            self._pages.add_named(Gtk.ScrolledWindow(
                child=page, hscrollbar_policy=Gtk.PolicyType.NEVER), name)
        self._toolbar.set_content(self._pages)

        group = Adw.PreferencesGroup()
        self._path_row = Adw.EntryRow(title=_("Project folder or compose file"))
        self._path_row.connect("changed", self._on_path_changed)
        self._path_row.connect("entry-activated", self._on_next_clicked)
        browse = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER)
        browse.add_css_class("flat")
        browse.set_tooltip_text(_("Browse…"))
        browse.connect("clicked", self._on_browse)
        self._path_row.add_suffix(browse)
        group.add(self._path_row)
        body.append(group)
        self._error = Gtk.Label(xalign=0, wrap=True, visible=False,
                                wrap_mode=Pango.WrapMode.WORD_CHAR)
        body.append(self._error)

        self.recent_rows: List[Adw.ActionRow] = []
        if recent:
            group = Adw.PreferencesGroup(title=_("Recent"))
            for path in recent:
                row = _plain_row(path, activatable=True)
                row.add_prefix(Gtk.Image.new_from_icon_name(
                    "text-x-generic-symbolic"
                    if path.lower().endswith((".yml", ".yaml"))
                    else "folder-symbolic"))
                row.connect("activated",
                            lambda _r, p=path: self._path_row.set_text(p))
                group.add(row)
                self.recent_rows.append(row)
            body.append(group)

        group = Adw.PreferencesGroup(
            description=_("Added to compose up -d, for example {example}").format(
                example=ComposeUpDialog.EXAMPLE))
        row = Adw.ActionRow(title=_("Pull newer images"))
        self._pull_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        row.add_suffix(self._pull_switch)
        row.set_activatable_widget(self._pull_switch)
        group.add(row)
        self._options_row = Adw.EntryRow(title=_("Options"))
        self._options_row.connect("entry-activated", self._on_next_clicked)
        group.add(self._options_row)
        body.append(group)

    def _on_close_request(self, *_a) -> bool:
        self._closed = True
        return False

    def _on_path_changed(self, *_a) -> None:
        self._path_row.remove_css_class("error")
        self._error.set_visible(False)
        self._next_btn.set_sensitive(bool(self._path_row.get_text().strip()))

    def _on_browse(self, *_a) -> None:
        ComposeFolderDialog(self, start=self._browse_from, list_dir=self._list_dir,
                            on_pick=self._path_row.set_text).present()

    def _on_next_clicked(self, *_a) -> None:
        path = self._path_row.get_text().strip()
        if not path or not self._next_btn.get_sensitive():
            return
        self._options_row.remove_css_class("error")
        try:
            self._argv = shlex.split(self._options_row.get_text().strip())
        except ValueError:
            self._options_row.add_css_class("error")
            return  # unbalanced quotes — keep the dialog open for a fix
        self._next_btn.set_sensitive(False)  # one request per click
        self._path_row.remove_css_class("error")
        self._error.remove_css_class("error")
        self._error.set_label(_("Loading…"))
        self._error.set_visible(True)

        def stale() -> bool:  # cancelled, or edited meanwhile
            return self._closed or path != self._path_row.get_text().strip()

        def found(info: Optional[dict], err: Optional[Exception]) -> None:
            if stale():
                return
            if err is not None or info is None:
                self._show_error(_folder_error(path, err))
            elif not info["files"]:
                self._show_error(_("There is no compose file in this folder"))
            else:
                self._info = info
                self._list_services(info["files"], listed)

        def listed(services: Optional[List[dict]], err: Optional[Exception]) -> None:
            if stale():
                return
            if err is not None:
                self._show_error(w.error_text(err))
            elif not services:
                self._show_error(_("This compose file has no services"))
            else:
                self._show_services(services)

        self._list_dir(path, found)

    def _show_error(self, message: str) -> None:
        self._next_btn.set_sensitive(True)
        self._path_row.add_css_class("error")
        self._error.add_css_class("error")
        self._error.set_label(message)
        self._error.set_visible(True)

    def _show_page(self, name: str) -> None:
        on_services = name == "services"
        self._pages.set_visible_child_name(name)
        self._back_btn.set_visible(on_services)
        self._deploy_btn.set_visible(on_services)
        self._next_btn.set_visible(not on_services)
        self._next_btn.set_sensitive(True)
        self._error.set_visible(False)

    def _show_services(self, services: List[dict]) -> None:
        """A switch per service, off for those the files do not start."""
        child = self._services_box.get_first_child()
        if child is not None:
            self._services_box.remove(child)
        self._services = services
        self.service_switches = {}
        group = Adw.PreferencesGroup(
            title=_("Services"),
            description=_("Only the services that are on will be started"))
        for service in services:
            row = _plain_row(service["name"], service["image"])
            switch = Gtk.Switch(valign=Gtk.Align.CENTER,
                                active=service["scale"] > 0)
            switch.connect("notify::active", self._on_service_toggled)
            row.add_suffix(switch)
            row.set_activatable_widget(switch)
            group.add(row)
            self.service_switches[service["name"]] = switch
        self._services_box.append(group)
        self._on_service_toggled()
        self._show_page("services")

    def _on_service_toggled(self, *_a) -> None:
        self._deploy_btn.set_sensitive(
            any(s.get_active() for s in self.service_switches.values()))

    def _on_deploy_clicked(self, *_a) -> None:
        wanted = [name for name, switch in self.service_switches.items()
                  if switch.get_active()]
        # Typed options come last, so an explicit --scale there wins.
        argv = DockerClient.scale_args(self._services, wanted) + self._argv
        self.close()
        self._on_deploy(self._info, argv, self._pull_switch.get_active())


class DockerConsoleSettingsDialog(_DialogBase):
    """Plugin settings for the Docker Console page."""

    def __init__(self, parent: Optional[Gtk.Window], *,
                 refresh_interval: int = 10,
                 on_refresh_interval_changed: Optional[Callable[[int], None]] = None,
                 log_tail: int = 200,
                 on_log_tail_changed: Optional[Callable[[int], None]] = None,
                 max_log_lines: int = 2000,
                 on_max_log_lines_changed: Optional[Callable[[int], None]] = None,
                 host_name: Optional[str] = None,
                 docker_host: str = "",
                 detected_docker_host: str = "",
                 on_docker_host_changed: Optional[Callable[[str], None]] = None,
                 ) -> None:
        super().__init__(parent, _("Docker Console Settings"), width=420, height=520)

        self._interval_row = Adw.SpinRow.new_with_range(2, 60, 1)
        self._interval_row.set_title(_("Auto-refresh interval"))
        self._interval_row.set_subtitle(_("Seconds between updates of the visible tab"))
        self._interval_row.set_value(int(refresh_interval))
        if on_refresh_interval_changed is not None:
            self._interval_row.connect(
                "notify::value",
                lambda row, _pspec: on_refresh_interval_changed(int(row.get_value())),
            )
        polling = Adw.PreferencesGroup(title=_("Polling"))
        polling.add(self._interval_row)

        logs = Adw.PreferencesGroup(title=_("Logs"))
        self._tail_row = Adw.SpinRow.new_with_range(10, 5000, 50)
        self._tail_row.set_title(_("Default log tail"))
        self._tail_row.set_subtitle(_("Lines fetched when loading or starting Follow"))
        self._tail_row.set_value(int(log_tail))
        if on_log_tail_changed is not None:
            self._tail_row.connect(
                "notify::value",
                lambda row, _pspec: on_log_tail_changed(int(row.get_value())),
            )
        logs.add(self._tail_row)
        self._max_lines_row = Adw.SpinRow.new_with_range(100, 20000, 100)
        self._max_lines_row.set_title(_("Max buffered lines"))
        self._max_lines_row.set_subtitle(
            _("Oldest lines are dropped when the ring buffer is full"))
        self._max_lines_row.set_value(int(max_log_lines))
        if on_max_log_lines_changed is not None:
            self._max_lines_row.connect(
                "notify::value",
                lambda row, _pspec: on_max_log_lines_changed(int(row.get_value())),
            )
        logs.add(self._max_lines_row)

        daemon = None
        if host_name and on_docker_host_changed is not None:
            daemon = Adw.PreferencesGroup(
                title=_("Daemon on {name}").format(name=host_name))
            if detected_docker_host and not docker_host:
                hint = _("Leave empty to auto-detect (found {socket}). "
                         "Example: unix:///run/user/1000/docker.sock").format(
                             socket=detected_docker_host)
            else:
                hint = _("Leave empty to auto-detect, e.g. a rootless daemon. "
                         "Example: unix:///run/user/1000/docker.sock")
            daemon.set_description(hint)
            self._docker_host_row = Adw.EntryRow(title=_("Socket"))
            self._docker_host_row.set_text(docker_host or "")
            self._docker_host_row.set_show_apply_button(True)
            self._docker_host_row.connect(
                "apply", lambda row: on_docker_host_changed(row.get_text()))
            daemon.add(self._docker_host_row)

        scroller = Gtk.ScrolledWindow(vexpand=True)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                       margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)
        if daemon is not None:
            body.append(daemon)
        body.append(polling)
        body.append(logs)
        scroller.set_child(body)
        self._toolbar.set_content(scroller)


def prompt_text(parent: Optional[Gtk.Window], heading: str, body: str,
                placeholder: str, ok_label: str,
                on_ok: Callable[[str], None]) -> None:
    """One-line input dialog (e.g. the image to pull)."""
    dialog = w.build_alert(heading, body)
    entry = Gtk.Entry(placeholder_text=placeholder, activates_default=True)
    dialog.set_extra_child(entry)
    dialog.add_response("cancel", _("Cancel"))
    dialog.add_response("ok", ok_label)
    dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("ok")
    dialog.set_close_response("cancel")

    def _resp(_d, response):
        if response == "ok":
            text = entry.get_text().strip()
            if text:
                on_ok(text)

    dialog.connect("response", _resp)
    w.present_alert(dialog, parent)
