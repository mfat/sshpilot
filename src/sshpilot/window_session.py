"""Session capture/restore for MainWindow.

Extracted verbatim from window.py as a mixin (matching WindowActions /
WindowBroadcastMixin) to shrink the window.py god-object. MainWindow inherits
this; methods keep their signatures and `self.` state access, so this is a pure
code move with no behavior change.

`TerminalWidget` is imported at module level so the isinstance() checks
below use the class object the session tests bind via
``window_session.TerminalWidget`` (window.py only imports it under
``TYPE_CHECKING``).
"""

import logging

from gettext import gettext as _

from gi.repository import GLib, Gtk

from .tab_pinning import is_tab_pinned, set_tab_pinned
from .session_manager import connection_session_reference, same_tab, tabs_with_pins
from .terminal import TerminalWidget
logger = logging.getLogger(__name__)


class _WaitingTab:
    """A saved tab that restoring has not opened yet."""

    def __init__(self, index, entry, place):
        self.index = index
        self.entry = entry
        self.place = place
        self.requested = False


class _SelectionKeeper:
    """Keeps the user's tab in front while restored tabs open behind it.

    Every way of opening a tab selects it, some of them much later (vault
    check), so the tab in front just before is remembered and brought back.
    """

    def __init__(self, view, is_start_page):
        self._view = view
        self._is_start_page = is_start_page
        self._before = None
        self._current = view.get_selected_page()
        self._handler = view.connect('notify::selected-page', self._on_selected)

    def _on_selected(self, view, _pspec=None):
        page = view.get_selected_page()
        if page is not self._current:
            self._before, self._current = self._current, page

    def opening(self):
        """A tab is about to be opened. One that is already the tab in front
        does not select anything, and must not bring an older tab back."""
        self._before = None

    def arrived(self, page):
        if self._view.get_selected_page() is not page:
            return
        before = self._before
        pages = list(self._view.get_pages())
        if before is None or before not in pages or self._is_start_page(before):
            return  # no tab was in use: this one stays in front
        self._view.set_selected_page(before)

    def stop(self):
        if self._handler is not None:
            self._view.disconnect(self._handler)
            self._handler = None
            self._before = self._current = None


class WindowSessionMixin:
    """Capture the open tabs to a dict and restore them later."""

    @staticmethod
    def _connection_session_reference(connection) -> dict:
        return connection_session_reference(connection)

    def _connection_from_session_reference(self, entry):
        if not isinstance(entry, dict):
            return None
        connection_id = entry.get('connection_id') or entry.get('nickname')
        if connection_id:
            return self.connection_manager.find_connection_by_nickname(connection_id)
        return None

    def capture_session(self) -> dict:
        """Capture the open tabs as a serializable session dict.

        Saves connection tabs (SSH, RDP and the other protocols), local
        terminals, split views (layout and each pane's terminals), file
        managers, dashboards and plugin pages, in left-to-right order.
        """
        tabs = []
        try:
            n_pages = self.tab_view.get_n_pages()
        except Exception:
            n_pages = 0

        for i in range(n_pages):
            try:
                page = self.tab_view.get_nth_page(i)
            except Exception:
                page = None
            entry = self._capture_page(page) if page is not None else None
            if entry is not None:
                if is_tab_pinned(page):
                    entry['pinned'] = True
                tabs.append(entry)

        # RDP tabs moved out into their own window are still open sessions.
        for rdp_window in list(self.__dict__.get('_rdp_windows', [])):
            tab = getattr(rdp_window, 'tab', None)
            if tab is None:
                continue
            try:
                page = rdp_window.tab_view.get_page(tab)
            except Exception:
                page = None
            entry = self._capture_other_tab(page, tab)
            if entry is not None:
                if is_tab_pinned(page):
                    entry['pinned'] = True
                tabs.append(entry)

        return {'tabs': tabs}

    def session_for_next_start(self):
        """The open tabs plus those still waiting to be restored.

        A tab behind the unlock prompt, or one whose daemon never came, was
        not closed by the user and must not drop out of the saved session.
        """
        data = self.capture_session()
        tabs = data['tabs']
        waiting = self.__dict__.get('_unrestored_tabs', [])
        for tab in sorted(waiting, key=lambda tab: tab.index):
            tabs.insert(min(tab.index, len(tabs)), tab.entry)
        data['tabs'] = tabs_with_pins(tabs, self.__dict__.get('_held_pins', []))
        return data

    # -- pinned tabs behind the Start page --------------------------------

    def hold_pins(self, entries) -> None:
        """Keep the pinned tabs back until a tab opens or the user asks.

        The app started on the Start page, which any open tab would replace.
        """
        self._held_pins = list(entries)
        self._show_held_pins()
        if self._held_pins and self.has_user_tabs():
            self.open_held_pins()  # a tab was opened before they were known

    def _show_held_pins(self) -> None:
        welcome = getattr(self, 'welcome_view', None)
        if welcome is not None:
            # Without the daemon they could not open; Retry is shown instead.
            has_daemon = getattr(self, 'client', None) is not None
            welcome.set_pinned_tab_count(
                len(self.__dict__.get('_held_pins', [])) if has_daemon else 0)

    def _open_held_pins_after(self, page) -> None:
        """The user opened ``page``: the pins follow once it is connected, so
        that their questions (passwords, host keys) do not mix with its own."""
        if not self.__dict__.get('_held_pins'):
            return

        def open_pins(*_args):
            GLib.idle_add(self.open_held_pins)

        child = page.get_child()
        if (
            isinstance(child, TerminalWidget)
            and not getattr(child.connection, 'is_local_shell', False)
            and not child.is_connected
        ):
            for signal in ('connection-established', 'connection-failed', 'connection-lost'):
                child.connect(signal, open_pins)
        else:
            open_pins()

    def open_held_pins(self):
        """Open the pinned tabs: behind the tab in use, else the first in front."""
        held = self.__dict__.get('_held_pins', [])
        if not held:
            return False
        self._held_pins = []
        self._show_held_pins()
        place = self._restored_tab_placer()
        # A pinned server the user has just opened is not opened again: that
        # tab is the pinned one. Local shells are all alike and stay apart.
        open_tabs = [(page, self._capture_page(page)) for page in self._open_pages()]
        waiting = []
        for index, entry in enumerate(held):
            match = next(
                (item for item in open_tabs
                 if item[1] and item[1].get('type') != 'local' and same_tab(item[1], entry)),
                None)
            if match is not None:
                open_tabs.remove(match)
                place(index, entry, match[0])
            else:
                waiting.append(_WaitingTab(index, entry, place))
        self.__dict__.setdefault('_unrestored_tabs', []).extend(waiting)
        if waiting and getattr(self, 'client', None) is not None:
            self._begin_opening_tabs()
        self._open_waiting_tabs(waiting, wait_for_daemon=True, keep_selection=True)
        self._finish_startup_restore('welcome')
        return False

    def _capture_page(self, page):
        """The saved-session entry for one tab, or None if it is not saved."""
        from .split_view import SplitViewTab

        if self._is_start_tab_page(page):
            return None
        child = page.get_child()
        if child is None:
            return None

        if isinstance(child, SplitViewTab):
            panes = []
            for pane in getattr(child, '_panes', []):
                pane_conns = []
                try:
                    terminals = pane.get_terminals()
                except Exception:
                    terminals = []
                for term in terminals:
                    if self._is_local_shell_terminal(term):
                        pane_conns.append({'type': 'local'})
                        continue
                    conn = self.terminal_to_connection.get(term)
                    nickname = getattr(conn, 'nickname', None)
                    if nickname:
                        pane_conns.append(
                            self._connection_session_reference(conn)
                        )
                panes.append(pane_conns)
            # Drop trailing empty panes so a freshly-restored split (which
            # always starts with two empty panes) round-trips cleanly.
            while panes and not panes[-1]:
                panes.pop()
            if not any(panes):
                return None
            return {
                'type': 'split',
                'layout': child.get_layout_mode(),
                'custom_title': getattr(page, 'custom_tab_title', None),
                'panes': panes,
            }

        if isinstance(child, TerminalWidget):
            if self._is_local_shell_terminal(child):
                return {'type': 'local'}
            conn = self.terminal_to_connection.get(child)
            if not getattr(conn, 'nickname', None):
                return None
            return {
                'type': 'ssh',
                **self._connection_session_reference(conn),
                'custom_title': getattr(page, 'custom_tab_title', None),
            }

        return self._capture_other_tab(page, child)

    @staticmethod
    def _is_local_shell_terminal(terminal) -> bool:
        try:
            return bool(terminal._is_local_terminal())
        except Exception:
            return False

    def _capture_other_tab(self, page, child):
        """Entry for a tab that is not a terminal or split view, or None.

        Web tabs are left out: the only ones are container web UIs reached
        through a local port forward that ends with the app, so the saved
        address would lead nowhere (or to whatever took the port since).
        """
        from .rdp_tab import RdpTab

        if isinstance(child, RdpTab):
            conn = getattr(child, 'connection', None)
            if not getattr(conn, 'nickname', None):
                return None
            # RDP opens through the same connect path as a terminal tab.
            return {
                'type': 'ssh',
                **self._connection_session_reference(conn),
                'custom_title': getattr(page, 'custom_tab_title', None),
            }

        files = getattr(child, '_sshpilot_session_entry', None)
        if isinstance(files, dict):
            return dict(files)

        dashboard_conn = None
        machine_info = getattr(child, '_sshpilot_machine_info', None)
        if machine_info is not None:
            dashboard_conn = getattr(machine_info, 'connection', None)
        else:
            from .host_info_tab import HostInfoTab

            if isinstance(child, HostInfoTab):
                dashboard_conn = getattr(child, 'connection', None)
        if getattr(dashboard_conn, 'nickname', None):
            return {
                'type': 'dashboard',
                **self._connection_session_reference(dashboard_conn),
            }

        plugin_host = getattr(self, 'plugin_host', None)
        ui = getattr(plugin_host, 'ui', None)
        if ui is not None and page is not None:
            entry = ui.session_entry_for_page(page)
            if entry is not None:
                return {'type': 'plugin-page', **entry}
        return None

    def _close_all_tabs(self):
        """Close every user tab; Start comes back once none are left.

        Suppressing the confirmation also skips on_tab_close's disconnect, so
        each page is torn down explicitly — otherwise a daemon session outlives
        its tab until the widget is finally garbage collected (GH #1176).
        """
        self._suppress_close_confirmation = True
        try:
            for page in list(self.tab_view.get_pages()):
                if self._is_start_tab_page(page):
                    continue
                self.teardown_page_terminals(page)
                try:
                    self.tab_view.close_page(page)
                except Exception:
                    pass
            # RDP tabs moved into their own window are saved with the
            # session too; left open, restoring would connect them twice.
            close_rdp_windows = getattr(self, '_close_all_rdp_windows', None)
            if callable(close_rdp_windows):
                close_rdp_windows()
        finally:
            self._suppress_close_confirmation = False
        self.show_start_tab()

    def _restore_split_tab(self, entry):
        """Recreate a split-view tab from a captured entry."""
        from .split_view import SplitViewTab
        from sshpilot import icon_utils

        panes = entry.get('panes') or []
        svt = SplitViewTab(self)
        page = self.tab_view.append(svt)
        page.set_title(_("Split View"))
        try:
            page.set_icon(icon_utils.new_gicon_from_icon_name('view-dual-symbolic'))
        except Exception:
            pass
        svt._tab_page = page
        layout = entry.get('layout')
        if layout in (SplitViewTab.HORIZONTAL, SplitViewTab.VERTICAL):
            svt.set_layout_mode(layout)

        for pane_index, pane_conns in enumerate(panes):
            if pane_index < len(svt._panes):
                pane = svt._panes[pane_index]
            else:
                pane = svt.add_pane(reveal=False)
            for conn_entry in pane_conns or []:
                nickname = conn_entry.get('nickname') if isinstance(conn_entry, dict) else None
                connection = self._connection_from_session_reference(conn_entry)
                if connection is None and self._is_local_pane_entry(conn_entry):
                    try:
                        pane.add_local_terminal()
                    except Exception as exc:
                        logger.error(f"Failed to restore local split terminal: {exc}")
                    continue
                if connection is None:
                    logger.warning(f"Session restore: split connection '{nickname}' not found; skipping")
                    continue
                try:
                    pane.add_connection(connection)
                except Exception as exc:
                    logger.error(f"Failed to restore split connection '{nickname}': {exc}")

        custom_title = entry.get('custom_title')
        if custom_title:
            self._apply_tab_title(page, custom_title)
        self.show_tab_view()
        self.tab_view.set_selected_page(page)

    @staticmethod
    def _is_local_pane_entry(entry) -> bool:
        """A local shell in a split pane.

        Older versions saved these like a connection named after the pane's
        title ("Terminal"); with no such connection that name means the shell.
        """
        if not isinstance(entry, dict):
            return False
        if entry.get('type') == 'local':
            return True
        name = entry.get('connection_id') or entry.get('nickname')
        return name in ('Terminal', _("Terminal"))

    def _restore_files_tab(self, entry, on_page) -> bool:
        """Reopen a file manager; True when it may open later."""
        if not (entry.get('connection_id') or entry.get('nickname')):
            self._open_file_manager_with_picker()
            return False
        connection = self._connection_from_session_reference(entry)
        if connection is None:
            logger.warning(
                "Session restore: file manager connection '%s' not found; skipping",
                entry.get('nickname'),
            )
            return False
        self._open_builtin_file_manager(connection, on_page=on_page)
        return True

    def _restore_other_tab(self, tab_type, entry) -> bool:
        """Reopen a dashboard or plugin tab; False if unknown."""
        if tab_type == 'dashboard':
            connection = self._connection_from_session_reference(entry)
            if connection is None:
                logger.warning(
                    "Session restore: dashboard connection '%s' not found; skipping",
                    entry.get('nickname'),
                )
                return True
            self._open_dashboard_for_connection(connection)
            return True
        if tab_type == 'plugin-page':
            plugin_host = getattr(self, 'plugin_host', None)
            ui = getattr(plugin_host, 'ui', None)
            if ui is None or not ui.restore_page(entry):
                logger.warning(
                    "Session restore: plugin page '%s' unavailable; skipping",
                    entry.get('page_id'),
                )
            return True
        return False

    def restore_session(self, data, replace: bool = True, *, startup: bool = False):
        """Recreate tabs from a captured session dict.

        When ``replace`` is True, all currently-open tabs are closed first,
        detached RDP windows included.

        With ``startup``, tabs that need the daemon wait while there is none
        (``restore_waiting_tabs`` opens them later), and the tab in front
        stays there: the one in use, or else the first one restored.
        """
        if not isinstance(data, dict):
            logger.warning("Session restore called with invalid data")
            return
        tabs = data.get('tabs')
        if not isinstance(tabs, list):
            tabs = []

        held = self.__dict__.get('_held_pins')
        if held:
            # The Start page's pins come along with the session.
            tabs = tabs_with_pins(tabs, held)
            self._held_pins = []
            self._show_held_pins()

        if replace:
            self._unrestored_tabs = []
            self._close_all_tabs()

        place = self._restored_tab_placer()
        waiting = [
            _WaitingTab(index, entry, place)
            for index, entry in enumerate(tabs) if isinstance(entry, dict)
        ]
        self.__dict__.setdefault('_unrestored_tabs', []).extend(waiting)
        self._open_waiting_tabs(
            waiting, wait_for_daemon=startup, keep_selection=startup)

    def tabs_waiting_for_daemon(self) -> list:
        """Saved tabs that were not asked for yet, for want of a daemon."""
        return [tab for tab in self.__dict__.get('_unrestored_tabs', [])
                if not tab.requested]

    def restore_waiting_tabs(self) -> None:
        """Open the tabs that waited for the daemon, behind the current one."""
        self._open_waiting_tabs(
            self.tabs_waiting_for_daemon(), wait_for_daemon=True, keep_selection=True)

    def _opens_without_daemon(self, entry) -> bool:
        if entry.get('type') == 'split':
            return all(
                self._is_local_pane_entry(conn)
                for pane in entry.get('panes') or [] for conn in pane or []
            )
        return entry.get('type') == 'local'

    def _open_waiting_tabs(self, tabs, *, wait_for_daemon, keep_selection) -> None:
        has_daemon = getattr(self, 'client', None) is not None
        if wait_for_daemon and not has_daemon:
            tabs = [tab for tab in tabs if self._opens_without_daemon(tab.entry)]
        if not tabs:
            return
        keeper = (
            _SelectionKeeper(self.tab_view, self._is_start_tab_page)
            if keep_selection else None
        )
        opening = list(tabs)
        # With no tab in use, the first one is shown before the others open:
        # one that opens at once would be seen until a slower one before it
        # came to the front.
        in_order = keep_selection and not self.has_user_tabs()
        running = False

        def settle(tab, page):
            """The tab opened as ``page``, or (None) never will."""
            waiting = self.__dict__.get('_unrestored_tabs', [])
            if tab in waiting:
                waiting.remove(tab)
            if page is not None:
                tab.place(tab.index, tab.entry, page)
                if keeper is not None:
                    keeper.arrived(page)
            if not waiting:
                self._end_opening_tabs()
            if tab in opening:
                opening.remove(tab)
                if keeper is not None and not opening:
                    keeper.stop()
            if not running:
                # Still none if this one opened outside the tab bar.
                GLib.idle_add(open_rest, in_order and not self.has_user_tabs())

        def open_rest(in_order=False):
            nonlocal running
            running = True
            try:
                for tab in tabs:
                    waiting = self.__dict__.get('_unrestored_tabs', [])
                    if tab.requested or tab not in waiting:
                        continue
                    if keeper is not None:
                        keeper.opening()
                    self._request_saved_tab(tab, settle)
                    if in_order and tab in waiting:
                        return  # settle() goes on
                    in_order = in_order and not self.has_user_tabs()
            finally:
                running = False
            return False

        self._open_held_tabs = open_rest
        open_rest(in_order)

    def _restored_tab_failed(self) -> None:
        """A tab being restored will not open now: do not wait for it."""
        self._end_opening_tabs()
        open_held_tabs = self.__dict__.get('_open_held_tabs')
        if open_held_tabs is not None:
            GLib.idle_add(open_held_tabs)

    def _request_saved_tab(self, tab, settle) -> None:
        """Open ``tab``; ``settle(tab, page)`` is called when it is there."""
        tab.requested = True
        before = {id(page) for page in self._open_pages()}
        opens_later = False
        try:
            opens_later = self._open_saved_tab(
                tab.entry, lambda page: settle(tab, page))
        except Exception as exc:
            logger.error(f"Failed to restore tab {tab.entry!r}: {exc}")
        # Tabs that open at once: the page this call appended.
        opened = [page for page in self._open_pages() if id(page) not in before]
        if opened:
            settle(tab, opened[-1])
        elif not opens_later:
            settle(tab, self._page_already_open(tab.entry))

    def _page_already_open(self, entry):
        """The tab showing this dashboard or plugin page, or None.

        There is only one of each: opening it again shows the open tab.
        """
        kind = entry.get('type')
        if kind not in ('dashboard', 'plugin-page'):
            return None
        for page in self._open_pages():
            open_entry = self._capture_page(page)
            if not open_entry or open_entry.get('type') != kind:
                continue
            if kind == 'plugin-page':
                # Its action may differ: the Tools menu opens it without one.
                found = open_entry.get('page_id') == entry.get('page_id')
            else:
                found = same_tab(open_entry, entry)
            if found:
                return page
        return None

    def _open_saved_tab(self, entry, on_page) -> bool:
        """Open one saved tab. True when it may open later (vault check, RDP
        details): ``on_page`` then reports that tab, and only that tab, or
        None if it opens outside the tab bar."""
        tab_type = entry.get('type')
        if tab_type == 'local':
            self.terminal_manager.show_local_terminal()
        elif tab_type == 'split':
            self._restore_split_tab(entry)
        elif tab_type == 'ssh':
            connection = self._connection_from_session_reference(entry)
            if connection is None:
                logger.warning(
                    "Session restore: connection '%s' not found; skipping",
                    entry.get('nickname'))
                return False
            self.terminal_manager.connect_to_host(
                connection, force_new=True, on_page=on_page)
            return True
        elif tab_type == 'files':
            return self._restore_files_tab(entry, on_page)
        elif not self._restore_other_tab(tab_type, entry):
            logger.debug("Session restore: unknown tab type %r", tab_type)
        return False

    def _begin_opening_tabs(self) -> None:
        """Say that tabs are being opened, in place of the Start page.

        The Start tab stays behind it, so the window works as usual; it is
        only seen if no tab opens after all.
        """
        if getattr(self, '_opening_tabs_view', None) is not None or self.has_user_tabs():
            return
        view = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        view.set_halign(Gtk.Align.CENTER)
        view.set_valign(Gtk.Align.CENTER)
        spinner = Gtk.Spinner()
        spinner.set_size_request(32, 32)
        spinner.start()
        view.append(spinner)
        view.append(Gtk.Label(label=_("Opening tabs…")))
        self._opening_tabs_view = view
        self.welcome_view.set_visible(False)
        self.tab_view_overlay.add_overlay(view)

    def _end_opening_tabs(self) -> None:
        view = getattr(self, '_opening_tabs_view', None)
        if view is None:
            return
        self._opening_tabs_view = None
        self.tab_view_overlay.remove_overlay(view)
        self.welcome_view.set_visible(True)

    def _open_pages(self) -> list:
        try:
            return [
                self.tab_view.get_nth_page(i)
                for i in range(self.tab_view.get_n_pages())
            ]
        except Exception:
            return []

    def _restored_tab_placer(self):
        """``place(index, entry, page)``: put a restored tab where it belongs.

        Connection and file-manager tabs open only after the vault check
        (and RDP after fetching its details), so they arrive after tabs that
        open at once. Each request reports the page it opened; restored
        pages are kept in saved order among the places they occupy, and tabs
        that were already open, or that the user opens meanwhile, stay put.
        """
        placed = {}  # entry index -> page (holding it keeps its wrapper)

        def place(index, entry, page):
            if index in placed:
                return
            placed[index] = page
            if entry.get('pinned') is True:
                set_tab_pinned(self.tab_view, page, True)
            title = entry.get('custom_title')
            if title and entry.get('type') == 'ssh':
                self._apply_tab_title(page, title)
            pages = self._open_pages()
            ids = {id(page): index for index, page in placed.items()}
            slots = [pos for pos, page in enumerate(pages) if id(page) in ids]
            ordered = sorted(
                (page for page in pages if id(page) in ids),
                key=lambda page: (not is_tab_pinned(page), ids[id(page)]),
            )
            for pos, page in zip(slots, ordered):
                try:
                    if self.tab_view.get_page_position(page) != pos:
                        self.tab_view.reorder_page(page, pos)
                except Exception:
                    logger.debug("Could not move a restored tab", exc_info=True)

        return place
