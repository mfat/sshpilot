"""The host status bar: one line under the tabs.

Shows the host of the tab on screen with its connection dot, CPU, memory,
root disk, load, network and uptime, then something about the tab itself
(terminal size, file selection, container counts) and a button that opens the
Dashboard.  The readings come from :mod:`sshpilot.host_status_monitor`, which
uses the Dashboard's own daemon probes and shares them with an open Dashboard.

The connection dot only ever means connection status.

Tabs describe themselves through :func:`describe_tab`.  A tab widget (or a
widget a few levels inside it) may implement ``status_bar_info()`` returning a
:class:`TabStatus` or a dict with the same keys; terminals, split views, file managers and the Dashboard
are recognised here so they need no change.
"""

from __future__ import annotations

import logging
import weakref
from dataclasses import dataclass
from gettext import gettext as _, ngettext
from typing import Any, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

from . import icon_utils  # noqa: E402
from .accessibility import label_icon_button, set_accessible_name  # noqa: E402
from .host_status_monitor import (  # noqa: E402
    HostStatusMonitor,
    acquire_monitor,
    allow_login,
    close_all,
    monitor_key,
    release_if_idle,
)

logger = logging.getLogger(__name__)

#: How often the bar re-reads the tab on screen: cheap attribute reads that
#: catch a split pane gaining focus, a Docker host switch or a file selection.
CONTEXT_REFRESH_MS = 1000

_SEVERITY_CLASSES = (
    "usage-ok",
    "usage-careful",
    "usage-warn",
    "usage-critical",
    "usage-unknown",
)

_CSS = b"""
.host-status-bar {
    /* As tall as the toolbar under the connection list, so the icons line up. */
    min-height: 58px;
    padding: 0 4px 0 8px;
    background-color: @window_bg_color;
    font-size: 0.86em;
}
.host-status-bar .status-segment { padding: 0 7px; }
/* Icons need more air than words: between readings, and around each icon.
   border-spacing adds to the boxes' own spacing. */
.host-status-bar.icons .status-stats .status-segment {
    padding: 0 12px;
    border-spacing: 3px;
}
.host-status-bar .status-caption {
    font-size: 0.86em;
    font-weight: 600;
}
/* Not "dimmed": libadwaita's own class of that name fades the whole bar. */
.host-status-bar.faint-details label { opacity: 0.65; }
.host-status-bar .status-value { font-weight: 600; font-feature-settings: "tnum"; }
.host-status-bar .status-host { font-weight: 700; }
.host-status-bar .status-value.usage-warn { color: @warning_color; }
.host-status-bar .status-value.usage-critical { color: @error_color; }
/* Load has no bar to carry the colour when its number is hidden. */
.host-status-bar .status-load.usage-warn { color: @warning_color; }
.host-status-bar .status-load.usage-critical { color: @error_color; }
.host-status-bar levelbar.usage-bar { min-width: 34px; }
.host-status-bar levelbar.usage-bar trough,
.host-status-bar levelbar.usage-bar block { min-height: 6px; }
.host-status-bar .status-separator {
    min-width: 1px;
    margin: 20px 2px;
    background-color: alpha(@window_fg_color, 0.12);
}
.host-status-bar .status-dot {
    min-width: 8px;
    min-height: 8px;
    border-radius: 99px;
    border: 1.5px solid alpha(@window_fg_color, 0.4);
}
.host-status-bar .status-dot.connected {
    background-color: @green_2;
    border-color: @green_2;
}
.host-status-bar button.status-dashboard {
    min-height: 34px;
    min-width: 34px;
    padding: 0;
}
/* libadwaita's OSD look: a dark rounded card with light text in either theme.
   Margin and height add up to the plain bar's, so nothing moves. The terminal
   card above brings its own 4px margin, which is the gap between the two. */
.host-status-bar.osd {
    min-height: 54px;
    margin: 0 4px 4px 4px;
    border-radius: 12px;
    background-color: rgba(0, 0, 0, 0.7);
    color: rgba(255, 255, 255, 0.9);
}
.host-status-bar.osd .status-separator {
    margin: 18px 2px;
    background-color: rgba(255, 255, 255, 0.2);
}
/* Hollow only: a connected dot keeps its own ring. */
.host-status-bar.osd .status-dot:not(.connected) { border-color: rgba(255, 255, 255, 0.5); }
.host-status-bar.osd levelbar.usage-bar trough { background-color: rgba(255, 255, 255, 0.2); }
/* The light theme's status colours are too dark for this card. */
.host-status-bar.osd .status-value.usage-warn,
.host-status-bar.osd .status-load.usage-warn { color: #ffc252; }
.host-status-bar.osd .status-value.usage-critical,
.host-status-bar.osd .status-load.usage-critical { color: #ff938c; }
"""

#: The readings, in the order the bar shows them. Each has its own switch,
#: ``ui.status_bar_show_<name>``.
MONITORS = ("cpu", "memory", "disk", "load", "network", "uptime")
#: The ones a new user sees; the others are switched on in Settings.
DEFAULT_MONITORS = frozenset(("cpu", "memory", "disk"))

_css_installed = False


def _ensure_css() -> None:
    global _css_installed
    if _css_installed:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    # The usage bars are the Dashboard's own (machine_info_dialog), so their
    # colours follow the same severity classes.
    try:
        from .machine_info_dialog import _ensure_css as _ensure_dashboard_css

        _ensure_dashboard_css()
    except Exception:
        logger.debug("Dashboard styling unavailable", exc_info=True)
    provider = Gtk.CssProvider()
    provider.load_from_data(_CSS)
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
    )
    _css_installed = True


# -- describing the tab on screen -------------------------------------------


@dataclass
class TabStatus:
    """What the bar shows for one tab."""

    #: The SSH connection whose host is summarised, or ``None`` for a tab with
    #: no remote host (a local terminal, local Docker).
    connection: Any = None
    #: Shown instead of the host name when there is no connection.
    label: str = ""
    #: Whether the tab's own session is up; False pauses the readings.
    #: ``None`` for tabs that cannot tell: the dot then appears only while
    #: the host is answering.
    connected: Optional[bool] = None
    #: The session is still being set up (so not "disconnected").
    connecting: bool = False
    #: The terminal whose session ``connected`` describes, if any.
    session: Any = None
    #: Short text about the tab itself, right-aligned.
    context: str = ""
    #: False for tabs that cannot have host stats at all (RDP, telnet).
    stats: bool = True
    #: False where the tab itself shows the readings (the Dashboard).
    monitors: bool = True
    #: False where the tab itself is the host's file manager.
    files_button: bool = True


def _terminal_size(terminal) -> str:
    backend = getattr(terminal, "backend", None)
    getter = getattr(backend, "get_size", None)
    if not callable(getter):
        return ""
    try:
        rows, cols = getter()
    except Exception:
        return ""
    if not rows or not cols:
        return ""
    # Translators: terminal size in columns and rows, as in "132×38".
    return _("%(cols)d×%(rows)d") % {"cols": int(cols), "rows": int(rows)}


def _describe_terminal(window, terminal, *, context_prefix: str = "") -> TabStatus:
    connection = None
    mapping = getattr(window, "terminal_to_connection", None)
    if mapping is not None:
        try:
            connection = mapping.get(terminal)
        except Exception:
            connection = None
    if connection is None:
        connection = getattr(terminal, "connection", None)
    size = _terminal_size(terminal)
    context = " · ".join(part for part in (context_prefix, size) if part)
    if connection is None or getattr(connection, "is_local_shell", False):
        return TabStatus(label=_("Local terminal"), context=context)
    from .connection_model import ConnectionState

    connected = bool(getattr(terminal, "is_connected", True))
    state = getattr(terminal, "connection_state", None)
    connecting = not connected and state in (
        ConnectionState.UNKNOWN, ConnectionState.CONNECTING
    )
    # A daemon session counts as connected once it starts, while ssh may still
    # be at a password or passphrase prompt. A background login then would
    # fail, or count as a failed login on the server; wait for the login.
    logged_in = getattr(terminal, "_has_connected_status_evidence", None)
    if connected and callable(logged_in):
        try:
            if not logged_in():
                connected, connecting = False, True
        except Exception:
            logger.debug("Login state of the terminal unavailable", exc_info=True)
    return TabStatus(
        connection=connection,
        connected=connected,
        session=terminal,
        connecting=connecting,
        context=context,
    )


def _has_capability(connection, name: str) -> bool:
    from .plugins.api import Capability
    from .plugins.registry import capabilities_for

    return Capability[name] in capabilities_for(connection)


def _describe_split(window, split) -> Optional[TabStatus]:
    try:
        terminal = split.get_focused_terminal()
    except Exception:
        terminal = None
    if terminal is None:
        return None
    prefix = ""
    try:
        panes = list(getattr(split, "_panes", ()))
        pane = None
        for candidate in panes:
            if terminal in candidate.get_terminals():
                pane = candidate
                break
        if pane is not None and len(panes) > 1:
            prefix = _("Pane %(index)d of %(count)d") % {
                "index": panes.index(pane) + 1,
                "count": len(panes),
            }
    except Exception:
        prefix = ""
    return _describe_terminal(window, terminal, context_prefix=prefix)


def _describe_file_manager(embed) -> Optional[TabStatus]:
    controller = getattr(embed, "_controller", None)
    connection = getattr(controller, "_connection", None)
    if connection is None:
        return None
    selected = 0
    for name in ("_left_pane", "_right_pane"):
        pane = getattr(controller, name, None)
        # Counted, not listed: this runs every second, and listing the
        # selection walks every file in the folder.
        getter = getattr(pane, "get_selected_count", None)
        if callable(getter):
            try:
                selected += getter()
            except Exception:
                pass
    context = ""
    if selected:
        context = ngettext("%d selected", "%d selected", selected) % selected
    return TabStatus(connection=connection, context=context, files_button=False)


def _children(widget, depth: int):
    """``widget`` and its descendants down to ``depth`` levels, breadth first."""

    level = [widget]
    for _level in range(depth + 1):
        following = []
        for item in level:
            yield item
            child = item.get_first_child() if hasattr(item, "get_first_child") else None
            while child is not None:
                following.append(child)
                child = child.get_next_sibling()
        level = following


def _coerce_status(value) -> Optional[TabStatus]:
    """Accept a :class:`TabStatus` or a plain dict with the same keys.

    Plugins answer with a dict so they need not import application internals.
    """

    if value is None or isinstance(value, TabStatus):
        return value
    if isinstance(value, dict):
        return TabStatus(
            connection=value.get("connection"),
            label=str(value.get("label") or ""),
            connected=value.get("connected"),
            connecting=bool(value.get("connecting", False)),
            context=str(value.get("context") or ""),
            stats=bool(value.get("stats", True)),
        )
    return None


def describe_tab(window, child) -> Optional[TabStatus]:
    """How the bar should summarise the tab whose page child is ``child``.

    ``None`` hides the bar (the Start tab, pages that are not about a host).
    """

    if child is None:
        return None
    from .split_view import SplitViewTab
    from .terminal import TerminalWidget

    if isinstance(child, SplitViewTab):
        return _describe_split(window, child)
    if isinstance(child, TerminalWidget):
        return _describe_terminal(window, child)

    machine_info = getattr(child, "_sshpilot_machine_info", None)
    if machine_info is not None:
        return TabStatus(
            connection=getattr(machine_info, "connection", None), monitors=False
        )
    try:
        from .host_info_tab import HostInfoTab

        if isinstance(child, HostInfoTab):
            return TabStatus(connection=child.connection, monitors=False)
    except Exception:
        pass
    try:
        from .rdp_tab import RdpTab

        if isinstance(child, RdpTab):
            connection = getattr(child, "connection", None)
            return TabStatus(
                label=getattr(connection, "nickname", "") or _("Remote desktop"),
                stats=False,
            )
    except Exception:
        pass

    try:
        from .file_manager_integration import FileManagerTabEmbed
    except Exception:
        FileManagerTabEmbed = None  # type: ignore[assignment]

    # A plugin page or a placeholder container can wrap the real widget, so
    # look a few levels down for something that describes itself.
    for widget in _children(child, 6):
        info = getattr(widget, "status_bar_info", None)
        if callable(info):
            try:
                return _coerce_status(info())
            except Exception:
                logger.debug("status_bar_info failed", exc_info=True)
                return None
        if FileManagerTabEmbed is not None and isinstance(widget, FileManagerTabEmbed):
            return _describe_file_manager(widget)
    return None


# -- the bar -----------------------------------------------------------------


class _Caption(Gtk.Box):
    """What a reading is: a word, or its icon when Settings asks for icons."""

    def __init__(self, text: str, icon: str, *, icon_only: bool = False) -> None:
        super().__init__()
        self._icon_only = icon_only
        self._icons = False
        #: No number follows, so the caption stands for the whole reading.
        self._alone = False
        self._label = Gtk.Label()
        self._label.add_css_class("status-caption")
        self._icon = icon_utils.new_image_from_icon_name(icon)
        # Finer drawings than the buttons' icons: at 16 px they look smaller.
        self._icon.set_pixel_size(18)
        self.append(self._label)
        self.append(self._icon)
        self.set_text(text)
        self.use_icon(False)

    def set_text(self, text: str) -> None:
        self._label.set_text(text)
        set_accessible_name(self._icon, text)
        self._update()

    def get_text(self) -> str:
        return self._label.get_text()

    def use_icon(self, use: bool) -> None:
        self._icons = use
        self._update()

    def stand_alone(self, alone: bool) -> None:
        self._alone = alone
        self._update()

    def _update(self) -> None:
        worded = self._alone or not self._icon_only
        self._icon.set_visible(self._icons)
        self._label.set_visible(not self._icons and worded)
        self.set_visible(self._icons or worded)
        # Alone, the reading's own tooltip (name and value) shows instead.
        self._icon.set_tooltip_text(None if self._alone else self.get_text())


def _hover_text(caption: str, value: str, detail: str, numbers: bool) -> Optional[str]:
    """A reading's tooltip; without numbers in the bar it names the value too."""

    parts = (detail,) if numbers else (caption, value, detail)
    return " · ".join(part for part in parts if part) or None


def _set_severity(widget: Gtk.Widget, severity: str) -> None:
    for css in _SEVERITY_CLASSES:
        widget.remove_css_class(css)
    widget.add_css_class("usage-" + (severity or "unknown"))


class _Gauge:
    """Caption, Dashboard usage bar and value: "CPU ▬▬ 23%"."""

    def __init__(self, caption: str, icon: str) -> None:
        self.box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self.box.add_css_class("status-segment")
        self.caption = _Caption(caption, icon)
        self.bar = Gtk.LevelBar()
        self.bar.add_css_class("usage-bar")
        self.bar.set_min_value(0.0)
        self.bar.set_max_value(1.0)
        self.bar.set_valign(Gtk.Align.CENTER)
        # GTK's own offsets colour a level as "good when full"; the usage-bar
        # severity classes paint it instead (machine_info_dialog._CSS).
        for name in ("low", "high", "full"):
            try:
                self.bar.remove_offset_value(name)
            except Exception:
                pass
        self.value = Gtk.Label()
        self.value.add_css_class("status-value")
        self.detail = Gtk.Label()
        self.detail.set_visible(False)
        for widget in (self.caption, self.bar, self.value, self.detail):
            self.box.append(widget)

    def show(
        self, reading: Optional[dict], *, detail_key: str = "", numbers: bool = True
    ) -> None:
        if not reading:
            self.box.set_visible(False)
            return
        self.box.set_visible(True)
        fraction = reading.get("fraction")
        self.bar.set_value(0.0 if fraction is None else float(fraction))
        for widget in (self.bar, self.value):
            _set_severity(widget, reading.get("severity"))
        text = reading.get("text") or "—"
        self.value.set_text(text)
        self.value.set_visible(numbers)
        detail = reading.get(detail_key, "") if detail_key else ""
        self.detail.set_text(detail)
        self.detail.set_visible(bool(detail))
        self.box.set_tooltip_text(_hover_text(
            self.caption.get_text(), text, reading.get("detail") or "", numbers
        ))


def _separator() -> Gtk.Widget:
    sep = Gtk.Box()
    sep.add_css_class("status-separator")
    return sep


class HostStatusBar(Gtk.Box):
    """The window-wide strip below the tab view."""

    def __init__(self, window) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        _ensure_css()
        self._window = window
        self._monitor: Optional[HostStatusMonitor] = None
        self._status: Optional[TabStatus] = None
        self._timer_id = 0
        self._enabled = True
        self._show_name = False
        self._show_status = False
        self._show_files = True
        self._show_numbers = True
        #: The readings switched on in Settings.
        self._monitors = DEFAULT_MONITORS
        #: Terminals last seen without a session.
        self._sessions_down: weakref.WeakSet = weakref.WeakSet()
        self.add_css_class("host-status-bar")
        self.add_css_class("faint-details")
        self.set_hexpand(True)
        self.set_visible(False)

        # Host: connection dot + name (+ "disconnected").
        host = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        host.add_css_class("status-segment")
        self._dot = Gtk.Box()
        self._dot.add_css_class("status-dot")
        self._dot.set_valign(Gtk.Align.CENTER)
        self._host_label = Gtk.Label()
        self._host_label.add_css_class("status-host")
        self._host_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._host_note = Gtk.Label()
        self._host_note.set_visible(False)
        host.append(self._dot)
        host.append(self._host_label)
        host.append(self._host_note)
        self._host = host
        self.append(host)
        self._host_separator = _separator()
        self.append(self._host_separator)

        # Readings, in priority order. The box clips on the right, so in a
        # narrow window the least important readings go first while the tab
        # context and the Dashboard button stay put.
        self._stats = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        self._stats.add_css_class("status-stats")
        self._stats.set_hexpand(True)
        self._stats.set_overflow(Gtk.Overflow.HIDDEN)
        # A plain box would make the window's minimum width the sum of every
        # reading; the scroller lets a narrow window clip them instead.
        self._stats_scroller = Gtk.ScrolledWindow()
        self._stats_scroller.set_policy(
            Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER
        )
        self._stats_scroller.set_propagate_natural_width(True)
        self._stats_scroller.set_propagate_natural_height(True)
        self._stats_scroller.set_hexpand(True)
        self._stats_scroller.set_child(self._stats)
        self.append(self._stats_scroller)

        self._message = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._message.add_css_class("status-segment")
        self._spinner = Gtk.Spinner()
        self._message_label = Gtk.Label()
        self._message_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._message.append(self._spinner)
        self._message.append(self._message_label)
        self._stats.append(self._message)

        self._cpu = _Gauge(_("CPU"), "processor-symbolic")
        self._memory = _Gauge(_("MEM"), "memory-symbolic")
        self._disk = _Gauge(_("DISK"), "drive-harddisk-symbolic")
        for gauge in (self._cpu, self._memory, self._disk):
            self._stats.append(gauge.box)

        self._load = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self._load.add_css_class("status-segment")
        load_caption = _Caption(_("LOAD"), "speedometer-symbolic")
        load_caption.add_css_class("status-load")
        self._load_caption = load_caption
        self._load_value = Gtk.Label()
        self._load_value.add_css_class("status-value")
        self._load.append(load_caption)
        self._load.append(self._load_value)
        self._stats.append(self._load)

        self._network = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self._network.add_css_class("status-segment")
        # The arrows tell traffic apart where icons are off.
        network_caption = _Caption(_("Network"), "network-symbolic", icon_only=True)
        self._network_value = Gtk.Label()
        self._network_value.add_css_class("status-value")
        self._network.append(network_caption)
        self._network.append(self._network_value)
        self._stats.append(self._network)

        self._uptime = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self._uptime.add_css_class("status-segment")
        # Written without a caption; the icon is what tells it apart.
        uptime_caption = _Caption(_("Uptime"), "clock-symbolic", icon_only=True)
        self._uptime_value = Gtk.Label()
        self._uptime.append(uptime_caption)
        self._uptime.append(self._uptime_value)
        self._stats.append(self._uptime)
        self._captions = (
            self._cpu.caption, self._memory.caption, self._disk.caption,
            load_caption, network_caption, uptime_caption,
        )

        # Takes the free space when there are no readings (a local terminal),
        # so the tab context stays right-aligned.
        self._spacer = Gtk.Box()
        self._spacer.set_hexpand(True)
        self._spacer.set_visible(False)
        self.append(self._spacer)

        self._context = Gtk.Label()
        self._context.add_css_class("status-segment")
        self._context.set_ellipsize(Pango.EllipsizeMode.END)
        self._context.set_max_width_chars(48)
        self.append(self._context)
        self._context_separator = _separator()
        self.append(self._context_separator)

        self._files = self._add_button(
            _("Manage Files"), "file-cabinet-symbolic", self._on_files_clicked
        )
        self._dashboard = self._add_button(
            _("Open Dashboard"), "info-outline-symbolic", self._on_dashboard_clicked
        )

        # The timer belongs to the window, not to the bar: a hidden bar is
        # unmapped, and it still has to notice when a tab becomes describable
        # (a file manager replacing its placeholder, a session reconnecting).
        self._start_timer()
        self.connect("destroy", lambda *_a: self.shutdown())

        config = getattr(window, "config", None)
        if config is not None:
            try:
                self._read_settings(config)
                config.connect("setting-changed", self._on_setting_changed)
            except Exception:
                logger.debug("Status bar preference unavailable", exc_info=True)

        manager = getattr(window, "connection_manager", None)
        if manager is not None:
            try:
                manager.connect_after("connection-updated", self._on_connection_updated)
            except Exception:
                logger.debug("Connection updates unavailable", exc_info=True)

    def _add_button(self, label: str, icon: str, on_clicked) -> Gtk.Button:
        button = icon_utils.new_button_from_icon_name(icon)
        button.add_css_class("flat")
        button.add_css_class("status-dashboard")
        button.set_valign(Gtk.Align.CENTER)
        label_icon_button(button, label)
        button.connect("clicked", on_clicked)
        self.append(button)
        return button

    def _on_connection_updated(self, _manager, connection) -> None:
        self.connection_edited(connection)

    def connection_edited(self, connection) -> None:
        """An edit, or a password saved with it, may have fixed the login."""

        if connection is not None:
            allow_login(self._window, connection)

    # -- preference -----------------------------------------------------

    def _read_settings(self, config) -> None:
        self._enabled = bool(config.get_setting("ui.show_status_bar", True))
        self._show_name = bool(
            config.get_setting("ui.status_bar_show_hostname", False)
        )
        self._show_status = bool(
            config.get_setting("ui.status_bar_show_connection_status", False)
        )
        self._show_files = bool(
            config.get_setting("ui.status_bar_show_file_manager_button", True)
        )
        self._show_numbers = bool(
            config.get_setting("ui.status_bar_show_numbers", True)
        )
        self._monitors = frozenset(
            name for name in MONITORS
            if config.get_setting(f"ui.status_bar_show_{name}", name in DEFAULT_MONITORS)
        )
        if config.get_setting("ui.status_bar_dimmed", True):
            self.add_css_class("faint-details")
        else:
            self.remove_css_class("faint-details")
        if config.get_setting("ui.status_bar_osd", False):
            self.add_css_class("osd")
        else:
            self.remove_css_class("osd")
        if config.get_setting("ui.status_bar_monospace", True):
            self.add_css_class("monospace")
        else:
            self.remove_css_class("monospace")
        icons = bool(config.get_setting("ui.status_bar_use_icons", True))
        if icons:
            self.add_css_class("icons")
        else:
            self.remove_css_class("icons")
        for caption in self._captions:
            caption.use_icon(icons)
            caption.stand_alone(not self._show_numbers)

    def _on_setting_changed(self, config, key, _value) -> None:
        if key == "ui.show_status_bar" or key.startswith("ui.status_bar_"):
            self._read_settings(config)
            self.sync()

    # -- following the tab on screen ------------------------------------

    def _start_timer(self) -> None:
        if not self._timer_id:
            self._timer_id = GLib.timeout_add(CONTEXT_REFRESH_MS, self._on_timer)

    def _stop_timer(self) -> None:
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0

    def _on_timer(self) -> bool:
        try:
            mapped = bool(self._window.get_mapped())
        except Exception:
            mapped = True
        if mapped:
            self.sync()
        return True

    def _selected_child(self):
        window = self._window
        tab_view = getattr(window, "tab_view", None)
        if tab_view is None:
            return None
        page = tab_view.get_selected_page()
        if page is None:
            return None
        try:
            if window._is_start_tab_page(page):
                return None
        except Exception:
            pass
        return page.get_child()

    def sync(self) -> None:
        """Re-read the tab on screen and follow its host."""

        status = None
        if self._enabled:
            try:
                status = describe_tab(self._window, self._selected_child())
            except Exception:
                logger.debug("Status bar could not describe the tab", exc_info=True)
                status = None
        self._apply_status(status)

    def _hidden_by_fullscreen(self) -> bool:
        controller = getattr(self._window, "fullscreen_controller", None)
        return bool(getattr(controller, "terminal_presentation_active", False))

    def _apply_status(self, status: Optional[TabStatus]) -> None:
        self._status = status
        if status is None:
            self._follow(None)
            self.set_visible(False)
            return
        # A tab shown full screen gets the whole window. The bar keeps
        # following the host, so its readings are current on the way out.
        self.set_visible(not self._hidden_by_fullscreen())
        connection = status.connection
        has_stats = (
            connection is not None and status.stats
            # What the Dashboard's commands need.
            and _has_capability(connection, "REMOTE_COMMAND")
        )
        if status.session is not None:
            if status.connected is False:
                self._sessions_down.add(status.session)
            elif status.session in self._sessions_down:
                # The user just logged in here, perhaps saving the password.
                self._sessions_down.discard(status.session)
                allow_login(self._window, connection)
        shows_stats = has_stats and status.monitors and bool(self._monitors)
        # With no reading to show the host is only asked when the connection
        # dot has no other way to know.
        wants_stats = (
            (shows_stats or (has_stats and self._show_status and status.connected is None))
            and status.connected is not False
            and not status.connecting
        )
        self._follow(connection if wants_stats else None)

        if connection is not None:
            name = getattr(connection, "nickname", "") or getattr(connection, "host", "")
        else:
            name = status.label
        self._host_label.set_text(name or "")
        self._host_label.set_tooltip_text(name or None)
        down = connection is not None and status.connected is False
        if down:
            self._host_note.set_text(
                _("Connecting…") if status.connecting else _("disconnected")
            )
        self._host_label.set_visible(self._show_name)
        self._host_note.set_visible(self._show_status and down)

        self._stats_scroller.set_visible(shows_stats)
        self._spacer.set_visible(not shows_stats)
        self._update_dot()
        self._files.set_visible(
            self._show_files
            and status.files_button
            and connection is not None
            and _has_capability(connection, "FILE_TRANSFER")
        )
        self._dashboard.set_visible(has_stats)
        self._context.set_text(status.context)
        self._context.set_visible(bool(status.context))
        self._context_separator.set_visible(
            bool(status.context)
            and (self._files.get_visible() or self._dashboard.get_visible())
        )
        if down:
            self._show_message(
                "" if status.connecting else _("Sampling paused"), busy=False
            )
            self._hide_readings()
        elif self._monitor is not None:
            self._render(self._monitor)

    def _update_dot(self) -> None:
        """Show the dot only where the connection status is known."""

        status = self._status
        connected = status.connected if status is not None else None
        if (
            connected is None
            and self._monitor is not None
            and self._monitor.state == HostStatusMonitor.READY
        ):
            connected = True
        self._dot.set_visible(
            self._show_status
            and status is not None
            and status.connection is not None
            and connected is not None
        )
        if connected:
            self._dot.add_css_class("connected")
        else:
            self._dot.remove_css_class("connected")
        shown = any(
            part.get_visible()
            for part in (self._dot, self._host_label, self._host_note)
        )
        self._host.set_visible(shown)
        self._host_separator.set_visible(shown and self._stats_scroller.get_visible())

    def _follow(self, connection) -> None:
        """Listen to ``connection``'s monitor (or to none)."""

        key = monitor_key(connection) if connection is not None else None
        if self._monitor is not None and self._monitor.key == key and not self._monitor.closed:
            self._monitor.check_client()
            return
        old, self._monitor = self._monitor, None
        if old is not None:
            old.remove_listener(self._render)
            release_if_idle(self._window, old)
        if connection is None:
            return
        monitor = acquire_monitor(self._window, connection)
        if monitor is None:
            return
        self._monitor = monitor
        monitor.add_listener(self._render)
        self._render(monitor)

    # -- rendering ------------------------------------------------------

    def _show_message(self, text: str, *, busy: bool) -> None:
        self._message_label.set_text(text)
        self._message.set_visible(bool(text))
        self._spinner.set_visible(busy)
        if busy:
            self._spinner.start()
        else:
            self._spinner.stop()

    def _hide_readings(self) -> None:
        for gauge in (self._cpu, self._memory, self._disk):
            gauge.box.set_visible(False)
        for widget in (self._load, self._network, self._uptime):
            widget.set_visible(False)

    def _render(self, monitor: HostStatusMonitor) -> None:
        if monitor is not self._monitor:
            return
        self._update_dot()
        if monitor.state == HostStatusMonitor.GATHERING:
            self._hide_readings()
            self._show_message(_("Loading…"), busy=True)
            return
        if monitor.state == HostStatusMonitor.UNAVAILABLE:
            self._hide_readings()
            text = _("Host stats unavailable")
            if monitor.reason:
                text = _("Host stats unavailable: %s") % monitor.reason
            self._show_message(text, busy=False)
            return
        if monitor.state == HostStatusMonitor.UNSUPPORTED:
            self._hide_readings()
            self._show_message("", busy=False)
            return
        payload = {
            name: reading for name, reading in monitor.payload().items()
            if name in self._monitors
        }
        numbers = self._show_numbers
        self._show_message("", busy=False)
        self._cpu.show(payload.get("cpu"), numbers=numbers)
        self._memory.show(payload.get("memory"), numbers=numbers)
        disk = payload.get("disk")
        if disk:
            self._disk.caption.set_text(_("DISK %s") % disk.get("mount", ""))
        self._disk.show(disk, numbers=numbers)
        load = payload.get("load")
        if load:
            self._load.set_visible(True)
            self._load_value.set_text(load.get("text", ""))
            self._load_value.set_visible(numbers)
            # The detail already names the load and repeats its value.
            self._load.set_tooltip_text(load.get("detail") or None)
            severity = load.get("severity")
            _set_severity(self._load_value, severity)
            _set_severity(self._load_caption, "unknown" if numbers else severity)
        else:
            self._load.set_visible(False)
        network = payload.get("network")
        if network:
            # Translators: network traffic, received then sent per second.
            rates = _("↓ %(rx)s  ↑ %(tx)s") % {"rx": network["rx"], "tx": network["tx"]}
            self._network_value.set_text(rates)
            self._network_value.set_visible(numbers)
            self._network.set_tooltip_text(None if numbers else rates)
            self._network.set_visible(True)
        else:
            self._network.set_visible(False)
        uptime = payload.get("uptime") or ""
        self._uptime_value.set_text(uptime)
        self._uptime_value.set_visible(numbers)
        self._uptime.set_tooltip_text(None if numbers else uptime or None)
        self._uptime.set_visible(bool(uptime))

    # -- actions --------------------------------------------------------

    def _on_files_clicked(self, _button) -> None:
        self._open("_open_manage_files_for_connection")

    def _on_dashboard_clicked(self, _button) -> None:
        self._open("_open_dashboard_for_connection")

    def _open(self, method: str) -> None:
        status = self._status
        connection = status.connection if status is not None else None
        if connection is None:
            return
        opener = getattr(self._window, method, None)
        if callable(opener):
            opener(connection)

    def shutdown(self) -> None:
        self._stop_timer()
        self._follow(None)
        close_all(self._window)
