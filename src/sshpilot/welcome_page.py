"""Welcome page widget for sshPilot."""

import gi
import logging

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')

from gi.repository import Gtk, Adw, Gdk, GdkPixbuf, GLib

from gettext import gettext as _, ngettext

from .api.errors import SshPilotError
from .connection_display import hosts_hidden, mask_host_display
from .dnd_payload import decode_dnd_payload, new_internal_drop_target
from .platform_utils import is_macos
from .plugins.api import Capability
from .plugins.registry import capabilities_for
from . import icon_utils

logger = logging.getLogger(__name__)

# The app icon art (same as the macOS icon,
# packaging/macos/sshpilot.svg), bundled rather than looked
# up in the icon theme so it also renders from a source checkout where hicolor
# has nothing installed.
_BRAND_MARK_RESOURCE = '/io/github/mfat/sshpilot/sshpilot-flat.svg'



def _ensure_css():
    # The .startpage-* styles now live in the bundled style.css (loaded once at
    # startup); nothing to install here.
    return


class WelcomePage(Gtk.Overlay):
    """Start page shown in the Start tab while no other tab is open."""

    def __init__(self, window) -> None:
        super().__init__()
        _ensure_css()
        self.window = window
        self.connection_manager = window.connection_manager
        self.client = window.client
        self.client_bridge = getattr(window, 'client_bridge', None)
        self._client_selection_pending = bool(
            getattr(window, '_api_client_selection_pending', False)
        )
        self._recent_request = None
        self._recent_generation = 0
        self._event_refresh_source = None
        self._event_refresh_follow_up = False
        self._closed = False
        self.config = window.config
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_can_focus(False)
        self.add_css_class('startpage')

        self._pinned_box = None
        self._recent_box = None
        self.omni_home = Adw.Bin()
        self.omni_home.set_hexpand(True)
        self.omni_home.set_size_request(-1, 58)

        self.connection_manager.connect_after('connection-added', self._on_connection_added)
        self.connection_manager.connect_after('connection-removed', self._on_connection_removed)
        self.connection_manager.connect_after('connection-updated', self._on_connection_updated)

        current_shortcuts = self._get_safe_current_shortcuts()
        self._shortcuts = current_shortcuts

        self.set_child(self._build_minimal_view(current_shortcuts))

        # Reserve the footer's geometry but construct its buttons and the DnD
        # controller after first paint; neither can affect the initial frame.
        self._footer_home = Adw.Bin()
        self._footer_home.set_halign(Gtk.Align.CENTER)
        self._footer_home.set_valign(Gtk.Align.END)
        self._footer_home.set_margin_bottom(32)
        self._footer_home.set_size_request(-1, 34)
        self.add_overlay(self._footer_home)
        schedule = getattr(window, '_run_after_first_paint', None)
        if callable(schedule):
            schedule(self._finish_deferred_chrome)
        else:
            self._finish_deferred_chrome()

    def _finish_deferred_chrome(self) -> bool:
        if self._closed:
            return GLib.SOURCE_REMOVE
        if self._footer_home.get_child() is None:
            self._footer_home.set_child(self._build_footer())
            self._setup_drop_target()
        return GLib.SOURCE_REMOVE

    # --- Sidebar drag → connect ---

    def _setup_drop_target(self) -> None:
        """Accept sidebar connection/group/local-terminal drops to open sessions."""
        dt = new_internal_drop_target()
        dt.connect('drop', self._on_drop)
        dt.connect('enter', self._on_drop_enter)
        dt.connect('leave', self._on_drop_leave)
        self.add_controller(dt)

    def _on_drop_enter(self, _target, _x: float, _y: float):
        self.add_css_class('drag-over')
        return Gdk.DragAction.MOVE

    def _on_drop_leave(self, _target) -> None:
        self.remove_css_class('drag-over')

    def _on_drop(self, _target, value, _x: float, _y: float) -> bool:
        """Open dropped sidebar hosts (or a local shell) from the Start page."""
        self.remove_css_class('drag-over')
        try:
            payload = decode_dnd_payload(value)
            if not isinstance(payload, dict):
                return False

            drag_type = payload.get('type')
            manager = self.window.terminal_manager

            if drag_type == 'local_terminal':
                # Defer past the drop/drag teardown. VTE local spawn runs
                # synchronously in show_local_terminal(); doing that inside the
                # DropTarget callback can leave a tab with no shell prompt.
                # SSH drops are already async (daemon), so they don't hit this.
                GLib.idle_add(self._open_dropped_local_terminal)
                return True

            if drag_type == 'connection':
                nicknames = payload.get('connection_nicknames') or []
                if not nicknames and payload.get('connection_nickname'):
                    nicknames = [payload['connection_nickname']]
                opened = False
                for nick in nicknames:
                    conn = self.connection_manager.find_connection_by_nickname(nick)
                    if conn is None:
                        continue
                    manager.connect_to_host(conn)
                    opened = True
                return opened

            if drag_type == 'group':
                group_id = payload.get('group_id')
                group_info = None
                if group_id:
                    group_info = self.window.group_manager.groups.get(group_id)
                if not group_info:
                    return False
                connections = []
                for nick in group_info.get('connections', []):
                    conn = self.connection_manager.find_connection_by_nickname(nick)
                    if conn is not None:
                        connections.append(conn)
                if not connections:
                    return False
                batch = getattr(self.window, '_open_connection_batch', None)
                if callable(batch):
                    # Prefer tabs from Start: there is no existing terminal to
                    # keep beside the drop, unlike convert-to-split on a tab.
                    batch(connections, prefer='tabs')
                else:
                    for conn in connections:
                        manager.connect_to_host(conn)
                return True

            return False
        except Exception as exc:
            logger.error('Start page drop failed: %s', exc)
            return False

    def _open_dropped_local_terminal(self) -> bool:
        """Idle callback: open a local shell after a Start-page drop settles."""
        try:
            self.window.terminal_manager.show_local_terminal()
        except Exception as exc:
            logger.error('Start page local-terminal drop failed: %s', exc)
        return False

    # --- Brand mark ---

    def _build_brand_mark(self, size: int = 96):
        """The flat app icon above the search field.

        Rasterised from the bundled resource rather than the icon theme: this
        is a full-colour mark, not a symbolic icon, and the resource is present
        even when the app runs from a source checkout.
        """
        img = Gtk.Image()
        img.set_pixel_size(size)
        # Keep the search field in exactly the same first-frame position while
        # the decorative resource is decoded after paint.
        img.set_size_request(size, size)
        img.set_halign(Gtk.Align.CENTER)
        img.set_margin_bottom(20)
        # Decorative: the search field beside it carries the accessible name.
        img.set_accessible_role(Gtk.AccessibleRole.PRESENTATION)
        schedule = getattr(self.window, '_run_after_first_paint', None)
        if callable(schedule):
            schedule(lambda: self._load_brand_mark(img, size))
        else:
            self._load_brand_mark(img, size)
        return img

    @staticmethod
    def _load_brand_mark(img, size: int) -> bool:
        """Decode the decorative brand resource outside the first-frame path."""
        try:
            # Rasterise at 2x so the mark stays crisp on HiDPI displays.
            pixbuf = GdkPixbuf.Pixbuf.new_from_resource_at_scale(
                _BRAND_MARK_RESOURCE, size * 2, size * 2, True)
            img.set_from_paintable(Gdk.Texture.new_for_pixbuf(pixbuf))
        except Exception:
            logger.debug("Start page mark unavailable", exc_info=True)
            img.set_visible(False)
        return GLib.SOURCE_REMOVE

    # --- Main view ---

    def _build_minimal_view(self, current_shortcuts):
        """Compact start page: omnisearch anchored at the vertical midpoint
        (top half of a homogeneous split), lists in a scrollable bottom half so
        the search never drifts."""
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, homogeneous=True)
        outer.set_hexpand(True)
        outer.set_vexpand(True)
        # Reserve the overlay footer's band so content never drifts
        # into (or under) it as the window shrinks.
        outer.set_margin_bottom(72)

        search_clamp = Adw.Clamp()
        search_clamp.set_maximum_size(600)
        search_clamp.set_tightening_threshold(420)
        search_clamp.set_hexpand(True)
        search_clamp.set_margin_start(24)
        search_clamp.set_margin_end(24)
        search_clamp.set_margin_bottom(28)
        search_clamp.set_child(self.omni_home)

        # The mark rides directly above the search field; the pair stays pinned
        # to the bottom of the top half so the field keeps its midpoint anchor.
        head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        head.set_hexpand(True)
        head.set_vexpand(True)
        head.set_valign(Gtk.Align.END)
        head.append(self._build_brand_mark())
        head.append(search_clamp)
        outer.append(head)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        scrolled.set_can_focus(False)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        inner.set_halign(Gtk.Align.FILL)
        inner.set_hexpand(True)
        inner.set_valign(Gtk.Align.START)
        inner.set_margin_bottom(24)

        lists = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        lists.set_hexpand(True)
        self._pinned_tabs_button = Gtk.Button()
        self._pinned_tabs_button.set_halign(Gtk.Align.CENTER)
        self._pinned_tabs_button.add_css_class('pill')
        self._pinned_tabs_button.set_visible(False)
        self._pinned_tabs_button.connect(
            'clicked', lambda _b: self.window.open_held_pins())
        lists.append(self._pinned_tabs_button)
        lists.append(self._build_min_connection_list())
        self._pinned_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._pinned_box.set_hexpand(True)
        lists.append(self._pinned_box)
        self._populate_pinned_box()

        clamp = Adw.Clamp()
        clamp.set_maximum_size(720)
        clamp.set_tightening_threshold(600)
        clamp.set_hexpand(True)
        clamp.set_child(lists)
        inner.append(clamp)

        scrolled.set_child(inner)
        outer.append(scrolled)
        return outer

    def set_pinned_tab_count(self, count: int) -> None:
        """Offer the pinned tabs that wait behind the Start page, if any."""
        self._pinned_tabs_button.set_label(
            ngettext('Open {count} pinned tab', 'Open {count} pinned tabs', count)
            .format(count=count))
        self._pinned_tabs_button.set_visible(count > 0)

    # --- Shared row/section widgets ---

    @staticmethod
    def _connection_title(connection) -> str:
        """Sidebar-matching label: display name when set, else nickname."""
        display = getattr(connection, 'display_name', None)
        if isinstance(display, str) and display.strip():
            return display.strip()
        return str(getattr(connection, 'nickname', '') or '')

    def _min_row(self, title, subtitle, on_click, *, on_info=None):
        """A single Recent/Pinned row: title left, subtitle (mono) right.

        When ``on_info`` is set, an info button is placed at the end and opens
        that connection's dashboard without connecting.
        """
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        name = Gtk.Label(label=title or '', xalign=0)
        name.set_ellipsize(3)
        name.set_hexpand(True)
        line.append(name)
        if subtitle:
            addr = Gtk.Label(label=subtitle, xalign=1)
            addr.add_css_class('startpage-mono')
            addr.add_css_class('dim-label')
            addr.set_ellipsize(3)
            line.append(addr)

        connect_btn = Gtk.Button()
        connect_btn.set_child(line)
        connect_btn.add_css_class('startpage-recent-connect')
        connect_btn.add_css_class('flat')
        connect_btn.set_hexpand(True)
        connect_btn.set_can_focus(False)
        connect_btn.connect('clicked', on_click)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        row.add_css_class('startpage-recent-row')
        row.set_hexpand(True)
        row.append(connect_btn)

        if on_info is not None:
            info_icon = icon_utils.new_image_from_icon_name('info-outline-symbolic')
            info_icon.add_css_class('dim-label')
            info_btn = Gtk.Button()
            info_btn.set_child(info_icon)
            info_btn.add_css_class('flat')
            info_btn.add_css_class('circular')
            info_btn.add_css_class('dim-label')
            info_btn.set_valign(Gtk.Align.CENTER)
            info_btn.set_can_focus(False)
            info_btn.set_tooltip_text(_('Dashboard'))
            info_btn.connect('clicked', lambda *_a: on_info())
            row.append(info_btn)

        return row

    def _attach_pinned_context_menu(self, row, conn):
        """Right-click a pinned row for a single label-only "Unpin" action."""
        self._attach_row_context_menu(
            row, _('Unpin'), lambda: self.window._toggle_pin_connections([conn]))

    def _attach_recent_context_menu(self, row, conn):
        """Right-click a Recent row to drop just that host from the list."""
        self._attach_row_context_menu(
            row, _('Remove from Recent'), lambda: self._clear_recent([conn]))

    def _attach_row_context_menu(self, row, label, action):
        """Right-click ``row`` for a single label-only menu item running ``action``.

        A plain popover with a flat button (direct ``clicked`` callback) — no Gio
        action muxer, whose resolution is finicky for a detached popover."""
        gesture = Gtk.GestureClick()
        gesture.set_button(3)  # secondary (right) button
        gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

        def _on_pressed(_g, _n, x, y):
            pop = Gtk.Popover()
            pop.add_css_class('menu')
            pop.set_has_arrow(False)
            item = Gtk.Button()
            item.set_child(Gtk.Label(label=label, xalign=0))
            item.add_css_class('flat')

            def _do_action(_b):
                pop.popdown()
                # The action rebuilds the section (destroying this row +
                # popover), so let the popover finish closing first.
                GLib.idle_add(lambda: (action(), False)[1])

            item.connect('clicked', _do_action)
            pop.set_child(item)
            pop.set_parent(row)
            pop.connect('closed', lambda p: p.unparent())
            rect = Gdk.Rectangle()
            rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
            pop.set_pointing_to(rect)
            pop.popup()

        gesture.connect('pressed', _on_pressed)
        row.add_controller(gesture)

    def _clear_recent(self, connections):
        """Forget the last-used time of ``connections`` so they leave Recent."""
        client = getattr(self.window, 'client', None)
        if client is None:
            return
        for conn in connections:
            nickname = getattr(conn, 'nickname', None)
            if not nickname:
                continue
            try:
                # A ``None`` value removes the key from the stored metadata.
                client.update_connection_metadata(nickname, {'last_used': None})
            except Exception:
                logger.debug("Failed to clear last-used time", exc_info=True)
        self.refresh_recent()

    def _min_section(self, heading_text, rows, *, action=None):
        """A headed list of rows; ``action`` is an optional ``(label, callback)``
        shown as a small link at the right end of the heading."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        box.set_hexpand(True)
        heading = Gtk.Label(label=heading_text, xalign=0)
        heading.set_hexpand(True)
        if action is None:
            heading.add_css_class('startpage-recent-head')
            heading.set_margin_bottom(4)
            box.append(heading)
        else:
            action_label, action_callback = action
            head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            head.add_css_class('startpage-recent-head')
            head.set_margin_bottom(4)
            head.append(heading)
            action_btn = Gtk.Button(label=action_label)
            action_btn.add_css_class('flat')
            action_btn.add_css_class('startpage-recent-head-action')
            action_btn.set_valign(Gtk.Align.CENTER)
            action_btn.set_can_focus(False)
            action_btn.connect('clicked', lambda *_a: action_callback())
            head.append(action_btn)
            box.append(head)
        for row in rows:
            box.append(row)
        return box

    @staticmethod
    def _conn_target(conn):
        # Prefer the real hostname/IP; ``host`` is often just the config alias.
        host = getattr(conn, 'hostname', '') or getattr(conn, 'host', '')
        user = getattr(conn, 'username', '')
        return f"{user}@{host}" if user and host else host

    def _build_min_connection_list(self):
        self._recent_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._recent_box.set_hexpand(True)
        self._populate_recent_box()
        return self._recent_box

    def _populate_recent_box(self):
        """Fill Recent rows, or a subtle empty-state hint when there are none."""
        box = getattr(self, '_recent_box', None)
        if box is None:
            return
        WelcomePage._clear_box(box)

        previous = getattr(self, '_recent_request', None)
        if previous is not None:
            previous.cancel()
            self._recent_request = None

        if getattr(self, '_client_selection_pending', False):
            WelcomePage._append_recent_message(
                box,
                _('Loading recent connections…'),
            )
            return

        client = getattr(self, 'client', None)
        if client is None:
            WelcomePage._append_recent_message(
                box,
                WelcomePage._recent_read_error_message(),
                warning=True,
            )
            return

        bridge = getattr(self, 'client_bridge', None)
        if bridge is not None:
            self._recent_generation = getattr(self, '_recent_generation', 0) + 1
            generation = self._recent_generation
            WelcomePage._append_recent_message(
                box,
                _('Loading recent connections…'),
            )
            self._recent_request = bridge.submit(
                client.list_connections,
                on_success=lambda connections: self._finish_recent_read(
                    generation,
                    connections,
                ),
                on_error=lambda error: self._fail_recent_read(generation, error),
            )
            return

        # Read presentation data through the frontend-neutral client boundary.
        # Activation remains on the existing terminal path in this milestone.
        read_error = False
        try:
            connections = client.list_connections()
        except SshPilotError as error:
            # Do not render or log the public message/details here. The stable
            # code is sufficient correlation without backend or connection data.
            logger.warning(
                "Welcome connection listing failed with API error code=%s",
                error.code.value,
            )
            connections = []
            read_error = True
        WelcomePage._render_recent_connections(self, connections, read_error)

    def _finish_recent_read(self, generation, connections):
        if (
            getattr(self, '_closed', False)
            or generation != getattr(self, '_recent_generation', 0)
        ):
            return
        self._recent_request = None
        WelcomePage._render_recent_connections(self, connections, False)
        if getattr(self, '_event_refresh_follow_up', False):
            self._event_refresh_follow_up = False
            self.schedule_connection_refresh()

    def _fail_recent_read(self, generation, error):
        if (
            getattr(self, '_closed', False)
            or generation != getattr(self, '_recent_generation', 0)
        ):
            return
        self._recent_request = None
        self._event_refresh_follow_up = False
        if isinstance(error, SshPilotError):
            logger.warning(
                "Welcome daemon connection listing failed with API error code=%s",
                error.code.value,
            )
        else:
            logger.error(
                "Welcome daemon connection listing failed unexpectedly type=%s",
                type(error).__name__,
            )
        WelcomePage._render_recent_connections(self, [], True)

    @staticmethod
    def _clear_box(box):
        child = box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    @staticmethod
    def _append_recent_message(box, message, *, warning=False):
        empty = Gtk.Label(label=message)
        empty.add_css_class('dim-label')
        if warning:
            empty.add_css_class('warning')
        empty.set_wrap(True)
        empty.set_justify(Gtk.Justification.CENTER)
        empty.set_halign(Gtk.Align.CENTER)
        empty.set_hexpand(True)
        empty.set_margin_top(8)
        box.append(empty)

    def _render_recent_connections(self, connections, read_error):
        box = getattr(self, '_recent_box', None)
        if box is None or getattr(self, '_closed', False):
            return
        # Keep the snapshot so the privacy toggle can re-render the rows without
        # a fresh (asynchronous) read that would flash the loading placeholder.
        self._recent_snapshot = (list(connections), read_error)
        WelcomePage._clear_box(box)

        def _last_used(conn):
            try:
                return self.window.connection_manager.get_metadata(conn.nickname).get('last_used', 0) or 0
            except Exception:
                return 0

        # Only hosts that have been connected to belong under Recent.
        recent = [
            c for c in sorted(connections, key=_last_used, reverse=True)
            if _last_used(c) > 0
        ][:4]

        if not recent:
            message = (
                self._recent_read_error_message()
                if read_error
                else self._empty_recent_message(bool(connections))
            )
            WelcomePage._append_recent_message(
                box,
                message,
                warning=read_error,
            )
            return

        hide = hosts_hidden(getattr(self, 'window', None))
        rows = []
        for conn in recent:
            row = self._min_row(
                self._connection_title(conn),
                mask_host_display(conn.display_target, hide),
                lambda _b, c=conn: self._connect_connection_summary(c),
                on_info=self._dashboard_callback(conn),
            )
            self._attach_recent_context_menu(row, conn)
            rows.append(row)
        # Clear every host with a last-used time, not just the four shown, so
        # older ones do not move up into the emptied list.
        used = [c for c in connections if _last_used(c) > 0]
        box.append(self._min_section(
            _('Recent'),
            rows,
            action=(_('Clear'), lambda: self._clear_recent(used)),
        ))

    def apply_hide_hosts(self, hide: bool | None = None):
        """Re-render Recent/Pinned so host text follows the privacy toggle."""
        if getattr(self, '_closed', False):
            return
        self._populate_pinned_box()
        snapshot = getattr(self, '_recent_snapshot', None)
        if snapshot is None:
            # Nothing rendered yet (still loading or never read); the pending
            # render already reads the current state.
            return
        WelcomePage._render_recent_connections(self, *snapshot)

    def set_client(self, client, *, bridge=None):
        """Install the selected application client and refresh through it."""

        self.client = client
        self.client_bridge = bridge
        self._client_selection_pending = False
        self.refresh_recent()

    def schedule_connection_refresh(self):
        """Coalesce connection events into bounded asynchronous snapshots."""

        if getattr(self, '_closed', False):
            return
        if getattr(self, '_recent_request', None) is not None:
            self._event_refresh_follow_up = True
            return
        if getattr(self, '_event_refresh_source', None) is not None:
            return
        self._event_refresh_source = GLib.idle_add(
            self._run_scheduled_connection_refresh
        )

    def _run_scheduled_connection_refresh(self):
        self._event_refresh_source = None
        if getattr(self, '_closed', False):
            return False
        if getattr(self, '_recent_request', None) is not None:
            self._event_refresh_follow_up = True
            return False
        self._populate_recent_box()
        self._populate_pinned_box()
        return False

    def mark_connection_data_unavailable(self):
        """Stop trusting daemon-backed data after continuity is lost."""

        if getattr(self, '_closed', False):
            return
        source = getattr(self, '_event_refresh_source', None)
        self._event_refresh_source = None
        if source is not None:
            try:
                GLib.source_remove(source)
            except Exception:
                pass
        request = getattr(self, '_recent_request', None)
        self._recent_request = None
        if request is not None:
            request.cancel()
        self._recent_generation += 1
        self._event_refresh_follow_up = False
        WelcomePage._render_recent_connections(self, [], True)

    def close(self):
        """Suppress late worker delivery after the containing window closes."""

        self._closed = True
        self._recent_generation += 1
        source = getattr(self, "_event_refresh_source", None)
        self._event_refresh_source = None
        if source is not None:
            try:
                GLib.source_remove(source)
            except Exception:
                pass
        self._event_refresh_follow_up = False
        request = getattr(self, "_recent_request", None)
        self._recent_request = None
        if request is not None:
            request.cancel()

    def _connect_connection_summary(self, summary):
        """Resolve a clicked DTO only when entering the legacy terminal path."""

        connection = self.connection_manager.find_connection_by_nickname(summary.nickname)
        if connection is not None:
            self.window.terminal_manager.connect_to_host(connection)

    def _dashboard_callback(self, connection_or_summary):
        """The row's info-button callback, or None when there is nothing to show.

        The Dashboard gathers by running a read-only shell probe on the host,
        so it means something only for a protocol that can run remote commands
        -- the same gate the sidebar context menu uses.  A summary DTO carries
        its own ``protocol``, so this needs no lookup.
        """

        if Capability.REMOTE_COMMAND not in capabilities_for(connection_or_summary):
            return None
        return lambda c=connection_or_summary: self._open_connection_dashboard(c)

    def _open_connection_dashboard(self, connection_or_summary):
        """Open the Host Info / Dashboard tab for a start-page connection row."""

        nickname = getattr(connection_or_summary, 'nickname', None)
        connection = connection_or_summary
        if nickname:
            resolved = self.connection_manager.find_connection_by_nickname(nickname)
            if resolved is not None:
                connection = resolved
        if connection is None:
            return
        from .host_info_tab import open_host_info_tab
        from .machine_info_dialog import open_machine_info_tab

        if open_machine_info_tab(self.window, connection):
            return
        open_host_info_tab(self.window, connection)

    @staticmethod
    def _empty_recent_message(has_connection_rows: bool) -> str:
        """Subtle hint when Recent is empty; copy depends on sidebar hosts."""
        if has_connection_rows:
            return _(
                'Double click a host to connect or press + to create a new connection'
            )
        return _('Press + to create a new connection')

    @staticmethod
    def _recent_read_error_message() -> str:
        """Safe, non-blocking fallback when the API cannot load connections."""

        return _('Recent connections are temporarily unavailable')

    def _populate_pinned_box(self):
        """Fill the Pinned section (rows, styled like Recent) below the list."""
        box = getattr(self, '_pinned_box', None)
        if box is None:
            return
        child = box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

        conn_map = {c.nickname: c for c in self.connection_manager.connections}
        pinned = [
            conn_map[n]
            for n in (
                item.connection_id
                for item in self.window.connection_manager.metadata
                if item.values.get("pinned")
            )
            if n in conn_map
        ][:4]
        if pinned:
            hide = hosts_hidden(getattr(self, 'window', None))
            rows = []
            for conn in pinned:
                row = self._min_row(
                    self._connection_title(conn),
                    mask_host_display(self._conn_target(conn), hide),
                    lambda _b, c=conn: self.window.terminal_manager.connect_to_host(c),
                    on_info=self._dashboard_callback(conn),
                )
                self._attach_pinned_context_menu(row, conn)
                rows.append(row)
            box.append(self._min_section(_('Pinned'), rows))

    def _build_footer(self):
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        shortcuts_link = Gtk.Button(label=_('Keyboard shortcuts'))
        shortcuts_link.add_css_class('flat')
        shortcuts_link.add_css_class('dim-label')
        shortcuts_link.set_can_focus(False)
        shortcuts_link.set_tooltip_text(self._tooltip(_('Keyboard shortcuts'), 'shortcuts'))
        shortcuts_link.connect('clicked', lambda *_a: self.window.show_shortcuts_window())
        footer.append(shortcuts_link)
        sep = Gtk.Label(label='·')
        sep.add_css_class('dim-label')
        footer.append(sep)
        docs_link = Gtk.Button(label=_('Online documentation'))
        docs_link.add_css_class('flat')
        docs_link.add_css_class('dim-label')
        docs_link.set_can_focus(False)
        docs_link.set_tooltip_text(self._tooltip(_('Online documentation'), 'help'))
        docs_link.connect('clicked', lambda *_a: self.open_online_help())
        footer.append(docs_link)
        return footer

    def _tooltip(self, text, action_name=None):
        """Label plus the action's current keyboard shortcut, if one is set."""
        accel = self._get_action_accel_display(getattr(self, '_shortcuts', {}) or {}, action_name) if action_name else ''
        return f"{text}  ({accel})" if accel else text

    def _show_toast(self, message):
        try:
            self.window.add_toast(Adw.Toast.new(message))
        except Exception:
            pass

    # --- Pinned connections ---

    def refresh_pinned(self):
        """Rebuild the pinned section after a pin/unpin action."""
        self._populate_pinned_box()

    def refresh_recent(self):
        """Rebuild the Recent section after connections or last-used change."""
        self._populate_recent_box()

    def _on_connection_added(self, _manager, _connection):
        """Refresh empty-state / Recent when a host is added to the inventory."""
        self.refresh_recent()
        self.refresh_pinned()

    def _on_connection_updated(self, _manager, _connection):
        """Refresh Recent/Pinned when a connection is renamed or edited."""
        self.schedule_connection_refresh()

    def _on_connection_removed(self, _manager, connection):
        """Auto-unpin a connection when it is deleted from the inventory."""
        try:
            nickname = getattr(connection, 'nickname', None)
            if nickname and self.window.connection_manager.get_metadata(nickname).get("pinned"):
                self.window.client.update_connection_metadata(nickname, {"pinned": False})
                self.refresh_pinned()
        except Exception:
            pass
        self.refresh_recent()
        self.refresh_pinned()

    def show_sidebar_hint(self):
        """Show a hint about using the sidebar to manage connections"""
        toast = Adw.Toast.new(_('Use the sidebar to add and manage your SSH connections'))
        toast.set_timeout(3)
        if hasattr(self.window, 'add_toast'):
            self.window.add_toast(toast)
        else:
            overlay = self.window.get_child()
            if isinstance(overlay, Adw.ToastOverlay):
                overlay.add_toast(toast)

    def _get_safe_current_shortcuts(self):
        """Safely get current shortcuts including user customizations from the app.
        Returns a dict: { action_name: [accel, ...] }
        """
        shortcuts = {}
        try:
            app = self.window.get_application()
            if not app:
                return shortcuts

            if hasattr(app, 'get_registered_shortcut_defaults'):
                defaults = app.get_registered_shortcut_defaults()
                if isinstance(defaults, dict):
                    shortcuts.update(defaults)

            if hasattr(app, 'config') and app.config:
                for action_name in list(shortcuts.keys()):
                    try:
                        override = app.config.get_shortcut_override(action_name)
                        if override is not None:
                            if override:
                                shortcuts[action_name] = override
                            else:
                                shortcuts.pop(action_name, None)
                    except Exception:
                        continue
        except Exception:
            pass
        return shortcuts

    def _format_accelerator_display(self, accel: str) -> str:
        """Convert a GTK accelerator like '<primary><Shift>comma' to a
        platform-friendly display like '⌘+⇧+,' or 'Ctrl+Shift+,'.
        Robust against mixed case/order like '<shift><ctrl>u'.
        """
        if not accel:
            return ''
        import re
        mac = is_macos()
        primary = '⌘' if mac else 'Ctrl'
        shift_lbl = '⇧' if mac else 'Shift'
        alt_lbl = '⌥' if mac else 'Alt'

        s = accel.strip()
        tokens = [m.group(1).lower() for m in re.finditer(r'<([^>]+)>', s)]
        key = re.sub(r'<[^>]+>', '', s).strip()

        mods = set()
        for t in tokens:
            if t in ('primary', 'meta', 'cmd', 'command'):
                mods.add('primary')
            elif t in ('ctrl', 'control'):
                mods.add('primary')
            elif t == 'shift':
                mods.add('shift')
            elif t == 'alt':
                mods.add('alt')

        parts = []
        if 'primary' in mods:
            parts.append(primary)
        if 'shift' in mods:
            parts.append(shift_lbl)
        if 'alt' in mods:
            parts.append(alt_lbl)

        key_map = {
            'comma': ',',
            'slash': '/',
            'backslash': '\\',
            'period': '.',
            'space': 'Space',
        }
        key_disp = key_map.get(key.lower(), key)
        if len(key_disp) == 1:
            key_disp = key_disp.upper()
        if key_disp:
            parts.append(key_disp)

        disp = '+'.join(parts)
        disp = re.sub(r'<[^>]+>', '', disp)
        return disp

    def _get_action_accel_display(self, shortcuts: dict, action_name: str) -> str:
        """Get the first accelerator for an action and format it for display."""
        try:
            accels = shortcuts.get(action_name)
            if not accels:
                return ''
            accel = accels[0] if isinstance(accels, (list, tuple)) else accels
            return self._format_accelerator_display(accel)
        except Exception:
            return ''

    def open_online_help(self):
        """Open online help documentation"""
        logger.debug("open_online_help called")
        import webbrowser
        try:
            webbrowser.open('https://github.com/mfat/sshpilot/wiki')
            logger.debug("Successfully opened browser")
        except Exception as e:
            logger.error(f"Failed to open browser: {e}")
            try:
                dialog = Adw.MessageDialog(
                    transient_for=self.window,
                    modal=True,
                    heading=_("Online Help"),
                    body=_("Visit the SSH Pilot documentation at:\nhttps://github.com/mfat/sshpilot/wiki")
                )
                dialog.add_response("ok", _("OK"))
                dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
                dialog.set_default_response("ok")
                dialog.set_close_response("ok")
                dialog.present()
                logger.debug("Showed fallback help dialog")
            except Exception as e2:
                logger.error(f"Failed to show help dialog: {e2}", exc_info=True)
