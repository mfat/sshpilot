from .api.connection_identity import connection_id_for
import os
import logging
import threading
import time
from typing import Optional


from gi.repository import Gio, GLib, Adw, Gdk, Gtk
from gettext import gettext as _

from .dialog_focus import mark_default_response_visible
from .terminal import TerminalWidget
from .terminal_input import typed_command_line
from .platform_utils import is_windows

logger = logging.getLogger(__name__)


class TerminalManager:
    """Manage terminal creation and connection lifecycle"""

    def __init__(self, window):
        self.window = window

    def _ensure_backend_alignment(self, terminal) -> None:
        """Ensure the given terminal uses the configured backend."""
        if not terminal or not hasattr(self.window, "config"):
            return
        desired = self.window.config.get_setting("terminal.backend", "vte")
        getter = getattr(terminal, "get_backend_name", None)
        current = getter() if callable(getter) else "vte"
        if isinstance(desired, str) and isinstance(current, str):
            if current.lower() == (desired or "vte").lower():
                return
        aligner = getattr(terminal, "ensure_backend", None)
        if callable(aligner):
            try:
                aligner(desired)
            except Exception:
                logger.error("Failed to align terminal backend", exc_info=True)

    def _iter_all_terminals(self):
        """Every known terminal widget, de-duplicated (connection map, active map, tab view)."""
        seen = set()
        collections = []
        connection_terms = getattr(self.window, "connection_to_terminals", None)
        if isinstance(connection_terms, dict):
            collections.extend(connection_terms.values())
        active = getattr(self.window, "active_terminals", None)
        if isinstance(active, dict):
            collections.append(active.values())
        for group in collections:
            for term in list(group):
                if term in seen:
                    continue
                seen.add(term)
                yield term
        tab_view = getattr(self.window, "tab_view", None)
        if tab_view is not None and hasattr(tab_view, "get_n_pages"):
            try:
                for index in range(tab_view.get_n_pages()):
                    page = tab_view.get_nth_page(index)
                    if page is None:
                        continue
                    term = page.get_child()
                    if term is None or term in seen:
                        continue
                    seen.add(term)
                    yield term
            except Exception:
                logger.debug("Failed to iterate tab view while enumerating terminals", exc_info=True)

    def refresh_backends(self) -> None:
        """Ensure all existing terminals use the configured backend."""
        for term in self._iter_all_terminals():
            self._ensure_backend_alignment(term)

    def rebind_client(self, client) -> None:
        """Push a replaced daemon client into every live terminal's session controller.

        The daemon owns session/attachment state across a transport reconnect —
        only each terminal's cached client handle needs to move. Without this,
        a deferred callback for an in-flight terminal (e.g. a session-opened
        success racing the old transport's shutdown) still calls through the
        closed old client and raises "The client is closed" uncaught."""
        for term in self._iter_all_terminals():
            rebind = getattr(term, "rebind_daemon_client", None)
            if callable(rebind):
                try:
                    rebind(client)
                except Exception:
                    logger.error("Failed to rebind terminal to new daemon client", exc_info=True)

    # Connecting/disconnecting hosts
    def _load_secret_state_with_retry(self, controller):
        """Load secret-backend state, riding out a transient "busy" controller.

        Must be called off the main thread. The controller rejects overlapping
        guarded operations with RuntimeError("...already in progress"), and a
        concurrent operation can hold it for as long as the user takes to
        answer a master-password prompt (e.g. the startup vault-unlock) - not
        milliseconds. Treating that RuntimeError as "no unlock needed" (the old
        behavior) silently skipped the unlock prompt and let SSH's own askpass
        fire for the host instead. Bound/interval mirrors
        _refresh_forget_master_row in preferences.py (~10s worst case).
        """
        for _attempt in range(40):
            try:
                return controller.load_state()
            except RuntimeError:
                time.sleep(0.25)
            except Exception:
                logger.error("Secret unlock prompt failed", exc_info=True)
                return None
        logger.debug("secret backend state query still busy after retries")
        return None

    def _maybe_unlock_secrets_then(self, retry, _allow_reprompt: bool = True) -> bool:
        """If the selected secret backend is session-backed and locked, show the unlock
        prompt and call ``retry`` when it finishes; return True. Otherwise return False so
        the caller proceeds immediately.

        When this connection only *rode* an already-open prompt (e.g. the startup unlock)
        and that prompt resolves with the vault **still locked** (the user deferred it),
        we don't silently start a background terminal — we re-show *our own* prompt once so
        the user can unlock for this connection. After that one re-prompt we proceed
        regardless (the user cancelling their own prompt falls back to SSH's own prompt).

        The state check itself always runs off the main thread (see
        _load_secret_state_with_retry) since it may need to wait out a
        concurrent guarded operation; ``retry`` is invoked once the outcome is
        known, so this always returns True when a controller is present."""
        controller = getattr(self.window, "secrets_controller", None)
        if controller is None:
            # A missing daemon controller is not permission to inspect or
            # unlock a frontend-owned backend.
            return False

        from .secret_unlock_dialog import prompt_unlock

        def _show_unlock():
            def _on_done(_success):
                still_locked = False
                try:
                    current = controller.load_state()
                    still_locked = bool(current.needs_unlock or current.login_required)
                except Exception:
                    still_locked = False
                if (
                    still_locked
                    and _allow_reprompt
                    and not owned[0]
                    and self._maybe_unlock_secrets_then(retry, _allow_reprompt=False)
                ):
                    return  # rode a deferred prompt -> our own prompt now drives the retry
                retry()

            owned = [True]
            owned[0] = bool(prompt_unlock(self.window, on_done=_on_done))

        # A vault that isn't signed in can't be unlocked. Re-read that
        # daemon-owned state before deciding whether to show the prompt.
        def _probe():
            state = self._load_secret_state_with_retry(controller)
            needs_login = bool(state.login_required) if state is not None else False
            GLib.idle_add(lambda: (_after_probe(needs_login), False)[1])

        def _after_probe(needs_login):
            if needs_login:
                retry()  # not signed in -> can't autofill; connect normally
                return
            _show_unlock()

        def _initial_check():
            state = self._load_secret_state_with_retry(controller)
            GLib.idle_add(lambda: (_after_initial(state), False)[1])

        def _after_initial(state):
            if state is None or (not state.needs_unlock and not state.login_required):
                retry()  # unlocked, no vault configured, or state undeterminable
                return
            threading.Thread(target=_probe, daemon=True).start()

        threading.Thread(target=_initial_check, daemon=True).start()
        return True

    def connect_to_host(
        self,
        connection,
        force_new: bool = False,
        remote_command: Optional[str] = None,
        tab_title: Optional[str] = None,
        force_tty: bool = False,
        pty_prompt: Optional[str] = None,
        pty_response: Optional[str] = None,
        _secret_unlock_attempted: bool = False,
        rdp_view: Optional[str] = None,
        on_page=None,
    ):
        """Open an SSH terminal using an explicit route decided once up front.

        ``on_page(page)`` is called with the tab this request opens, whenever
        it opens (after the vault check, or once RDP details arrive); never
        for a tab that was only focused. It is called with None when the
        connection opens in an external terminal instead.

        Phases:
        1. Resolve route (policy only — never readiness)
        2. External / legacy / daemon ownership branches
        3. Daemon readiness (+ bounded startup) without legacy fallthrough
        4. Construct terminal view and launch the selected backend only
        """

        from .daemon_terminal_policy import (
            SshTerminalRoute,
            resolve_ssh_terminal_route,
        )

        window = self.window
        if str(getattr(connection, "protocol", "") or "") == "rdp" and rdp_view != "window":
            self._route_rdp(connection, force_new=force_new, on_page=on_page)
            return

        if not force_new:
            if connection in window.active_terminals:
                terminal = window.active_terminals[connection]
                self._ensure_backend_alignment(terminal)
                page = window._page_for_child(terminal)
                if page is not None:
                    window.tab_view.set_selected_page(page)
                    return
                logger.warning(
                    f"Terminal for {connection.nickname} not found in tab view, "
                    "removing from active terminals"
                )
                del window.active_terminals[connection]
            existing_terms = window.connection_to_terminals.get(connection) or []
            for existing in reversed(existing_terms):
                page = window._page_for_child(existing)
                if page is not None:
                    self._ensure_backend_alignment(existing)
                    window.active_terminals[connection] = existing
                    window.tab_view.set_selected_page(page)
                    return

        route = resolve_ssh_terminal_route(window, connection)
        if route is None:
            route = SshTerminalRoute.DAEMON

        if route is SshTerminalRoute.EXTERNAL:
            self._open_external_ssh(
                connection,
                _secret_unlock_attempted=_secret_unlock_attempted,
                on_page=on_page,
            )
            return

        # Daemon route — never fall through to local SSH on readiness failure.
        self._open_daemon_ssh(
            connection,
            remote_command=remote_command,
            tab_title=tab_title,
            force_tty=force_tty,
            pty_prompt=pty_prompt,
            pty_response=pty_response,
            _secret_unlock_attempted=_secret_unlock_attempted,
            on_page=on_page,
        )

    def reopen_rdp(self, connection) -> None:
        """Open a just-saved RDP connection with its saved settings,
        restarting the session it already has open."""
        self._route_rdp(connection, force_new=False, restart=True)

    def _route_rdp(self, connection, *, force_new: bool, on_page=None,
                   restart: bool = False) -> None:
        """Open an RDP connection in an embedded tab or in FreeRDP's window.

        Sidebar rows carry no plugin settings, so the daemon's full details
        are fetched first and the choice is made from them
        (``rdp_view_policy``). The FreeRDP route continues through
        ``connect_to_host``, which reports daemon problems as usual.

        With ``restart``, an open session is replaced by one that uses the
        settings just fetched; it is left alone if they cannot be fetched."""
        window = self.window

        def to_window():
            if restart and connection in window.active_terminals:
                self.reconnect_now(connection)
                return
            self.connect_to_host(connection, force_new=force_new, rdp_view="window",
                                 on_page=on_page)

        open_tab = window.rekey_rdp_tab(connection) if restart else None
        if not force_new and not restart:
            existing = window.existing_rdp_tab(connection)
            if existing is not None:
                window.focus_rdp_tab(existing)
                if not existing.connected:
                    existing.connect_session()
                return

        bridge = getattr(window, "client_bridge", None)
        client = getattr(window, "client", None)
        try:
            from .api.connection_identity import connection_id_for

            connection_id = connection_id_for(connection)
        except Exception:
            connection_id = None
        if bridge is None or client is None or connection_id is None:
            to_window()
            return

        def on_details(details):
            from .rdp_tab import embedded_rdp_available, embedded_rdp_supported_options
            from .rdp_view_policy import (
                RdpView,
                RdpViewReason,
                connection_data_from_details,
                decide_view,
            )

            data = connection_data_from_details(details)
            decision = decide_view(data, embedded_available=embedded_rdp_available(),
                                   supported=embedded_rdp_supported_options())
            message = None
            if decision.reason is RdpViewReason.NOT_INSTALLED and decision.explicit_tab:
                message = _("RDP tabs need gtk4-frdp, which is not installed. "
                            "Opening in a FreeRDP window instead.")
            elif decision.reason is RdpViewReason.UNSUPPORTED_OPTIONS:
                options = ", ".join(self._rdp_option_labels(decision.options))
                if decision.view is RdpView.TAB:
                    message = _("The RDP tab ignores these settings: {options}.").format(
                        options=options)
                else:
                    message = _("Opening in a FreeRDP window: the RDP tab does not "
                                "support {options}.").format(options=options)
            if message:
                self._toast(message)
            # The tab may have been closed while the settings were fetched.
            live_tab = open_tab if (
                open_tab is not None and open_tab.get_parent() is not None
            ) else None
            if live_tab is not None and decision.view is RdpView.TAB:
                window.focus_rdp_tab(live_tab)
                live_tab.restart_session(connection, data)
            elif live_tab is not None:
                window.close_rdp_tab(live_tab)
                to_window()
            elif decision.view is RdpView.TAB:
                tab = window.open_rdp_tab(connection, data, force_new=force_new)
                if on_page is not None and tab is not None:
                    page = window.tab_view.get_page(tab)
                    if page is not None:
                        on_page(page)
            else:
                to_window()

        def on_error(error):
            logger.warning("Could not load RDP settings for %s: %s",
                           getattr(connection, "nickname", "?"), error)
            if open_tab is not None:
                window._error_dialog(
                    _("Reconnection Failed"),
                    _(
                        "Failed to reconnect with the new settings. Please try connecting again manually."
                    ),
                )
                return
            to_window()

        bridge.submit(lambda: client.get_connection(connection_id),
                      on_success=on_details, on_error=on_error)

    @staticmethod
    def _rdp_option_labels(keys):
        """The RDP editor's (translated) labels for field ``keys``."""
        labels = {}
        try:
            from .plugins.registry import protocol_registry

            backend = protocol_registry().get("rdp")
            labels = {spec.key: spec.label for spec in backend.connection_fields()}
        except Exception:
            logger.debug("RDP field labels unavailable", exc_info=True)
        return [labels.get(key, key) for key in keys]

    def _toast(self, message: str) -> None:
        overlay = getattr(self.window, "toast_overlay", None)
        if overlay is None:
            logger.info("%s", message)
            return
        toast = Adw.Toast.new(message)
        toast.set_timeout(6)
        overlay.add_toast(toast)

    def _open_external_ssh(self, connection, *, _secret_unlock_attempted: bool = False,
                           on_page=None):
        """External-process-owned SSH — no internal tab, no daemon session."""

        window = self.window

        def _launch():
            window._open_connection_in_external_terminal(connection)
            if on_page is not None:
                on_page(None)

        # External terminals still use GTK-side askpass/secret policy when a
        # session-backed vault must be unlocked before the external spawn.
        if not _secret_unlock_attempted and self._maybe_unlock_secrets_then(
            lambda: self._open_external_ssh(
                connection, _secret_unlock_attempted=True, on_page=on_page)
        ):
            return
        _launch()

    def _open_daemon_ssh(
        self,
        connection,
        *,
        remote_command: Optional[str] = None,
        tab_title: Optional[str] = None,
        force_tty: bool = False,
        pty_prompt: Optional[str] = None,
        pty_response: Optional[str] = None,
        _secret_unlock_attempted: bool = False,
        on_page=None,
    ):
        """Daemon-owned SSH — no native_connect, VTE SSH spawn, or local askpass.

        GTK may unlock a session-backed *vault* after readiness succeeds so the
        daemon broker can read stored credentials; SSH secrets themselves stay
        daemon-owned and are never retrieved into GTK for this route.
        """

        from .daemon_terminal_policy import (
            daemon_readiness_user_message,
            resolve_daemon_terminal_readiness,
        )

        window = self.window
        readiness = self._ensure_daemon_terminal_ready()
        if not readiness.ready:
            self._show_daemon_error_dialog(
                window,
                daemon_readiness_user_message(readiness),
            )
            return

        # Backend unlock only — not SSH password/passphrase retrieval into GTK.
        # After unlock, the daemon interaction broker remains authoritative.
        if not _secret_unlock_attempted and self._maybe_unlock_secrets_then(
            lambda: self._open_daemon_ssh(
                connection,
                remote_command=remote_command,
                tab_title=tab_title,
                force_tty=force_tty,
                pty_prompt=pty_prompt,
                pty_response=pty_response,
                _secret_unlock_attempted=True,
                on_page=on_page,
            )
        ):
            return

        # Re-check after unlock: session may have closed / daemon dropped.
        readiness = resolve_daemon_terminal_readiness(
            getattr(window, "client", None),
            getattr(window, "client_bridge", None),
            selection_pending=bool(getattr(window, "_api_client_selection_pending", False)),
        )
        if not readiness.ready:
            self._show_daemon_error_dialog(
                window,
                daemon_readiness_user_message(readiness),
            )
            return

        terminal, _page = self._create_internal_terminal_tab(
            connection,
            tab_title=tab_title,
            pty_prompt=pty_prompt,
            pty_response=pty_response,
        )
        if on_page is not None and _page is not None:
            on_page(_page)

        try:
            connection_id = connection_id_for(connection)
            terminal.start_daemon_session(
                window.client,
                window.client_bridge,
                connection_id,
                remote_command=remote_command,
                force_tty=force_tty,
            )
        except Exception as exc:
            logger.error(
                "Failed to initialize daemon session type=%s",
                type(exc).__name__,
            )
            self._unregister_terminal(connection, terminal)
            try:
                page = window._page_for_child(terminal)
                if page is not None:
                    window.tab_view.close_page(page)
            except Exception:
                pass
            self._show_daemon_error_dialog(
                window,
                _(
                    "The daemon-backed SSH session could not be started.\n"
                    "Check the daemon status and try again."
                ),
            )
            return

        def _apply_theme():
            if getattr(window, "_is_quitting", False):
                return
            try:
                terminal.apply_theme()
                terminal.queue_terminal_draw()
            except Exception as exc:
                logger.error("Error applying daemon terminal theme: %s", exc)

        GLib.idle_add(_apply_theme)

    def _ensure_daemon_terminal_ready(self):
        """Evaluate readiness; attempt one bounded on-demand daemon start if needed."""

        from .daemon_terminal_policy import (
            DaemonTerminalReadinessReason,
            resolve_daemon_terminal_readiness,
        )

        window = self.window
        pending = bool(getattr(window, "_api_client_selection_pending", False))
        readiness = resolve_daemon_terminal_readiness(
            getattr(window, "client", None),
            getattr(window, "client_bridge", None),
            selection_pending=pending,
        )
        if readiness.ready:
            return readiness
        if readiness.reason is DaemonTerminalReadinessReason.SELECTION_PENDING:
            return readiness
        if readiness.reason not in {
            DaemonTerminalReadinessReason.CLIENT_UNAVAILABLE,
            DaemonTerminalReadinessReason.HANDSHAKE_INCOMPLETE,
            DaemonTerminalReadinessReason.SERVER_INSTANCE_MISSING,
        }:
            return readiness

        startup_failure = self._try_start_daemon_client()
        return resolve_daemon_terminal_readiness(
            getattr(window, "client", None),
            getattr(window, "client_bridge", None),
            selection_pending=bool(getattr(window, "_api_client_selection_pending", False)),
            startup_failure=startup_failure,
        )

    def _try_start_daemon_client(self) -> Optional[object]:
        """Bounded reconnect/start. Returns a readiness reason on failure, else None."""

        from .daemon_terminal_policy import DaemonTerminalReadinessReason
        from .daemon.launcher import DaemonLaunchError, DaemonLauncher, DaemonStartupFailure
        from .gtk_client_bridge import GtkClientBridge

        window = self.window
        app = None
        try:
            app = window.get_application()
        except Exception:
            app = None

        bridge = getattr(window, "client_bridge", None)
        if bridge is None:
            bridge = getattr(app, "_api_client_bridge", None) if app is not None else None
        if bridge is None:
            try:
                bridge = GtkClientBridge()
            except Exception:
                return DaemonTerminalReadinessReason.BRIDGE_UNAVAILABLE
            window.client_bridge = bridge
            if app is not None:
                app._api_client_bridge = bridge

        launcher = getattr(app, "_api_daemon_launcher", None) if app else None
        if launcher is None:
            verbose = bool(getattr(app, "verbose_override", False)) if app else False
            quiet = bool(getattr(app, "quiet_override", False)) if app else False
            launcher = DaemonLauncher(verbose=verbose, quiet=quiet)
            if app is not None:
                app._api_daemon_launcher = launcher

        try:
            launched = launcher.connect_or_start()
        except DaemonLaunchError as error:
            if error.reason is DaemonStartupFailure.STARTUP_TIMEOUT:
                return DaemonTerminalReadinessReason.DAEMON_START_TIMEOUT
            return DaemonTerminalReadinessReason.DAEMON_START_FAILED
        except Exception:
            logger.error("On-demand daemon start failed", exc_info=True)
            return DaemonTerminalReadinessReason.DAEMON_START_FAILED

        previous = getattr(window, "client", None)
        window.client = launched.client
        if app is not None:
            from .api.client_factory import ClientSelection

            app._api_client_selection = ClientSelection(
                client=launched.client,
                daemon_process=launched.process,
            )
            if hasattr(app, "install_api_event_subscription"):
                try:
                    app.install_api_event_subscription(launched.client)
                except Exception:
                    logger.debug(
                        "Failed to install API event subscription after daemon start",
                        exc_info=True,
                    )
        if previous is not None and previous is not launched.client:
            try:
                previous.close()
            except Exception:
                pass
        return None

    def _create_internal_terminal_tab(
        self,
        connection,
        *,
        tab_title: Optional[str] = None,
        pty_prompt: Optional[str] = None,
        pty_response: Optional[str] = None,
    ):
        window = self.window
        group_color, group_name = self._resolve_group_color_and_name(connection)
        terminal = TerminalWidget(
            connection,
            window.config,
            window.connection_manager,
            group_color=group_color,
        )
        terminal._reconnect_handler = self._reconnect_terminal_gated
        terminal.connect("connection-established", self.on_terminal_connected)
        terminal.connect("connection-failed", self._on_terminal_failed)
        terminal.connect("connection-lost", self.on_terminal_disconnected)
        terminal.connect("title-changed", self.on_terminal_title_changed)

        if pty_prompt and pty_response is not None:
            terminal._pty_autofill = (pty_prompt, pty_response)

        from sshpilot import icon_utils
        from .forwarding_only_ui import (
            connection_forwarding_only,
            forwarding_only_tab_title,
        )

        # Register the connection before appending: the first tab replaces
        # the Start tab and is selected during append, and the tab-selected
        # handler needs the connection to highlight its sidebar row.
        window.connection_to_terminals.setdefault(connection, []).append(terminal)
        window.terminal_to_connection[terminal] = connection
        window.active_terminals[connection] = terminal
        page = window.tab_view.append(terminal)
        default_title = (
            tab_title
            or getattr(connection, "display_name", None)
            or connection.nickname
        )
        if tab_title is None and connection_forwarding_only(connection) is True:
            default_title = forwarding_only_tab_title(str(default_title))
        page.set_title(default_title)
        page.set_icon(icon_utils.new_gicon_from_icon_name("utilities-terminal-symbolic"))
        if group_name:
            setattr(terminal, "group_name", group_name)
        self._apply_tab_group_color(page, group_color, tooltip=group_name)

        window.show_tab_view()
        window.tab_view.set_selected_page(page)
        try:
            terminal.ensure_forwarding_only_context(
                getattr(window, "client", None),
                getattr(window, "client_bridge", None),
            )
        except Exception:
            logger.debug(
                "Failed to resolve forwarding-only context for new tab",
                exc_info=True,
            )
        return terminal, page

    def _unregister_terminal(self, connection, terminal) -> None:
        window = self.window
        try:
            if (
                connection in window.active_terminals
                and window.active_terminals[connection] is terminal
            ):
                del window.active_terminals[connection]
            window.terminal_to_connection.pop(terminal, None)
            terms = window.connection_to_terminals.get(connection)
            if terms and terminal in terms:
                terms.remove(terminal)
                if not terms:
                    del window.connection_to_terminals[connection]
        except Exception:
            pass

    def create_terminal_for_pane(self, connection, on_connected=None, on_disconnected=None):
        """
        Create and connect a TerminalWidget for use inside a SplitPane.

        Unlike connect_to_host(), this does NOT append the terminal to tab_view.
        The caller (SplitPane) embeds the returned widget in its own layout.

        Route is resolved once. Daemon readiness failure never falls through to
        local SSH spawn for a daemon-selected route.
        """
        from .daemon_terminal_policy import (
            daemon_readiness_user_message,
        )

        window = self.window
        # Split panes are internal renderers, so external preference still uses
        # the daemon rather than creating a second process-owning path.
        use_daemon = True
        if use_daemon:
            readiness = self._ensure_daemon_terminal_ready()
            if not readiness.ready:
                self._show_daemon_error_dialog(
                    window,
                    daemon_readiness_user_message(readiness),
                )
                # Return an inert widget rather than spawning local SSH.
                group_color, group_name = self._resolve_group_color_and_name(connection)
                terminal = TerminalWidget(
                    connection,
                    window.config,
                    window.connection_manager,
                    group_color=group_color,
                )
                terminal._reconnect_handler = self._reconnect_terminal_gated
                if group_name:
                    setattr(terminal, "group_name", group_name)
                return terminal

        group_color, group_name = self._resolve_group_color_and_name(connection)

        terminal = TerminalWidget(
            connection,
            window.config,
            window.connection_manager,
            group_color=group_color,
        )
        terminal._reconnect_handler = self._reconnect_terminal_gated
        terminal.connect("connection-established", self.on_terminal_connected)
        terminal.connect("connection-failed", self._on_terminal_failed)
        terminal.connect("connection-lost", self.on_terminal_disconnected)
        terminal.connect("title-changed", self._on_pane_terminal_title_changed)

        if on_connected:
            terminal.connect("connection-established", on_connected)
        if on_disconnected:
            terminal.connect("connection-lost", on_disconnected)

        if group_name:
            setattr(terminal, "group_name", group_name)

        window.connection_to_terminals.setdefault(connection, []).append(terminal)
        window.terminal_to_connection[terminal] = connection
        window.active_terminals[connection] = terminal

        def _start_pane_session():
            try:
                connection_id = connection_id_for(connection)
                terminal.start_daemon_session(
                    window.client,
                    window.client_bridge,
                    connection_id,
                )
                terminal.apply_theme()
                terminal.queue_terminal_draw()
            except Exception as exc:
                logger.error(
                    "Failed to initialize daemon session for pane type=%s",
                    type(exc).__name__,
                )
                self._unregister_terminal(connection, terminal)

        def _set_terminal_colors():
            try:
                if use_daemon:
                    # A locked session-backed vault has no stored credential for
                    # the daemon to hand off; unlock it first the same way a
                    # fresh connect does (see _maybe_unlock_secrets_then).
                    if not self._maybe_unlock_secrets_then(
                        _start_pane_session
                    ):
                        _start_pane_session()
                    return

            except Exception as exc:
                logger.error(f"Error initialising pane terminal: {exc}")

        def _start_pane_connect():
            GLib.idle_add(_set_terminal_colors)

        _start_pane_connect()
        return terminal

    def _on_pane_terminal_title_changed(self, terminal, title):
        """Title-changed handler for terminals embedded in split panes."""
        # Title updates are reflected in the tab title via SplitViewTab._update_tab_title

    def _resolve_group_color(self, connection):
        color_value, _ = self._resolve_group_color_and_name(connection)
        return color_value

    def _resolve_group_color_and_name(self, connection):
        manager = getattr(self.window, "group_manager", None)
        if not manager:
            return None, None

        nickname = getattr(connection, "nickname", None)
        if not nickname:
            return None, None

        try:
            group_id = manager.get_connection_group(nickname)
        except Exception:
            group_id = None

        visited = set()
        while group_id:
            if group_id in visited:
                break
            visited.add(group_id)

            try:
                group_info = getattr(manager, "groups", {}).get(group_id)
            except Exception:
                group_info = None

            if not isinstance(group_info, dict):
                break

            color = group_info.get("color")
            if color:
                return color, group_info.get("name")

            group_id = group_info.get("parent_id")

        return None, None

    def _create_tab_color_icon(self, rgba: Gdk.RGBA):
        # Use a simple themed icon instead of creating custom icons
        # This avoids the pixbuf save issues and works reliably
        return Gio.ThemedIcon.new("tag-symbolic")

    def _apply_tab_group_color(self, page, color_value, tooltip=None):
        use_pref = False
        try:
            use_pref = bool(self.window.config.get_setting("ui.use_group_color_in_tab", False))
        except Exception:
            use_pref = False

        if not use_pref or not color_value:
            self._clear_tab_group_color(page)
            return

        tooltip_text = tooltip or _("Group color")

        rgba = Gdk.RGBA()
        try:
            if not rgba.parse(str(color_value)):
                self._clear_tab_group_color(page)
                return
        except Exception:
            self._clear_tab_group_color(page)
            return

        # Create a themed icon and apply color via CSS
        icon = self._create_tab_color_icon(rgba)
        if icon is None:
            self._clear_tab_group_color(page)
            return

        if hasattr(page, "set_indicator_icon"):
            try:
                page.set_indicator_icon(icon)
                if hasattr(page, "set_indicator_tooltip"):
                    page.set_indicator_tooltip(tooltip_text)

                # Apply color to the icon using CSS
                self._apply_tab_icon_color(page, rgba, tooltip_text)
                setattr(page, "_sshpilot_group_indicator_icon", icon)
                setattr(page, "_sshpilot_group_color", rgba.to_string())
            except Exception as exc:
                logger.debug("Failed to set tab indicator icon: %s", exc)
        elif hasattr(page, "set_icon") and hasattr(page, "get_icon"):
            try:
                if not hasattr(page, "_sshpilot_original_icon"):
                    setattr(page, "_sshpilot_original_icon", page.get_icon())
                page.set_icon(icon)

                if hasattr(page, "set_indicator_tooltip"):
                    page.set_indicator_tooltip(tooltip_text)

                # Apply color to the icon using CSS
                self._apply_tab_icon_color(page, rgba, tooltip_text)
                setattr(page, "_sshpilot_group_indicator_icon", icon)
                setattr(page, "_sshpilot_group_color", rgba.to_string())
            except Exception as exc:
                logger.debug("Failed to set tab icon for group color: %s", exc)

    def _clear_tab_group_color(self, page):
        if hasattr(page, "set_indicator_icon"):
            try:
                page.set_indicator_icon(None)
                if hasattr(page, "set_indicator_tooltip"):
                    page.set_indicator_tooltip(None)
            except Exception:
                pass
        elif hasattr(page, "set_icon") and hasattr(page, "_sshpilot_original_icon"):
            try:
                original = getattr(page, "_sshpilot_original_icon")
                if original is not None:
                    page.set_icon(original)
            except Exception:
                pass

        # Clear the custom icon from the tab page
        if hasattr(page, "set_indicator_icon"):
            try:
                page.set_indicator_icon(None)
                if hasattr(page, "set_indicator_tooltip"):
                    page.set_indicator_tooltip(None)
            except Exception:
                pass

        # No CSS provider to remove since we're using direct colored icons

        setattr(page, "_sshpilot_group_indicator_icon", None)
        if hasattr(page, "_sshpilot_group_color"):
            delattr(page, "_sshpilot_group_color")

    def _create_colored_tab_icon(self, rgba: Gdk.RGBA):
        """Create a simple colored icon for the tab indicator"""
        try:
            # Use a simple approach - create a basic colored icon
            # Convert RGBA to hex for CSS
            hex_color = (
                f"#{int(rgba.red * 255):02x}{int(rgba.green * 255):02x}{int(rgba.blue * 255):02x}"
            )

            # Create a tag SVG icon with the color
            # Based on tag-symbolic.svg but with the group color
            svg_data = f"""<svg xmlns="http://www.w3.org/2000/svg" height="16px" viewBox="0 0 16 16" width="16px">
                <path d="m 1 2 v 6 l 6.691406 6.691406 c 0.1875 0.1875 0.414063 0.203125 0.597656 0.019532 l 6.382813 -6.382813 c 0.222656 -0.222656 0.207031 -0.449219 0.019531 -0.636719 l -6.691406 -6.691406 h -6 c -0.464844 0 -1 0.492188 -1 1 z m 3 0.960938 c 0.589844 0 1.070312 0.480468 1.070312 1.070312 s -0.480468 1.070312 -1.070312 1.070312 s -1.070312 -0.480468 -1.070312 -1.070312 s 0.480468 -1.070312 1.070312 -1.070312 z m 0 0" fill="{hex_color}"/>
            </svg>"""

            # Create a bytes icon from the SVG
            svg_bytes = svg_data.encode("utf-8")
            return Gio.BytesIcon.new(GLib.Bytes.new(svg_bytes))
        except Exception as exc:
            logger.debug(f"Failed to create colored tab icon: {exc}")
            # Fallback to themed icon
            return Gio.ThemedIcon.new("tag-symbolic")

    def _apply_tab_css_color(self, page, rgba: Gdk.RGBA):
        """Apply CSS color to the tab view to color indicator icons"""
        try:
            # Get the tab view
            tab_view = None
            try:
                if hasattr(self.window, "tab_view"):
                    tab_view = self.window.tab_view
            except Exception:
                pass

            if not tab_view:
                return

            # Remove any existing CSS provider
            if hasattr(tab_view, "_sshpilot_tab_css_provider"):
                tab_view.get_style_context().remove_provider(tab_view._sshpilot_tab_css_provider)

            # Create new CSS provider with the group color
            provider = Gtk.CssProvider()
            color_value = rgba.to_string()

            # Use a simple CSS rule to color indicator icons
            css_data = f"tab page indicator-icon {{ color: {color_value}; }}"
            provider.load_from_data(css_data.encode())
            tab_view.get_style_context().add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_USER)
            tab_view._sshpilot_tab_css_provider = provider

        except Exception as exc:
            logger.debug(f"Failed to apply tab CSS color: {exc}")

    def _apply_tab_icon_color(self, page, rgba: Gdk.RGBA, tooltip_text=None):
        """Apply color to tab icon by setting a colored icon"""
        try:
            # Create a colored icon
            icon = self._create_colored_tab_icon(rgba)
            if icon is None:
                self._clear_tab_group_color(page)
                return

            # Set the colored icon on the tab page
            page.set_indicator_icon(icon)
            page.set_indicator_activatable(True)
            if hasattr(page, "set_indicator_tooltip"):
                page.set_indicator_tooltip(tooltip_text or _("Group color"))

            # Store reference to the icon and color for cleanup
            setattr(page, "_sshpilot_group_indicator_icon", icon)
            setattr(page, "_sshpilot_group_color", rgba)
        except Exception as exc:
            logger.debug("Failed to apply tab icon color: %s", exc)
            self._clear_tab_group_color(page)

    def restyle_open_terminals(self):
        window = self.window
        n_pages = window.tab_view.get_n_pages() if hasattr(window.tab_view, "get_n_pages") else 0
        for index in range(n_pages):
            try:
                page = window.tab_view.get_nth_page(index)
            except Exception:
                continue
            if not page:
                continue

            terminal = page.get_child() if hasattr(page, "get_child") else None
            if terminal is None:
                continue

            connection = window.terminal_to_connection.get(terminal)
            if connection:
                color_value, group_name = self._resolve_group_color_and_name(connection)
                if group_name:
                    setattr(terminal, "group_name", group_name)
            else:
                color_value, group_name = None, None

            if hasattr(terminal, "set_group_color"):
                try:
                    terminal.set_group_color(color_value, force=True)
                except Exception as exc:
                    logger.debug("Failed to update terminal group color: %s", exc)

            tooltip = getattr(terminal, "group_name", None)
            self._apply_tab_group_color(page, color_value, tooltip=tooltip)

    def _on_disconnect_confirmed(self, dialog, response_id, connection):
        dialog.destroy()
        window = self.window
        if response_id == "disconnect" and connection in window.active_terminals:
            terminal = window.active_terminals[connection]
            terminal.disconnect()

    def disconnect_from_host(self, connection):
        window = self.window
        if connection not in window.active_terminals:
            return
        confirm_disconnect = window.config.get_setting("confirm-disconnect", True)
        if confirm_disconnect:
            host_value = getattr(
                connection,
                "hostname",
                getattr(connection, "host", getattr(connection, "nickname", "")),
            )
            dialog = Adw.MessageDialog(
                transient_for=window,
                modal=True,
                heading=_("Disconnect from {host}").format(host=connection.nickname or host_value),
                body=_("Are you sure you want to disconnect from this host?"),
            )
            dialog.add_response("cancel", _("Cancel"))
            dialog.add_response("disconnect", _("Disconnect"))
            dialog.set_response_appearance("disconnect", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("disconnect")
            dialog.set_close_response("cancel")
            dialog.connect("response", self._on_disconnect_confirmed, connection)
            dialog.present()
            mark_default_response_visible(dialog)
        else:
            terminal = window.active_terminals[connection]
            terminal.disconnect()

    # Tab management and local terminals
    def _add_terminal_tab(self, terminal_widget, title):
        try:
            from sshpilot import icon_utils

            page = self.window.tab_view.append(terminal_widget)
            page.set_title(title)
            page.set_icon(icon_utils.new_gicon_from_icon_name("utilities-terminal-symbolic"))
            self.window.show_tab_view()
            self.window.tab_view.set_selected_page(page)
            logger.info(f"Added terminal tab: {title}")
        except Exception as e:
            logger.error(f"Failed to add terminal tab: {e}")

    def create_local_terminal_for_pane(
        self, title: Optional[str] = None, cwd: Optional[str] = None
    ):
        """Create a local-shell TerminalWidget for use inside a SplitPane.

        Mirrors :meth:`show_local_terminal` but does NOT append the terminal
        to tab_view. The caller (SplitPane) embeds the returned widget in its
        own layout via ``add_terminal``. The shell starts in *cwd* when given.
        """
        effective_title = title or _("Terminal")

        class LocalConnection:
            def __init__(self):
                self.nickname = effective_title
                self.hostname = "localhost"
                self.host = self.hostname
                self.username = os.getenv("USER", "user")
                self.port = 22
                self.is_connected = True
                # Not an SSH host — never SessionType-none / forwarding-only.
                self.forwarding_only = False
                # Distinguishes from a saved SSH Connection to localhost.
                self.is_local_shell = True

        local_connection = LocalConnection()
        terminal_widget = TerminalWidget(
            local_connection, self.window.config, self.window.connection_manager
        )
        terminal_widget._local_shell_cwd = cwd
        terminal_widget.setup_local_shell()

        # Register terminal so theme/font updates and pane cleanup work,
        # mirroring show_local_terminal()/create_terminal_for_pane().
        window = self.window
        window.connection_to_terminals.setdefault(local_connection, []).append(
            terminal_widget
        )
        window.terminal_to_connection[terminal_widget] = local_connection
        window.active_terminals[local_connection] = terminal_widget
        return terminal_widget

    def show_local_terminal(
        self,
        *,
        title: Optional[str] = None,
        command: Optional[str] = None,
        pty_prompt: Optional[str] = None,
        pty_response: Optional[str] = None,
    ) -> bool:
        logger.info("Show local terminal tab")
        try:
            effective_title = title or _("Terminal")
            command_data = None
            run_command = None
            if command and str(command).strip():
                if is_windows():
                    # cmd.exe/PowerShell quoting differs from the POSIX
                    # quoting plugins build; Windows still types the line.
                    command_data = typed_command_line(str(command).strip())
                else:
                    # Run it as the tab's program (``sh -lc``), not typed
                    # into an interactive shell: typing echoes the line
                    # before the prompt and leaves the shell behind on exit.
                    run_command = str(command).strip()

            class LocalConnection:
                def __init__(self):
                    self.nickname = effective_title
                    self.hostname = "localhost"
                    self.host = self.hostname
                    self.username = os.getenv("USER", "user")
                    self.port = 22
                    self.is_connected = True
                    # Not an SSH host — never SessionType-none / forwarding-only.
                    # Without this, post-connect overlay stays on "Connecting".
                    self.forwarding_only = False
                    # Distinguishes from a saved SSH Connection to localhost.
                    self.is_local_shell = True

            local_connection = LocalConnection()
            terminal_widget = TerminalWidget(
                local_connection, self.window.config, self.window.connection_manager
            )
            if pty_prompt and pty_response is not None:
                terminal_widget._pty_autofill = (pty_prompt, pty_response)
            if run_command:
                terminal_widget.set_local_command(run_command)
            if command_data:

                def _run_command(*_args):
                    terminal_widget.feed_child_data(command_data)

                terminal_widget.connect("connection-established", _run_command)
            # Add to the tab view *before* scheduling the shell spawn so the
            # widget can map and receive a real size. Spawning first (while
            # still parentless) loses the initial prompt on a cold start.
            self._add_terminal_tab(terminal_widget, effective_title)

            # Register terminal so theme/font updates affect existing local tabs
            window = self.window
            window.connection_to_terminals.setdefault(local_connection, []).append(terminal_widget)
            window.terminal_to_connection[terminal_widget] = local_connection
            window.active_terminals[local_connection] = terminal_widget

            terminal_widget.setup_local_shell()

            GLib.idle_add(terminal_widget.show)
            # Show the terminal widget (backend-agnostic)
            GLib.idle_add(terminal_widget.show_terminal)

            def _focus_local_terminal():
                try:
                    if hasattr(terminal_widget, "get_mapped") and not terminal_widget.get_mapped():
                        return
                    terminal_widget.grab_terminal_focus()
                except Exception as focus_error:
                    logger.debug(f"Failed to focus local terminal: {focus_error}")

            # Use window's focus coordinator to avoid race conditions
            if hasattr(self.window, "_queue_focus_operation"):
                self.window._queue_focus_operation(_focus_local_terminal)
            else:
                # Fallback for older versions
                GLib.timeout_add(100, _focus_local_terminal)
            logger.info("Local terminal tab created successfully")
            return True
        except Exception as e:
            logger.error(f"Failed to show local terminal: {e}")
            try:
                dialog = Adw.MessageDialog(
                    transient_for=self.window,
                    modal=True,
                    heading=_("Error"),
                    body=_("Could not open local terminal.\n\n{error}").format(error=e),
                )
                dialog.add_response("ok", _("OK"))
                dialog.present()
            except Exception:
                pass
            return False

    # Terminal discovery (regular tabs + split-view panes)
    def _is_broadcastable_ssh_terminal(self, terminal) -> bool:
        if terminal is None:
            return False
        if not (hasattr(terminal, "backend") or hasattr(terminal, "vte")):
            return False
        connection = getattr(terminal, "connection", None)
        if connection is None:
            return False
        try:
            if terminal._is_local_terminal():
                return False
        except Exception:
            pass
        return hasattr(connection, "hostname")

    def iter_terminals(self):
        """Yield TerminalWidgets from regular tabs and split-view panes."""
        from .split_view import SplitViewTab

        tab_view = getattr(self.window, "tab_view", None)
        if tab_view is None:
            return

        try:
            n_pages = tab_view.get_n_pages()
        except Exception:
            return

        for i in range(n_pages):
            try:
                page = tab_view.get_nth_page(i)
            except Exception:
                continue
            if page is None:
                continue
            try:
                child = page.get_child()
            except Exception:
                child = None
            if child is None:
                continue

            if isinstance(child, TerminalWidget):
                yield child
            elif isinstance(child, SplitViewTab):
                yield from child.get_all_terminals()

    def iter_ssh_terminals(self):
        """Yield SSH TerminalWidgets from regular tabs and split-view panes."""
        for terminal in self.iter_terminals():
            if self._is_broadcastable_ssh_terminal(terminal):
                yield terminal

    def broadcast_tabs(self) -> list:
        """The tabs with SSH terminals, in order, for the broadcast list."""
        from .broadcast_target_list import BroadcastTab
        from .split_view import SplitViewTab

        tab_view = getattr(self.window, "tab_view", None)
        if tab_view is None:
            return []
        tabs = []
        for i in range(tab_view.get_n_pages()):
            page = tab_view.get_nth_page(i)
            child = page.get_child()
            title = page.get_title() or ""
            is_split = isinstance(child, SplitViewTab)
            if is_split:
                titled = child.get_titled_terminals()
            elif isinstance(child, TerminalWidget):
                titled = [(child, title)]
            else:
                continue
            titled = tuple(
                pair for pair in titled if self._is_broadcastable_ssh_terminal(pair[0])
            )
            if titled:
                tabs.append(BroadcastTab(title, is_split, titled))
        return tabs

    def get_focused_terminal(self):
        """Return the focused TerminalWidget from the selected main tab, if any."""
        from .split_view import SplitViewTab

        tab_view = getattr(self.window, "tab_view", None)
        if tab_view is None:
            return None

        try:
            page = tab_view.get_selected_page()
        except Exception:
            return None
        if page is None:
            return None

        try:
            child = page.get_child()
        except Exception:
            return None

        if isinstance(child, TerminalWidget):
            return child
        if isinstance(child, SplitViewTab):
            return child.get_focused_terminal()
        return None

    # Broadcast commands
    def _broadcast_sessions(self, terminals=None) -> dict:
        """``{session id: terminal}`` behind broadcast_session_ids()."""
        if terminals is None:
            candidates = self.iter_ssh_terminals()
        else:
            candidates = filter(self._is_broadcastable_ssh_terminal, terminals)
        result = {}
        for terminal_widget in candidates:
            if not getattr(terminal_widget, "is_daemon_backed", False):
                continue
            tab_state = getattr(terminal_widget, "daemon_tab_state", None)
            session_id = getattr(tab_state, "session_id", None)
            if session_id is not None:
                result.setdefault(session_id, terminal_widget)
        return result

    def broadcast_session_ids(self, terminals=None):
        """Return unique daemon session IDs from open SSH terminals.

        ``terminals`` limits it to those (a split view's panes); by default
        every tab counts.
        """
        return tuple(self._broadcast_sessions(terminals))

    def broadcast_command(
        self, command: str, *, terminals=None, on_success=None, on_error=None
    ):
        """Write a command to the existing daemon-backed terminal sessions.

        ``terminals`` limits it to those; by default every tab gets it.

        A terminal still sending earlier input, such as a large paste, gets
        the command behind it instead of in the middle: only this client can
        type into its sessions, so its own queue is the order. Those follow
        once the others were accepted, so a refusal still means nobody got it.
        """
        from .api.models.terminal import BroadcastTerminalInputRequest

        sessions = self._broadcast_sessions(terminals)
        if not command.strip() or not sessions:
            return None
        waiting = [
            terminal for terminal in sessions.values()
            if getattr(
                getattr(terminal, "_daemon_controller", None), "input_is_held", False
            ) is True
        ]
        session_ids = tuple(
            session_id for session_id, terminal in sessions.items()
            if terminal not in waiting
        )
        succeed = on_success or (lambda _result: None)

        def send_waiting(result):
            for terminal in waiting:
                if not terminal.feed_child_data((command + "\n").encode("utf-8")):
                    logger.warning("A terminal did not take a waiting broadcast")
            succeed(result)

        if not session_ids:
            send_waiting(None)
            return True
        client = getattr(self.window, "client", None)
        bridge = getattr(self.window, "client_bridge", None)
        if client is None or bridge is None:
            if on_error:
                on_error(RuntimeError("Daemon broadcast capability unavailable"))
            return None
        request = BroadcastTerminalInputRequest(session_ids, command)
        return bridge.submit(
            lambda: client.broadcast_terminal_input(request),
            on_success=send_waiting,
            on_error=on_error
            or (lambda error: logger.error("Broadcast request failed: %s", error)),
        )

    def _show_daemon_error_dialog(self, window, message):
        """Show error dialog for daemon terminal failures (no automatic fallback)."""
        # It may have been a tab being restored, which others wait for.
        restored_tab_failed = getattr(window, "_restored_tab_failed", None)
        if callable(restored_tab_failed):
            restored_tab_failed()
        try:
            dialog = Adw.AlertDialog.new(
                _("Daemon Terminal Unavailable"),
                message,
            )
            dialog.add_response("ok", _("OK"))
            dialog.add_response("prefs", _("Open Preferences"))
            dialog.set_response_appearance("prefs", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("ok")
            dialog.set_close_response("ok")

            def _respond(_dialog, response):
                if response != "prefs":
                    return
                try:
                    app = window.get_application()
                    if app is not None and hasattr(app, "on_preferences_action"):
                        app.on_preferences_action(None, None)
                    elif hasattr(window, "on_preferences_action"):
                        window.on_preferences_action(None, None)
                except Exception:
                    logger.debug(
                        "Failed to open preferences from daemon error dialog",
                        exc_info=True,
                    )

            dialog.connect("response", _respond)
            dialog.present(window)
        except Exception as e:
            logger.error(f"Failed to show daemon error dialog: {e}")

    def record_last_used(self, connection) -> None:
        """Stamp the connection's last-used time; the start page's Recent
        list is ordered by it. Called once a session is up: a terminal, or
        an embedded RDP tab (which is no terminal)."""
        # An unsaved target (quick connect, a plugin's unsaved host) has no
        # record to stamp: the daemon only answers "does not exist".
        if isinstance(getattr(connection, "transient_connection_id", None), str):
            return
        try:
            import time

            nickname = getattr(connection, "nickname", None)
            if nickname:
                self.window.client.update_connection_metadata(nickname, {"last_used": time.time()})
                welcome = getattr(self.window, "welcome_view", None)
                if welcome is not None and hasattr(welcome, "refresh_recent"):
                    welcome.refresh_recent()
        except Exception:
            logger.debug("Failed to record last-used time", exc_info=True)

    # Terminal signal handlers
    def on_terminal_connected(self, terminal):
        # Aggregate across all terminals of this connection (OR-logic) and set
        # the authoritative state in the reporting layer instead of writing the
        # boolean here.
        self.window._recompute_connection_state(terminal.connection)
        self.record_last_used(terminal.connection)
        for row in self.window._rows_for_connection(terminal.connection):
            row.update_status()
            row.queue_draw()

        if hasattr(self.window, "_hide_reconnecting_message"):
            GLib.idle_add(self.window._hide_reconnecting_message)

        self.window._is_controlled_reconnect = False
        if not getattr(self.window, "_is_controlled_reconnect", False):
            host_value = getattr(
                terminal.connection,
                "hostname",
                getattr(terminal.connection, "host", getattr(terminal.connection, "nickname", "")),
            )
            logger.info(
                f"Terminal connected: {terminal.connection.nickname} ({terminal.connection.username}@{host_value})"
            )
        else:
            logger.debug(
                f"Terminal reconnected after settings update: {terminal.connection.nickname}"
            )

        # Notify plugins (session_opened). The host dedupes reconnects by
        # terminal identity, so this is safe to call on every connect.
        try:
            host = getattr(self.window, "plugin_host", None)
            if host is not None:
                host.dispatch_session_opened(terminal)
        except Exception:
            logger.exception("Plugin session_opened dispatch failed")

        self._maybe_offer_save_connection(terminal)

    def _maybe_offer_save_connection(self, terminal):
        """After a successful CLI/ad-hoc connect, offer to save if the host is unsaved."""
        try:
            connection = getattr(terminal, "connection", None)
            if connection is None:
                return
            data = getattr(connection, "data", None) or {}
            from .cli_connect import CLI_CONNECT_FLAG

            # ``ssh user@host`` carries the CLI flag; "mosh host", "serial
            # /dev/ttyUSB0" and the other unsaved targets from the search box
            # carry only the id the daemon registered them under.
            transient = getattr(connection, "transient_connection_id", None)
            if not data.get(CLI_CONNECT_FLAG) and not isinstance(transient, str):
                return

            from .api.connection_identity import connection_id_for
            from .api.models.connections import UnsavedHostCheckRequest
            from .unsaved_host import (
                SavePromptDismissals,
                connection_destination,
                connection_target,
            )

            window = self.window
            app = window.get_application() if hasattr(window, "get_application") else None
            dismissals = getattr(app, "save_prompt_dismissals", None) if app else None
            if dismissals is None:
                dismissals = SavePromptDismissals()
                if app is not None:
                    app.save_prompt_dismissals = dismissals

            if dismissals.is_connection_dismissed(connection):
                return
            hostname, username = connection_destination(connection)
            protocol = str(getattr(connection, "protocol", "ssh") or "ssh")
            target = ()
            if protocol != "ssh":
                target = connection_target(
                    connection, self._required_protocol_fields(protocol)
                )

            bridge = getattr(window, "client_bridge", None)
            client = getattr(window, "client", None)
            if bridge is None or client is None:
                window._show_daemon_unavailable_dialog()
                return
            # A CLI-created projection receives ``id == nickname`` for UI
            # compatibility, but that is not a durable daemon identity.  Do
            # not let a hostname-shaped nickname short-circuit the
            # authoritative host/user comparison.
            if data.get(CLI_CONNECT_FLAG) or isinstance(transient, str):
                stored_id = None
            else:
                try:
                    stored_id = connection_id_for(connection)
                except Exception:
                    stored_id = None

            request = UnsavedHostCheckRequest(
                hostname=hostname,
                username=username,
                connection_id=stored_id,
                port=(
                    int(getattr(connection, "port", 22) or 22)
                    if bool(data.get("port_explicit")) or protocol != "ssh"
                    else None
                ),
                protocol=protocol,
                proxy_jump=(
                    tuple(getattr(connection, "proxy_jump", ()) or ())
                    if protocol == "ssh"
                    else ()
                ),
                target=target,
            )

            def _after_check(result):
                if result.saved:
                    return

                def _on_save(term):
                    try:
                        window.show_connection_dialog(term.connection, as_new=True)
                    except Exception:
                        logger.debug("Failed to open save connection dialog", exc_info=True)

                def _on_dismiss(term):
                    try:
                        dismissals.dismiss_connection(term.connection)
                    except Exception:
                        logger.debug("Failed to record save-prompt dismissal", exc_info=True)

                if hasattr(terminal, "show_save_connection_prompt"):
                    # Delay the reveal so the revealer is mapped by the time it
                    # fires; otherwise GTK skips the slide-up animation.
                    from gi.repository import GLib

                    def _reveal():
                        terminal.show_save_connection_prompt(
                            on_save=_on_save, on_dismiss=_on_dismiss
                        )
                        return False

                    GLib.timeout_add(600, _reveal)

            bridge.submit(
                lambda: client.check_unsaved_host(request),
                on_success=_after_check,
                on_error=lambda error: logger.info(
                    "Optional unsaved-host check skipped after daemon error: %s", error
                ),
            )
        except Exception:
            logger.debug("Save-connection offer skipped", exc_info=True)

    @staticmethod
    def _required_protocol_fields(protocol):
        """The required fields of ``protocol``'s editor, for the save check."""
        try:
            from .plugins.registry import protocol_registry

            backend = protocol_registry().get(protocol)
            fields = backend.connection_fields() if backend is not None else []
        except Exception:
            logger.debug("No fields for protocol %s", protocol, exc_info=True)
            return []
        return [
            field.key for field in fields
            if field.required and field.kind != "password"
        ]

    def _on_terminal_failed(self, terminal, error):
        logger.error(f"Connection failed: {error}")
        self._try_plugin_setup(terminal)

    def _try_plugin_setup(self, terminal):
        try:
            self._offer_plugin_setup(terminal)
        except Exception:
            logger.debug("Plugin setup check skipped", exc_info=True)

    @staticmethod
    def _ended_with_error(terminal) -> bool:
        """Whether the tab's program itself gave up, rather than being closed."""
        controller = getattr(terminal, "_daemon_controller", None)
        exit_info = getattr(getattr(controller, "tab_state", None), "exit_info", None)
        return bool(getattr(exit_info, "exit_code", None))

    def _offer_plugin_setup(self, terminal):
        """Ask the plugin behind a failed connection what is missing.

        A program to install or a sign-in is shown as an alert over the
        window; once a sign-in succeeds the tab reconnects.
        """
        from .plugins.api import ProtocolBackend
        from .plugins.registry import protocol_registry

        connection = terminal.connection
        protocol = getattr(connection, "protocol", None) or "ssh"
        registry = protocol_registry()
        backend = registry.get_or_none(protocol)
        if (
            backend is None
            or type(backend).check_setup is ProtocolBackend.check_setup
            # One failed launch can report twice.
            or getattr(terminal, "_setup_check_active", False)
        ):
            return
        client = getattr(self.window, "client", None)
        bridge = getattr(self.window, "client_bridge", None)
        connection_id = getattr(connection, "id", None)
        if client is None or bridge is None or connection_id is None:
            return
        from .gtk.setup_dialog import SetupRequiredDialog, check_setup_async

        terminal._setup_check_active = True

        def finished(*_args):
            terminal._setup_check_active = False

        def on_required(error, ctx):
            if terminal.get_root() is None:  # the tab was closed meanwhile
                finished()
                return
            alert = SetupRequiredDialog(
                terminal, error, ctx, on_ready=terminal._on_reconnect_clicked)
            alert.dialog.connect("closed", finished)

        def on_details(details):
            check_setup_async(
                backend,
                registry.plugin_id_for(protocol) or protocol,
                dict(getattr(details, "plugin_data", None) or {}),
                on_required,
                on_nothing=finished,
            )

        bridge.submit(lambda: client.get_connection(connection_id),
                      on_success=on_details, on_error=finished)

    def on_terminal_disconnected(self, terminal):
        # A tool that needs a second to find its sign-in expired has counted
        # as connected by then, so its failure arrives as a lost connection.
        if self._ended_with_error(terminal):
            self._try_plugin_setup(terminal)
        # The just-disconnected terminal has already flipped its own
        # is_connected flag; recompute the connection's aggregate state so a
        # connection with other live terminals stays CONNECTED.
        self.window._recompute_connection_state(terminal.connection)
        for row in self.window._rows_for_connection(terminal.connection):
            row.update_status()
            row.queue_draw()
        host_value = getattr(
            terminal.connection,
            "hostname",
            getattr(terminal.connection, "host", getattr(terminal.connection, "nickname", "")),
        )
        logger.info(
            f"Terminal disconnected: {terminal.connection.nickname} ({terminal.connection.username}@{host_value})"
        )

        # Notify plugins (session_closed).
        try:
            host = getattr(self.window, "plugin_host", None)
            if host is not None:
                host.dispatch_session_closed(terminal)
        except Exception:
            logger.exception("Plugin session_closed dispatch failed")

    def on_terminal_title_changed(self, terminal, title):
        page = self.window._page_for_child(terminal)
        if page:
            if getattr(page, "custom_tab_title", None):
                return
            if getattr(terminal, "is_forwarding_only_session", None) and (
                terminal.is_forwarding_only_session()
            ):
                from .forwarding_only_ui import forwarding_only_tab_title

                name = (
                    getattr(terminal.connection, "display_name", None)
                    or terminal.connection.nickname
                )
                page.set_title(forwarding_only_tab_title(str(name)))
                return
            # The tab keeps the connection's sidebar name; the shell's own
            # title goes to the tooltip. Rewriting the label when the remote
            # shell first reports its title made the tab jump just after
            # connecting.
            connection = terminal.connection
            page.set_title(
                getattr(connection, "display_name", None) or connection.nickname
            )
            tooltip = ""
            if title and title != connection.nickname:
                tooltip = _("{nickname} - {title}").format(
                    nickname=connection.nickname, title=title
                )
            if hasattr(page, "set_tooltip"):
                # Adw.TabPage tooltips are Pango markup.
                from html import escape

                page.set_tooltip(escape(tooltip, quote=False))

    def get_terminal_job_status(self, terminal):
        """
        Get the job status of a terminal.
        Only works for local terminals.

        Args:
            terminal: TerminalWidget instance

        Returns:
            dict: Job status information including idle state and status string
        """
        if not hasattr(terminal, "is_terminal_idle"):
            return {
                "is_idle": False,
                "has_active_job": False,
                "status": "UNKNOWN",
                "error": "Terminal does not support job detection",
            }

        try:
            is_idle = terminal.is_terminal_idle()
            has_active_job = terminal.has_active_job()
            status = terminal.get_job_status()

            # Check if this is an SSH terminal
            is_ssh = status == "SSH_TERMINAL"

            return {
                "is_idle": is_idle,
                "has_active_job": has_active_job,
                "status": status,
                "is_ssh_terminal": is_ssh,
                "error": None,
            }
        except Exception as e:
            return {
                "is_idle": False,
                "has_active_job": False,
                "status": "ERROR",
                "is_ssh_terminal": False,
                "error": str(e),
            }

    def get_all_terminal_job_statuses(self):
        """
        Get job status for all active terminals.
        Only local terminals will have meaningful job detection.

        Returns:
            list: List of dicts with terminal info and job status
        """
        statuses = []

        for terminal_widget in self.iter_terminals():
            if not (hasattr(terminal_widget, "backend") or hasattr(terminal_widget, "vte")):
                continue

            connection_info = (
                terminal_widget.get_connection_info()
                if hasattr(terminal_widget, "get_connection_info")
                else None
            )
            job_status = self.get_terminal_job_status(terminal_widget)
            connection = getattr(terminal_widget, "connection", None)
            page_title = getattr(connection, "nickname", None) or _("Terminal")

            statuses.append(
                {
                    "page_title": page_title,
                    "connection_info": connection_info,
                    "job_status": job_status,
                }
            )

        return statuses

    # --- Controlled reconnect after a connection edit ----------------------

    def prompt_reconnect(self, connection):
        """Ask whether to reconnect *connection* after a connection save.

        Says so when a port forward the save took away is still on: it belongs
        to the open terminals, not to the settings.
        """
        window = self.window
        by_connection = getattr(window, "connection_to_terminals", None)
        terminals = by_connection.get(connection, ()) if by_connection else ()
        sessions = tuple(
            session for session in (
                getattr(getattr(terminal, "_daemon_tab_state", None), "session_id", None)
                for terminal in terminals)
            if session is not None)
        bridge = getattr(window, "client_bridge", None)
        client = getattr(window, "client", None)
        if not sessions or bridge is None or client is None:
            self._present_reconnect_prompt(connection)
            return
        from .api.connection_identity import connection_id_for
        from .api.models.operations import CheckTerminalForwardsRequest
        from .gtk.forward_messages import leftover_forwards_message

        def present(forwards):
            # The answer takes a moment; the terminal may have gone meanwhile.
            if connection in window.active_terminals:
                self._present_reconnect_prompt(
                    connection, leftover_forwards_message(forwards, len(sessions)))

        def failed(error):
            logger.debug("Could not check the forwards of open terminals: %s", error)
            present(())

        try:
            request = CheckTerminalForwardsRequest(connection_id_for(connection), sessions)
            bridge.submit(
                lambda: client.check_terminal_forwards(request),
                on_success=present, on_error=failed,
            )
        except Exception as error:  # noqa: BLE001 - the question matters more
            failed(error)

    def _present_reconnect_prompt(self, connection, body=None):
        dialog = Adw.AlertDialog(
            heading=_("Reconnect?"),
            body=body or _("If you changed settings, you can reconnect to apply them."),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("reconnect", _("Reconnect"))
        dialog.set_response_appearance("reconnect", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("reconnect")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_reconnect_response, connection)
        dialog.present(self.window)

    def _on_reconnect_response(self, dialog, response, connection):
        """Handle response from the reconnect prompt."""
        if response != "reconnect":
            return
        self.reconnect_now(connection)

    def reconnect_now(self, connection):
        """Reconnect *connection*'s terminal with its saved settings.

        Used once the user confirmed the reconnect prompt, or chose Save and
        Connect for a connection that is already open.
        """
        window = self.window
        if connection not in window.active_terminals:
            return

        terminal = window.active_terminals.get(connection)
        if not terminal:
            logger.warning("No terminal instance found for reconnection")
            return

        # Ensure the tab for this connection is focused so the user can
        # observe the reconnection process even if another tab was
        # previously active.
        try:
            window._focus_most_recent_tab(connection)
        except Exception:
            pass

        # Set controlled reconnect flag (read by terminal.py via the root window)
        window._is_controlled_reconnect = True

        try:
            # The reconnect helper terminates the old daemon controller and
            # opens its replacement.  Do not call TerminalWidget.disconnect()
            # first: its normal tab-close policy may detach or prompt, neither
            # of which is appropriate after the user explicitly confirmed a
            # settings-change reconnect.
            logger.debug("Scheduling daemon terminal reconnection")

            def _safe_reconnect():
                try:
                    self._reconnect_terminal(connection)
                except Exception as e:
                    logger.error(f"Error during daemon reconnect: {e}")
                    GLib.idle_add(self._show_reconnect_error, connection, str(e))
                return False

            GLib.idle_add(_safe_reconnect)

        except Exception as e:
            logger.error(f"Error during reconnection: {e}")
            # Remove from active terminals if reconnection fails
            if connection in window.active_terminals:
                del window.active_terminals[connection]
            window._error_dialog(
                _("Reconnection Failed"),
                _(
                    "Failed to reconnect with the new settings. Please try connecting again manually."
                ),
            )

        finally:
            # Reset the flag after a delay to ensure it's not set during normal operations
            GLib.timeout_add(1000, self._reset_controlled_reconnect)

    def _reset_controlled_reconnect(self):
        """Reset the controlled reconnect flag"""
        self.window._is_controlled_reconnect = False

    def _reconnect_terminal(self, connection):
        """Reconnect a terminal with updated connection settings"""
        window = self.window
        if connection not in window.active_terminals:
            logger.warning(f"Connection {connection.nickname} not found in active terminals")
            return False  # Don't repeat the timeout

        terminal = window.active_terminals[connection]

        try:
            logger.debug(f"Attempting to reconnect terminal for {connection.nickname}")

            if not self._reconnect_terminal_gated(terminal):
                logger.error("Failed to reconnect with new settings")
                GLib.idle_add(self._show_reconnect_error, connection)
                return False

            logger.info(f"Successfully reconnected terminal for {connection.nickname}")

        except Exception as e:
            logger.error(f"Error reconnecting terminal: {e}", exc_info=True)
            GLib.idle_add(self._show_reconnect_error, connection, str(e))

        return False  # Don't repeat the timeout

    def _reconnect_terminal_gated(self, terminal) -> bool:
        """Unlock a locked session-backed vault before reconnecting.

        A terminal can outlive the vault's own lock (e.g. KeePassXC's idle
        timeout firing while the connection was dropped), so a reconnect must
        re-check it the same way a fresh connect does - otherwise the daemon
        finds no stored credential to hand off and falls back to a raw
        host-password prompt instead of the vault-unlock prompt.
        """
        def _do_reconnect():
            if self.reconnect_terminal(terminal) is False:
                terminal._set_connecting_overlay_visible(False)
                terminal._record_error_detail(_('Reconnect failed to start'))
                terminal._set_disconnected_banner_visible(
                    True, _('Reconnect failed to start')
                )

        # A reconnect re-opens the SSH session, so it re-runs the
        # pre-connection command as much as the first connect does: a
        # knock-gated host refuses the reconnect outright once the earlier
        # access window has closed. That now happens daemon-side, inside the
        # launch the reconnect starts.
        if self._maybe_unlock_secrets_then(_do_reconnect):
            return True
        return self.reconnect_terminal(terminal)

    def reconnect_terminal(self, terminal) -> bool:
        """Open a fresh daemon session in an existing terminal widget."""
        from .daemon_terminal_policy import (
            daemon_readiness_user_message,
        )

        connection = getattr(terminal, "connection", None)
        if connection is None:
            logger.error("Cannot reconnect terminal without a connection")
            return False

        readiness = self._ensure_daemon_terminal_ready()
        if not readiness.ready:
            message = daemon_readiness_user_message(readiness)
            logger.error("Daemon terminal reconnect unavailable: %s", message)
            return False

        old_controller = getattr(terminal, "_daemon_controller", None)
        if old_controller is not None:
            try:
                # Retire widget callbacks before the asynchronous close.  A
                # transport error while closing the old session must not mark
                # its freshly opened replacement as failed.
                old_controller._on_output = None
                old_controller._on_continuity_lost = None
                old_controller._on_state_changed = None
                old_controller._on_error = lambda error: logger.debug(
                    "Retired daemon controller close error: %s", error
                )
                old_controller.close()
            except Exception:
                logger.debug(
                    "Failed to close previous daemon session during reconnect",
                    exc_info=True,
                )

        terminal._uninstall_daemon_backend_io()
        terminal._daemon_mode = False
        terminal._daemon_controller = None
        terminal._daemon_tab_state = None
        terminal._hide_view_only_indicator()
        terminal.last_error_message = None
        terminal.connection_state_reason = ""
        terminal._set_disconnected_banner_visible(False)
        terminal._set_connecting_overlay_visible(True)
        # The old scrollback is kept, and output does not move a view the
        # user scrolled up (#1425): bring the new session's output into view.
        terminal.scroll_to_bottom()

        if isinstance(getattr(connection, "transient_connection_id", None), str):
            # An unsaved target lives in the daemon's memory only: a daemon
            # restart, or the limit on unsaved targets, may have dropped it.
            # Register it again and reconnect on the new id.
            return self._reregister_then_start(terminal, connection)
        return self._start_reconnected_session(terminal, connection)

    def _reregister_then_start(self, terminal, connection) -> bool:
        from .cli_connect import transient_request_data

        window = self.window
        data = transient_request_data(getattr(connection, "data", None) or {})

        def _registered(details):
            object.__setattr__(
                connection, "transient_connection_id", str(details.id)
            )
            self._start_reconnected_session(terminal, connection)

        def _failed(error):
            logger.warning("Could not register unsaved target again: %s", error)
            terminal._set_connecting_overlay_visible(False)
            terminal._on_connection_failed(
                getattr(error, "message", None) or str(error)
            )

        try:
            window.client_bridge.submit(
                lambda: window.plugin_connection_services.open_transient_from_data(data),
                on_success=_registered,
                on_error=_failed,
            )
        except RuntimeError as error:
            _failed(error)
            return False
        return True

    def _start_reconnected_session(self, terminal, connection) -> bool:
        window = self.window
        try:
            # The save flow re-keys every terminal from the pre-save snapshot
            # to the authoritative post-save ConnectionSummary, so the id
            # derived here is exactly the alias the daemon holds after a
            # rename.
            started = terminal.start_daemon_session(
                window.client,
                window.client_bridge,
                connection_id_for(connection),
            )
        except Exception:
            logger.exception("Failed to start replacement daemon terminal session")
            started = False

        if not started:
            terminal._set_connecting_overlay_visible(False)
            return False

        try:
            terminal.apply_theme()
            terminal.queue_terminal_draw()
        except Exception:
            logger.debug("Failed to refresh reconnected terminal theme", exc_info=True)
        return True

    def _show_reconnect_error(self, connection, error_message=None):
        """Show an error message when reconnection fails"""
        window = self.window
        # Remove from active terminals if reconnection fails
        if connection in window.active_terminals:
            del window.active_terminals[connection]

        # Update UI to show disconnected state
        for row in window._rows_for_connection(connection):
            row.update_status()

        window._error_dialog(
            _("Reconnection Failed"),
            error_message
            or _(
                "Failed to reconnect with the new settings. Please try connecting again manually."
            ),
        )
