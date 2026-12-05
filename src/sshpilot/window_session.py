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

from .session_manager import connection_session_reference
from .terminal import TerminalWidget
logger = logging.getLogger(__name__)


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
                tabs.append(entry)

        # RDP tabs moved out into their own window are still open sessions.
        for rdp_window in list(self.__dict__.get('_rdp_windows', [])):
            tab = getattr(rdp_window, 'tab', None)
            entry = self._capture_other_tab(None, tab) if tab is not None else None
            if entry is not None:
                tabs.append(entry)

        return {'tabs': tabs}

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

    def _restore_other_tab(self, tab_type, entry) -> bool:
        """Reopen a file manager, dashboard or plugin tab; False if unknown."""
        if tab_type == 'files':
            connection = None
            if entry.get('connection_id') or entry.get('nickname'):
                connection = self._connection_from_session_reference(entry)
                if connection is None:
                    logger.warning(
                        "Session restore: file manager connection '%s' not found; skipping",
                        entry.get('nickname'),
                    )
                    return True
            if connection is None:
                self._open_file_manager_with_picker()
            else:
                self._open_builtin_file_manager(connection)
            return True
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

    def restore_session(self, data, replace: bool = True):
        """Recreate tabs from a captured session dict.

        When ``replace`` is True, all currently-open tabs are closed first.
        """
        if not isinstance(data, dict):
            logger.warning("Session restore called with invalid data")
            return
        tabs = data.get('tabs')
        if not isinstance(tabs, list):
            tabs = []

        if replace:
            self._close_all_tabs()
        already_open = self._open_pages()

        for entry in tabs:
            if not isinstance(entry, dict):
                continue
            tab_type = entry.get('type')
            try:
                if tab_type == 'local':
                    self.terminal_manager.show_local_terminal()
                elif tab_type == 'split':
                    self._restore_split_tab(entry)
                elif tab_type == 'ssh':
                    nickname = entry.get('nickname')
                    connection = self._connection_from_session_reference(entry)
                    if connection is None:
                        logger.warning(f"Session restore: connection '{nickname}' not found; skipping")
                        continue
                    # Its tab may arrive later (the vault check runs first);
                    # _arrange_restored_tabs gives it its title then.
                    self.terminal_manager.connect_to_host(connection, force_new=True)
                elif not self._restore_other_tab(tab_type, entry):
                    logger.debug("Session restore: unknown tab type %r", tab_type)
            except Exception as exc:
                logger.error(f"Failed to restore tab {entry!r}: {exc}")

        self._arrange_restored_tabs(
            [entry for entry in tabs if isinstance(entry, dict)], already_open
        )

    def _open_pages(self) -> list:
        try:
            return [
                self.tab_view.get_nth_page(i)
                for i in range(self.tab_view.get_n_pages())
            ]
        except Exception:
            return []

    @staticmethod
    def _session_entry_key(entry) -> tuple:
        """What identifies a restored tab as the one an entry asked for."""
        tab_type = entry.get('type')
        if tab_type in ('split', 'local'):
            return (tab_type,)
        if tab_type == 'plugin-page':
            return (tab_type, entry.get('page_id'))
        return (tab_type, entry.get('connection_id') or entry.get('nickname'))

    #: How long restored tabs that open late (vault prompt, RDP details)
    #: are still put in their saved place.
    _ARRANGE_RESTORED_TABS_SECONDS = 120

    def _arrange_restored_tabs(self, entries, already_open) -> None:
        """Put restored tabs in their saved order and give them their titles.

        Connection and file-manager tabs open only after the vault check
        (and RDP after fetching its details), so they arrive after tabs
        that open at once. Each new tab is matched to the first unmatched
        entry for the same thing, and the matched tabs are reordered among
        the places they occupy; tabs that were already open, or that the
        user opens meanwhile, stay where they are.
        """
        from gi.repository import GLib

        known = {id(page) for page in already_open}
        wanted = [
            (index, self._session_entry_key(entry), entry)
            for index, entry in enumerate(entries)
        ]
        matched = {}  # id(page) -> entry index
        # Holding the pages keeps their Python wrappers, and so their ids.
        held = list(already_open)
        state = {'handler': None, 'timeout': None}

        def stop():
            handler = state['handler']
            state['handler'] = None
            if handler is not None:
                try:
                    self.tab_view.disconnect(handler)
                except Exception:
                    pass
            timeout = state['timeout']
            state['timeout'] = None
            if timeout is not None:
                GLib.source_remove(timeout)

        def arrange(*_args):
            pages = self._open_pages()
            for page in pages:
                if id(page) in known or id(page) in matched:
                    continue
                entry = self._capture_page(page)
                if entry is None:
                    continue
                key = self._session_entry_key(entry)
                for item in wanted:
                    index, wanted_key, wanted_entry = item
                    if wanted_key != key:
                        continue
                    matched[id(page)] = index
                    held.append(page)
                    wanted.remove(item)
                    title = wanted_entry.get('custom_title')
                    if title and wanted_entry.get('type') == 'ssh':
                        self._apply_tab_title(page, title)
                    break
            ours = [page for page in pages if id(page) in matched]
            slots = [pos for pos, page in enumerate(pages) if id(page) in matched]
            ordered = sorted(ours, key=lambda page: matched[id(page)])
            for pos, page in zip(slots, ordered):
                try:
                    if self.tab_view.get_page_position(page) != pos:
                        self.tab_view.reorder_page(page, pos)
                except Exception:
                    logger.debug("Could not move a restored tab", exc_info=True)
            if not wanted:
                stop()
            return False

        arrange()
        if not wanted:
            return
        try:
            # A tab's connection or tag is set just after it is appended.
            state['handler'] = self.tab_view.connect(
                'page-attached', lambda *_a: GLib.idle_add(arrange)
            )
        except Exception:
            return

        def expire():
            state['timeout'] = None
            stop()
            return False

        state['timeout'] = GLib.timeout_add_seconds(
            self._ARRANGE_RESTORED_TABS_SECONDS, expire
        )
