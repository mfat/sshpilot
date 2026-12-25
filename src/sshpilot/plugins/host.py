"""Plugin host services: the event bus, UI extension surface, and the
bridges that turn internal application activity into stable plugin events.

This module is the engine behind the public ``PluginContext`` facades in
``api.py``. Plugins never import it directly — they receive scoped facades
(``ctx.events``, ``ctx.ui``) that delegate here. Keeping the machinery out of
``api.py`` lets the public surface stay small and stable.

Design notes that matter:

* **Timing.** Plugins are activated *before* the main window's UI exists
  (``MainWindow.__init__`` loads plugins, then ``setup_ui`` builds the
  widgets). So everything UI-facing is deferred: registrations are recorded
  and ``open_page``/``notify`` calls queue until :meth:`PluginHost.bind_window`
  wires the live window at the end of ``setup_ui``. ``activate(ctx)`` must
  therefore be registration-only; live UI/terminal/key work is valid only
  after the ``app_started`` event.
* **Decoupling.** Events carry frozen :class:`ConnectionInfo` / :class:`SessionInfo`
  snapshots built at emit time — the internal ``Connection`` object never
  enters a payload.
* **Solidity.** Event emit is synchronous and on the main thread; each plugin
  callback is wrapped so one misbehaving plugin cannot break dispatch, other
  plugins, or the app.
"""

from __future__ import annotations

import logging
from gettext import gettext as _
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from sshpilot.core.plugins import (
    ALL_EVENTS,
    ConnectionInfo,
    EventBus,
    Events,
    SessionInfo,
)

logger = logging.getLogger(__name__)

SEND_TERMINAL_TIMEOUT_SECONDS = 30.0

# Re-export core event contracts for compatibility.
__all__ = [
    "ALL_EVENTS",
    "ConnectionInfo",
    "EventBus",
    "Events",
    "PluginHost",
    "SessionInfo",
    "UiHost",
]


# Events / ConnectionInfo / SessionInfo / EventBus / ALL_EVENTS imported from core.


@dataclass
class _PageReg:
    full_id: str
    title: str
    icon_name: str
    factory: Callable[[], Any]
    plugin_id: str
    tab_page: Any = None  # cached Adw.TabPage once opened
    add_menu_item: bool = True            # whether to add a Tools-menu entry
    on_activate: Optional[Callable[[], None]] = None  # menu click handler (overrides open_page)
    # (connection action id, nickname) when a connection's menu item opened
    # the page: pages such as Docker's per-host tab are registered only by
    # that click, so a restored session reopens them through it.
    opened_via: Optional[Tuple[str, str]] = None


@dataclass
class _ViewReg:
    """A plugin-contributed view of the window (``ctx.ui.register_view``)."""
    full_id: str
    title: str
    icon_name: str
    factory: Callable[[], Any]  # returns a RailView
    plugin_id: str
    add_menu_item: bool = True


@dataclass
class _ConnActionReg:
    """A plugin-contributed item in the connection-list right-click menu."""
    full_id: str
    label: str
    icon_name: str
    callback: Callable[[str], None]  # called with the connection nickname
    plugin_id: str


class UiHost:
    """Hosts plugin-contributed UI. Registration is always safe; live calls
    (open_page/notify) queue until a window is bound."""

    def __init__(self) -> None:
        self._window = None
        self._pages: Dict[str, _PageReg] = {}
        self._views: Dict[str, _ViewReg] = {}
        self._pending_open: List[str] = []
        self._pending_toasts: List[Tuple[str, int]] = []
        # Plugin-contributed connection context-menu actions. The window reads
        # this when it builds a connection's right-click menu (rebuilt each
        # time), so actions registered at activate time appear without any
        # window-action plumbing.
        self._connection_actions: Dict[str, _ConnActionReg] = {}
        self._running_action: Optional[Tuple[str, str]] = None

    # --- registration (safe before or after bind) ---------------------
    def register_page(self, full_id: str, title: str, icon_name: str,
                      factory: Callable[[], Any], *, plugin_id: str,
                      add_menu_item: bool = True,
                      on_activate: Optional[Callable[[], None]] = None) -> None:
        if full_id in self._pages:
            logger.warning("Plugin page %r already registered; ignoring", full_id)
            return
        self._pages[full_id] = _PageReg(full_id, title, icon_name, factory, plugin_id,
                                        add_menu_item=add_menu_item, on_activate=on_activate)
        if self._window is not None:
            self._ensure_page_action(self._pages[full_id])
        # Registry changed → rebuild both dynamic menu sections from it.
        self._refresh_plugin_menu_sections()

    def register_view(self, full_id: str, title: str, icon_name: str,
                      factory: Callable[[], Any], *, plugin_id: str,
                      add_menu_item: bool = True) -> None:
        """Record a view of the window; its rail button appears once a
        window is bound (at once if one already is)."""
        if full_id in self._views or full_id in self._pages:
            logger.warning("Plugin view %r already registered; ignoring", full_id)
            return
        reg = _ViewReg(full_id, title, icon_name, factory, plugin_id,
                       add_menu_item=add_menu_item)
        self._views[full_id] = reg
        if self._window is not None:
            self._install_view(reg)
        self._refresh_plugin_menu_sections()

    def open_view(self, full_id: str) -> None:
        if full_id not in self._views:
            logger.warning("open_view for unknown view %r", full_id)
            return
        if self._window is None:
            self._pending_open.append(full_id)
            return
        self._open_view_now(full_id)

    def page_ids_for_plugin(self, plugin_id: str) -> List[str]:
        """Full ids of pages and views registered by ``plugin_id`` (empty if
        none / the plugin isn't active). Used by Preferences to offer an
        'open page' gear; ``open_page`` opens either."""
        ids = [fid for fid, reg in self._pages.items() if reg.plugin_id == plugin_id]
        ids += [fid for fid, reg in self._views.items() if reg.plugin_id == plugin_id]
        return ids

    def register_connection_action(self, action_id: str, label: str,
                                   icon_name: str, callback: Callable[[str], None],
                                   *, plugin_id: str) -> None:
        """Register an item for the connection-list right-click menu. ``callback``
        is called with the connection's nickname when chosen. Safe before or
        after bind — the menu is rebuilt on each right-click."""
        full_id = f"{plugin_id}:{action_id}"
        if full_id in self._connection_actions:
            logger.warning("Connection action %r already registered; ignoring", full_id)
            return
        self._connection_actions[full_id] = _ConnActionReg(
            full_id, label, icon_name, callback, plugin_id)

    def connection_actions(self) -> List[_ConnActionReg]:
        """All registered connection context-menu actions (window reads this)."""
        return list(self._connection_actions.values())

    def run_connection_action(self, full_id: str, nickname: str) -> bool:
        """Run a connection action for ``nickname``; False if not registered."""
        reg = self._connection_actions.get(full_id)
        if reg is None:
            return False
        previous = self._running_action
        self._running_action = (full_id, nickname)
        try:
            reg.callback(nickname)
        finally:
            self._running_action = previous
        return True

    # --- sessions -----------------------------------------------------
    def session_entry_for_page(self, page) -> Optional[Dict[str, str]]:
        """How to reopen the plugin page shown in ``page``, or None."""
        for reg in self._pages.values():
            if reg.tab_page is page:
                entry = {'page_id': reg.full_id}
                if reg.opened_via is not None:
                    entry['action'], entry['nickname'] = reg.opened_via
                return entry
        return None

    def restore_page(self, entry: Dict[str, Any]) -> bool:
        """Reopen a page saved by :meth:`session_entry_for_page`."""
        action = entry.get('action')
        nickname = entry.get('nickname')
        if action and nickname is not None:
            if self.run_connection_action(action, nickname):
                return True
        page_id = entry.get('page_id')
        reg = self._pages.get(page_id) if page_id else None
        if reg is None or reg.on_activate is not None:
            return False
        self.open_page(page_id)
        return True

    def remove_plugin_actions(self, plugin_id: str) -> None:
        """Drop every connection action a plugin registered (used on deactivate)."""
        for full_id in [fid for fid, reg in self._connection_actions.items()
                        if reg.plugin_id == plugin_id]:
            self._connection_actions.pop(full_id, None)

    def remove_plugin_pages(self, plugin_id: str) -> None:
        """Drop every page a plugin registered (used on deactivate): close its
        open tab, remove its window action, and forget the registration.
        Best-effort — a failure on one page never blocks the others."""
        for full_id in [fid for fid, reg in self._pages.items()
                        if reg.plugin_id == plugin_id]:
            reg = self._pages.pop(full_id, None)
            if reg is None:
                continue
            try:
                self._pending_open.remove(full_id)
            except ValueError:
                pass
            window = self._window
            if window is None:
                continue
            # Close the tab if it's still attached. Skip during shutdown: the
            # window is being destroyed anyway, and AdwTabView.close_page
            # snapshots the closing page to a texture for its close animation —
            # against an already-unrealized surface that raises Gsk-CRITICAL
            # (gsk_renderer_render_texture: renderer is NULL).
            if reg.tab_page is not None and not getattr(window, '_is_quitting', False):
                try:
                    if reg.tab_page in list(window.tab_view.get_pages()):
                        window.tab_view.close_page(reg.tab_page)
                except Exception:
                    logger.exception("Failed to close plugin page %r", full_id)
                reg.tab_page = None
            # Remove the menu action so it can't be re-invoked.
            try:
                from gi.repository import Gio  # noqa: F401
                action_name = self._action_name(reg)
                if window.lookup_action(action_name) is not None:
                    window.remove_action(action_name)
            except Exception:
                logger.exception("Failed to remove action for page %r", full_id)
        for full_id in [fid for fid, reg in self._views.items()
                        if reg.plugin_id == plugin_id]:
            reg = self._views.pop(full_id, None)
            try:
                self._pending_open.remove(full_id)
            except ValueError:
                pass
            window = self._window
            if reg is None or window is None:
                continue
            try:
                remove = getattr(window, 'remove_rail_view', None)
                if callable(remove) and not getattr(window, '_is_quitting', False):
                    remove(full_id)
            except Exception:
                logger.exception("Failed to remove plugin view %r", full_id)
            try:
                action_name = self._action_name(reg)
                if window.lookup_action(action_name) is not None:
                    window.remove_action(action_name)
            except Exception:
                logger.exception("Failed to remove action for view %r", full_id)
        # Registry changed → rebuild both dynamic menu sections from it.
        self._refresh_plugin_menu_sections()

    # --- live calls ---------------------------------------------------
    def open_page(self, full_id: str) -> None:
        if full_id in self._views:
            self.open_view(full_id)
            return
        if full_id not in self._pages:
            logger.warning("open_page for unknown page %r", full_id)
            return
        if self._window is None:
            self._pending_open.append(full_id)
            return
        self._open_now(full_id)

    def notify(self, message: str, timeout: int = 3) -> None:
        if self._window is None:
            self._pending_toasts.append((message, timeout))
            return
        self._show_toast(message, timeout)

    # --- binding ------------------------------------------------------
    def bind_window(self, window) -> None:
        self._window = window
        for reg in self._pages.values():
            self._ensure_page_action(reg)
        for view in self._views.values():
            self._install_view(view)
        # Registry is the source of truth: rebuild the dynamic menu sections
        # for this window (and any macOS native section) from it.
        self._refresh_plugin_menu_sections()
        for message, timeout in self._pending_toasts:
            self._show_toast(message, timeout)
        self._pending_toasts.clear()
        for full_id in self._pending_open:
            if full_id in self._views:
                self._open_view_now(full_id)
            elif full_id in self._pages:
                self._open_now(full_id)
        self._pending_open.clear()

    # --- internals ----------------------------------------------------
    def _show_toast(self, message: str, timeout: int) -> None:
        try:
            from gi.repository import Adw
            toast = Adw.Toast.new(str(message))
            # Plugin messages carry command output ("<none>", "a && b"):
            # plain text, not Pango markup (use-markup is libadwaita 1.4+).
            if hasattr(toast, "set_use_markup"):
                toast.set_use_markup(False)
            try:
                toast.set_timeout(int(timeout))
            except Exception:
                pass
            self._window.toast_overlay.add_toast(toast)
        except Exception:
            logger.exception("Failed to show plugin toast")

    def _action_name(self, reg) -> str:
        safe = reg.full_id.replace(":", "-").replace(".", "-")
        kind = "view" if isinstance(reg, _ViewReg) else "page"
        return f"plugin-{kind}-{safe}"

    def _install_view(self, reg: _ViewReg) -> None:
        """Put a view's button on the rail and its Tools-menu action on the
        window. Plugin code runs only when the view is first shown."""
        window = self._window
        if window is None:
            return
        try:
            # The window owns the rail; this module stays free of GTK views
            # (the daemon imports it, see tests/core/test_dependency_boundary).
            add = getattr(window, "add_rail_view", None)

            def build(reg=reg):
                return reg.factory()

            if callable(add):
                add(reg.full_id, reg.title, reg.icon_name, build,
                    plugin_id=reg.plugin_id)
        except Exception:
            logger.exception("Failed to add plugin view %r to the rail", reg.full_id)
        if not reg.add_menu_item:
            return
        try:
            from gi.repository import Gio
            action_name = self._action_name(reg)
            if window.lookup_action(action_name) is None:
                action = Gio.SimpleAction.new(action_name, None)
                action.connect("activate",
                               lambda *_a, fid=reg.full_id: self.open_view(fid))
                window.add_action(action)
        except Exception:
            logger.exception("Failed to install menu item for view %r", reg.full_id)

    def _open_view_now(self, full_id: str) -> None:
        try:
            opener = getattr(self._window, "open_rail_view", None)
            if callable(opener):
                opener(full_id)
        except Exception:
            logger.exception("Failed to open plugin view %r", full_id)

    def _ensure_page_action(self, reg: _PageReg) -> None:
        """Ensure the window-owned ``win.plugin-page-...`` action exists.

        Idempotent: the action is created once per window and kept window-owned
        (no duplicate app-scope actions). Menu entries are not touched here —
        they are rebuilt from the registry by :meth:`_refresh_plugin_menu_sections`.
        """
        window = self._window
        if window is None:
            return
        if not reg.add_menu_item:
            return  # page is opened directly (e.g. per-host tabs), no menu entry
        try:
            from gi.repository import Gio
            action_name = self._action_name(reg)

            def _activate(*_a, reg=reg):
                if reg.on_activate is not None:
                    reg.on_activate()
                else:
                    self.open_page(reg.full_id)

            if window.lookup_action(action_name) is None:
                action = Gio.SimpleAction.new(action_name, None)
                action.connect("activate", _activate)
                window.add_action(action)
        except Exception:
            logger.exception("Failed to install menu item for page %r", reg.full_id)

    def _refresh_plugin_menu_sections(self) -> None:
        """Rebuild the dynamic plugin menu sections from the page registry.

        ``self._pages`` is the source of truth for active pages; both the
        in-window hamburger section and (on macOS) the app-owned native Tools
        section are cleared and repopulated so a deactivated/re-enabled plugin
        can never leave a stale entry behind or duplicate itself.
        """
        active_pages = [
            reg for reg in self._pages.values() if reg.add_menu_item
        ] + [
            reg for reg in self._views.values() if reg.add_menu_item
        ]

        window = self._window
        if window is not None:
            section = getattr(window, "_plugins_menu_section", None)
            if section is not None:
                section.remove_all()
                for reg in active_pages:
                    section.append(reg.title, f"win.{self._action_name(reg)}")

        app = None
        if window is not None:
            try:
                app = window.get_application()
            except Exception:
                pass
        macos_section = getattr(app, "_macos_plugins_menu_section", None)
        if macos_section is not None:
            macos_section.remove_all()
            for reg in active_pages:
                macos_section.append(reg.title, f"win.{self._action_name(reg)}")

    def _open_now(self, full_id: str) -> None:
        reg = self._pages[full_id]
        # Pages registered with on_activate are opened indirectly (e.g. Docker
        # Console's Tools-menu entry redirects to a per-host tab). Match the
        # menu handler so open_page / Preferences gear behave the same way.
        if reg.on_activate is not None:
            reg.on_activate()
            return
        window = self._window
        # Re-focus an already-open page if its tab is still attached.
        if reg.tab_page is not None:
            try:
                pages = window.tab_view.get_pages()
                if reg.tab_page in list(pages):
                    if reg.opened_via is None:
                        reg.opened_via = self._running_action
                    window.tab_view.set_selected_page(reg.tab_page)
                    if hasattr(window, "show_tab_view"):
                        window.show_tab_view()
                    return
            except Exception:
                pass
            reg.tab_page = None
        # Build the widget (plugin code — isolate failures).
        try:
            widget = reg.factory()
        except Exception:
            logger.exception("Plugin page factory for %r failed", full_id)
            self._show_toast(
                _("Failed to open {title}").format(title=reg.title), 3
            )
            return
        if widget is None:
            logger.error("Plugin page factory for %r returned None", full_id)
            self._show_toast(
                _("Failed to open {title}").format(title=reg.title), 3
            )
            return
        try:
            if hasattr(window, "show_tab_view"):
                window.show_tab_view()
            page = window.tab_view.append(widget)
            page.set_title(reg.title)
            try:
                from sshpilot import icon_utils
                page.set_icon(icon_utils.new_gicon_from_icon_name(reg.icon_name))
            except Exception:
                pass
            window.tab_view.set_selected_page(page)
            reg.tab_page = page
            reg.opened_via = self._running_action
        except Exception:
            logger.exception("Failed to open plugin page %r", full_id)
            self._show_toast(
                _("Failed to open {title}").format(title=reg.title), 3
            )

    def open_web_tab(self, url: str, title: str) -> bool:
        """Show ``url`` in an embedded WebKit tab, or in the system default
        browser when WebKit (or the window) is unavailable. Returns False only
        when nothing could be opened. Backs ``ctx.ui.open_web_tab``."""
        from ..web_tab import WebTab, open_url_in_browser, webkit_available

        window = self._window
        if window is None or not webkit_available():
            return open_url_in_browser(url)
        try:
            widget = WebTab(url)
            if hasattr(window, "show_tab_view"):
                window.show_tab_view()
            page = window.tab_view.append(widget)
            page.set_title(title)
            try:
                from sshpilot import icon_utils
                page.set_icon(
                    icon_utils.new_gicon_from_icon_name("web-browser-symbolic"))
            except Exception:
                pass
            window.tab_view.set_selected_page(page)
            return True
        except Exception:
            logger.exception("Failed to open web tab for %s", url)
            return open_url_in_browser(url)


class PluginHost:
    """Owns the event bus and UI host, bridges internal signals to events,
    and exposes the live services (open connection, generate key, run on UI
    thread). Created once per process and bound to the first window."""

    def __init__(self, *, connection_manager) -> None:
        self.events = EventBus()
        self.ui = UiHost()
        self._cm = connection_manager
        self._window = None
        self._cm_handlers: List[int] = []
        # id(terminal) -> SessionInfo; also the reconnect-dedupe set.
        self._terminal_sessions: Dict[int, SessionInfo] = {}
        # session_id (str) -> weakref to the live terminal widget for
        # presentation/event compatibility. Plugin session operations use the
        # daemon client below, not this bookkeeping.
        self._terminal_widgets: Dict[str, Any] = {}
        # Attachment handles are daemon resources, not a session registry.
        self._plugin_attachments: Dict[str, Any] = {}
        # app_started is the documented "now you may use the backend" signal,
        # so it is held until daemon client selection resolves. The window
        # presents before that async selection completes, so emitting on
        # present() would hand plugins a context whose daemon-backed calls all
        # raise. See notify_backend_settled().
        self._app_started_requested = False
        self._app_started_emitted = False
        self._backend_settled = False
        # User plugins activated before the client exists. Each entry is
        # (plugin_id, callback) and runs once, just before app_started, when
        # daemon_client() can answer. See defer_until_backend().
        self._backend_deferred: List[Tuple[str, Callable[[], None]]] = []

    # --- binding ------------------------------------------------------
    def bind_window(self, window) -> None:
        if self._window is not None:
            return  # idempotent; first window wins (activate runs once/process)
        self._window = window
        self.ui.bind_window(window)
        self._connect_cm_signals()

    def daemon_client(self) -> Optional[Any]:
        """The live daemon ``SshPilotClient`` once the main window is bound, or
        None before the window/client exist.

        Read-only observation facades (e.g. ``ctx.identities``) use this to
        reach daemon-owned state through the typed API; they never fall back
        to a frontend process route.
        """
        window = self._window
        if window is None:
            return None
        return getattr(window, "client", None)

    def _connect_cm_signals(self) -> None:
        cm = self._cm
        # ConnectionManager overrides connect() (it's the async per-connection
        # connect), so subscribe to its GObject signals via connect_after, the
        # same way the window does.
        if cm is None or not hasattr(cm, "connect_after"):
            return
        try:
            self._cm_handlers = [
                cm.connect_after("connection-added", self._on_cm_added),
                cm.connect_after("connection-updated", self._on_cm_updated),
                cm.connect_after("connection-removed", self._on_cm_removed),
            ]
        except Exception:
            logger.exception("Failed to connect connection-manager signals")

    # --- connection event bridges (main thread) -----------------------
    def _on_cm_added(self, _cm, conn) -> None:
        self.events.emit(Events.CONNECTION_CREATED, ConnectionInfo.from_connection(conn))

    def _on_cm_updated(self, _cm, conn) -> None:
        self.events.emit(Events.CONNECTION_UPDATED, ConnectionInfo.from_connection(conn))

    def _on_cm_removed(self, _cm, conn) -> None:
        self.events.emit(Events.CONNECTION_DELETED, ConnectionInfo.from_connection(conn))

    # --- session event dispatch (called from terminal_manager) --------
    @staticmethod
    def _daemon_session_id(terminal) -> Optional[str]:
        """Return the daemon session identity carried by a terminal tab."""
        tab_state = getattr(terminal, "daemon_tab_state", None)
        if tab_state is None:
            tab_state = getattr(terminal, "_daemon_tab_state", None)
        if tab_state is None:
            controller = getattr(terminal, "_daemon_controller", None)
            tab_state = getattr(controller, "tab_state", None)
        session_id = getattr(tab_state, "session_id", None)
        return str(session_id) if session_id is not None else None

    def dispatch_session_opened(self, terminal) -> None:
        key = id(terminal)
        if key in self._terminal_sessions:
            return  # reconnect of an already-tracked terminal; not a new session
        session_id = self._daemon_session_id(terminal)
        if session_id is None:
            logger.debug("Ignoring session_opened without a daemon session id")
            return
        info = SessionInfo(
            ConnectionInfo.from_connection(getattr(terminal, "connection", None)),
            session_id,
        )
        self._terminal_sessions[key] = info
        import weakref
        try:
            self._terminal_widgets[session_id] = weakref.ref(terminal)
        except TypeError:
            self._terminal_widgets[session_id] = lambda t=terminal: t
        self.events.emit(Events.SESSION_OPENED, info)

    def dispatch_session_closed(self, terminal) -> None:
        key = id(terminal)
        info = self._terminal_sessions.pop(key, None)
        if info is None:
            session_id = self._daemon_session_id(terminal)
            if session_id is None:
                logger.debug("Ignoring session_closed without a daemon session id")
                return
            info = SessionInfo(
                ConnectionInfo.from_connection(getattr(terminal, "connection", None)),
                session_id,
            )
        self._terminal_widgets.pop(info.session_id, None)
        self.events.emit(Events.SESSION_CLOSED, info)

    # --- app lifecycle (called from main.py) --------------------------
    def dispatch_app_started(self) -> None:
        """Record that the window is up; emit once the backend has settled.

        Both conditions must hold before ``app_started`` fires, and they can
        complete in either order: the daemon client may already be selected
        when the first window is built, or selection may finish seconds after
        the window is presented."""
        self._app_started_requested = True
        self._emit_app_started_if_ready()

    def notify_backend_settled(self) -> None:
        """Daemon client selection has resolved — attached or unavailable.

        Called by the window from both outcomes. A failed selection still
        settles: plugins must get ``app_started`` so they can run, and their
        daemon-backed calls then raise honestly instead of never firing."""
        if self._backend_settled:
            return
        self._backend_settled = True
        self._emit_app_started_if_ready()

    def defer_until_backend(self, callback: Callable[[], None], *,
                            plugin_id: str = "") -> None:
        """Run ``callback`` once, immediately before ``app_started``.

        Plugin ``activate()`` runs while the daemon client is still being
        selected, so a settings read raises ``BackendUnavailable`` and used
        to abandon the plugin (issue #1342: health, inventory-import,
        tailscale). The loader hands that activation back here. Both startup
        orders are safe: selection can resolve before the window is bound,
        and ``daemon_client()`` stays None until then, so the callback waits
        for the emit — the first moment the window and the client both exist.
        Subscribers registered by the callback still receive ``app_started``.
        """
        item = (plugin_id, callback)
        if self._app_started_emitted:
            self._run_one_deferred(item)
            return
        self._backend_deferred.append(item)

    def _run_backend_deferred(self) -> None:
        pending = self._backend_deferred
        self._backend_deferred = []
        if not pending:
            return
        if self.daemon_client() is None:
            for plugin_id, _callback in pending:
                logger.warning(
                    "Daemon backend unavailable; user plugin %r was not loaded",
                    plugin_id or "?",
                )
            return
        for item in pending:
            self._run_one_deferred(item)
        self._refresh_plugins_preferences()

    def _run_one_deferred(self, item: Tuple[str, Callable[[], None]]) -> None:
        plugin_id, callback = item
        if self.daemon_client() is None:
            # app_started is firing (or already fired) and there is still no
            # client. Waiting any longer would never finish.
            logger.warning(
                "Daemon backend unavailable; user plugin %r was not loaded",
                plugin_id or "?",
            )
            return
        try:
            callback()
        except Exception:
            logger.exception(
                "Deferred plugin activation failed for %r", plugin_id or "?")

    def _refresh_plugins_preferences(self) -> None:
        """Rebuild the Plugins page if it was filled in before activation finished.

        Preferences can be preloaded while client selection is still in
        flight. It decides Active/Inactive from ``loaded_plugins``, which the
        deferred callbacks append to, so a page built in that window would
        keep saying Inactive after the plugin actually loaded."""
        window = self._window
        if window is None:
            return
        prefs = getattr(window, "_preferences_window", None)
        rebuild = getattr(prefs, "_rebuild_plugins_page", None)
        if not callable(rebuild):
            return
        try:
            rebuild()
        except Exception:
            logger.exception("Failed to refresh the Plugins preferences page")

    def _emit_app_started_if_ready(self) -> None:
        if self._app_started_emitted:
            return
        if not (self._app_started_requested and self._backend_settled):
            return
        # Set this before the deferred activations so a callback that
        # re-enters cannot emit twice or run the queue twice. Subscriptions
        # made inside those callbacks still observe the emit below.
        self._app_started_emitted = True
        self._run_backend_deferred()
        self.events.emit(Events.APP_STARTED, None)

    def dispatch_app_shutdown(self) -> None:
        self.events.emit(Events.APP_SHUTDOWN, None)

    # --- live services exposed via PluginContext ----------------------
    def open_connection(self, nickname: str) -> bool:
        if self._window is None:
            logger.warning("open_connection(%r) before window is ready", nickname)
            return False
        try:
            conn = self._cm.find_connection_by_nickname(nickname)
        except Exception:
            conn = None
        if conn is None:
            self.ui.notify(
                _("No connection named {nickname!r}").format(nickname=nickname)
            )
            return False
        try:
            self._window.terminal_manager.connect_to_host(conn)
            return True
        except Exception:
            logger.exception("open_connection(%r) failed", nickname)
            return False

    def open_split_view(self, targets, title: Optional[str] = None) -> bool:
        """One split view with a pane per target (nickname or unsaved data)."""
        window = self._window
        if window is None:
            logger.warning("open_split_view before window is ready")
            return False
        opener = getattr(window, "open_split_view_targets", None)
        if not callable(opener):
            return False
        try:
            return bool(opener(list(targets or ()), title))
        except Exception:
            logger.exception("open_split_view failed")
            return False

    def open_files(self, nickname: str) -> bool:
        """The file manager on a saved connection, as Manage Files opens it."""
        window = self._window
        if window is None:
            logger.warning("open_files(%r) before window is ready", nickname)
            return False
        opener = getattr(window, "open_files_for_nickname", None)
        if not callable(opener):
            return False
        try:
            return bool(opener(nickname))
        except Exception:
            logger.exception("open_files(%r) failed", nickname)
            return False

    def open_unsaved_connection(self, data: Dict[str, Any], *, files: bool = False) -> bool:
        """Open a terminal (or with *files* the file manager) on a target
        that is never saved: the same unsaved ("transient") path as
        ``ssh user@host`` typed into the search box. The daemon registers it
        without writing anything, so it is in no list. Returns False if the
        window isn't ready or the data has no host; the daemon's own refusal
        is shown to the user."""
        window = self._window
        if window is None:
            logger.warning("open_unsaved_connection before window is ready")
            return False
        values = dict(data or {})
        if not str(values.get("hostname") or values.get("host") or "").strip():
            return False
        opener = getattr(window, "open_unsaved_connection_data", None)
        if not callable(opener):
            return False
        try:
            return bool(opener(values, files=files) if files else opener(values))
        except Exception:
            logger.exception("open_unsaved_connection(%r) failed",
                             values.get("nickname"))
            return False

    def open_command_terminal(self, nickname: str, remote_command: str,
                              *, title: Optional[str] = None,
                              pty_prompt: Optional[str] = None,
                              pty_response: Optional[str] = None) -> bool:
        if self._window is None:
            logger.warning("open_command_terminal(%r) before window is ready", nickname)
            return False
        if not remote_command or not str(remote_command).strip():
            return False
        try:
            conn = self._cm.find_connection_by_nickname(nickname)
        except Exception:
            conn = None
        if conn is None:
            self.ui.notify(
                _("No connection named {nickname!r}").format(nickname=nickname)
            )
            return False
        try:
            # The daemon terminal route re-resolves the latest connection
            # snapshot and only needs the durable connection identity; the
            # frozen ConnectionSummary DTO is passed straight through (same as
            # open_connection). The one-off command runs in its own tab via
            # force_new=True and the remote_command argument — no local SSH
            # clone/state mutation (those legacy fields no longer exist on the
            # presentation DTO and were never used by the daemon route).
            self._window.terminal_manager.connect_to_host(
                conn, force_new=True,
                remote_command=str(remote_command), tab_title=title,
                force_tty=True,  # a command in a terminal tab always wants a PTY
                pty_prompt=pty_prompt, pty_response=pty_response,
            )
            return True
        except Exception:
            logger.exception("open_command_terminal(%r) failed", nickname)
            return False

    def open_local_command_terminal(self, command: str, *,
                                    title: Optional[str] = None,
                                    pty_prompt: Optional[str] = None,
                                    pty_response: Optional[str] = None) -> bool:
        if self._window is None:
            logger.warning("open_local_command_terminal before window is ready")
            return False
        if not command or not str(command).strip():
            return False
        try:
            return bool(self._window.terminal_manager.show_local_terminal(
                title=title or "Local Command",
                command=str(command),
                pty_prompt=pty_prompt,
                pty_response=pty_response,
            ))
        except Exception:
            logger.exception("open_local_command_terminal failed")
            return False

    # --- connection groups -------------------------------------------
    def ensure_group(self, name: str, color: Optional[str] = None) -> Optional[str]:
        """Find-or-create a connection group by display name; return its id.

        Idempotent: re-provisioning the same workspace reuses the existing
        group instead of erroring on a duplicate name. None if no window."""
        window = self._window
        gm = getattr(window, "group_manager", None) if window is not None else None
        if gm is None:
            logger.warning("ensure_group(%r) before window is ready", name)
            return None
        try:
            target = str(name).strip().lower()
            for g in gm.get_all_groups():
                if str(g.get("name", "")).strip().lower() == target:
                    return g.get("id")
            return gm.create_group(name, color=color)
        except Exception:
            logger.exception("ensure_group(%r) failed", name)
            return None

    def add_connection_to_group(self, nickname: str, group_id: str,
                                rebuild: bool = True) -> bool:
        """Move a connection (by nickname) into a group. Returns False if no
        window or the group does not exist (guarding the move's silent
        drop-to-root)."""
        window = self._window
        gm = getattr(window, "group_manager", None) if window is not None else None
        if gm is None or group_id not in getattr(gm, "groups", {}):
            return False
        try:
            gm.move_connection(nickname, group_id)
        except Exception:
            logger.exception("add_connection_to_group(%r, %r) failed",
                             nickname, group_id)
            return False
        if rebuild:
            self.rebuild_sidebar()
        return True

    def rebuild_sidebar(self) -> None:
        window = self._window
        if window is None or not hasattr(window, "rebuild_connection_list"):
            return
        # run_on_ui_thread runs inline on the main thread (group ops happen
        # there) and marshals from a worker; also works under the test stub.
        self.run_on_ui_thread(window.rebuild_connection_list)

    def generate_key(self, name: str, **kwargs) -> Optional[str]:
        """Generate an SSH key via the app's KeyManager. Returns the private
        key path, or None on failure. Valid after app_started."""
        window = self._window
        km = getattr(window, "key_manager", None) if window is not None else None
        if km is None:
            logger.warning("generate_key(%r) before key manager is ready", name)
            return None
        try:
            key = km.generate_key(name, **kwargs)
        except Exception:
            logger.exception("generate_key(%r) failed", name)
            return None
        if key is None:
            return None
        path = getattr(key, "private_path", None) or getattr(key, "path", None)
        return str(path) if path else None

    # --- keys ---------------------------------------------------------
    def list_keys(self) -> List[Dict[str, str]]:
        """Public+private paths of keys known to the app's KeyManager."""
        window = self._window
        km = getattr(window, "key_manager", None) if window is not None else None
        if km is None:
            return []
        try:
            keys = km.discover_keys()
        except Exception:
            logger.exception("list_keys failed")
            return []
        out: List[Dict[str, str]] = []
        for k in keys or []:
            priv = getattr(k, "private_path", None) or getattr(k, "path", None)
            if not priv:
                continue
            pub = getattr(k, "public_path", None) or f"{priv}.pub"
            out.append({"private_path": str(priv), "public_path": str(pub)})
        return out

    def delete_key(self, private_path: str) -> bool:
        """Delete a daemon-discovered key matching the legacy path argument."""
        window = self._window
        km = getattr(window, "key_manager", None) if window is not None else None
        if km is None or not private_path:
            return False
        try:
            keys = km.discover_keys()
            key = next(
                (
                    item
                    for item in keys or []
                    if str(getattr(item, "private_path", "")) == str(private_path)
                ),
                None,
            )
            return bool(key is not None and km.delete_key(key))
        except Exception:
            logger.exception("delete_key failed")
            return False

    # --- terminals / sessions -----------------------------------------
    def list_sessions(self) -> List[SessionInfo]:
        """Project the daemon's authoritative session snapshot."""
        client = self.daemon_client()
        if client is None:
            return []
        connections = {item.id: item for item in client.list_connections()}
        result = []
        for session in client.list_sessions():
            connection = connections.get(session.connection_id)
            if connection is None:
                continue
            result.append(
                SessionInfo(
                    ConnectionInfo(
                        nickname=connection.nickname,
                        host=connection.hostname or connection.host,
                        username=connection.username,
                        protocol=connection.protocol,
                        port=connection.port,
                    ),
                    str(session.id),
                )
            )
        return result

    def _attachment_for(self, session_id: str, *, request_input: bool):
        client = self.daemon_client()
        if client is None:
            return None
        cached = self._plugin_attachments.get(str(session_id))
        if cached is not None:
            if not request_input or cached.attachment.input_owner:
                return cached
            # A read-only attachment cannot be upgraded in place. Ask the
            # daemon for an input-owner attachment through its normal rules.
            self._plugin_attachments.pop(str(session_id), None)
        from sshpilot.api.models.sessions import AttachSessionRequest

        attached = client.attach_session(
            AttachSessionRequest(
                session_id=str(session_id),
                request_input=request_input,
                want_terminal_output=False,
            )
        )
        self._plugin_attachments[str(session_id)] = attached
        return attached

    def read_terminal(self, session_id: str,
                      max_chars: Optional[int] = None) -> Optional[str]:
        """Read daemon terminal replay as a bounded text projection."""
        client = self.daemon_client()
        attached = self._attachment_for(session_id, request_input=False)
        if client is None or attached is None:
            return None
        from sshpilot.api.models.terminal import ReplayRequest
        import threading

        chunks = []
        done = threading.Event()

        def receive(output):
            if output.replay:
                chunks.append(output.data)
            if output.eof:
                done.set()

        try:
            subscription = client.subscribe_terminal(session_id, receive)
            try:
                client.replay_terminal(
                    ReplayRequest(
                        session_id=str(session_id),
                        attachment_id=attached.attachment.id,
                        max_bytes=16 * 1024 * 1024,
                    )
                )
                done.wait(2.0)
            finally:
                subscription.close()
            text = b"".join(chunks).decode("utf-8", "replace")
            return text[-max_chars:] if max_chars is not None else text
        except Exception:
            logger.exception("read_terminal failed")
        return None

    def send_terminal(self, session_id: str, text: str) -> bool:
        """Send input through the daemon terminal ownership mechanism."""
        client = self.daemon_client()
        attached = self._attachment_for(session_id, request_input=True)
        if client is None or attached is None or text is None:
            return False
        try:
            from sshpilot.api.models.terminal import TerminalInput
            from sshpilot.api.transport.terminal_frames import (
                MAX_TERMINAL_PAYLOAD_SIZE,
            )

            data = text.encode("utf-8")
            if len(data) > MAX_TERMINAL_PAYLOAD_SIZE:
                import time

                from sshpilot.api.terminal_input import send_paced_terminal_input

                deadline = time.monotonic() + SEND_TERMINAL_TIMEOUT_SECONDS
                sent = send_paced_terminal_input(
                    client,
                    str(session_id),
                    attached.attachment.id,
                    data,
                    should_stop=lambda: time.monotonic() > deadline,
                )
                return sent == len(data)
            client.send_terminal_input(
                TerminalInput(
                    session_id=str(session_id),
                    attachment_id=attached.attachment.id,
                    data=data,
                )
            )
            return True
        except Exception:
            logger.exception("send_terminal failed")
            return False

    def present_operation_prompts(self, operation_id: Any) -> Callable[[], None]:
        """Show the daemon prompts (host key, password, OTP) of one command a
        plugin runs, as Host Info and terminals do for theirs.

        Without a presenter bound to the operation, a prompt is raised but
        never shown, and the command just times out. Returns a function that
        removes the presenter again; both run on the UI thread.
        """
        # The window builds the presenter: this module is in the daemon's
        # import closure and must not import UI code itself.
        window = self._window
        bind = getattr(window, "bind_operation_prompts", None) if window is not None else None
        if (bind is None or getattr(window, "client", None) is None
                or getattr(window, "client_bridge", None) is None or not operation_id):
            return lambda: None
        state: Dict[str, Any] = {"closed": False}

        def _bind() -> None:
            if state["closed"]:
                return
            try:
                dialogs = bind(operation_id)
                if dialogs is not None:
                    state["dialogs"] = dialogs
            except Exception:  # noqa: BLE001 — prompts stay unanswered, as before
                logger.debug("Plugin command prompt presenter unavailable", exc_info=True)

        def _close() -> None:
            state["closed"] = True
            dialogs = state.pop("dialogs", None)
            if dialogs is not None:
                try:
                    dialogs.close()
                except Exception:  # noqa: BLE001
                    logger.debug("Plugin command prompt presenter close failed",
                                 exc_info=True)

        self.run_on_ui_thread(_bind)
        return lambda: self.run_on_ui_thread(_close)

    def run_on_ui_thread(self, fn: Callable, *args) -> None:
        # Already on the main thread (or in a headless test) → run inline.
        # From a worker thread → marshal onto the GLib main loop.
        import threading
        if threading.current_thread() is threading.main_thread():
            fn(*args)
            return
        try:
            from gi.repository import GLib

            def _wrapped():
                fn(*args)
                return False

            GLib.idle_add(_wrapped)
        except Exception:
            fn(*args)
