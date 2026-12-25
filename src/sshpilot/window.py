"""
Main Window for SSH Pilot
Primary UI with connection list, tabs, and terminal management
"""

from __future__ import annotations

from .api.connection_identity import connection_id_for
import copy
import os
import logging
import shlex
import shutil  # noqa: F401  patched as sshpilot.window.shutil by tests
import sys
import time
import traceback
from datetime import datetime
from typing import TYPE_CHECKING, Optional, Dict, Any, List

if TYPE_CHECKING:
    from .api.models.connections import ConnectionSummary
    from .command_blocks import CommandBlocksPanel, CommandBlockStore
    from .terminal import TerminalWidget


import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
try:
    gi.require_version('Vte', '3.91')
    _HAS_VTE = True
except Exception:
    _HAS_VTE = False

try:
    gi.require_version('PangoFT2', '1.0')
except ValueError:  # not shipped by every GTK build (e.g. Windows)
    pass
from gi.repository import Gtk, Adw, Gio, GLib, Gdk
import threading

# Feature detection for libadwaita versions across distros
HAS_NAV_SPLIT = hasattr(Adw, 'NavigationSplitView')
HAS_OVERLAY_SPLIT = hasattr(Adw, 'OverlaySplitView')
HAS_TOOLBAR_VIEW = hasattr(Adw, 'ToolbarView')

from gettext import gettext as _, ngettext

from .accessibility import label_icon_button, set_accessible_name
from .connection_model import Connection, ConnectionState
from .gtk.connection_store import ConnectionPresentationStore
from .gtk.daemon_connection_services import DaemonConnectionServices
from .gtk.connection_runtime_status import ConnectionRuntimeStatusStore
from .config import Config
from .dialog_focus import capture_toplevels, mark_new_dialog_default_visible
from sshpilot.api.models.keys import KeyStoreScope
from sshpilot.api.models.daemon import OperationMode, SetOperationModeRequest
from sshpilot.api.models.pre_command import PRE_COMMAND_METADATA_KEYS
from .connection_display import (
    get_connection_alias,
    get_connection_host,
    format_connection_host_display,
)
from .connection_sort import (
    CONNECTION_SORT_MENU,
    CONNECTION_SORT_PRESETS,
    DEFAULT_CONNECTION_SORT,
    MANUAL_CONNECTION_SORT,
    CONNECTION_SORT_SETTING,
    apply_connection_sort as apply_sort_to_manager,
    layout_request_from_projection,
    layout_request_from_snapshot,
    load_connection_sort,
)
# Port forwarding UI is now integrated into connection_dialog.py
# ConnectionDialog is imported lazily at its use site (show_connection_dialog) so
# the connection-dialog module stays off the startup import path.
# SshCopyIdRunner/SshCopyIdWindow and ScpWindowController are imported lazily
# (see the sshcopyid_runner / scp_controller properties and their use sites) so
# the sshcopyid_window and scp_window modules stay off the startup import path.
from .groups import GroupManager
from .session_manager import SessionManager, pinned_tabs, tabs_with_pins
from .sidebar import (
    GroupRow,
    ConnectionRow,
    SectionHeaderRow,
    apply_interface_monospace_font,
    build_sidebar,
    install_sidebar_css,
    reset_connection_list_drag_session,
    sync_grip_color,
)
from .sidebar_paned import DEFAULT_MAX_WIDTH as DEFAULT_SIDEBAR_MAX_WIDTH, SidebarPaned

from .welcome_page import WelcomePage
from .actions import (
    HEADERBAR_VISIBILITY_ACTIONS,
    VIEW_VISIBILITY_ACTIONS,
    WindowActions,
    register_window_actions,
)
from .window_broadcast import WindowBroadcastMixin
from .window_session import WindowSessionMixin
from .window_help import WindowHelpMixin
from .window_file_manager import WindowFileManagerMixin
from .tab_pinning import keep_tab_group
from .window_tabs import WindowTabsMixin
from .window_fullscreen import WindowFullscreenController
from .shortcut_utils import TOGGLE_FULLSCREEN_ACTION
from .window_dialogs import (
    unminimize_window,
    WindowConfigDialogsMixin,
    resolve_app_modal_parent,  # noqa: F401  re-exported for tests / other modules
    present_for_modal_dialog,
    show_ssh_password_dialog,
)
from . import shutdown
from . import startup_timing
from .search_utils import connection_matches
from .tag_groups import effective_tags
from .shortcut_utils import (
    DOUBLE_SHIFT_SHORTCUT,
    DoubleShiftDetector,
    accel_matches_latin_fallback,
    get_primary_modifier_label,
    latin_fallback_keyvals,
)
from .platform_utils import is_windows
from .system_terminal import (
    get_default_terminal_command,
    get_user_preferred_terminal,
    find_any_terminal,
    open_system_terminal,
)
from .plugins.api import Capability as PluginCapability
from .api.capabilities import Capability as ApiCapability
from .plugins.registry import capabilities_for
logger = logging.getLogger(__name__)


def _new_key_manager(client, scope):
    # key_manager loads the whole API client stack; it is first needed once
    # the daemon confirms its operation mode, not to build the window.
    from .key_manager import KeyManager

    return KeyManager(client, scope)


def check_for_updates_async(*args, **kwargs):
    # update_checker imports urllib; the check itself runs after startup.
    from .update_checker import check_for_updates_async as implementation

    return implementation(*args, **kwargs)


def _describe_daemon_start_failure(reason: str) -> str:
    """Human-readable sentence for a ``DaemonStartupFailure`` reason string.

    Falls back to a generic sentence for reasons this map does not know
    about (including plain exception type names) instead of leaking the
    internal enum value into user-facing text.
    """
    from .daemon.launcher import DaemonStartupFailure

    messages = {
        DaemonStartupFailure.PROCESS_EXITED.value: _(
            "The background service exited unexpectedly during startup."
        ),
        DaemonStartupFailure.STARTUP_TIMEOUT.value: _(
            "The background service did not become ready in time."
        ),
        DaemonStartupFailure.HANDSHAKE_FAILED.value: _(
            "The background service did not respond correctly during startup."
        ),
        DaemonStartupFailure.INCOMPATIBLE_PROTOCOL.value: _(
            "A running background service uses an incompatible protocol version."
        ),
        DaemonStartupFailure.API_VERSION_MISMATCH.value: _(
            "A background service from a different app version is running and "
            "could not be replaced."
        ),
        DaemonStartupFailure.MISSING_CAPABILITY.value: _(
            "The running background service does not support required features."
        ),
        DaemonStartupFailure.UNSAFE_SOCKET.value: _(
            "The background service socket location is not safe to use."
        ),
        DaemonStartupFailure.INTERNAL_ERROR.value: _(
            "The background service could not be started."
        ),
    }
    return messages.get(reason, _("The background service could not be started."))


def maybe_set_native_controls(widget: Gtk.Widget, value: bool = False) -> None:
    """
    Safely configure a title-button widget, with fallback for older GTK versions.
    Only affects macOS and requires GTK 4.18+.
    """
    # Only exists in GTK 4.18+
    is_418_plus = (
        Gtk.get_major_version() > 4 or
        (Gtk.get_major_version() == 4 and Gtk.get_minor_version() >= 18)
    )

    if sys.platform == "darwin" and is_418_plus:
        try:
            widget.set_use_native_controls(value)
        except AttributeError:
            pass  # extra safety in case of odd bindings


def _decoration_layout_without_app_icon(layout: str | None) -> str:
    """Keep the desktop button layout but omit its duplicate app icon/menu."""
    raw = str(layout or 'icon:minimize,maximize,close')
    start, separator, end = raw.partition(':')
    if not separator:
        end = ''

    def filtered(side: str) -> str:
        return ','.join(
            token
            for token in (part.strip() for part in side.split(','))
            if token and token not in {'icon', 'menu'}
        )

    return f'{filtered(start)}:{filtered(end)}'


def _apply_content_window_control_layout(*controls: Gtk.WindowControls) -> None:
    """Apply the user's decoration layout without duplicating the sidebar icon."""
    try:
        settings = Gtk.Settings.get_default()
        layout = (
            settings.get_property('gtk-decoration-layout')
            if settings is not None else None
        )
    except Exception:
        layout = None
    layout = _decoration_layout_without_app_icon(layout)
    for control in controls:
        try:
            control.set_decoration_layout(layout)
        except Exception:
            logger.debug('Could not set content title-bar decoration layout', exc_info=True)


_get_connection_host = get_connection_host
_get_connection_alias = get_connection_alias
_format_connection_host_display = format_connection_host_display

# Narrowest full sidebar that still reserves space for a group row's split-view
# action and connection-row port-forwarding indicator. Below it the rows
# shed that chrome (``GroupRow.set_actions_reserved``,
# ``ConnectionRow.set_indicators_reserved``) so names keep their
# ``FULL_LABEL_MIN_CHARS`` floor — and so the sidebar's measured minimum drops
# with the group button, since the group row is what sets that minimum. Must
# stay above the floor the reserved button produces (~150px) or the two would
# fight.
_ROW_ACTIONS_MIN_WIDTH = 230

# Connections whose forwarding rules one sidebar bridge request fetches.
_SIDEBAR_FORWARDING_FETCH_CHUNK = 16

# A split sidebar rebuild (startup) builds the rows that fit the sidebar's
# height first; this is the smallest row height it assumes (a compact row).
_MIN_CONNECTION_ROW_HEIGHT = 28
# Time each idle callback of a split rebuild spends building the remaining
# rows: well under a 60 Hz frame (16.7 ms), so a slice never delays one much.
_DEFERRED_ROWS_SLICE_SECONDS = 0.008
# Rows hidden under collapsed groups cost the same to build but fill no
# height: the first part of a split rebuild stops at this many rows in all.
_SPLIT_BUILD_HIDDEN_FACTOR = 2
# Work deferred until the first frame runs anyway after this long without one.
_FIRST_PAINT_FALLBACK_MS = 5000


def _section_expanded(header) -> bool:
    """Whether a Groups/Ungrouped section header (or no header) shows its rows."""
    if header is None:
        return True
    return bool(getattr(header, '_expanded', True))


def _accelerator_label(accel: str) -> str:
    """Human-readable form of a GTK accelerator ("F11", "⌃⌘F"), for tooltips."""
    try:
        ok, keyval, mods = Gtk.accelerator_parse(accel)
        if ok and keyval:
            return Gtk.accelerator_get_label(keyval, mods)
    except Exception:
        pass
    return accel


@Gtk.Template(resource_path="/io/github/mfat/sshpilot/ui/window.ui")
class MainWindow(Adw.ApplicationWindow, WindowBroadcastMixin, WindowSessionMixin, WindowHelpMixin, WindowFileManagerMixin, WindowTabsMixin, WindowConfigDialogsMixin, WindowActions):
    """Main application window"""

    __gtype_name__ = "SshPilotMainWindow"

    toast_overlay = Gtk.Template.Child()
    main_box = Gtk.Template.Child()

    def __init__(self, *args, isolated: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        # GTK4 binds F10 to the menubar on each window; the GTK3
        # gtk-menu-bar-accel setting no longer exists. Disable it here as well
        # as on Gtk.Application.window-added so F10 reaches htop/mc/vim even
        # if this window is constructed without an application.
        try:
            self.set_handle_menubar_accel(False)
        except Exception:
            logger.debug("Could not disable handle-menubar-accel")

        # Icon theme path is already registered in main.py load_resources()
        # No need to register again here

        self.active_terminals = {}
        self.connections = []
        self._is_quitting = False  # Flag to prevent multiple quit attempts
        self._is_controlled_reconnect = False  # Flag to track controlled reconnection
        self._internal_file_manager_windows: List[Any] = []

        # Command Snippets palette
        self.command_block_store: Optional[CommandBlockStore] = None
        self.command_blocks_panel: Optional[CommandBlocksPanel] = None
        self._command_popup = None
        self._command_panel_home = None
        self._command_content_overlay = None
        self._command_sidebar_visible: bool = False
        self._cmd_blocks_toggle_btn = None
        self._broadcast_toggle_btn = None
        self._headerbar_theme_menu_button = None
        self._terminal_theme_menu_button = None
        self._headerbar_transfers_slot = None
        self._terminal_theme_chooser = None

        # Update notification
        self.update_banner = None
        self._latest_version = None

        # Initialize managers
        app = self.get_application()
        app_config = getattr(app, 'config', None) if app else None
        if app_config is not None:
            self.config = app_config
        else:
            self.config = Config()
            if app is not None:
                setattr(app, 'config', self.config)
        self._config_changed_handler = None
        self._startup_tasks_scheduled = False
        self._startup_complete = False
        self._first_window_painted = False
        self._after_first_paint_callbacks = []
        self._preferences_preload_source = 0
        self._preferences_preload_attempted = False
        self._first_paint_fallback_source = 0
        self._initial_connection_list_focus_done = False
        # Coalesces projection-reset rebuilds; see on_projection_reset.
        self._connection_list_rebuild_count = 0
        self._projection_rebuild_mark = 0
        self._projection_rebuild_pending = False
        self._start_tab_focus_idle_id = None
        self._pending_focus_operations = []
        if hasattr(self.config, 'connect'):
            try:
                self._config_changed_handler = self.config.connect('setting-changed', self._on_config_setting_changed)
            except Exception:
                self._config_changed_handler = None
        # Start with a conservative semantic scope only until the daemon
        # confirms its current operation mode.  GTK never reads config.json to
        # select an SSH root; ``_refresh_operation_mode_scope`` replaces this
        # projection after the typed client is attached.
        self._requested_operation_mode = (
            OperationMode.ISOLATED if isolated else None
        )
        # Set only when a mode change had to restart the daemon: the app then
        # restarts too, once the reconnected daemon confirms the new mode.
        self._pending_mode_change_restart = False
        self._confirmed_operation_mode = None
        self._daemon_client_generation = 0
        self._key_scope = KeyStoreScope.DEFAULT
        self.key_manager = None
        # Compatibility attribute while call sites migrate terminology. This is
        # a DTO projection, never a persistence-capable backend manager.
        self.connection_manager = ConnectionPresentationStore(
            dispatch=lambda callback: GLib.idle_add(
                lambda: (callback(), GLib.SOURCE_REMOVE)[1]
            )
        )
        self.plugin_connection_services = DaemonConnectionServices(
            self.connection_manager
        )
        self.connection_runtime_status = ConnectionRuntimeStatusStore(
            dispatch=lambda callback: GLib.idle_add(
                lambda: (callback(), GLib.SOURCE_REMOVE)[1]
            ),
            on_changed=self._on_runtime_connection_status_changed,
        )

        # Menu section that plugin pages append to (built before create_menu
        # runs during setup_ui; the host mutates it on bind).
        self._plugins_menu_section = Gio.Menu()

        # Load plugins once per process (cached on the application object so a
        # second window doesn't re-activate them) before any terminal can spawn.
        # The PluginHost (event bus + UI host) is likewise process-wide; it is
        # bound to the first window's live UI at the end of setup_ui.
        try:
            from .plugins.loader import load_plugins
            from .plugins.host import PluginHost
            host = getattr(app, 'plugin_host', None) if app else None
            if host is None:
                host = PluginHost(
                    connection_manager=self.plugin_connection_services
                )
                if app is not None:
                    setattr(app, 'plugin_host', host)
            self.plugin_host = host
            if app is not None:
                setattr(app, 'plugin_host', host)
            loaded_plugins = getattr(app, 'loaded_plugins', None) if app else None
            if loaded_plugins is None:
                loaded_plugins = load_plugins(
                    app_config=self.config,
                    connection_manager=self.plugin_connection_services,
                    plugin_host=host,
                )
                if app is not None:
                    setattr(app, 'loaded_plugins', loaded_plugins)
            self.loaded_plugins = loaded_plugins
            startup_timing.mark("plugins_loaded")
        except Exception:
            logger.exception("Plugin loading failed")
            self.loaded_plugins = []
            self.plugin_host = None

        self.group_manager = GroupManager(
            self.config,
            connection_manager=self.connection_manager,
        )
        self.session_manager = SessionManager(
            self.config,
            connection_manager=self.connection_manager,
        )
        self.client_bridge = None
        self._api_client_selection_pending = False
        self._api_client_selection_request = None
        self._client_mode_warning = None
        self._compose_api_client(app)
        if self.client is not None:
            self._attach_client_backed_services()

        # UI state
        self.active_terminals: Dict[Connection, TerminalWidget] = {}  # most recent terminal per connection
        self.connection_to_terminals: Dict[Connection, List[TerminalWidget]] = {}
        self.terminal_to_connection: Dict[TerminalWidget, Connection] = {}
        self.connection_rows = {}   # connection -> [row_widget, ...] (a connection may appear in several groups)
        self._sidebar_overlay = False   # overlay (covers content) vs side-by-side
        self._context_menu_row = None
        self._context_menu_group_rows = None
        self._context_menu_popover = None
        # Hide hosts toggle state
        try:
            self._hide_hosts = bool(self.config.get_setting('ui.hide_hosts', False))
        except Exception:
            self._hide_hosts = False

        # Active tag filter (casefolded tag key), or None for all connections
        self._tag_filter = None

        # Sorting is a display choice layered on the daemon's (manual) order:
        # every list rebuild re-applies it, so a daemon refresh never drops it.
        self._connection_sort_last = load_connection_sort(self.config)
        self.sort_button = None

        # Set up window
        self.setup_window()
        self.setup_ui()
        startup_timing.mark("window_ui_built")
        # Fullscreen is window state: exactly one controller per window owns the
        # saved chrome, the F11/Escape controllers and the top-edge exit
        # controls, so a closing terminal can never strand the window
        # fullscreen (issue #1102).
        self.fullscreen_controller = WindowFullscreenController(self)
        self.fullscreen_controller.install()
        self._setup_omnisearch_shortcut()
        self._setup_latin_fallback_shortcuts()
        self.setup_connections()
        self.setup_signals()
        # Authoritative SSH files are monitored by the daemon; GTK refreshes
        # from connection events and never installs a filesystem watcher.

        # Terminal manager handles terminal-related operations (import deferred so
        # terminal.py stays off the window module import path until __init__).
        from .terminal_manager import TerminalManager
        self.terminal_manager = TerminalManager(self)
        self._sshcopyid_runner = None  # built lazily via the sshcopyid_runner property
        self._scp_controller = None  # built lazily via the scp_controller property

        # Add action for activating connections
        self.activate_action = Gio.SimpleAction.new('activate-connection', None)
        self.activate_action.connect('activate', self.on_activate_connection)
        self.add_action(self.activate_action)

        # Register remaining window actions
        register_window_actions(self)
        # (Toasts disabled) Remove any toast-related actions if previously defined
        try:
            if hasattr(self, '_toast_reconnect_action'):
                self.remove_action('toast-reconnect')
        except Exception:
            pass

        # Connect to close request signal
        self.connect('close-request', self.on_close_request)
        # The Settings window belongs to this window; it must not outlive it
        # (a registered app window keeps the application running).
        self.connect('destroy', self._destroy_preferences_window)

        # Start with welcome view (tab view setup already shows welcome initially)

        # Schedule deferred startup behaviors
        self._schedule_startup_tasks()
        if self._api_client_selection_pending:
            self._begin_daemon_client_selection()
        elif self._client_mode_warning:
            GLib.idle_add(self._show_client_mode_warning)

        logger.info("Main window initialized")

    def _compose_api_client(self, app) -> None:
        """Select and store the client; never attach client-backed services.

        Attaching happens exactly once per selection: ``__init__`` does it for
        an already-selected client and ``_apply_client_selection`` does it for a
        newly completed asynchronous selection. Keeping attachment out of this
        method prevents the duplicate attach path (services were attached here
        *and* again in ``__init__``).
        """
        existing = getattr(app, '_api_client_selection', None) if app else None
        if existing is not None:
            self.client = existing.client
            self.client_bridge = getattr(app, '_api_client_bridge', None)
            return
        from .gtk_client_bridge import GtkClientBridge
        self.client = None
        self.client_bridge = GtkClientBridge()
        if app is not None:
            app._api_client_bridge = self.client_bridge
        self._api_client_selection_pending = True

    def _attach_client_backed_services(self) -> None:
        """Attach every client-backed frontend service for the active daemon client.

        Called for both an already-selected client (``_compose_api_client``) and
        a newly completed asynchronous selection (``_apply_client_selection``).
        The key manager is only ever built over the daemon client; when no
        client is available it stays ``None`` and there is no local fallback.
        """
        if self.client is None:
            self.key_manager = None
            return
        self.connection_manager.attach_client(self.client)
        startup_timing.mark(
            "connection_snapshot_applied",
            f"{len(self.connection_manager.connections)} connections",
        )
        self.group_manager.attach_client(self.client)
        from .gtk.group_store import GroupMutationController
        if getattr(self, "_group_mutation_controller", None) is None:
            self._group_mutation_controller = GroupMutationController(
                self.client,
                bridge=self.client_bridge,
                refresh=self.connection_manager.refresh,
                dispatch=lambda callback: GLib.idle_add(
                    lambda: (callback(), GLib.SOURCE_REMOVE)[1]
                ),
            )
            self.group_manager.set_mutation_controller(self._group_mutation_controller)
        self.connection_runtime_status.attach_client(self.client)
        self.plugin_connection_services.attach_client(self.client)
        # Key operations stay unavailable until the daemon confirms its
        # semantic mode; never construct a DEFAULT manager during a delayed
        # isolated-mode status response.
        self.key_manager = (
            _new_key_manager(self.client, self._key_scope)
            if self._confirmed_operation_mode is not None
            else None
        )
        self._refresh_operation_mode_scope()
        self.secrets_controller = self._build_secrets_controller()
        self._attach_secrets_interaction_presenter()
        self._settle_plugin_backend()

    def _settle_plugin_backend(self) -> None:
        """Release the held ``app_started`` event now that selection resolved.

        Plugins are activated during ``__init__``, long before the daemon
        client exists, so ``app_started`` is the first point at which their
        context can reach the backend."""
        host = getattr(self, 'plugin_host', None)
        if host is None:
            return
        try:
            host.notify_backend_settled()
        except Exception:
            logger.exception("Plugin backend-settled dispatch failed")

    def _replace_daemon_client(self, client) -> None:
        """Atomically rebind every long-lived frontend service to *client*.

        Reconnect used to update the projection and runtime status objects in
        isolation.  Controllers kept by Preferences, plugins, groups, keys,
        and secret interaction routing could therefore continue using the
        closed transport.  This is the one replacement lifecycle used by the
        application after a transport replacement; initial attachment still
        uses :meth:`_attach_client_backed_services` directly.
        """
        if client is None:
            raise ValueError("a daemon client is required")
        if client is getattr(self, "client", None):
            return

        old_client = getattr(self, "client", None)
        old_generation = getattr(self, "_daemon_client_generation", 0)
        controller = getattr(self, "_group_mutation_controller", None)
        if controller is not None:
            controller.close()
            self._group_mutation_controller = None
        presenter = getattr(self, "_secrets_interaction_presenter", None)
        if presenter is not None:
            presenter.close()
            self._secrets_interaction_presenter = None

        # Do not expose DEFAULT-scope key operations while the new daemon's
        # mode is still unconfirmed. The async status request below recreates
        # the manager only after the daemon confirms its semantic scope.
        self.client = client
        self._daemon_client_generation = old_generation + 1
        self._confirmed_operation_mode = None
        self.key_manager = None
        try:
            self._attach_client_backed_services()
            terminal_manager = getattr(self, "terminal_manager", None)
            if terminal_manager is not None:
                terminal_manager.rebind_client(client)
        except Exception:
            # Rebind is a prepare/commit operation.  If a dependent service
            # rejects the candidate, restore a complete old-client graph and
            # leave publication to the application layer untouched.
            logger.warning("Daemon client rebind failed; restoring old client", exc_info=True)
            failed_controller = getattr(self, "_group_mutation_controller", None)
            if failed_controller is not None:
                failed_controller.close()
            failed_presenter = getattr(self, "_secrets_interaction_presenter", None)
            if failed_presenter is not None:
                failed_presenter.close()
            self.client = old_client
            self._daemon_client_generation = old_generation
            self._confirmed_operation_mode = None
            self.key_manager = None
            if old_client is not None:
                self._attach_client_backed_services()
            raise

        preferences = getattr(self, "_preferences_window", None)
        if preferences is not None:
            preferences.set_ssh_overrides_controller(
                self._build_ssh_overrides_controller()
            )
            reset = getattr(preferences, "reset_operation_mode_confirmation", None)
            if callable(reset):
                reset()
        # File managers (and the remote editors they opened) hold the client
        # directly; without this they kept failing on the closed transport.
        try:
            from .file_manager_window import rebind_file_manager_windows

            rebind_file_manager_windows(client, getattr(self, "client_bridge", None))
        except Exception:
            logger.warning("Failed to rebind file managers to the new daemon client", exc_info=True)
        # Tabs still waiting for a daemon after a failed start.
        self._run_client_ready_callbacks(True)

    def _refresh_operation_mode_scope(self) -> None:
        """Project the daemon-confirmed mode into client-backed UI services."""
        client = self.client
        bridge = getattr(self, "client_bridge", None)
        if client is None or bridge is None:
            return
        try:
            capabilities = client.get_capabilities()
            if not capabilities.supports(ApiCapability.OPERATION_MODE):
                self._operation_mode_settled()
                return
        except Exception:
            logger.debug("Operation-mode capability is not available", exc_info=True)
            self._operation_mode_settled()
            return

        def _apply(result) -> None:
            if (
                self.client is not client
                or getattr(self, "_daemon_client_generation", 0) != generation
            ):
                logger.debug("Ignoring stale operation-mode result")
                return
            if not getattr(result, "accepted", True):
                message = getattr(
                    result,
                    "message",
                    "The daemon could not confirm operation mode",
                )
                if getattr(result, "recovery_required", False):
                    self._show_operation_mode_recovery(message)
                else:
                    logger.warning("Daemon rejected startup operation mode: %s", message)
                self._operation_mode_settled()
                return
            self._apply_confirmed_operation_mode(result.active_mode)
            requested = getattr(self, "_requested_operation_mode", None)
            if requested is not None and result.active_mode is not requested:
                bridge.submit(
                    lambda: client.set_operation_mode(
                        SetOperationModeRequest(mode=requested)
                    ),
                    on_success=self._on_startup_operation_mode_result,
                    on_error=self._on_startup_operation_mode_error,
                )
                return
            self._operation_mode_settled()

        generation = getattr(self, "_daemon_client_generation", 0)
        self._operation_mode_pending = True
        try:
            bridge.submit(client.get_operation_mode, on_success=_apply,
                          on_error=lambda _error: self._operation_mode_settled())
        except Exception:
            logger.debug("Could not request daemon operation mode", exc_info=True)
            self._operation_mode_settled()

    def _when_operation_mode_settled(self, callback) -> None:
        """Call ``callback()`` once the daemon said which mode it is in.

        The mode decides which saved-session store and which connections are
        in use. Runs at once when no answer is awaited; also runs when the
        daemon could not say.
        """
        if not getattr(self, "_operation_mode_pending", False):
            callback()
            return
        waiting = getattr(self, "_operation_mode_callbacks", None)
        if waiting is None:
            waiting = self._operation_mode_callbacks = []
        waiting.append(callback)

    def _operation_mode_settled(self) -> None:
        self._operation_mode_pending = False
        callbacks = getattr(self, "_operation_mode_callbacks", None) or []
        self._operation_mode_callbacks = []
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.exception("Operation mode callback failed")

    def _on_startup_operation_mode_result(self, result) -> None:
        if not result.accepted:
            logger.warning("Daemon rejected startup operation mode: %s", result.message)
            self._pending_mode_change_restart = False
            if getattr(result, "recovery_required", False):
                self._show_operation_mode_recovery(result.message)
            self._operation_mode_settled()
            return
        self._requested_operation_mode = None
        self._apply_confirmed_operation_mode(result.active_mode)
        self._operation_mode_settled()
        if getattr(self, "_pending_mode_change_restart", False):
            # A mode change that live sessions were blocking: the daemon was
            # restarted with the user's consent, which closed every session,
            # and it has now confirmed the new mode. The tabs those sessions
            # belonged to are still on screen holding session ids the new
            # daemon has never heard of, so start the app fresh rather than
            # leave them to fail on their next request.
            self._pending_mode_change_restart = False
            self._restart_after_operation_mode_change()
            return
        # This path also fires after a mid-session daemon restart (e.g. to
        # apply an operation-mode change that live sessions were blocking),
        # so an already-open Preferences window can be showing the stale
        # pre-restart radio state. Resync it from the daemon-confirmed mode.
        preferences = getattr(self, "_preferences_window", None)
        if preferences is not None:
            refresh = getattr(preferences, "_request_confirmed_operation_mode", None)
            if callable(refresh):
                refresh()

    def _restart_after_operation_mode_change(self) -> None:
        """Re-exec the app so it comes up in the newly selected workspace."""
        try:
            from .platform_utils import restart_app

            restart_app()
        except Exception:
            logger.error(
                "Could not restart after an operation-mode change", exc_info=True
            )

    def _on_startup_operation_mode_error(self, error) -> None:
        """Report a failed startup mode request without losing its detail."""
        self._operation_mode_settled()
        self._show_daemon_unavailable_dialog(error)

    def _apply_confirmed_operation_mode(self, mode: OperationMode) -> None:
        """Project one daemon-confirmed mode into all GTK-owned state."""
        if not isinstance(mode, OperationMode):
            raise TypeError("mode must be an OperationMode")
        self._confirmed_operation_mode = mode
        self._key_scope = (
            KeyStoreScope.ISOLATED
            if mode is OperationMode.ISOLATED
            else KeyStoreScope.DEFAULT
        )
        config_data = getattr(getattr(self, "config", None), "config_data", None)
        if isinstance(config_data, dict):
            ssh = config_data.setdefault("ssh", {})
            if isinstance(ssh, dict):
                ssh["use_isolated_config"] = mode is OperationMode.ISOLATED
        # Saved sessions name their tabs by nickname, and a nickname means a
        # different server in the two roots, so the store follows the mode.
        session_manager = getattr(self, "session_manager", None)
        if session_manager is not None:
            set_isolated = getattr(session_manager, "set_isolated", None)
            if callable(set_isolated):
                try:
                    set_isolated(mode is OperationMode.ISOLATED)
                except Exception:
                    logger.warning(
                        "Could not switch the saved-session store to %s mode",
                        mode.value,
                        exc_info=True,
                    )
        if self.client is not None:
            self.key_manager = _new_key_manager(self.client, self._key_scope)

    def _build_secrets_controller(self):
        """Build the daemon-backed secrets controller for the frontend.

        Returns ``None`` when the daemon does not advertise the secrets
        capability, so backend management stays disabled instead of falling
        back to GTK-owned secret code.
        """
        client = getattr(self, "client", None)
        if client is None:
            return None
        try:
            capabilities = client.get_capabilities()
        except Exception:
            return None
        if not capabilities.supports(ApiCapability.SECRETS_READ):
            return None
        from .gtk.secret_backends_controller import SecretBackendsController

        controller = SecretBackendsController(client)
        self._prime_secret_state(controller)
        return controller

    @staticmethod
    def _prime_secret_state(controller) -> None:
        """Populate the controller's cached secret-backend state, off-thread.

        Password dialogs read that cache to decide whether to offer "Store
        password" (``window_dialogs._secrets_persist_for``). They must not query
        it synchronously — an operation holding the daemon's secret-service lock
        would deadlock against its own prompt — so a cold cache falls back to
        "storage works", which on an SSH-Agent-Only backend offers a checkbox
        that silently stores nothing. Filling it once here means a prompt has an
        answer to read; ``load_state`` releases its lock across the RPC, so this
        never blocks the GTK thread.
        """
        def _warm():
            try:
                controller.load_state()
            except Exception:
                logger.debug("Priming secret backend state failed", exc_info=True)

        threading.Thread(target=_warm, name="secret-state-prime", daemon=True).start()

    def _attach_secrets_interaction_presenter(self) -> None:
        """Present daemon-owned secret-backend interactions app-wide.

        The presenter subscribes to the daemon event stream and claims
        interactions in the reserved ``secret-session`` namespace (unlock,
        Bitwarden login/2FA, backup passphrases). It is not session-scoped.
        """
        if self.client is None or self.client_bridge is None:
            return
        from .gtk.secrets_interaction_presenter import SecretsInteractionPresenter

        presenter = getattr(self, "_secrets_interaction_presenter", None)
        if presenter is not None:
            presenter.close()
        try:
            self._secrets_interaction_presenter = SecretsInteractionPresenter(
                self.client,
                self.client_bridge,
                self,
            )
        except Exception:
            logger.debug("Secret interaction presenter unavailable", exc_info=True)

    def _begin_daemon_client_selection(self) -> None:
        """Locate/start and validate the sole backend away from the GTK thread."""
        app = self.get_application()
        launcher = getattr(app, '_api_daemon_launcher', None) if app else None
        from . import daemon_prelaunch
        if daemon_prelaunch.ready(launcher):
            # Not here in __init__: attaching runs the snapshot RPC and builds
            # the rows on this thread, and a slow daemon must not hold the
            # window back from being presented. A high-priority idle still
            # runs after present() but ahead of the first frame.
            GLib.idle_add(
                self._apply_ready_early_client,
                launcher,
                priority=GLib.PRIORITY_HIGH_IDLE,
            )
            return
        self._submit_client_selection(launcher)

    def _submit_client_selection(self, launcher) -> None:
        from .api.client_factory import select_client
        self._api_client_selection_request = self.client_bridge.submit(
            lambda: select_client(launcher=launcher),
            on_success=self._apply_startup_client_selection,
            on_error=self._handle_client_selection_error,
            # The bridge delivers at PRIORITY_DEFAULT, ahead of the frame
            # clock: a selection that completes while the window is being
            # presented reaches the first frame.
            on_discard=lambda selection: selection.client.close(),
        )

    def _apply_ready_early_client(self, launcher):
        """Attach the entry point's early daemon client before the first frame.

        The early start (``daemon_prelaunch``) often has a connected client
        before the window is built. Taking it on the GTK thread, from an idle
        callback that runs ahead of the frame clock, lets the first frame
        already show the populated sidebar; the bridge round trip would
        deliver it only after that frame. If the early client is gone by now
        or cannot be handed over, the asynchronous selection runs instead.
        """
        if getattr(self, '_is_quitting', False):
            return GLib.SOURCE_REMOVE
        from . import daemon_prelaunch
        from .api.client_factory import select_client
        selection = None
        if daemon_prelaunch.ready(launcher):
            try:
                selection = select_client(launcher=launcher)
            except Exception:
                logger.debug("Early daemon client hand-over failed", exc_info=True)
        if selection is None:
            self._submit_client_selection(launcher)
        else:
            self._apply_startup_client_selection(selection)
        return GLib.SOURCE_REMOVE

    def _apply_startup_client_selection(self, selection) -> None:
        """Attach a selected client; the first one also builds the rows now.

        Attaching installs the store snapshot and queues its projection reset
        on an idle callback (the store dispatches its signals through
        ``GLib.idle_add``), which runs only after the next frame. For the
        first client the rows are built at once instead, so that frame
        already shows them; the queued reset then skips its rebuild (see
        ``on_projection_reset``) and only does the startup focus. Later
        selections (retry, reconnect) rebuild through the reset as usual.
        """
        self._apply_client_selection(selection)
        if self.client is None or getattr(self, '_client_rows_built', False):
            return
        self._client_rows_built = True
        # Only the rows that fit on screen before the frame; the rest follow.
        self.rebuild_connection_list(
            first_rows=self._initial_sidebar_row_budget()
        )
        self._attach_rows_generation = self._sidebar_store_generation()
        # The attach's reset is already queued at this priority, so this runs
        # right after it: the skip covers that one reset and never a later
        # one (a refresh at the same generation), even if the store dropped
        # it for a newer attach.
        GLib.idle_add(self._disarm_attach_rows_skip)
        self._mark_sidebar_populated()

    def _disarm_attach_rows_skip(self):
        self._attach_rows_generation = None
        return GLib.SOURCE_REMOVE

    def _apply_client_selection(self, selection) -> None:
        startup_timing.mark("daemon_client_received")
        if self._is_quitting:
            selection.client.close()
            return
        self.client = selection.client
        self._attach_client_backed_services()
        preferences = getattr(self, '_preferences_window', None)
        if preferences is not None:
            try:
                preferences.set_ssh_overrides_controller(
                    self._build_ssh_overrides_controller()
                )
            except Exception:
                logger.debug(
                    "Failed to attach SSH overrides controller to Preferences",
                    exc_info=True,
                )
            # Preferences is preloaded on a low-priority idle, which can win
            # the race against this first attach. Built without a client, it
            # greys out the operation-mode radios and returns; nothing else
            # would ever tell it the daemon arrived, so the modes stayed
            # unswitchable until a restart happened to lose the race. The
            # rebind path already re-asks here -- the first attach must too.
            try:
                reset = getattr(
                    preferences, "reset_operation_mode_confirmation", None
                )
                if callable(reset):
                    reset()
            except Exception:
                logger.debug(
                    "Failed to resync the Preferences operation mode",
                    exc_info=True,
                )
        self._api_client_selection_pending = False
        self._api_client_selection_request = None
        app = self.get_application()
        if app is not None:
            app._api_client_selection = selection
            if hasattr(app, 'install_api_event_subscription'):
                app.install_api_event_subscription(self.client)
        if hasattr(self, 'welcome_view') and self.welcome_view is not None:
            self.welcome_view.set_client(self.client, bridge=self.client_bridge)
        schedule = getattr(self, '_schedule_config_syntax_check', None)
        if callable(schedule):
            schedule()
        self._run_client_ready_callbacks(True)

    def when_daemon_client_ready(self, callback) -> None:
        """Call ``callback(ready)`` once a daemon client is attached.

        Runs at once when one already is. While the first selection is still
        pending (the window is shown before the daemon answers), it waits:
        ``ready`` is True after the client and its connection snapshot are
        attached, False when the selection fails.
        """
        if self.client is not None and self.client_bridge is not None:
            callback(True)
            return
        if not getattr(self, '_api_client_selection_pending', False):
            callback(False)
            return
        pending = getattr(self, '_client_ready_callbacks', None)
        if pending is None:
            pending = self._client_ready_callbacks = []
        pending.append(callback)

    def _run_client_ready_callbacks(self, ready: bool) -> None:
        callbacks = getattr(self, '_client_ready_callbacks', None) or []
        self._client_ready_callbacks = []
        for callback in callbacks:
            try:
                callback(ready)
            except Exception:
                logger.exception("Daemon client ready callback failed")

    def _handle_client_selection_error(self, error) -> None:
        """Keep the backend unavailable and expose retry/diagnostic recovery."""
        self._api_client_selection_pending = False
        self._api_client_selection_request = None
        self.client = None
        self.key_manager = None
        self._mark_daemon_unavailable()
        presenter = getattr(self, "_secrets_interaction_presenter", None)
        if presenter is not None:
            presenter.close()
            self._secrets_interaction_presenter = None
        self.secrets_controller = None
        controller = getattr(self, "_group_mutation_controller", None)
        if controller is not None:
            controller.close()
            self._group_mutation_controller = None
        self.plugin_connection_services.detach_client()
        self.connection_runtime_status.close()
        self._settle_plugin_backend()
        reason = getattr(getattr(error, 'reason', None), 'value', type(error).__name__)
        logger.error(
            "Daemon client selection failed reason=%s type=%s",
            reason,
            type(error).__name__,
        )
        frames = traceback.extract_tb(error.__traceback__)
        if frames:
            logger.debug(
                "Daemon client selection traceback (exception text redacted): %s",
                " -> ".join(
                    f"{frame.filename}:{frame.lineno} in {frame.name}"
                    for frame in frames
                ),
            )
        cause = error.__cause__ or error.__context__
        if cause is not None:
            logger.debug(
                "Daemon client selection cause type=%s code=%s",
                type(cause).__name__,
                getattr(getattr(cause, 'code', None), 'value', None),
            )
        self._client_mode_warning = _(
            "SSH Pilot requires its background service. %s "
            "Retry, restart the service, inspect diagnostics, or exit."
        ) % _describe_daemon_start_failure(reason)
        if hasattr(self, 'welcome_view') and self.welcome_view is not None:
            self.welcome_view.set_client(None)
        self._show_client_mode_warning()
        self._run_client_ready_callbacks(False)

    def _mark_daemon_unavailable(self) -> None:
        """Invalidate daemon-dependent UI state without selecting a fallback."""
        self._confirmed_operation_mode = None
        self.key_manager = None
        preferences = getattr(self, "_preferences_window", None)
        mark_unavailable = getattr(preferences, "mark_daemon_unavailable", None)
        if callable(mark_unavailable):
            mark_unavailable()

    def retry_daemon_connection(self) -> None:
        """Explicit recovery action; never changes backend ownership."""
        if self._api_client_selection_pending:
            return
        self._api_client_selection_pending = True
        if self.tabs_waiting_for_daemon():
            self._begin_opening_tabs()
        self._begin_daemon_client_selection()

    def _show_client_mode_warning(self) -> bool:
        message = self._client_mode_warning
        self._client_mode_warning = None
        if not message or self._is_quitting:
            return False
        try:
            toast = Adw.Toast.new(message)
            toast.set_timeout(0)
            # Retry is the right action for every reason, including a stale
            # peer: each attempt runs the launcher's full recovery, which
            # stops or kills a daemon that cannot serve this build before
            # starting a current one.
            toast.set_button_label(_("Retry"))
            toast.connect("button-clicked", lambda *_args: self.retry_daemon_connection())
            self.toast_overlay.add_toast(toast)
        except Exception:
            logger.warning("Unable to display daemon recovery diagnostics")
        return False

    @property
    def sshcopyid_runner(self):
        """Lazily build the ssh-copy-id runner on first use, keeping the
        sshcopyid_window module off the startup import path."""
        if self._sshcopyid_runner is None:
            from .sshcopyid_window import SshCopyIdRunner
            self._sshcopyid_runner = SshCopyIdRunner(self)
        return self._sshcopyid_runner

    @sshcopyid_runner.setter
    def sshcopyid_runner(self, value):
        # Preserve the previously-assignable public attribute (e.g. tests inject a runner).
        self._sshcopyid_runner = value

    @property
    def scp_controller(self):
        """Lazily build the SCP controller on first use, keeping the scp_window
        module off the startup import path."""
        if self._scp_controller is None:
            from .scp_window import ScpWindowController
            self._scp_controller = ScpWindowController(self)
        return self._scp_controller

    @scp_controller.setter
    def scp_controller(self, value):
        self._scp_controller = value

    def _on_config_setting_changed(self, _config, key, value):
        """Synchronize runtime state when configuration values change."""
        if key == 'command_blocks.always_show_sidebar':
            if bool(value):
                self._ensure_command_blocks_panel()
                self._toggle_command_blocks_panel(True)
            return

        if key == 'terminal.pass_through_mode':
            try:
                self._update_sidebar_accelerators()
            except Exception:
                pass
            return

        if key == 'app-theme':
            try:
                self._sync_theme_menu_button()
            except Exception:
                logger.debug("Failed to sync theme toggle button", exc_info=True)
            return

        if key == 'terminal.theme':
            self._sync_terminal_theme_selector(str(value))
            return

        if key == 'terminal.custom_themes':
            chooser = getattr(self, '_terminal_theme_chooser', None)
            if chooser is not None:
                chooser.set_themes(
                    getattr(self.config, 'terminal_themes', {}) or {},
                    str(self.config.get_setting('terminal.theme', 'default')),
                    self.config.custom_theme_keys(),
                )
            self._sync_terminal_theme_selector()
            return

    def _schedule_startup_tasks(self):
        """Schedule one-time startup behaviors such as focus and welcome state."""
        if getattr(self, '_startup_tasks_scheduled', False):
            return

        self._startup_tasks_scheduled = True

        try:
            install_sidebar_css()
        except Exception as e:
            logger.error(f"Failed to install sidebar CSS: {e}")

        try:
            apply_interface_monospace_font(self.config)
        except Exception as e:
            logger.error(f"Failed to apply interface monospace font: {e}")

        # Apply header-bar button visibility preferences now that the buttons
        # exist (split view, commands, local terminal).
        try:
            self.update_headerbar_buttons()
        except Exception as e:
            logger.error(f"Failed to apply header-bar button visibility: {e}")

        # Check startup behavior setting and show appropriate view
        try:
            startup_behavior = self.config.get_setting('app-startup-behavior', 'welcome')
        except Exception as e:
            logger.error(f"Error handling startup behavior: {e}")
            startup_behavior = 'welcome'

        # On startup, focus the appropriate widget based on preference
        if startup_behavior in ('previous-session', 'saved-session'):
            # Late focus pass once tabs (if any) have been created
            try:
                GLib.timeout_add(700, self._focus_connection_list_first_row)
            except Exception:
                pass
        elif startup_behavior == 'terminal':
            # Show terminal when explicitly requested. Create it SYNCHRONOUSLY
            # here (this runs during __init__, before the window is presented) so
            # the tab view is shown from the first frame — deferring it via
            # idle_add briefly flashed the welcome/start page first.
            try:
                self.terminal_manager.show_local_terminal()
            except Exception as e:
                logger.error(f"Failed to show local terminal on startup: {e}")

            def _focus_terminal_when_ready():
                try:
                    terminal_widget = self._get_active_terminal_widget()
                    if terminal_widget is None:
                        return
                    terminal_widget.grab_terminal_focus()
                except Exception as focus_error:
                    logger.debug(f"Failed to focus startup terminal: {focus_error}")

            # Queue terminal focus operation to avoid race conditions
            self._queue_focus_operation(_focus_terminal_when_ready)
        else:
            # Two calls: early (100 ms) for immediate visual feedback, and late
            # (700 ms, after _on_startup_complete at 500 ms) to win back focus
            # if anything else grabbed it during startup.
            try:
                GLib.timeout_add(100, self._focus_first_row_without_tabs)
                GLib.timeout_add(700, self._focus_first_row_without_tabs)
            except Exception:
                pass

        # Saved tabs name connections, which only exist once the daemon's
        # connection snapshot is attached; restoring earlier finds none of
        # them (seen in the Flatpak, where the daemon starts slower). The
        # mode says which saved-session store to read: until it is known
        # that is the default one, which has no Isolated Mode sessions.
        self._startup_restore_state = 'waiting'
        try:
            # The Start page does not wait: its pinned tabs open later.
            if startup_behavior in ('terminal', 'previous-session', 'saved-session') \
                    and self._startup_session_tabs(startup_behavior):
                self._begin_opening_tabs()
        except Exception:
            logger.debug("Could not show that tabs are opening", exc_info=True)
        try:
            self.when_daemon_client_ready(
                lambda _ready: self._when_operation_mode_settled(
                    lambda: GLib.idle_add(
                        self._restore_startup_session, startup_behavior
                    )
                )
            )
        except Exception as e:
            logger.error(f"Failed to restore session on startup: {e}")

        # Mark startup as complete after a short delay to allow all initialization to finish
        GLib.timeout_add(500, self._on_startup_complete)
        # Note: "hide sidebar on startup" is applied at split-view creation
        # (before the window is presented) so it never flashes visible.

        # If the previous run crashed, surface it once the UI has settled.
        GLib.timeout_add(1200, self._check_previous_crash)

    def _build_ssh_overrides_controller(self):
        """Build the daemon-backed SSH overrides controller for Preferences.

        Returns ``None`` when the daemon does not advertise the SSH overrides
        capability, so the SSH override controls are disabled instead of
        failing at save time.
        """
        client = getattr(self, 'client', None)
        if client is None:
            return None
        try:
            capabilities = client.get_capabilities()
        except Exception:
            return None
        if not capabilities.supports(ApiCapability.SSH_OVERRIDES_READ):
            return None
        from .gtk.ssh_overrides_controller import SshOverridesController
        return SshOverridesController(client)

    def _preload_preferences_window(self) -> bool:
        """Pre-instantiate PreferencesWindow on low-priority idle so opening Settings is instant."""
        self._preferences_preload_source = 0
        if getattr(self, '_preferences_window', None) is not None or getattr(self, '_is_quitting', False):
            return GLib.SOURCE_REMOVE
        if getattr(self, '_pending_connection_rows', None) is not None:
            # Don't stall the deferred sidebar rows; try again once they land.
            self._schedule_preferences_preload()
            return GLib.SOURCE_REMOVE
        self._preferences_preload_attempted = True
        try:
            from .preferences import PreferencesWindow
            if getattr(self, '_preferences_window', None) is None:
                controller = self._build_ssh_overrides_controller()
                self._preferences_window = PreferencesWindow(
                    self,
                    self.config,
                    ssh_overrides_controller=controller,
                )
        except Exception as exc:
            logger.debug("Preloading preferences page skipped/failed: %s", exc)
        return GLib.SOURCE_REMOVE

    def _schedule_preferences_preload(self) -> bool:
        """Warm Settings after the visible startup work has settled."""
        if (
            getattr(self, '_preferences_preload_source', 0)
            or getattr(self, '_preferences_preload_attempted', False)
            or getattr(self, '_preferences_window', None) is not None
            or getattr(self, '_is_quitting', False)
        ):
            return GLib.SOURCE_REMOVE
        self._preferences_preload_source = GLib.timeout_add(
            250, self._preload_preferences_window
        )
        return GLib.SOURCE_REMOVE

    def _check_previous_crash(self):
        """If the previous run left a crash report, offer to view/report it."""
        try:
            app = self.get_application()
            crash_path = getattr(app, '_previous_crash_report', None) if app else None
            if not crash_path:
                return False
            # Consume so the prompt only appears once per crash.
            app._previous_crash_report = None
            self._pending_crash_report = crash_path

            heading = _("SSH Pilot closed unexpectedly")
            body = _(
                "An error report from your previous session was saved. "
                "Sending it helps us find and fix the problem."
            )
            if hasattr(Adw, 'AlertDialog'):
                dialog = Adw.AlertDialog(heading=heading, body=body)
                present = lambda d: d.present(self)
            else:
                dialog = Adw.MessageDialog(
                    transient_for=self, modal=True, heading=heading, body=body)
                present = lambda d: d.present()
            dialog.add_response('dismiss', _("Not Now"))
            dialog.add_response('logs', _("View Logs…"))
            dialog.add_response('report', _("Report a Problem…"))
            dialog.set_default_response('report')
            dialog.set_close_response('dismiss')
            try:
                dialog.set_response_appearance(
                    'report', Adw.ResponseAppearance.SUGGESTED)
            except Exception:
                pass
            dialog.connect('response', self._on_previous_crash_response)
            present(dialog)
        except Exception as exc:
            logger.debug("Previous-crash check failed: %s", exc, exc_info=True)
        return False  # one-shot

    def _on_previous_crash_response(self, dialog, response):
        # NB: self.activate_action is shadowed by a SimpleAction attribute
        # (window.py: self.activate_action = Gio.SimpleAction.new(...)), so the
        # GtkWidget.activate_action() method is not callable here. Invoke the
        # handler / action object directly instead.
        try:
            if response == 'report':
                self.on_report_problem_action()
            elif response == 'logs':
                action = getattr(self, 'view_logs_action', None)
                if action is not None:
                    action.activate(None)
        except Exception as exc:
            logger.debug("Crash dialog response failed: %s", exc, exc_info=True)

    def on_report_problem_action(self, action=None, param=None):
        """Copy a diagnostic bundle (incl. crash report), then confirm before
        opening the new-issue page so the user can paste it."""
        try:
            from .log_viewer import build_report_bundle
            crash_path = getattr(self, '_pending_crash_report', None)
            bundle = build_report_bundle(crash_path)
        except Exception as exc:
            logger.error("Could not build problem report: %s", exc, exc_info=True)
            bundle = ''
        copied = False
        try:
            display = self.get_display() or Gdk.Display.get_default()
            if display is not None and bundle:
                display.get_clipboard().set(bundle)
                copied = True
        except Exception as exc:
            logger.error("Could not copy report to clipboard: %s", exc)

        heading = _("Report a Problem")
        if copied:
            body = _(
                "Diagnostic information has been copied to your clipboard.\n\n"
                "Press OK to open the issue page, then paste (Ctrl+V) it into "
                "the report."
            )
        else:
            body = _(
                "Press OK to open the issue page. You can attach your logs from "
                "Help ▸ View Logs."
            )

        if hasattr(Adw, 'AlertDialog'):
            dialog = Adw.AlertDialog(heading=heading, body=body)
            present = lambda d: d.present(self)
        else:
            dialog = Adw.MessageDialog(
                transient_for=self, modal=True, heading=heading, body=body)
            present = lambda d: d.present()
        dialog.add_response('cancel', _("Cancel"))
        dialog.add_response('open', _("OK"))
        dialog.set_default_response('open')
        dialog.set_close_response('cancel')
        try:
            dialog.set_response_appearance('open', Adw.ResponseAppearance.SUGGESTED)
        except Exception:
            pass
        dialog.connect('response', self._on_report_problem_response)
        present(dialog)

    def bind_operation_prompts(self, operation_id):
        """Show the daemon prompts of a plugin's command (see PluginHost)."""
        from .gtk.operation_prompts import bind_operation_prompts
        return bind_operation_prompts(self, operation_id)

    def _on_report_problem_response(self, dialog, response):
        if response != 'open':
            return
        try:
            Gtk.show_uri(self, 'https://github.com/mfat/sshpilot/issues/new',
                         Gdk.CURRENT_TIME)
        except Exception as exc:
            logger.error("Could not open issue tracker: %s", exc)

    def on_export_diagnostics_action(self, action=None, param=None):
        """Save a ZIP of logs + system info + redacted config for bug reports."""
        file_dialog = Gtk.FileDialog()
        file_dialog.set_title(_("Export Diagnostics"))
        file_dialog.set_initial_name(
            "sshpilot-diagnostics-%s.zip" % datetime.now().strftime('%Y%m%d-%H%M%S'))
        try:
            docs = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOCUMENTS)
            if docs:
                file_dialog.set_initial_folder(Gio.File.new_for_path(docs))
        except Exception:
            pass

        def _on_save(dialog, result):
            try:
                gfile = dialog.save_finish(result)
            except GLib.Error as exc:
                if getattr(exc, 'code', None) != 2:  # 2 = dismissed
                    logger.error("Export diagnostics dialog failed: %s", exc)
                return
            if gfile is None:
                return
            path = gfile.get_path()

            def _work():
                try:
                    from .log_viewer import build_diagnostics_zip
                    build_diagnostics_zip(path)
                    GLib.idle_add(self._on_export_diagnostics_done, True, None, path)
                except Exception as exc:
                    logger.error("Export diagnostics failed: %s", exc, exc_info=True)
                    GLib.idle_add(self._on_export_diagnostics_done, False, str(exc), path)

            threading.Thread(target=_work, daemon=True).start()

        file_dialog.save(self, None, _on_save)

    def _on_export_diagnostics_done(self, ok, error, path):
        if ok:
            dialog = Adw.MessageDialog(
                transient_for=self, modal=True,
                heading=_("Diagnostics Exported"),
                body=_("Saved to:\n{path}\n\nSecrets are redacted. Your saved connections "
                       "and SSH config are not included; a maintainer can request them "
                       "separately if needed.").format(path=path),
            )
            dialog.add_response('open', _("Open Folder"))
            dialog.add_response('ok', _("OK"))
            dialog.set_default_response('ok')
            dialog.connect(
                'response',
                lambda d, r: self._open_containing_folder(path) if r == 'open' else None)
        else:
            dialog = Adw.MessageDialog(
                transient_for=self, modal=True,
                heading=_("Export Failed"),
                body=_("Could not export diagnostics:\n{error}").format(error=error or _("Unknown error")),
            )
            dialog.add_response('ok', _("OK"))
        dialog.present()
        return False

    def _open_containing_folder(self, path):
        try:
            from .file_manager.portal_docs import open_in_file_manager

            if open_in_file_manager(path, parent=self):
                return
            folder = os.path.dirname(path) or '.'
            uri = Gio.File.new_for_path(folder).get_uri()
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except Exception as exc:
            logger.debug("Could not open containing folder: %s", exc)

    def _startup_session_tabs(self, startup_behavior) -> list:
        """The saved tabs the configured startup behavior brings back."""
        session_manager = getattr(self, 'session_manager', None)
        if session_manager is None:
            return []
        previous = session_manager.get_previous()
        data = None
        if startup_behavior == 'previous-session':
            data = previous
        elif startup_behavior == 'saved-session':
            name = self.config.get_setting('app-startup-session-name', '')
            if not name:
                # Settings showed the first session without storing it
                # (fixed there now); open what the user saw selected.
                names = session_manager.list_session_names()
                name = names[0] if names else ''
            if name:
                data = session_manager.get_session(name)
            if data is None:
                logger.info(f"Startup session '{name}' not found; using the previous one")
                data = previous
        tabs = data.get('tabs') if isinstance(data, dict) else None
        if startup_behavior == 'previous-session':
            return tabs if isinstance(tabs, list) else []
        # Pinned tabs come back whatever the app starts with.
        return tabs_with_pins(
            tabs if isinstance(tabs, list) else [], pinned_tabs(previous))

    def _session_store_isolated(self):
        return getattr(getattr(self, 'session_manager', None), 'is_isolated', None)

    def _restore_startup_session(self, startup_behavior):
        """Restore a session on startup based on the configured behavior."""
        self._startup_restore_isolated = self._session_store_isolated()
        try:
            self._undo_early_quit_save()
            tabs = self._startup_session_tabs(startup_behavior)
            if startup_behavior not in ('terminal', 'previous-session', 'saved-session'):
                self.hold_pins(tabs)
            elif tabs:
                self.restore_session(
                    {'tabs': tabs},
                    replace=startup_behavior != 'terminal',
                    startup=True)
        except Exception as e:
            logger.error(f"Failed to restore startup session: {e}")
            self._end_opening_tabs()
        finally:
            self._finish_startup_restore(startup_behavior)
        return False  # Don't repeat

    def _finish_startup_restore(self, startup_behavior) -> None:
        """Done, or without a daemon: wait for the user's Retry to bring one."""
        self._show_held_pins()
        waiting = self.tabs_waiting_for_daemon() or self.__dict__.get('_held_pins')
        if getattr(self, 'client', None) is not None or not waiting:
            self._startup_restore_state = None
            if not self.__dict__.get('_unrestored_tabs'):
                self._end_opening_tabs()
            return
        self._end_opening_tabs()
        self._startup_restore_state = 'incomplete'
        self._resume_restore_with_next_client(startup_behavior)

    def _resume_restore_with_next_client(self, startup_behavior) -> None:
        if getattr(self, '_restore_resumes_with_client', False):
            return
        self._restore_resumes_with_client = True

        def on_client(ready):
            self._restore_resumes_with_client = False
            if not ready:
                self._end_opening_tabs()
                self._resume_restore_with_next_client(startup_behavior)
                return
            self._startup_restore_state = 'waiting'
            self._when_operation_mode_settled(
                lambda: GLib.idle_add(self._resume_startup_restore, startup_behavior))

        # Not when_daemon_client_ready(): with no attempt under way it
        # answers at once that there is no daemon.
        if getattr(self, '_client_ready_callbacks', None) is None:
            self._client_ready_callbacks = []
        self._client_ready_callbacks.append(on_client)

    def _resume_startup_restore(self, startup_behavior):
        """Open the saved tabs a failed daemon start held back."""
        try:
            isolated = self._session_store_isolated()
            if isolated != self._startup_restore_isolated:
                # The daemon turned out to be in the other mode, where the
                # same names mean other servers: use that mode's session.
                self._startup_restore_isolated = isolated
                self._unrestored_tabs = []
                tabs = self._startup_session_tabs(startup_behavior)
                if self.__dict__.get('_held_pins'):
                    self.hold_pins(tabs)
                else:
                    self.restore_session({'tabs': tabs}, replace=False, startup=True)
            else:
                self.restore_waiting_tabs()
        except Exception as e:
            logger.error(f"Failed to resume the startup session: {e}")
            self._end_opening_tabs()
        finally:
            self._finish_startup_restore(startup_behavior)
        return False  # Don't repeat

    def _startup_session_still_unrestored(self) -> bool:
        """Whether the open tabs are fewer than the session being restored.

        True when the app quits before the daemon was ready (or it never
        was): saving the tabs now would replace the previous session with an
        emptier one.
        """
        state = getattr(self, '_startup_restore_state', None)
        return state == 'waiting' or (
            state == 'incomplete' and getattr(self, 'client', None) is None
        )

    def _stored_session_with_changed_pins(self):
        """The stored session, pinned as the user left it; None if unchanged.

        For a quit before the session is back: its other tabs stay as stored.
        """
        stored = current = self.session_manager.get_previous()
        if '_startup_restore_isolated' in self.__dict__:
            if self._session_store_isolated() != self._startup_restore_isolated:
                return None  # the open tabs belong to the other mode's session
            pins = pinned_tabs(self.session_for_next_start())
        else:
            if getattr(self, '_requested_operation_mode', None) is OperationMode.ISOLATED:
                return None  # that mode's session store is not in use yet
            # Not read yet, so what is open comes on top of it. A quit that
            # is called off can come here again: start from the same session.
            stored = self.__dict__.setdefault(
                '_session_before_early_quit', stored or {'tabs': []})
            # A connection may belong to a mode that is not known yet.
            pins = pinned_tabs(stored) + [
                tab for tab in pinned_tabs(self.capture_session())
                if self._opens_without_daemon(tab)]
        before = (stored or {}).get('tabs')
        before = before if isinstance(before, list) else []
        unpinned = [
            {key: value for key, value in tab.items() if key != 'pinned'}
            if isinstance(tab, dict) else tab for tab in before]
        tabs = tabs_with_pins(unpinned, pins)
        if pinned_tabs({'tabs': tabs}) == pinned_tabs(stored):
            # An earlier quit that was called off may have saved more pins.
            return stored if current not in (None, stored) else None
        return {**(stored or {}), 'tabs': tabs}

    def _undo_early_quit_save(self) -> None:
        """The quit was called off: the pins saved for it are still open."""
        stored = self.__dict__.pop('_session_before_early_quit', None)
        if stored is not None and not self._session_store_isolated() \
                and stored is not self.session_manager.get_previous():
            self.session_manager.save_previous(stored)

    def _save_session_on_quit(self) -> None:
        """Keep the open tabs for the next start."""
        try:
            if self._startup_session_still_unrestored():
                data = self._stored_session_with_changed_pins()
            else:
                data = self.session_for_next_start()
            if data is not None:
                self.session_manager.save_previous(data)
        except Exception as e:
            logger.debug(f"Failed to capture previous session on close: {e}")

    def _on_startup_complete(self):
        """Called when startup is complete - process any pending focus operations"""
        self._startup_complete = True

        # Process any pending focus operations
        for focus_op in self._pending_focus_operations:
            try:
                focus_op()
            except Exception as e:
                logger.debug(f"Failed to execute pending focus operation: {e}")

        self._pending_focus_operations.clear()

        self._run_after_first_paint(self._start_post_paint_services)
        return False  # Don't repeat

    def _start_post_paint_services(self) -> bool:
        """Start non-visual services only after the first frame was displayed."""
        self._schedule_preferences_preload()

        # Check for updates if enabled in preferences.
        try:
            from .installer_update_choice import apply_installer_choice
            apply_installer_choice(self.config)
            check_on_startup = self.config.get_setting('updates.check_on_startup', True)
            if check_on_startup:
                logger.debug("Checking for updates on startup")

                def on_update_check_complete(latest_version):
                    """Callback when startup update check completes.

                    Always route through the result handler, even when there is
                    no update. ``from_startup=True`` keeps the silent check from
                    raising a toast.
                    """
                    if latest_version is None:
                        # Nothing to install: drop what the last update left.
                        from .self_update import discard_downloads
                        discard_downloads()
                    GLib.idle_add(
                        self._handle_update_check_result, latest_version, True
                    )

                check_for_updates_async(on_update_check_complete)
            else:
                from .self_update import discard_downloads
                discard_downloads()
        except Exception as e:
            logger.debug(f"Failed to check for updates on startup: {e}")

        return False  # Don't repeat

    def _queue_focus_operation(self, focus_func):
        """Queue a focus operation to be executed after startup is complete"""
        if self._startup_complete:
            # Startup is complete, execute immediately
            try:
                focus_func()
            except Exception as e:
                logger.debug(f"Failed to execute focus operation: {e}")
        else:
            # Queue for later execution
            self._pending_focus_operations.append(focus_func)

    def _toggle_class(self, widget, name, on):
        """Helper to toggle CSS class on a widget"""
        if on:
            widget.add_css_class(name)
        else:
            widget.remove_css_class(name)


    def _first_connection_row(self) -> Optional[Gtk.ListBoxRow]:
        """Return the first row in the connection list that is a connection.

        Skips group header rows so search results that start with a matching
        group still resolve to the first matching host."""
        if not getattr(self, 'connection_list', None):
            return None
        index = 0
        while True:
            row = self.connection_list.get_row_at_index(index)
            if row is None:
                return None
            if hasattr(row, 'connection'):
                return row
            index += 1

    def _on_connection_list_nav_key(self, controller, keyval, keycode, state):
        """Keyboard handling while the connection list has focus.

        - Arrow Up from the first row returns focus to the search entry (when
          the search bar is open) so the user can keep editing the query.
        - Space selects the focused row, Ctrl/⌘+Space toggles it in the
          multi-selection (the rows are activatable, so without this the
          row's default Space binding would activate it, i.e. connect).
        - Typing a printable character starts a search (type-ahead): the search
          bar opens, takes focus, and receives the character.
        """
        if keyval in (Gdk.KEY_space, Gdk.KEY_KP_Space):
            row = self.connection_list.get_focus_child()
            if row is None:
                return False
            toggle_mask = (
                Gdk.ModifierType.CONTROL_MASK
                | getattr(Gdk.ModifierType, 'META_MASK', 0)
            )
            try:
                if state & toggle_mask:
                    # Toggle the focused row in the multi-selection.
                    if row in self.connection_list.get_selected_rows():
                        self.connection_list.unselect_row(row)
                    else:
                        self.connection_list.select_row(row)
                else:
                    self._select_only_row(row)
            except Exception:
                logger.debug("Space selection handling failed", exc_info=True)
            return True
        if keyval in (Gdk.KEY_Up, Gdk.KEY_KP_Up):
            if (
                getattr(self, 'search_container', None)
                and self.search_container.get_visible()
                and getattr(self, 'search_entry', None)
                and getattr(self, 'connection_list', None)
            ):
                first_row = self.connection_list.get_row_at_index(0)
                focused = self.connection_list.get_focus_child()
                if first_row is not None and focused is first_row:
                    self.search_entry.grab_focus()
                    text = self.search_entry.get_text()
                    if text:
                        self.search_entry.select_region(0, len(text))
                    return True
            return False

        # Type-ahead: a printable key starts/continues a search.
        if not getattr(self, 'search_entry', None):
            return False
        shortcut_modifiers = (
            Gdk.ModifierType.CONTROL_MASK
            | Gdk.ModifierType.ALT_MASK
            | getattr(Gdk.ModifierType, 'META_MASK', 0)
            | getattr(Gdk.ModifierType, 'SUPER_MASK', 0)
        )
        if state & shortcut_modifiers:
            return False
        unicode_point = Gdk.keyval_to_unicode(keyval)
        if not unicode_point:
            return False
        char = chr(unicode_point)
        # Skip control chars and Space (Space toggles row selection in the list).
        if not char.isprintable() or char == ' ':
            return False
        self.activate_search_entry()
        self.search_entry.set_text(self.search_entry.get_text() + char)
        self.search_entry.set_position(-1)
        return True

    def _focus_is_in_connection_list(self) -> bool:
        """Return True if keyboard focus is currently on/within the connection list."""
        if not getattr(self, 'connection_list', None):
            return False
        try:
            widget = self.get_focus()
        except Exception:
            return False
        while widget is not None:
            if widget is self.connection_list:
                return True
            widget = widget.get_parent()
        return False

    def _on_focus_visible_changed(self, *args) -> None:
        """Keep the keyboard focus ring visible while navigating the connection list.

        GTK hides the window's focus-visible state after a few seconds of
        keyboard inactivity. While the user is navigating the connection list
        that reads as the selection being lost, so re-assert it as long as
        focus remains inside the list."""
        try:
            if self.get_focus_visible():
                return
            if self._focus_is_in_connection_list():
                self.set_focus_visible(True)
        except Exception:
            pass

    def _select_only_row(self, row: Optional[Gtk.ListBoxRow]) -> None:
        """Select only the provided row, clearing any other selections."""
        if not row or not getattr(self, 'connection_list', None):
            return

        try:
            if hasattr(self.connection_list, 'unselect_all'):
                self.connection_list.unselect_all()
        except Exception:
            pass

        try:
            self.connection_list.select_row(row)
        except Exception:
            pass

    def _get_selected_connection_rows(self) -> List[Gtk.ListBoxRow]:
        """Return all selected rows that represent connections."""
        if not getattr(self, 'connection_list', None):
            return []

        try:
            selected_rows = list(self.connection_list.get_selected_rows())
        except Exception:
            selected_row = self.connection_list.get_selected_row()
            selected_rows = [selected_row] if selected_row else []

        return [row for row in selected_rows if hasattr(row, 'connection')]

    def _get_selected_group_rows(self) -> List[Gtk.ListBoxRow]:
        """Return all selected rows that represent groups."""
        if not getattr(self, 'connection_list', None):
            return []

        try:
            selected_rows = list(self.connection_list.get_selected_rows())
        except Exception:
            selected_row = self.connection_list.get_selected_row()
            selected_rows = [selected_row] if selected_row else []

        return [row for row in selected_rows if hasattr(row, 'group_id')]

    def _get_target_connection_rows(self, prefer_context: bool = False) -> List[Gtk.ListBoxRow]:
        """Return rows targeted by the current action, respecting context menus."""
        rows = self._get_selected_connection_rows()
        context_row = getattr(self, '_context_menu_row', None)

        if context_row and hasattr(context_row, 'connection'):
            if rows and context_row in rows:
                return rows
            if prefer_context or not rows:
                return [context_row]

        return rows

    def _get_target_group_rows(self, prefer_context: bool = False) -> List[Gtk.ListBoxRow]:
        """Return real group rows targeted by the current action.

        Tag rows carry a synthetic ``group_id`` and nothing to mutate, so they
        never target a group action. A context menu opened on a row inside an
        existing multi-selection keeps that selection; opened elsewhere it
        narrows to the row the user actually clicked.
        """
        snapshot = getattr(self, '_context_menu_group_rows', None)
        if snapshot:
            return list(snapshot)

        rows = [
            row for row in self._get_selected_group_rows()
            if not getattr(row, 'is_tag_group', False)
        ]
        context_row = getattr(self, '_context_menu_group_row', None)
        if (context_row is not None
                and hasattr(context_row, 'group_id')
                and not getattr(context_row, 'is_tag_group', False)):
            if rows and context_row in rows:
                return rows
            if prefer_context or not rows:
                return [context_row]

        return rows

    def _connections_from_rows(self, rows: List[Gtk.ListBoxRow]) -> List[Connection]:
        """Return unique connections represented by the provided rows."""
        connections: List[Connection] = []
        seen_ids = set()
        for row in rows:
            connection = getattr(row, 'connection', None)
            if connection and id(connection) not in seen_ids:
                seen_ids.add(id(connection))
                connections.append(connection)
        return connections

    def _get_target_connections(self, prefer_context: bool = False) -> List[Connection]:
        """Return connection objects targeted by the current action."""
        rows = self._get_target_connection_rows(prefer_context=prefer_context)
        return self._connections_from_rows(rows)

    def _reload_ssh_config(self, create_missing=True):
        """Compatibility callback: refresh only from the attached daemon."""
        try:
            self.connection_manager.refresh()
            self.group_manager.bind_connections(self.connection_manager.get_connections())
            self.rebuild_connection_list()
        except Exception as error:
            logger.error("Failed to refresh daemon connection state: %s", error)

    def _observe_and_reload_ssh_config(self):
        """Compatibility callback for dialogs; no local file is observed."""
        self._reload_ssh_config()

    def _teardown_ssh_config_monitor(self):
        """Compatibility no-op: GTK never creates configuration monitors."""

    def _rows_for_connection(self, connection) -> List[Gtk.ListBoxRow]:
        """Return every visible row representing ``connection``.

        A connection can be shown in more than one group, so several rows may
        map to the same connection object.
        """
        rows = self.connection_rows.get(connection)
        if not rows:
            return []
        if isinstance(rows, list):
            return list(rows)
        return [rows]

    def _select_opened_connection(self, connection, *, focus=False) -> bool:
        """Reveal one occurrence of the connection, optionally focusing its row."""
        self.complete_pending_connection_rows()
        pending = getattr(self, "_sidebar_reveal_tick", None)
        if pending:
            self.connection_list.remove_tick_callback(pending)
            self._sidebar_reveal_tick = None
        rows = self._rows_for_connection(connection)
        if not rows:
            return False
        self._sidebar_scroll_request = object()
        visible = [row for row in rows if row.get_visible()]
        if visible:
            target = next((row for row in visible if row.is_selected()), visible[0])
        else:
            target = rows[0]
            group_id = getattr(target, "_group_id", None)
            section_id = "groups" if group_id else "ungrouped"
            ancestors = set()
            while group_id and group_id not in ancestors:
                ancestors.add(group_id)
                group_id = self.group_manager.groups.get(group_id, {}).get("parent_id")
            # Headers precede their children, so parents expand first.
            for header in self.connection_list:
                if isinstance(header, SectionHeaderRow) and header.section_id == section_id:
                    header.set_expanded(True)
                elif isinstance(header, GroupRow) and header.group_id in ancestors:
                    header.set_expanded(True)
        if not target.is_selected() or focus:
            self._select_only_row(target)

        # A tick runs before layout. Let one layout pass after expansion, then
        # clamp the adjustment to the allocated row without moving terminal focus.
        frames = 0
        target_group = getattr(target, "_group_id", None)

        def reveal(listbox, _clock):
            nonlocal frames
            frames += 1
            if frames == 1:
                return GLib.SOURCE_CONTINUE
            # Clearing search can rebuild the list again before the next frame.
            for row in self._rows_for_connection(connection):
                if not row.is_selected() or getattr(row, "_group_id", None) != target_group:
                    continue
                viewport = listbox.get_ancestor(Gtk.Viewport)
                if viewport is not None:
                    ok, bounds = row.compute_bounds(viewport.get_child())
                    if ok and bounds.get_height() > 0:
                        top = bounds.get_y()
                        viewport.get_vadjustment().clamp_page(top, top + bounds.get_height())
                    elif frames < 5:
                        return GLib.SOURCE_CONTINUE
                if focus:
                    row.grab_focus()
                break
            self._sidebar_reveal_tick = None
            return GLib.SOURCE_REMOVE

        self._sidebar_reveal_tick = self.connection_list.add_tick_callback(reveal)
        return True

    def _primary_row_for_connection(self, connection) -> Optional[Gtk.ListBoxRow]:
        """Return the first row representing ``connection`` (or ``None``)."""
        rows = self._rows_for_connection(connection)
        return rows[0] if rows else None

    def _determine_neighbor_connection_row(
        self, target_rows: List[Gtk.ListBoxRow]
    ) -> Optional[Gtk.ListBoxRow]:
        """Find the closest remaining connection row after deleting target_rows."""
        if not target_rows or not getattr(self, 'connection_list', None):
            return None

        try:
            all_rows = list(self.connection_list)
        except Exception:
            # If iteration fails, fall back to default behavior.
            return None

        if not all_rows:
            return None

        index_map = {row: idx for idx, row in enumerate(all_rows)}
        target_indexes = sorted(
            index_map[row]
            for row in target_rows
            if row in index_map
        )

        if not target_indexes:
            return None

        max_index = target_indexes[-1]
        min_index = target_indexes[0]

        # Try to find the next connection row after the targeted range.
        for idx in range(max_index + 1, len(all_rows)):
            row = all_rows[idx]
            if hasattr(row, 'connection') and row not in target_rows:
                return row

        # Fall back to previous connection rows before the targeted range.
        for idx in range(min_index - 1, -1, -1):
            row = all_rows[idx]
            if hasattr(row, 'connection') and row not in target_rows:
                return row

        return None

    def _disconnect_connection_terminals(self, connection: Connection) -> None:
        """Disconnect all tracked terminals for a connection."""
        try:
            for term in list(self.connection_to_terminals.get(connection, [])):
                try:
                    if hasattr(term, 'disconnect'):
                        term.disconnect()
                except Exception:
                    pass

            term = self.active_terminals.get(connection)
            if term and hasattr(term, 'disconnect'):
                try:
                    term.disconnect()
                except Exception:
                    pass
        except Exception:
            pass

    def _prompt_delete_connections(
        self,
        connections: List[Connection],
        neighbor_row: Optional[Gtk.ListBoxRow] = None,
    ) -> None:
        """Show a confirmation dialog for deleting one or more connections."""
        unique_connections: List[Connection] = []
        seen_ids = set()
        for connection in connections:
            if connection and id(connection) not in seen_ids:
                seen_ids.add(id(connection))
                unique_connections.append(connection)

        if not unique_connections:
            return

        # A connection in a read-only SSH config (Home Manager) cannot be
        # removed here: explain that instead of asking to confirm a delete
        # that can only fail.
        from .gtk.ssh_config_access_messages import (
            is_config_read_only,
            read_only_body,
            read_only_heading,
        )
        unavailable = bool(getattr(self, '_ssh_config_unavailable', None))
        if unavailable or any(is_config_read_only(c) for c in unique_connections):
            self._error_dialog(
                read_only_heading(unavailable), read_only_body(unavailable)
            )
            return

        active_connections = [
            connection
            for connection in unique_connections
            if getattr(connection, 'is_connected', False)
            or bool(self.connection_to_terminals.get(connection, []))
        ]

        if active_connections:
            heading = _('Remove host?') if len(unique_connections) == 1 else _('Remove connections?')
            body = _('Close connections and remove host?') if len(unique_connections) == 1 else _(
                'Close connections and remove the selected hosts?'
            )
            dialog = Adw.MessageDialog(
                transient_for=self,
                modal=True,
                heading=heading,
                body=body,
            )
            dialog.add_response('cancel', _('Cancel'))
            dialog.add_response('close_remove', _('Close and Remove'))
            dialog.set_response_appearance('close_remove', Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response('close_remove')
            dialog.set_close_response('cancel')
        else:
            heading = _('Delete Connection?') if len(unique_connections) == 1 else _('Delete Connections?')
            if len(unique_connections) == 1:
                nickname = unique_connections[0].nickname if hasattr(unique_connections[0], 'nickname') else ''
                body = _('Are you sure you want to delete "{}"?').format(nickname)
            else:
                body = _('Are you sure you want to delete the selected connections?')

            dialog = Adw.MessageDialog.new(self, heading, body)
            dialog.add_response('cancel', _('Cancel'))
            dialog.add_response('delete', _('Delete'))
            dialog.set_response_appearance('delete', Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response('cancel')
            dialog.set_close_response('cancel')

        payload = {
            'connections': unique_connections,
            'neighbor_row': neighbor_row,
        }
        dialog.connect('response', self.on_delete_connection_response, payload)
        dialog.present()


    def _on_connection_list_key_pressed(self, controller, keyval, keycode, state):
        """Handle key presses in the connection list"""

        # Handle Enter key specifically
        if keyval == Gdk.KEY_Return or keyval == Gdk.KEY_KP_Enter:
            selected_row = self.connection_list.get_selected_row()
            if selected_row and hasattr(selected_row, 'connection'):
                self._return_to_tab_view_if_welcome()
                connection = selected_row.connection
                self._focus_most_recent_tab_or_open_new(connection)
                return True  # Consume the event to prevent row-activated
            return False  # Allow group rows to be handled by row-activated

        # Handle deletion keys to remove selected connections
        if keyval in (
            Gdk.KEY_Delete,
            Gdk.KEY_KP_Delete,
            Gdk.KEY_BackSpace,
        ):
            target_rows = self._get_target_connection_rows()
            connections = self._connections_from_rows(target_rows)

            if connections:
                neighbor_row = self._determine_neighbor_connection_row(target_rows)
                self._prompt_delete_connections(connections, neighbor_row)
                return True

            return False
        return False



        # Sidebar toggle action registered via register_window_actions

    def setup_window(self):
        """Configure main window properties"""
        self.set_title('SSH Pilot')
        self.set_icon_name('io.github.mfat.sshpilot')

        # Load window geometry
        geometry = self.config.get_window_geometry()
        self.set_default_size(geometry['width'], geometry['height'])
        self.set_resizable(True)

        # Connect window state signals
        self.connect('notify::default-width', self.on_window_size_changed)
        self.connect('notify::default-height', self.on_window_size_changed)
        # Ensure initial focus after the window is mapped
        try:
            self.connect('map', lambda *a: GLib.timeout_add(200, self._focus_connection_list_first_row))
        except Exception:
            pass

        # Tab navigation shortcuts are handled by application actions (see sshpilot/main.py)

    def _sync_ssh_config_link_notice(self, manager=None):
        """Explain an empty list caused by an SSH config the daemon can't read.

        The daemon names why (a link it can't follow -- inside the Flatpak
        usually a NixOS Home Manager link into /nix/store --, a folder or
        file that refuses access, a folder the sandbox doesn't share, an
        unreadable include, a config it can't parse) and the path at fault.
        Without this the list is just empty.
        """
        try:
            snapshot = (manager or self.connection_manager).snapshot()
            reason = getattr(snapshot, 'ssh_config_unavailable', None)
            path = str(getattr(snapshot, 'ssh_config_unavailable_path', '') or '')
        except Exception:
            reason, path = None, ''
        self._ssh_config_unavailable = (reason, path) if reason is not None else None
        container = getattr(self, 'ssh_config_banner_container', None)
        if container is None:
            return
        banner = self.ssh_config_link_banner
        if reason is None:
            if banner is not None:
                banner.set_revealed(False)
            container.set_visible(False)
            return
        from .gtk.ssh_config_access_messages import (
            details_button_label,
            unavailable_banner_title,
        )
        from .platform.detect import is_flatpak
        if banner is None:
            banner = Adw.Banner()
            try:
                banner.set_use_markup(False)
            except Exception:
                pass
            banner.set_button_label(details_button_label())
            banner.connect('button-clicked', self._on_ssh_config_link_details)
            container.append(banner)
            self.ssh_config_link_banner = banner
        banner.set_title(unavailable_banner_title(reason, is_flatpak()))
        container.set_visible(True)
        banner.set_revealed(True)

    def _schedule_config_syntax_check(self) -> None:
        """Ask whether OpenSSH accepts the config shortly after the store settles.

        Store refreshes come in bursts; one check follows the last of them.
        """
        notice = getattr(self, '_config_syntax_notice', None)
        if notice is None:
            return
        if getattr(self, '_config_syntax_check_timer', 0):
            GLib.source_remove(self._config_syntax_check_timer)

        def fire():
            self._config_syntax_check_timer = 0
            if self._daemon_ready():
                notice.check()
            return False

        self._config_syntax_check_timer = GLib.timeout_add(1000, fire)

    def _on_active_for_config_syntax(self, *_args) -> None:
        """Ask again whether OpenSSH accepts the config on return to the window.

        A file corrected in another program changes no connection, so the
        daemon announces nothing; coming back to this window is the cue.
        """
        notice = getattr(self, '_config_syntax_notice', None)
        if notice is None or not self.is_active() or not self._daemon_ready():
            return
        logger.debug("Window active again: asking whether OpenSSH accepts the config")
        notice.check()

    def _on_ssh_config_link_details(self, *_args):
        from .gtk.ssh_config_access_messages import (
            copy_command_label,
            fix_command,
            unavailable_details_body,
            unavailable_details_heading,
        )
        from .platform.detect import is_flatpak

        if not self._ssh_config_unavailable:
            return
        reason, path = self._ssh_config_unavailable
        flatpak = is_flatpak()
        command = fix_command(reason, path, flatpak)
        dialog = Adw.MessageDialog(
            transient_for=self,
            modal=True,
            heading=unavailable_details_heading(reason),
            body=unavailable_details_body(reason, path, flatpak),
        )
        if command:
            dialog.add_response('copy', copy_command_label())
            dialog.set_response_appearance('copy', Adw.ResponseAppearance.SUGGESTED)
        dialog.add_response('close', _('_Close'))
        dialog.set_default_response('copy' if command else 'close')
        dialog.set_close_response('close')

        def _on_response(_dialog, response):
            if response != 'copy':
                return
            try:
                self.get_clipboard().set(command)
                self.toast_overlay.add_toast(Adw.Toast.new(_('Copied to clipboard')))
            except Exception:
                logger.warning("Could not copy the SSH config fix command")

        dialog.connect('response', _on_response)
        dialog.present()

    def _ensure_update_banner(self):
        """Build the update banner only when an update is ready to display."""
        if getattr(self, 'update_banner', None) is not None:
            return self.update_banner
        banner = Adw.Banner()
        banner.set_revealed(False)
        overlay = Gtk.Overlay()
        overlay.set_child(banner)
        dismiss_button = Gtk.Button(label=_('Dismiss'))
        dismiss_button.set_halign(Gtk.Align.START)
        dismiss_button.set_valign(Gtk.Align.CENTER)
        dismiss_button.set_margin_start(12)
        dismiss_button.connect('clicked', self._on_update_banner_dismiss)
        overlay.add_overlay(dismiss_button)
        # Download progress, along the banner's bottom edge.
        progress = Gtk.ProgressBar(visible=False, can_target=False)
        progress.add_css_class('osd')
        progress.set_valign(Gtk.Align.END)
        overlay.add_overlay(progress)
        self.update_banner_container.append(overlay)
        self.update_progress_bar = progress
        self.update_banner = banner
        self.update_banner_dismiss_button = dismiss_button
        return banner

    def setup_ui(self):
        """Set up the user interface"""
        # Outer skeleton (ToastOverlay -> main_box) is in the template; the split
        # view, custom title bar, banners, sidebar, and tabs are appended below.
        main_box = self.main_box

        # Keep stable slots in the content hierarchy, but do not construct the
        # hidden banners and their controls until they are actually displayed.
        self.update_banner = None
        self.update_banner_dismiss_button = None
        self.update_banner_container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL
        )
        self.update_banner_container.set_visible(False)
        # SSH config the daemon cannot read (#1373); built on first use.
        self.ssh_config_link_banner = None
        self._ssh_config_unavailable = None
        self.ssh_config_banner_container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL
        )
        self.ssh_config_banner_container.set_visible(False)
        self._config_syntax_check_timer = 0
        # A line OpenSSH rejects: no SSH connection starts until it is fixed.
        self.config_syntax_banner_container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL
        )
        self.config_syntax_banner_container.set_visible(False)
        from .gtk.config_syntax_notice import ConfigSyntaxNotice
        self._config_syntax_notice = ConfigSyntaxNotice(
            self, self.config_syntax_banner_container
        )
        self.connect('notify::is-active', self._on_active_for_config_syntax)

        # macOS creates a real header bar for native fullscreen. It is attached
        # above the tab row only while fullscreen, giving the menu-bar spacer
        # and top-edge reveal workaround a stable title-bar surface.
        self._macos_header_bar = None
        self._macos_fullscreen_header_attached = False
        if sys.platform == 'darwin':
            self._macos_header_bar = Adw.HeaderBar()
            self._macos_header_bar.add_css_class('content-titlebar')
            maybe_set_native_controls(self._macos_header_bar, False)

        # Custom one-row title/tab bar. Gtk.WindowHandle supplies window dragging,
        # double-click maximise and the title-bar context menu; WindowControls
        # on both sides follow the desktop's configured button placement. The
        # centre stack shows either the full-width tab bar or an empty
        # draggable region.
        self.header_bar = Gtk.WindowHandle()
        self.header_bar.add_css_class('content-titlebar')
        self._content_header_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=0,
        )
        self._content_header_box.add_css_class('toolbar')
        # Keep the titlebar height stable when the Start tab hides the tab bar.
        # Adw.TabBar's natural height includes its tab-pill padding, so without
        # this floor the empty title-stack state becomes visibly shorter.
        self._content_header_box.set_size_request(-1, 46)

        self._window_controls_start = Gtk.WindowControls.new(Gtk.PackType.START)
        self._window_controls_end = Gtk.WindowControls.new(Gtk.PackType.END)
        _apply_content_window_control_layout(
            self._window_controls_start,
            self._window_controls_end,
        )
        maybe_set_native_controls(self._window_controls_start, False)
        maybe_set_native_controls(self._window_controls_end, False)

        # Match Adwaita's headerbar start-box spacing (6px) so the gap between
        # the sidebar toggle and the local-terminal button equals the gap from
        # that button to the first tab (home); see _headerbar_start_and_title.
        self._headerbar_start_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
        )
        self._headerbar_end_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=0,
        )

        # This titlebar is a hand-built GtkBox, not an AdwHeaderBar, so nothing
        # centres its children: GtkBox defaults them to Gtk.Align.FILL and they
        # stretch to the full 46px row. A flat button then paints its hover
        # highlight 46px tall next to a 34px tab pill, and sits 6px higher than
        # the pills it lines up with. AdwHeaderBar centres both its packed
        # widgets and its window controls at their natural 34px; match that so
        # every element in the row shares the tab pills' baseline.
        for _row_widget in (
            self._window_controls_start,
            self._window_controls_end,
            self._headerbar_start_box,
            self._headerbar_end_box,
        ):
            _row_widget.set_valign(Gtk.Align.CENTER)

        self._content_title_stack = Gtk.Stack()
        self._content_title_stack.set_hexpand(True)
        self._content_title_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self._content_empty_title = Gtk.Box()
        self._content_title_stack.add_named(self._content_empty_title, 'empty')
        self._content_title_stack.set_visible_child_name('empty')

        self._content_header_box.append(self._window_controls_start)
        # The start controls and the tabs share a box with a tighter gap
        # (2px, not the row's 6px), so the sidebar-toggle -> terminal and
        # terminal -> first tab gaps match without changing the spacing around
        # the window controls. This replaces a -4px margin on the tab bar,
        # which GTK warns about on every measure ("adjusted size ... must not
        # decrease below ...", #1423).
        self._headerbar_start_and_title = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=2,
        )
        self._headerbar_start_and_title.append(self._headerbar_start_box)
        self._headerbar_start_and_title.append(self._content_title_stack)
        self._content_header_box.append(self._headerbar_start_and_title)
        self._content_header_box.append(self._headerbar_end_box)
        self._content_header_box.append(self._window_controls_end)
        self.header_bar.set_child(self._content_header_box)
        self._tab_bar_in_custom_titlebar = True

        # Sidebar control is a flat Gtk.Button (Planify-style), not a
        # ToggleButton — toggles keep Adwaita's :checked fill even with .flat.
        self.sidebar_toggle_button = Gtk.Button()
        self.sidebar_toggle_button.set_can_focus(False)
        self.sidebar_toggle_button.add_css_class('flat')

        # Sidebar always starts visible
        sidebar_visible = True

        from sshpilot import icon_utils
        icon_utils.set_button_icon(self.sidebar_toggle_button, 'sidebar-show-symbolic')
        # Show the effective (possibly user-customized) shortcut in the tooltip.
        sidebar_accels = self._get_safe_current_shortcuts().get('toggle_sidebar') or ['F9']

        accel_labels = ', '.join(_accelerator_label(a) for a in sidebar_accels)
        label_icon_button(
            self.sidebar_toggle_button,
            _('Toggle Sidebar'),
            tooltip=_('Hide Sidebar ({accels})').format(accels=accel_labels),
        )
        self.sidebar_toggle_button.connect('clicked', self.on_sidebar_toggle)
        self._headerbar_start_box.append(self.sidebar_toggle_button)

        # Add local terminal button right after the sidebar toggle
        self.local_terminal_button = Gtk.Button()
        icon_utils.set_button_icon(self.local_terminal_button, 'utilities-terminal-symbolic')
        label_icon_button(
            self.local_terminal_button,
            _('New Local Terminal'),
            tooltip=_('New local terminal ({modifier}+Shift+T)').format(
                modifier=get_primary_modifier_label()),
        )
        self.local_terminal_button.add_css_class('flat')
        self.local_terminal_button.set_action_name('app.local-terminal')
        self._headerbar_start_box.append(self.local_terminal_button)
        # Toggled by Preferences ▸ Interface ▸ Header Bar.
        self._headerbar_local_terminal_button = self.local_terminal_button

        # Add the custom title bar directly for the legacy content fallback
        # (without Adw.ToolbarView there is nowhere else to put it).
        if not HAS_TOOLBAR_VIEW:
            main_box.append(self.header_bar)

        # The sidebar lives in a Gtk.Paned so its divider can be dragged; the
        # split-view width API the sidebar machinery drives is implemented on
        # top of the paned position (see sidebar_paned.SidebarPaned). The width
        # itself is the user's: dragged, remembered, and restored here.
        saved_width = None
        if self.config.get_setting('ui.sidebar_width', None) is not None:
            saved_width = self.config.get_window_geometry()['sidebar_width']
        self.split_view = SidebarPaned(
            max_width=DEFAULT_SIDEBAR_MAX_WIDTH,
            fraction=0.25,
            user_width=saved_width,
            on_user_resize=self._on_sidebar_width_dragged,
            # Too narrow to dock it unclipped: the sidebar collapses and the
            # header toggle floats it over the content instead (#1423).
            on_collapsed_changed=self._on_sidebar_collapsed_changed,
            collapse_floor=self._measure_sidebar_content_min,
            docking_cost=self._view_rail_docking_cost,
        )
        self.split_view.set_vexpand(True)
        self.split_view.connect(
            'notify::position', self._on_sidebar_position_changed)
        self._split_variant = 'paned'
        logger.debug("Using resizable Gtk.Paned split view")

        # Initial sidebar visibility. Apply "hide on startup" HERE — before the
        # window is presented — so it never flashes visible then collapses.
        try:
            start_hidden = bool(self.config.get_setting('ui.sidebar_hide_on_startup', False))
        except Exception:
            start_hidden = False
        sidebar_visible = not start_hidden
        # Tracked alongside the widget state so callers have a cheap answer.
        self._sidebar_visible = sidebar_visible
        self._sync_sidebar_toggle_button(sidebar_visible)

        # Recorded on the split view now; setup_sidebar() applies it to the
        # sidebar widget as soon as that widget exists.
        try:
            self.split_view.set_show_sidebar(sidebar_visible)
            logger.debug(f"Set sidebar visible={sidebar_visible}")
        except Exception as e:
            logger.error(f"Failed to set initial sidebar visibility: {e}")

        # Create sidebar
        self.setup_sidebar()

        # Create main content area
        self.setup_content_area()

        # Wrap the work UI in an overlay so the detachable sidebar popup can
        # float over the content without affecting layout (see search_popup.py).
        self._content_overlay = Gtk.Overlay()
        self._content_overlay.set_hexpand(True)
        self._content_overlay.set_vexpand(True)
        self._content_overlay.set_child(self.split_view)
        self._search_popup = None
        # Resting the pointer on the header bar's sidebar toggle while the
        # sidebar is hidden floats it out in the same popup (see
        # sidebar_hover_reveal.py).
        from .sidebar_hover_reveal import SidebarHoverReveal
        self._sidebar_hover_reveal = SidebarHoverReveal(
            self._content_overlay,
            popup_func=self._ensure_search_popup,
            is_hidden=self._sidebar_hidden_by_toggle,
            keep_open=lambda: bool(getattr(self, '_search_expanded_sidebar', False)),
            in_hot_zone=self._in_sidebar_toggle_zone,
        )
        # The first start with the sidebar hidden explains the hover above.
        from . import sidebar_peek_hint
        sidebar_peek_hint.schedule(self)
        # Upgraders still on Dots are offered the Colored Grips style.
        from . import sidebar_grip_hint
        sidebar_grip_hint.schedule(self)
        if bool(self.config.get_setting('command_blocks.always_show_sidebar', False)):
            self._toggle_command_blocks_panel(True)

        # The rail that picks the window's view stays beside the sidebar,
        # not in it: hiding the sidebar leaves it, and the sidebar popup
        # floats beside it rather than over it.
        from .sidebar_views import build_view_rail
        root_widget = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        root_widget.append(build_view_rail(self))
        root_widget.append(self._content_overlay)

        # The omni-search floats above the whole work UI.
        self._global_overlay = Gtk.Overlay()
        self._global_overlay.set_hexpand(True)
        self._global_overlay.set_vexpand(True)
        self._global_overlay.set_child(root_widget)
        main_box.append(self._global_overlay)

        self._omni_search = None
        # The Start page's search field is built by the omni-search controller,
        # so it must follow the first frame directly, not the startup timer.
        self._run_after_first_paint(self._ensure_omni_search)
        self._run_after_first_paint(self._ensure_search_popup)

        # Sidebar is always visible on startup
        # (toast_overlay + main_box come from the template)

        # The window UI now exists (tab_view, toast_overlay, the plugins menu
        # section). Bind the plugin host so plugin pages, toasts, events, and
        # terminal control go live. Idempotent: only the first window binds.
        try:
            if getattr(self, 'plugin_host', None) is not None:
                self.plugin_host.bind_window(self)
        except Exception:
            logger.exception("Plugin host bind_window failed")

    def _destroy_preferences_window(self, *_args) -> None:
        prefs = getattr(self, '_preferences_window', None)
        self._preferences_window = None
        if prefs is not None:
            try:
                prefs.destroy()
            except Exception:
                logger.debug('Failed to destroy the Settings window', exc_info=True)

    def is_preferences_visible(self) -> bool:
        """True when this window's Settings window is shown."""
        prefs = getattr(self, '_preferences_window', None)
        try:
            return prefs is not None and prefs.get_visible()
        except Exception:
            return False

    def leave_preferences(self) -> bool:
        """Hide the Settings window if it is shown. Returns True if it was showing."""
        prefs = getattr(self, '_preferences_window', None)
        if not self.is_preferences_visible():
            return False
        try:
            prefs.set_visible(False)
            return True
        except Exception:
            logger.debug('Failed to hide the Settings window', exc_info=True)
        return False

    def _set_sidebar_widget(self, widget: Gtk.Widget) -> None:
        try:
            self.split_view.set_sidebar(widget)
        except Exception:
            logger.debug("Failed to attach sidebar widget", exc_info=True)

    def _set_content_widget(self, widget: Gtk.Widget) -> None:
        try:
            self.split_view.set_content(widget)
        except Exception:
            logger.debug("Failed to attach content widget", exc_info=True)

    def _get_remembered_sidebar_width(self) -> int:
        """The sidebar width to save: the one the user dragged to, else the
        width it rests at. Not the live divider, which a narrow window squeezes
        to make room for the content side."""
        try:
            width = self.split_view.user_width
            if width is None:
                width = self.split_view.get_resting_sidebar_width()
            return int(width)
        except Exception:
            return self._get_sidebar_width()

    def _get_sidebar_width(self) -> int:
        """The sidebar's current width in pixels (the paned divider position)."""
        try:
            return int(self.split_view.get_sidebar_width())
        except Exception:
            pass
        # Fallback: attempt to read the allocation of the sidebar child
        try:
            sidebar = self.split_view.get_start_child()
            if sidebar is not None:
                alloc = sidebar.get_allocation()
                return int(alloc.width)
        except Exception:
            pass
        return 0

    def _add_content_top_bars(self, toolbar_view) -> None:
        """Install the normal, single-row title chrome."""
        toolbar_view.add_top_bar(self.header_bar)

    def _set_macos_fullscreen_headerbar(self, visible: bool) -> None:
        """Temporarily place the macOS fullscreen header above the tab row."""
        toolbar = getattr(self, '_content_toolbar_view', None)
        macos_header = getattr(self, '_macos_header_bar', None)
        if toolbar is None or macos_header is None:
            return
        visible = bool(visible)
        if visible == bool(getattr(self, '_macos_fullscreen_header_attached', False)):
            return
        try:
            if visible:
                # add_top_bar() appends, so reinsert the tab row after the
                # dedicated header to guarantee top-to-bottom ordering.
                toolbar.remove(self.header_bar)
                toolbar.add_top_bar(macos_header)
                toolbar.add_top_bar(self.header_bar)
            else:
                toolbar.remove(macos_header)
            self._window_controls_start.set_visible(not visible)
            self._window_controls_end.set_visible(not visible)
            self._macos_fullscreen_header_attached = visible
        except Exception:
            logger.debug('Failed to update macOS fullscreen header bar', exc_info=True)

    def update_headerbar_buttons(self):
        """Show/hide the toggleable header-bar buttons per preferences
        (Settings ▸ Interface ▸ Header Bar). The sidebar toggle is not one
        of them: it is always shown, being the way back to a hidden sidebar."""
        mapping = (
            ('split_view_button', 'ui.headerbar_show_split_view', False),
            ('tab_button', 'ui.headerbar_show_tab_button', True),
            ('_cmd_blocks_toggle_btn', 'ui.headerbar_show_commands', False),
            ('_broadcast_toggle_btn', 'ui.headerbar_show_broadcast', True),
            ('_terminal_theme_menu_button', 'ui.headerbar_show_terminal_theme', False),
            ('_headerbar_theme_menu_button', 'ui.headerbar_show_theme_toggle', False),
            ('_headerbar_local_terminal_button', 'ui.headerbar_show_local_terminal', True),
            ('_headerbar_transfers_slot', 'ui.headerbar_show_transfers', True),
        )
        for attr, key, default in mapping:
            visible = bool(self.config.get_setting(key, default))
            action = getattr(self, '_headerbar_visibility_actions', {}).get(key)
            if action is not None:
                try:
                    if action.get_state().get_boolean() != visible:
                        action.set_state(GLib.Variant.new_boolean(visible))
                except Exception:
                    logger.debug("Failed to synchronize View menu action for %s", key, exc_info=True)
            # Tab overview visibility also depends on whether user tabs exist;
            # _update_tab_button_visibility applies that after this loop.
            if attr == 'tab_button':
                continue
            btn = getattr(self, attr, None)
            if btn is None:
                continue
            try:
                btn.set_visible(visible)
            except Exception:
                logger.debug("Failed to apply header-bar button visibility for %s", attr, exc_info=True)

        # The preference controls whether the button is allowed at all; the
        # selected-tab state is a separate runtime condition. Apply it last so
        # preference refreshes cannot resurrect the button on the Start page.
        self._update_tab_button_visibility()
        self._update_command_snippets_button_visibility()
        # The Transfers button also depends on the tab in front.
        update_transfers = getattr(self, 'update_transfers_header_button', None)
        if callable(update_transfers):
            update_transfers()

    def update_sidebar_display(self):
        """Update sidebar display based on current preferences."""
        if not hasattr(self, 'connection_list'):
            return
        if getattr(self, '_staged_connection_rows', None) is not None:
            # Rows already built off-tree would otherwise keep whichever
            # presentation settings were active when they were constructed.
            self._staged_sidebar_display_dirty = True

        try:
            connections = self.connection_manager.get_connections()
        except Exception:
            connections = []
        self._attach_sidebar_forwarding_rules(connections)
        self._refresh_sidebar_forwarding_rules(connections)

        compact = False
        try:
            compact = (
                str(self.config.get_setting('ui.sidebar_mode', 'full')).lower()
                == 'compact'
            )
        except Exception:
            compact = False

        show_user_hostname = (
            False if compact
            else self.config.get_setting('ui.sidebar_show_user_hostname', False)
        )
        show_group_count = (
            False if compact
            else self.config.get_setting('ui.sidebar_show_group_count', False)
        )
        show_status = (
            False if compact
            else self.config.get_setting('ui.sidebar_show_connection_status', True)
        )
        show_connection_icon = (
            False if compact
            else self.config.get_setting('ui.sidebar_show_connection_icon', True)
        )
        show_group_icon = (
            False if compact
            else self.config.get_setting('ui.sidebar_show_group_icon', True)
        )
        # Compact is always flat; otherwise honor the sidebar Row Style.
        flat_rows = True if compact else self.config.get_setting(
            'ui.sidebar_flat_rows', False
        )

        try:
            from sshpilot.sidebar import (
                _apply_sidebar_list_compact_class,
                _apply_sidebar_list_corner_class,
            )
            _apply_sidebar_list_compact_class(self.connection_list, self.config)
            _apply_sidebar_list_corner_class(self.connection_list, self.config)
        except Exception:
            logger.debug(
                "Failed to apply sidebar-compact list class",
                exc_info=True,
            )
        try:
            from sshpilot.sidebar import update_hide_hosts_button_visibility
            update_hide_hosts_button_visibility(self)
        except Exception:
            logger.debug(
                "Failed to update hide-hostnames button visibility",
                exc_info=True,
            )

        # Update all rows in the connection list
        row = self.connection_list.get_first_child()
        while row:
            if hasattr(row, 'apply_sidebar_mode'):
                try:
                    row.apply_sidebar_mode()
                except Exception:
                    logger.debug(
                        "Failed to apply sidebar mode density",
                        exc_info=True,
                    )
            if hasattr(row, 'apply_row_style'):
                row.apply_row_style(flat_rows)
            # Update ConnectionRow elements
            if hasattr(row, 'connection_icon'):
                row.connection_icon.set_visible(show_connection_icon)
            if hasattr(row, 'host_label'):
                row.host_label.set_visible(show_user_hostname)
            if hasattr(row, 'status_icon'):
                # update_status() applies both the icon and visibility, honoring
                # the show_status pref AND keeping idle (UNKNOWN) rows iconless.
                if hasattr(row, 'update_status'):
                    row.update_status()
                else:
                    row.status_icon.set_visible(show_status)
            if hasattr(row, '_update_forwarding_indicators'):
                row._update_forwarding_indicators()

            # Update GroupRow elements
            if hasattr(row, 'count_label'):
                row.count_label.set_visible(show_group_count)
            if hasattr(row, 'group_id') and hasattr(row, 'icon'):
                row.icon.set_visible(show_group_icon)
            if hasattr(row, 'expand_button') and row.expand_button is not None:
                # Expand chevron stays visible in Compact as well as Full.
                row.expand_button.set_visible(True)

            # Re-evaluate hover action buttons against current prefs / hover.
            if hasattr(row, '_reveal_hover_actions'):
                try:
                    on_row = (
                        row._pointer_is_on_row()
                        if hasattr(row, '_pointer_is_on_row')
                        else False
                    )
                    row._reveal_hover_actions(on_row)
                except Exception:
                    logger.debug(
                        "Failed to refresh connection-row hover actions",
                        exc_info=True,
                    )
            if hasattr(row, '_reveal_row_actions'):
                try:
                    on_row = (
                        row._pointer_is_on_row()
                        if hasattr(row, '_pointer_is_on_row')
                        else False
                    )
                    row._reveal_row_actions(on_row)
                except Exception:
                    logger.debug(
                        "Failed to refresh group-row split view button",
                        exc_info=True,
                    )

            row = row.get_next_sibling()
        # Drag grips (Display Drag Handles, compact layout) and the colour
        # they may carry.
        self._apply_sidebar_row_actions(force=True)

    def _sidebar_forwarding_rules_enabled(self) -> bool:
        try:
            return bool(self.config.get_setting('ui.sidebar_show_port_forwarding', True))
        except Exception:
            return True

    def _sidebar_store_generation(self) -> int:
        try:
            return int(getattr(self.connection_manager, 'generation', 0) or 0)
        except Exception:
            return 0

    @staticmethod
    def _sidebar_connection_key(connection) -> Optional[str]:
        value = getattr(connection, 'id', None) or getattr(connection, 'nickname', None)
        return str(value or '').strip() or None

    @staticmethod
    def _sidebar_connection_uses_ssh(connection) -> bool:
        return str(getattr(connection, 'protocol', 'ssh') or 'ssh').lower() == 'ssh'

    def _attach_sidebar_forwarding_rules(self, connections) -> None:
        """Give rebuilt connections the forwarding rules already known.

        Rules from an older store generation are attached too: any store
        write (connecting records "last used") bumps the generation, and
        leaving them off made the forwarding badge blink out until the
        refetch, which ``_refresh_sidebar_forwarding_rules`` always starts
        for stale entries, replaced them.
        """
        cache = getattr(self, '_forwarding_rules_cache', None)
        if not cache:
            return
        for connection in connections:
            if not self._sidebar_connection_uses_ssh(connection):
                continue
            key = self._sidebar_connection_key(connection)
            if key is None:
                continue
            entry = cache.get(key)
            if entry is None:
                continue
            try:
                object.__setattr__(connection, 'forwarding_rules', entry[1])
            except Exception:
                pass

    def _refresh_sidebar_forwarding_rules(self, connections) -> None:
        if not self._sidebar_forwarding_rules_enabled():
            return
        if getattr(self, '_is_quitting', False):
            return
        bridge = getattr(self, 'client_bridge', None)
        client = getattr(self, 'client', None)
        if bridge is None or client is None:
            return
        cache = getattr(self, '_forwarding_rules_cache', None)
        if cache is None:
            cache = {}
            self._forwarding_rules_cache = cache
        pending = getattr(self, '_forwarding_rules_pending', None)
        if pending is None:
            pending = set()
            self._forwarding_rules_pending = pending
        generation = self._sidebar_store_generation()
        batch = []
        for connection in connections:
            if not self._sidebar_connection_uses_ssh(connection):
                continue
            key = self._sidebar_connection_key(connection)
            if key is None:
                continue
            entry = cache.get(key)
            if entry is not None and entry[0] == generation:
                continue
            if key in pending:
                continue
            pending.add(key)
            batch.append((connection, key))
        # One bridge request per chunk instead of one per connection: a single
        # main-thread callback applies a whole chunk, and other daemon calls
        # can still run between chunks on the bridge's one worker.
        for start in range(0, len(batch), _SIDEBAR_FORWARDING_FETCH_CHUNK):
            self._submit_sidebar_forwarding_fetch(
                client,
                bridge,
                batch[start:start + _SIDEBAR_FORWARDING_FETCH_CHUNK],
                generation,
                cache,
                pending,
            )

    def _schedule_sidebar_forwarding_refresh(self) -> None:
        """Fetch missing forwarding rules once the sidebar has been painted.

        A rebuild attaches the rules it already has at once; fetching the
        rest waits for a low-priority idle callback, so the daemon calls and
        their callbacks never compete with building or painting the rows.
        Several rebuilds before it runs share one fetch.
        """
        if getattr(self, '_sidebar_forwarding_refresh_scheduled', False):
            return
        self._sidebar_forwarding_refresh_scheduled = True

        def _run():
            self._sidebar_forwarding_refresh_scheduled = False
            try:
                connections = self.connection_manager.get_connections()
            except Exception:
                return GLib.SOURCE_REMOVE
            self._refresh_sidebar_forwarding_rules(connections)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(_run, priority=GLib.PRIORITY_LOW)

    def _submit_sidebar_forwarding_fetch(
        self, client, bridge, batch, generation, cache, pending
    ) -> None:
        """Fetch the editor details of ``batch`` ((connection, key) pairs).

        The request resolves to one ``(details, error)`` per entry, so one
        connection's failure leaves the others' rules intact.
        """

        def fetch():
            results = []
            for connection, _key in batch:
                try:
                    results.append((
                        client.get_connection_editor(connection_id_for(connection)),
                        None,
                    ))
                except Exception as error:
                    results.append((None, error))
            return results

        def refetch_if_stale() -> bool:
            current_generation = self._sidebar_store_generation()
            if current_generation == generation:
                return False
            logger.debug(
                "Discarding stale forwarding rules for %d connection(s) "
                "(generation %s -> %s)",
                len(batch),
                generation,
                current_generation,
            )
            self._refresh_sidebar_forwarding_rules(
                [connection for connection, _key in batch]
            )
            return True

        def on_success(results):
            for _connection, key in batch:
                pending.discard(key)
            if refetch_if_stale():
                return
            from .api.models.connections import (
                ForwardingRule,
                forwarding_rule_to_dict,
            )
            from .forwarding_only_ui import apply_forwarding_only_flag

            updates = []
            for (connection, key), (details, error) in zip(batch, results):
                if error is not None:
                    logger.debug(
                        "Failed to fetch forwarding rules for %s: %s",
                        key,
                        type(error).__name__,
                    )
                    continue
                try:
                    raw = getattr(details, 'forwarding_rules', None) or ()
                    rules = tuple(
                        forwarding_rule_to_dict(rule)
                        for rule in raw
                        if isinstance(rule, (ForwardingRule, dict))
                    )
                    cache[key] = (generation, rules)
                    apply_forwarding_only_flag(
                        connection, getattr(details, 'extra_ssh_config', None) or ''
                    )
                    updates.append((connection, rules))
                except Exception:
                    logger.debug(
                        "Failed to cache forwarding rules for %s", key, exc_info=True
                    )
            self._apply_sidebar_forwarding_rules(updates)

        def on_error(_error):
            for _connection, key in batch:
                pending.discard(key)
            refetch_if_stale()

        try:
            bridge.submit(fetch, on_success=on_success, on_error=on_error)
        except Exception:
            for _connection, key in batch:
                pending.discard(key)
            logger.debug(
                "Failed to submit forwarding-rule fetch for %d connection(s)",
                len(batch),
                exc_info=True,
            )

    def _apply_sidebar_forwarding_rules(self, updates) -> None:
        """Attach fetched rules ((connection, rules) pairs) and refresh rows.

        Rows are found by connection key, since a rebuild may have replaced
        the connection objects the fetch started with.
        """
        if not updates:
            return
        by_key = {}
        for connection, rules in updates:
            key = self._sidebar_connection_key(connection)
            if key is not None:
                by_key[key] = rules
        try:
            for conn, rows in list(getattr(self, 'connection_rows', {}).items()):
                key = self._sidebar_connection_key(conn)
                if key not in by_key:
                    continue
                rules = by_key[key]
                # Most hosts have no rules, and a row built without any
                # already shows the right (absent) indicator.
                had_rules = bool(getattr(conn, 'forwarding_rules', None))
                try:
                    object.__setattr__(conn, 'forwarding_rules', rules)
                except Exception:
                    pass
                if not rules and not had_rules:
                    continue
                for row in (rows if isinstance(rows, list) else [rows]):
                    if hasattr(row, '_update_forwarding_indicators'):
                        row._update_forwarding_indicators()
        except Exception:
            logger.debug("Failed to refresh sidebar forwarding rows", exc_info=True)
        for connection, rules in updates:
            try:
                object.__setattr__(connection, 'forwarding_rules', rules)
            except Exception:
                pass

    def _on_sidebar_width_dragged(self, width: int) -> None:
        """Persist a sidebar width the user dragged the paned divider to."""
        try:
            self.config.set_setting('ui.sidebar_width', int(width))
        except Exception:
            logger.debug("Failed to save dragged sidebar width", exc_info=True)

    def _move_title_to_content_header(self) -> None:
        """Select the tab bar, the controls of the view shown (Configuration,
        a plugin's), or the empty drag region in the content title."""
        stack = getattr(self, '_content_title_stack', None)
        if stack is None:
            return
        tab_bar = getattr(self, 'tab_bar', None)
        try:
            from .sidebar_views import shown_header_name
            header = shown_header_name(self)
            if header and stack.get_child_by_name(header):
                stack.set_visible_child_name(header)
            elif tab_bar is not None and tab_bar.get_visible():
                stack.set_visible_child(tab_bar)
            else:
                stack.set_visible_child(self._content_empty_title)
        except Exception:
            pass

    def _apply_sidebar_row_actions(self, *, force: bool = False) -> None:
        """Reserve or shed narrow-sidebar chrome for this width.

        Below :data:`_ROW_ACTIONS_MIN_WIDTH` group rows drop the split-view
        button and connection rows drop the port-forwarding indicator so names
        keep their ``FULL_LABEL_MIN_CHARS`` floor. The group button is also
        what sets the sidebar's measured minimum, so shedding it lets the
        divider keep narrowing past a width the name has already been
        ellipsised out of.
        """
        lb = getattr(self, 'connection_list', None)
        if lb is None:
            return
        try:
            width = int(self._get_sidebar_width())
        except Exception:
            return
        reserved = width >= _ROW_ACTIONS_MIN_WIDTH
        if not force and reserved == getattr(self, '_sidebar_row_actions_reserved', None):
            return
        self._sidebar_row_actions_reserved = reserved
        # The drag grips go with the row actions (sidebar.py's
        # _set_child_with_grip): only while the sidebar is wide enough, not
        # in the compact layout, where every pixel is the point, and not
        # when turned off in Settings ▸ Sidebar.
        try:
            wanted = bool(self.config.get_setting('ui.sidebar_show_drag_handles', True))
        except Exception:
            wanted = True
        grips = reserved and wanted and not lb.has_css_class('sidebar-compact')
        row = lb.get_first_child()
        while row is not None:
            grip = getattr(row, 'drag_grip', None)
            if grip is not None:
                grip.set_visible(grips)
                # 'Colored Grips': the colour moves to the dot while hidden.
                sync_grip_color(row)
            setter = getattr(row, 'set_actions_reserved', None)
            if setter is not None:
                try:
                    setter(reserved)
                except Exception:
                    logger.debug("row set_actions_reserved failed", exc_info=True)
            ind_setter = getattr(row, 'set_indicators_reserved', None)
            if ind_setter is not None:
                try:
                    ind_setter(reserved)
                except Exception:
                    logger.debug("row set_indicators_reserved failed", exc_info=True)
            row = row.get_next_sibling()

    def _on_sidebar_position_changed(self, *_args) -> None:
        """Re-evaluate narrow-sidebar row chrome when the divider moves."""
        self._apply_sidebar_row_actions()

    def _measure_sidebar_content_min(self) -> int:
        """Largest minimum width among the sidebar's full-content strips.

        The header/toolbar button rows and the connection rows each request a
        minimum width; the widest is the floor the sidebar rests at once fit
        (unclipped), and it is the sidebar's only minimum — it can exceed the
        width the sidebar would otherwise pick for itself.
        """
        widest = 0
        for attr in ('sidebar_header_bar', '_sidebar_toolbar_box', 'connection_list'):
            widget = getattr(self, attr, None)
            if widget is None:
                continue
            try:
                minimum, _nat, _a, _b = widget.measure(Gtk.Orientation.HORIZONTAL, -1)
                widest = max(widest, int(minimum))
            except Exception:
                pass
        return widest

    def _view_rail_docking_cost(self) -> int:
        from .sidebar_views import rail_docking_cost

        return rail_docking_cost(self)

    def _show_duplicate_connection_error(self, connection: Optional[Connection], error: Exception) -> None:
        """Display an error dialog when duplication fails."""
        try:
            nickname = (getattr(connection, 'nickname', '') or _('Connection')).strip()
            heading = _('Duplicate Failed')
            body = _('Failed to duplicate connection "{name}".\n\n{details}').format(
                name=nickname,
                details=str(error) or _('An unknown error occurred.')
            )
            dialog = Adw.MessageDialog(
                transient_for=self,
                modal=True,
                heading=heading,
                body=body,
            )
            dialog.add_response('close', _('Close'))
            dialog.set_close_response('close')
            dialog.present()
        except Exception:
            pass

    def duplicate_connection(self, connection: Optional[Connection]) -> None:
        """Duplicate through the daemon and select its refreshed projection."""
        if connection is None or self.client_bridge is None or self.client is None:
            return

        def _select_duplicate(result):
            duplicated = self.connection_manager.get_connection_by_id(
                result.connection_id
            )
            self.rebuild_connection_list()
            row = self._primary_row_for_connection(duplicated)
            if row is None:
                return
            self._select_only_row(row)
            try:
                self.connection_list.scroll_to_row(row)
                self.connection_list.grab_focus()
            except Exception:
                pass

        def _refresh_after_duplicate(result):
            try:
                self.client_bridge.submit(
                    self.connection_manager.refresh,
                    on_success=lambda _snapshot: _select_duplicate(result),
                    on_error=lambda error: self._show_duplicate_connection_error(
                        connection, error
                    ),
                )
            except RuntimeError as error:
                self._show_duplicate_connection_error(connection, error)

        def _failed(error):
            self._show_duplicate_connection_error(connection, error)
            logger.error(
                "Failed to duplicate connection type=%s",
                type(error).__name__,
            )

        try:
            self.client_bridge.submit(
                lambda: self.client.duplicate_connection(
                    connection_id_for(connection)
                ),
                on_success=_refresh_after_duplicate,
                on_error=_failed,
            )
        except RuntimeError as error:
            _failed(error)

    def setup_sidebar(self):
        """Build the sidebar UI (implementation in sidebar.build_sidebar)."""
        build_sidebar(self)

    def _copy_connection_address(self):
        conn = getattr(self, '_context_menu_connection', None)
        if conn:
            host = getattr(conn, 'hostname', '') or getattr(conn, 'host', '')
            if host:
                self.get_clipboard().set(host)

    def _toggle_pin_connection(self, conn):
        """Pin or unpin a connection from the start page."""
        if conn is None:
            return
        self._toggle_pin_connections([conn])

    def _toggle_pin_connections(self, conns):
        """Pin or unpin a batch of connections from the start page.

        If every connection is already pinned, all are unpinned; otherwise
        all are pinned (the same aggregate rule the context menu label uses).
        """
        conns = [c for c in (conns or []) if c is not None]
        if not conns:
            return
        try:
            all_pinned = all(
                bool(self.connection_manager.get_metadata(c.nickname).get("pinned"))
                for c in conns
            )
            for c in conns:
                self.client.update_connection_metadata(
                    c.nickname, {"pinned": not all_pinned}
                )
            if len(conns) == 1:
                msg = _("Unpinned from start page") if all_pinned else _("Pinned to start page")
            elif all_pinned:
                msg = ngettext(
                    "Unpinned {n} connection from start page",
                    "Unpinned {n} connections from start page",
                    len(conns),
                ).format(n=len(conns))
            else:
                msg = ngettext(
                    "Pinned {n} connection to start page",
                    "Pinned {n} connections to start page",
                    len(conns),
                ).format(n=len(conns))
            if hasattr(self, 'toast_overlay') and self.toast_overlay:
                previous = getattr(self, '_pin_status_toast', None)
                if previous is not None:
                    previous.dismiss()

                toast = Adw.Toast.new(msg)
                toast.set_timeout(3)
                self._pin_status_toast = toast

                def _clear_pin_status_toast(dismissed_toast):
                    if getattr(self, '_pin_status_toast', None) is dismissed_toast:
                        self._pin_status_toast = None

                toast.connect('dismissed', _clear_pin_status_toast)
                self.toast_overlay.add_toast(toast)
            if hasattr(self, 'welcome_view') and self.welcome_view:
                self.welcome_view.refresh_pinned()
        except Exception as e:
            logger.error(f"Failed to toggle pin for {len(conns)} connection(s): {e}")

    def _pick_connection_list_row(
        self, x: float, y: float
    ) -> Optional[Gtk.ListBoxRow]:
        """Return the ListBoxRow under a pointer event on the connection list.

        The coordinates come from a gesture attached to ``connection_list``
        itself, so they are already in the ListBox's content space. ``pick()``
        resolves the row directly with no scroll adjustment, which is why both
        the right-click and middle-click handlers must share this path: any
        manual vadjustment math would double-count the scroll offset and select
        a row further down the list (see issue #1013).
        """
        try:
            widget = self.connection_list.pick(x, y, Gtk.PickFlags.DEFAULT)
        except Exception as e:
            logger.debug(f"Failed to pick connection list row: {e}")
            return None

        while widget is not None:
            if isinstance(widget, Gtk.ListBoxRow):
                return widget
            if widget == self.connection_list:
                break
            widget = widget.get_parent()

        return None

    # ------------------------------------------------------------------
    # Connection sorting helpers
    # ------------------------------------------------------------------

    def _apply_app_theme(self, theme: str) -> None:
        """Apply application light/dark/system theme and persist app-theme."""
        theme_key = str(theme).lower()
        if theme_key not in {'default', 'light', 'dark'}:
            theme_key = 'default'

        style_manager = Adw.StyleManager.get_default()
        if theme_key == 'light':
            style_manager.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        elif theme_key == 'dark':
            style_manager.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        else:
            style_manager.set_color_scheme(Adw.ColorScheme.DEFAULT)

        self.config.set_setting('app-theme', theme_key)
        action = self.lookup_action('set-app-theme')
        if action is not None:
            action.set_state(GLib.Variant('s', theme_key))
        self._sync_theme_menu_button()

    def _install_main_menu_theme_selector(self) -> None:
        """Fill the main menu's custom theme-selector placeholder."""
        popover = self.menu_button.get_popover()
        if not isinstance(popover, Gtk.PopoverMenu):
            return
        from .theme_selector import create_theme_selector
        popover.add_child(create_theme_selector(), 'theme-selector')

    def _create_theme_menu(self) -> Gio.Menu:
        menu = Gio.Menu()
        menu.append(_('Follow System'), 'win.set-app-theme::default')
        menu.append(_('Light'), 'win.set-app-theme::light')
        menu.append(_('Dark'), 'win.set-app-theme::dark')
        return menu

    def _sync_theme_menu_button(self) -> None:
        btn = getattr(self, '_headerbar_theme_menu_button', None)
        if btn is None:
            return

        labels = {
            'default': _('Follow System'),
            'light': _('Light'),
            'dark': _('Dark'),
        }
        saved = str(self.config.get_setting('app-theme', 'default'))
        current = labels.get(saved, labels['default'])
        label_icon_button(
            btn,
            _('Application theme'),
            tooltip=_('Application theme: {theme}').format(theme=current),
            description=current,
        )

    def _on_terminal_theme_selected(self, theme_key: str) -> None:
        """Persist a terminal scheme selected from the tab-bar chooser."""
        themes = getattr(self.config, 'terminal_themes', {}) or {}
        if theme_key not in themes:
            theme_key = 'default'
        self.config.set_setting('terminal.theme', theme_key)
        self._popdown_terminal_theme_menu()

    def _popdown_terminal_theme_menu(self) -> None:
        popover = getattr(self._terminal_theme_menu_button, 'get_popover', lambda: None)()
        if popover is not None:
            popover.popdown()

    def _on_new_terminal_theme(self) -> None:
        from .terminal_theme_editor import edit_custom_theme
        self._popdown_terminal_theme_menu()
        edit_custom_theme(self, self.config)

    def _on_edit_terminal_theme(self, theme_key: str) -> None:
        from .terminal_theme_editor import edit_custom_theme
        self._popdown_terminal_theme_menu()
        edit_custom_theme(self, self.config, theme_key)

    def _on_delete_terminal_theme(self, theme_key: str) -> None:
        from .terminal_theme_editor import confirm_delete_custom_theme
        self._popdown_terminal_theme_menu()
        confirm_delete_custom_theme(self, self.config, theme_key)

    def _ensure_terminal_theme_chooser(self):
        chooser = getattr(self, '_terminal_theme_chooser', None)
        if chooser is None and not getattr(self, '_is_quitting', False):
            if hasattr(self, '_terminal_theme_menu_button') and hasattr(self, 'config') and self.config is not None:
                from .terminal_theme_selector import TerminalThemeChooser
                selected_theme = str(
                    self.config.get_setting('terminal.theme', 'default')
                )
                self._terminal_theme_chooser = TerminalThemeChooser(
                    getattr(self.config, 'terminal_themes', {}) or {},
                    selected_theme,
                    self._on_terminal_theme_selected,
                    custom_keys=self.config.custom_theme_keys(),
                    on_new=self._on_new_terminal_theme,
                    on_edit=self._on_edit_terminal_theme,
                    on_delete=self._on_delete_terminal_theme,
                )
                terminal_theme_popover = Gtk.Popover()
                terminal_theme_popover.set_child(self._terminal_theme_chooser.widget)
                self._terminal_theme_menu_button.set_popover(terminal_theme_popover)
                self._sync_terminal_theme_selector(selected_theme)
                chooser = self._terminal_theme_chooser
        return chooser

    def _sync_terminal_theme_selector(self, theme_key: str | None = None) -> None:
        """Keep the terminal color button and chooser aligned with Config."""
        themes = getattr(self.config, 'terminal_themes', {}) or {}
        key = str(theme_key or self.config.get_setting('terminal.theme', 'default'))
        if key not in themes:
            key = 'default'
        chooser = getattr(self, '_terminal_theme_chooser', None)
        if chooser is not None:
            chooser.set_selected(key)
        button = getattr(self, '_terminal_theme_menu_button', None)
        if button is None:
            return
        name = str((themes.get(key) or {}).get('name') or key)
        label_icon_button(
            button,
            _('Terminal color scheme'),
            tooltip=_('Terminal color scheme: {theme}').format(theme=name),
            description=name,
        )

    def _build_sort_button(self):
        """A menu of the sort choices; the current one carries a radio mark."""
        button = Gtk.MenuButton()
        button.add_css_class('flat')
        button.set_can_focus(False)
        button.set_icon_name('view-more-symbolic')
        menu = Gio.Menu()
        for preset_id in CONNECTION_SORT_MENU:
            item = Gio.MenuItem.new(CONNECTION_SORT_PRESETS[preset_id].title, None)
            item.set_action_and_target_value(
                'win.sort-connections', GLib.Variant('s', preset_id)
            )
            menu.append_item(item)
        button.set_menu_model(menu)
        self.sort_button = button
        self._update_sort_button()
        return button

    def _update_sort_button(self):
        preset_id = self._connection_sort_last or DEFAULT_CONNECTION_SORT
        preset = CONNECTION_SORT_PRESETS.get(preset_id, CONNECTION_SORT_PRESETS[DEFAULT_CONNECTION_SORT])
        # The action state drives the radio mark in the button's menu.
        action = getattr(self, 'sort_connections_action', None)
        if action is not None and action.get_state().get_string() != preset_id:
            action.set_state(GLib.Variant('s', preset_id))
        if not self.sort_button:
            return

        # The button is the sidebar's View Options menu (fixed "more" icon);
        # the active sort shows as its radio mark and accessible description.
        label_icon_button(
            self.sort_button,
            _("View Options"),
            description=preset.title,
        )

    def apply_connection_sort_preset(self, preset_id: str):
        preset = CONNECTION_SORT_PRESETS.get(preset_id)
        if not preset:
            preset_id = DEFAULT_CONNECTION_SORT
            preset = CONNECTION_SORT_PRESETS[preset_id]

        self._set_connection_sort(preset_id)
        # Start from the daemon's own order; the rebuild sorts it when the
        # preset asks for that.
        self.group_manager.bind_connections(self.connection_manager.connections)
        self.rebuild_connection_list()
        self._notify_sort_result(preset)

    def _set_connection_sort(self, preset_id: str) -> None:
        """Record and persist the sort choice without touching the list."""
        self._connection_sort_last = preset_id
        try:
            self.config.set_setting(CONNECTION_SORT_SETTING, preset_id)
        except Exception:
            logger.debug("Failed to save the connection sort", exc_info=True)
        self._update_sort_button()

    def _apply_connection_sort_to_projection(self) -> None:
        """Sort the group projection in place when a sort is selected."""
        preset_id = getattr(self, "_connection_sort_last", MANUAL_CONNECTION_SORT)
        preset = CONNECTION_SORT_PRESETS.get(preset_id)
        if preset is None or preset.manual:
            return
        apply_sort_to_manager(
            self.group_manager,
            self.connection_manager.get_connections(),
            preset_id,
        )

    def begin_saving_sorted_view(self, expected_generation=None):
        """Prepare to save the sorted view as the manual order.

        A drag in a sorted view is placed against the order on screen, not
        the manual order stored in the daemon, so the drop must apply on top
        of the sorted order saved as the new manual order. Returns ``None``
        in manual mode, otherwise ``(layout_request, undo_request,
        sorted_preset_id)``, and switches to manual order right away: the
        projection already holds the sorted order, which is what is about to
        be saved, so the next rebuild must not sort it again.
        """
        preset = CONNECTION_SORT_PRESETS.get(self._connection_sort_last)
        if preset is None or preset.manual:
            return None
        snapshot = getattr(self.connection_manager, "snapshot", lambda: None)()
        if snapshot is None:
            return None
        # Check the save against the projection the drag was computed from,
        # so a stale drag still fails before anything changes.
        if expected_generation is None:
            expected_generation = getattr(snapshot, "generation", None)
        layout = layout_request_from_projection(
            self.group_manager, expected_generation=expected_generation
        )
        undo = layout_request_from_snapshot(snapshot)
        sorted_preset_id = self._connection_sort_last
        self._set_connection_sort(MANUAL_CONNECTION_SORT)
        return layout, undo, sorted_preset_id

    def sorted_view_save_failed(self, sorted_preset_id: str) -> None:
        """The sorted view was not saved: go back to showing it sorted."""
        self._set_connection_sort(sorted_preset_id)
        self.group_manager.bind_connections(self.connection_manager.connections)
        self.rebuild_connection_list()

    def offer_sorted_view_undo(self, undo_request, sorted_preset_id: str) -> None:
        """Tell the user the sorted view became the manual order; offer Undo.

        Called once the store has been refreshed after the drop, so the
        snapshot now holds the arrangement Undo is allowed to replace.
        """
        toast_overlay = getattr(self, "toast_overlay", None)
        if not toast_overlay:
            return
        snapshot = getattr(self.connection_manager, "snapshot", lambda: None)()
        if snapshot is None:
            return
        saved_arrangement = layout_request_from_snapshot(snapshot)
        toast = Adw.Toast.new(_("Saved as your manual order"))
        toast.set_button_label(_("Undo"))
        toast.set_timeout(8)
        toast.connect(
            "button-clicked",
            lambda *_args: self._undo_sorted_view_save(
                undo_request, sorted_preset_id, saved_arrangement
            ),
        )
        toast_overlay.add_toast(toast)

    def _refuse_sorted_view_undo(self) -> None:
        toast_overlay = getattr(self, "toast_overlay", None)
        if toast_overlay:
            toast_overlay.add_toast(Adw.Toast.new(
                _("Could not undo: the connection list has changed since")
            ))

    def _undo_sorted_view_save(
        self, undo_request, sorted_preset_id: str, saved_arrangement
    ) -> None:
        controller = getattr(self.group_manager, "controller", None)
        client = getattr(self, "client", None)
        if controller is None or client is None:
            return
        # Undo replaces the whole arrangement, so it may only replace the one
        # the drag produced. Compare arrangements rather than the generation:
        # metadata writes (last_used on every connect, tags) bump the
        # generation without moving anything.
        snapshot = getattr(self.connection_manager, "snapshot", lambda: None)()
        if snapshot is None or layout_request_from_snapshot(snapshot) != saved_arrangement:
            logger.info("Not undoing the saved sorted order: the arrangement changed since")
            self._refuse_sorted_view_undo()
            return
        # Show the sort again straight away, so the refresh that follows the
        # restore does not flash the restored manual order first.
        self._set_connection_sort(sorted_preset_id)

        def _failed(error):
            logger.warning(
                "Undoing the saved sorted order failed: %s",
                getattr(getattr(error, "code", None), "value", type(error).__name__),
            )
            self._set_connection_sort(MANUAL_CONNECTION_SORT)
            self.group_manager.bind_connections(self.connection_manager.connections)
            self.rebuild_connection_list()
            self._refuse_sorted_view_undo()

        try:
            controller.run(
                lambda: client.set_connection_layout(undo_request),
                on_success=lambda _generation: None,
                on_error=_failed,
            )
        except Exception as error:
            _failed(error)

    def _notify_sort_result(self, preset):
        toast_overlay = getattr(self, "toast_overlay", None)
        if not toast_overlay:
            return

        if preset.manual:
            message = _("Sorting switched to manual order")
        else:
            message = _("Connections sorted — {title}").format(title=preset.title)

        toast = Adw.Toast.new(message)
        toast.set_timeout(3)
        toast_overlay.add_toast(toast)

    def setup_content_area(self):
        """Set up the main content area with tab overview and Start tab."""
        # Create tab view
        self.tab_view = Adw.TabView()
        self.tab_view.set_hexpand(True)
        self.tab_view.set_vexpand(True)

        # SSH Pilot owns *all* keyboard-driven tab navigation through its own
        # configurable Gio.SimpleAction layer (tab-next, tab-prev,
        # tab-move-left, tab-move-right, tab-overview — see main.py
        # create_action calls and shortcut_editor.py). Adw.TabView's built-in
        # accelerators (Ctrl+PageUp/Down, Ctrl+Shift+PageUp/Down, Ctrl+Tab,
        # Ctrl+Shift+Tab, Ctrl+Home/End, Alt+digits, ...) are a second,
        # independent handler for the same keys that GTK dispatches *before*
        # our app-level accelerators are even considered, and they are not
        # wired to the shortcut editor at all. That meant disabling a tab
        # shortcut in preferences only removed our accelerator while
        # Adw.TabView kept eating the key, so it never reached the focused
        # VTE terminal (e.g. Ctrl+PageUp/Down in vim/nano) — see issue #1170.
        # Disable every Adw.TabView built-in so there is exactly one
        # authoritative owner of tab-navigation keys; anything not claimed by
        # an SSH Pilot accelerator falls straight through to the terminal.
        try:
            self.tab_view.set_shortcuts(Adw.TabViewShortcuts.NONE)
        except Exception:
            logger.debug("Could not adjust Adw.TabView shortcuts", exc_info=True)

        # Provide widget-scoped Alt+Arrow navigation helpers for tab-specific focus
        try:
            tab_nav = Gtk.ShortcutController()
            tab_nav.set_scope(Gtk.ShortcutScope.LOCAL)

            tab_nav.add_shortcut(Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string('<Alt>Right'),
                Gtk.CallbackAction.new(lambda widget, *a: self._on_tab_nav_shortcut(1))
            ))
            tab_nav.add_shortcut(Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string('<Alt>Left'),
                Gtk.CallbackAction.new(lambda widget, *a: self._on_tab_nav_shortcut(-1))
            ))

            self.tab_view.add_controller(tab_nav)
        except Exception:
            pass

        # Connect tab signals
        self.tab_view.connect('close-page', self.on_tab_close)
        self.tab_view.connect('page-attached', self.on_tab_attached)
        self.tab_view.connect('page-detached', self.on_tab_detached)
        self.tab_view.connect('page-reordered', keep_tab_group)
        self.tab_view.connect('page-attached', keep_tab_group)
        # Track selected tab to keep row selection in sync
        self.tab_view.connect('notify::selected-page', self.on_tab_selected)

        # Context-aware right-click tab menu (official AdwTabView mechanism:
        # set_menu_model + setup-menu signal). A single menu model holds every
        # item; the setup-menu handler enables only the actions relevant to the
        # right-clicked tab type, and each item is hidden when its action is
        # disabled (hidden-when="action-disabled"). The model/popover is built
        # once and cached by AdwTabBox, so per-tab differences must come from
        # action state, not from swapping the model.
        self._tab_menu_page = None
        self._tab_menu_xy = None
        self._build_tab_context_menus()
        self.tab_view.set_menu_model(self._tab_menu_model)
        self.tab_view.connect('setup-menu', self._on_tab_setup_menu)
        self.install_file_manager_pane_shortcut(self, self.tab_view)

        # Whenever the window layout changes, propagate toolbar height to
        # any TerminalWidget so the reconnect banner exactly matches.
        try:
            # Capture the toolbar variable from this scope for measurement
            local_toolbar = locals().get('toolbar', None)
            def _sync_banner_heights(*args):
                try:
                    # Re-measure toolbar height in case style/theme changed
                    try:
                        if local_toolbar is not None:
                            min_h, nat_h, min_baseline, nat_baseline = local_toolbar.measure(Gtk.Orientation.VERTICAL, -1)
                            self._toolbar_row_height = max(min_h, nat_h)
                    except Exception:
                        pass
                    # Push exact allocated height to all terminal widgets (+5px)
                    for terms in self.connection_to_terminals.values():
                        for term in terms:
                            if hasattr(term, 'set_banner_height'):
                                term.set_banner_height(getattr(self, '_toolbar_row_height', 37) + 55)
                except Exception:
                    pass
            # Call once after UI is built and again after a short delay
            def _push_now():
                try:
                    height = getattr(self, '_toolbar_row_height', 36)
                    for terms in self.connection_to_terminals.values():
                        for term in terms:
                            if hasattr(term, 'set_banner_height'):
                                term.set_banner_height(height + 55)
                except Exception:
                    pass
                return False
            GLib.idle_add(_sync_banner_heights)
            GLib.timeout_add(200, _sync_banner_heights)
            GLib.idle_add(_push_now)
        except Exception:
            pass

        # Create tab overview
        self.tab_overview = Adw.TabOverview()
        self.tab_overview.set_view(self.tab_view)
        self.tab_overview.set_enable_new_tab(False)
        self.tab_overview.set_enable_search(True)
        # Hide window buttons in tab overview
        self.tab_overview.set_show_start_title_buttons(False)
        self.tab_overview.set_show_end_title_buttons(False)

        # Create tab bar
        self.tab_bar = Adw.TabBar()
        self.tab_bar.set_view(self.tab_view)
        self.tab_bar.set_autohide(False)
        self.tab_bar.set_expand_tabs(False)
        self.tab_bar.set_hexpand(True)
        # No negative margin to pull the first tab toward the start controls:
        # the tighter gap lives on _headerbar_start_and_title instead.
        # The tab bar fills the custom title bar's centre stack. "inline"
        # avoids drawing another toolbar surface inside the WindowHandle row.
        self.tab_bar.add_css_class('inline')
        self._content_title_stack.add_named(self.tab_bar, 'tabs')

        self.tab_button = Adw.TabButton()
        self.tab_button.set_view(self.tab_view)
        self.tab_button.connect('clicked', self.on_tab_button_clicked)
        self.tab_button.set_visible(False)  # Hidden by default, shown when tabs exist

        self.tab_bar.set_end_action_widget(self.tab_button)

        # Double-click on a tab to rename it inline
        rename_gesture = Gtk.GestureClick()
        rename_gesture.set_button(1)
        rename_gesture.connect('pressed', self._on_tab_bar_pressed)
        self.tab_bar.add_controller(rename_gesture)

        # Clicking the already-selected tab makes AdwTabBox focus the pill,
        # which leaves the terminal cursor inactive. Record the focus before
        # AdwTabBox sees the press so _on_tab_bar_pressed can hand it back.
        focus_memo = Gtk.GestureClick()
        focus_memo.set_button(1)
        focus_memo.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        focus_memo.connect('pressed', self._on_tab_bar_capture_press)
        self.tab_bar.add_controller(focus_memo)

        # Suppress the context menu on the Start tab. This capture-phase
        # gesture runs before AdwTabBox's own (bubble-phase) right-click handler,
        # so we can clear the view's menu model just-in-time when the click lands
        # on the Start tab — AdwTabBox.do_popup early-returns on a NULL model.
        menu_guard = Gtk.GestureClick()
        menu_guard.set_button(Gdk.BUTTON_SECONDARY)
        menu_guard.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        menu_guard.connect('pressed', self._on_tab_bar_secondary_press)
        self.tab_bar.add_controller(menu_guard)

        # Create tab content box
        self.tab_content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        # What the overlay holds: "Opening tabs…" (_begin_opening_tabs).
        self.tab_view_overlay = Gtk.Overlay()
        self.tab_view_overlay.set_hexpand(True)
        self.tab_view_overlay.set_vexpand(True)
        self.tab_view_overlay.set_child(self.tab_view)
        self.tab_content_box.append(self.tab_view_overlay)
        if hasattr(self.tab_view, 'add_css_class'):
            self.tab_view.add_css_class('terminal-bg')

        # Host status bar: one line under every tab with the tab's host
        # readings (status_bar.py). It sits below the tab view, so a tab's
        # own bottom strips (reconnect banner, split view bar) stay above it.
        self.host_status_bar = None
        try:
            from .status_bar import HostStatusBar
            self.host_status_bar = HostStatusBar(self)
            self.tab_content_box.append(self.host_status_bar)
        except Exception:
            logger.debug("Host status bar unavailable", exc_info=True)

        # Set the tab content box as the child of the tab overview
        self.tab_overview.set_child(self.tab_content_box)

        self._create_start_tab()
        self._update_tab_button_visibility()

        # Split-view button — opens a new split-view tab
        from sshpilot import icon_utils as _iu
        self.split_view_button = Gtk.Button()
        _iu.set_button_icon(self.split_view_button, 'view-grid-symbolic')
        label_icon_button(self.split_view_button, _('New Split View'))
        self.split_view_button.add_css_class('flat')
        self.split_view_button.connect('clicked', self.on_open_split_view_clicked)
        self._headerbar_start_box.append(self.split_view_button)

        # Command Snippets palette toggle button
        from sshpilot import icon_utils as _cmd_icon_utils

        self._headerbar_theme_menu_button = Gtk.MenuButton()
        _cmd_icon_utils.set_button_icon(self._headerbar_theme_menu_button, 'dark-mode-symbolic')
        self._headerbar_theme_menu_button.add_css_class('flat')
        label_icon_button(self._headerbar_theme_menu_button, _('Application theme'))
        self._headerbar_theme_menu_button.set_menu_model(self._create_theme_menu())

        # Terminal color schemes use the same compact color-button/popover
        # pattern as the SSH config editor. The button is only shown when the
        # selected tab contains a terminal.
        self._terminal_theme_menu_button = Gtk.MenuButton()
        _cmd_icon_utils.set_button_icon(
            self._terminal_theme_menu_button, 'brush-monitor-symbolic'
        )
        self._terminal_theme_menu_button.add_css_class('flat')
        selected_theme = str(
            self.config.get_setting('terminal.theme', 'default')
        )
        self._terminal_theme_chooser = None
        self._sync_terminal_theme_selector(selected_theme)

        def _on_terminal_theme_menu_button_toggled(_btn, _pspec):
            # GtkMenuButton has no clicked signal; its internal toggle flips
            # "active" even with no popover wired yet. Pre-idle activation
            # would otherwise no-op. Post-idle the popover exists and the
            # default machinery already showed it, so only intervene when the
            # button went active with nothing to show.
            if (
                self._terminal_theme_menu_button.get_active()
                and self._terminal_theme_menu_button.get_popover() is None
            ):
                self._ensure_terminal_theme_chooser()
                popover = self._terminal_theme_menu_button.get_popover()
                if popover is not None:
                    popover.popup()

        self._terminal_theme_menu_button.connect(
            'notify::active', _on_terminal_theme_menu_button_toggled
        )
        GLib.idle_add(
            lambda: (self._ensure_terminal_theme_chooser(), GLib.SOURCE_REMOVE)[1],
            priority=GLib.PRIORITY_LOW,
        )

        self._cmd_blocks_toggle_btn = Gtk.ToggleButton()
        _cmd_icon_utils.set_button_icon(self._cmd_blocks_toggle_btn, 'modifier-key-symbolic')
        self._cmd_blocks_toggle_btn.add_css_class('flat')
        label_icon_button(self._cmd_blocks_toggle_btn, _('Command Snippets'))
        self._updating_cmd_toggle = False

        def _on_cmd_toggle_btn_toggled(btn):
            if self._updating_cmd_toggle:
                return
            self._toggle_command_blocks_panel(btn.get_active())

        self._cmd_blocks_toggle_btn.connect('toggled', _on_cmd_toggle_btn_toggled)

        self._broadcast_toggle_btn = Gtk.ToggleButton()
        _cmd_icon_utils.set_button_icon(self._broadcast_toggle_btn, 'radio-wave-symbolic')
        self._broadcast_toggle_btn.add_css_class('flat')
        self._broadcast_toggle_btn.set_visible(False)
        label_icon_button(self._broadcast_toggle_btn, _('Broadcast Command'))
        self._broadcast_toggle_btn.connect('toggled', self._on_broadcast_toggle)

        # Fullscreen toggle. Hidden outside fullscreen so normal chrome is
        # unchanged; shown while fullscreen so the revealed title bar carries
        # its own way out (no bespoke overlay button is needed).
        self.fullscreen_button = Gtk.Button()
        _cmd_icon_utils.set_button_icon(self.fullscreen_button, 'view-restore-symbolic')
        self.fullscreen_button.add_css_class('flat')
        self.fullscreen_button.set_visible(False)
        # Same window action every fullscreen accelerator resolves to, so the
        # button and the shortcut can never drift apart.
        self.fullscreen_button.set_action_name(f'win.{TOGGLE_FULLSCREEN_ACTION}')
        self._update_fullscreen_button_tooltip()
        self._update_shortcut_button_tooltips()
        self._headerbar_end_box.append(self.fullscreen_button)

        # File transfers: the transfer pie of the Files tab in front, or of
        # one whose transfer runs or has failed while another tab is in
        # front. update_transfers_header_button puts it here.
        self._headerbar_transfers_slot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._headerbar_transfers_slot.set_valign(Gtk.Align.CENTER)
        self._headerbar_transfers_slot.set_visible(False)
        self._headerbar_end_box.append(self._headerbar_transfers_slot)

        # One or two panes, for the Files tab in front (only shown there).
        self._headerbar_layout_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._headerbar_layout_box.add_css_class('linked')
        self._headerbar_layout_box.set_valign(Gtk.Align.CENTER)
        # The header's other buttons are flat and need no gap; this pair is
        # boxed, so it keeps clear of its neighbours: the transfer pie
        # (filled while its list is open or it pulses) and the main menu.
        self._headerbar_layout_box.set_margin_start(6)
        self._headerbar_layout_box.set_margin_end(6)
        self._headerbar_layout_box.set_visible(False)
        _layout_shortcut = Gtk.accelerator_get_label(Gdk.KEY_F3, Gdk.ModifierType(0))
        self._headerbar_one_pane_button = Gtk.ToggleButton()
        self._headerbar_two_panes_button = Gtk.ToggleButton()
        self._headerbar_two_panes_button.set_group(self._headerbar_one_pane_button)
        self._syncing_headerbar_layout = False
        for _button, _icon, _tip, _single in (
            (self._headerbar_one_pane_button, 'view-single-pane-symbolic',
             _("Show One Pane ({shortcut})").format(shortcut=_layout_shortcut), True),
            (self._headerbar_two_panes_button, 'view-dual-symbolic',
             _("Show Both Panes ({shortcut})").format(shortcut=_layout_shortcut), False),
        ):
            _cmd_icon_utils.set_button_icon(_button, _icon)
            label_icon_button(_button, _tip)
            _button.set_focus_on_click(False)
            _button.connect(
                'toggled',
                lambda b, single=_single: self._on_headerbar_layout_toggled(b, single),
            )
            self._headerbar_layout_box.append(_button)
        self._headerbar_end_box.append(self._headerbar_layout_box)
        self._headerbar_end_box.append(self._broadcast_toggle_btn)
        self._headerbar_end_box.append(self._cmd_blocks_toggle_btn)
        self._headerbar_end_box.append(self._terminal_theme_menu_button)
        self._headerbar_end_box.append(self._headerbar_theme_menu_button)
        self._headerbar_end_box.append(self.menu_button)
        self._update_command_snippets_button_visibility()
        self._sync_theme_menu_button()

        # Create broadcast command banner (custom banner-like widget)
        self.broadcast_banner = Gtk.Revealer()
        self.broadcast_banner.set_visible(False)
        self.broadcast_banner.set_reveal_child(False)
        self.broadcast_banner.set_transition_type(Gtk.RevealerTransitionType.NONE)

        # Create banner content box
        banner_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        banner_box.add_css_class('banner')
        banner_box.set_can_focus(True)
        banner_box.set_focusable(True)

        # Create banner header with title and send button
        banner_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        banner_header.set_margin_start(12)
        banner_header.set_margin_end(12)
        banner_header.set_margin_top(8)
        banner_header.set_margin_bottom(4)

        # Banner title
        banner_title = Gtk.Label(label=_("Broadcast Command"))
        banner_title.set_xalign(0)
        banner_title.add_css_class('title-4')
        banner_header.append(banner_title)

        # Send button
        self.broadcast_send_button = Gtk.Button()
        self.broadcast_send_button.set_label(_("Send"))
        self.broadcast_send_button.add_css_class('suggested-action')
        self.broadcast_send_button.connect('clicked', self.on_broadcast_send_clicked)
        # Beside it, the terminals it reaches, to leave some out.
        from .broadcast_target_list import BroadcastTargetList
        self.broadcast_target_list = BroadcastTargetList(
            lambda: self.terminal_manager.broadcast_tabs(),
            self._refresh_broadcast_send_button,
        )
        self.broadcast_targets_button = Gtk.MenuButton()
        self.broadcast_targets_button.set_icon_name('pan-down-symbolic')
        self.broadcast_targets_button.set_popover(self.broadcast_target_list)
        label_icon_button(self.broadcast_targets_button, _("Choose Terminals"))
        send_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        send_box.add_css_class('linked')
        send_box.append(self.broadcast_send_button)
        send_box.append(self.broadcast_targets_button)
        banner_header.append(send_box)

        banner_box.append(banner_header)

        # Create banner content with entry and cancel button
        banner_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        banner_content.set_margin_start(12)
        banner_content.set_margin_end(12)
        banner_content.set_margin_bottom(8)

        # Create command entry
        self.broadcast_entry = Gtk.Entry()
        self.broadcast_entry.set_placeholder_text(_("e.g., ls -la"))
        # The banner title is a sibling label, and GTK/PyGObject cannot publish
        # a labelled-by relation, so name the entry directly.
        set_accessible_name(self.broadcast_entry, _("Broadcast Command"))
        self.broadcast_entry.set_hexpand(True)
        self._update_broadcast_clear_icon()
        self.broadcast_entry.connect('activate', self.on_broadcast_entry_activate)
        self.broadcast_entry.connect('changed', self.on_broadcast_entry_changed)
        self.broadcast_entry.connect('icon-release', self.on_broadcast_entry_icon_release)

        # Add ESC key handling to the entry
        entry_controller = Gtk.EventControllerKey()
        entry_controller.connect('key-pressed', self.on_broadcast_entry_key_pressed)
        self.broadcast_entry.add_controller(entry_controller)

        banner_content.append(self.broadcast_entry)

        from .snippet_picker import SnippetPicker
        self.broadcast_snippet_button = SnippetPicker(
            self, self._insert_broadcast_snippet
        )
        banner_content.append(self.broadcast_snippet_button)

        # Create cancel button
        self.broadcast_cancel_button = Gtk.Button()
        self.broadcast_cancel_button.set_label(_("Cancel"))
        self.broadcast_cancel_button.connect('clicked', self.on_broadcast_cancel_clicked)
        banner_content.append(self.broadcast_cancel_button)

        banner_box.append(banner_content)

        # Set the banner box as the revealer's child
        self.broadcast_banner.set_child(banner_box)

        # Add global ESC key handling to the entire banner
        banner_controller = Gtk.EventControllerKey()
        banner_controller.connect('key-pressed', self.on_broadcast_banner_key_pressed)
        banner_box.add_controller(banner_controller)

        # The content side is an Adw.ToolbarView carrying the custom title bar,
        # which keeps the sidebar and the content edge to edge under their own
        # headers. The legacy fallback below has none, and fullscreen degrades
        # to plain hiding there.
        self._content_toolbar_view = None

        if HAS_TOOLBAR_VIEW:
            content_box = Adw.ToolbarView()
            # Pair with the sidebar's .sidebar-pane so the paned split matches
            # AdwOverlaySplitView's content/sidebar tone split.
            content_box.add_css_class('content-pane')
            # Kept on the window: terminal fullscreen drives this view's
            # reveal/extend properties to overlay the custom tab/title bar
            # chrome (see window_fullscreen.py).
            self._content_toolbar_view = content_box
            self._add_content_top_bars(content_box)
            # Create content wrapper with banners below the title bar.
            content_wrapper = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            content_wrapper.append(self.ssh_config_banner_container)
            content_wrapper.append(self.config_syntax_banner_container)
            content_wrapper.append(self.update_banner_container)
            content_wrapper.append(self.broadcast_banner)
            content_wrapper.append(self.tab_overview)
            self._command_content_overlay = Gtk.Overlay()
            self._command_content_overlay.set_hexpand(True)
            self._command_content_overlay.set_vexpand(True)
            self._command_content_overlay.set_child(content_wrapper)
            content_box.set_content(self._command_content_overlay)
            main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            main_box.append(content_box)
            self._set_content_widget(main_box)
            logger.debug("Set content widget in toolbar view")
        else:
            # For non-split views, create a vertical box to contain banners and content
            main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            main_box.append(self.ssh_config_banner_container)
            main_box.append(self.config_syntax_banner_container)
            main_box.append(self.update_banner_container)
            main_box.append(self.broadcast_banner)
            self._command_content_overlay = Gtk.Overlay()
            self._command_content_overlay.set_hexpand(True)
            self._command_content_overlay.set_vexpand(True)
            self._command_content_overlay.set_child(self.tab_overview)
            main_box.append(self._command_content_overlay)
            self._set_content_widget(main_box)
            logger.debug("Set content widget for other split view types")

    def _ensure_command_block_store(self) -> Optional[CommandBlockStore]:
        """Create the command-block store on first use."""
        if self.command_block_store is not None:
            return self.command_block_store
        app = self.get_application()
        config = getattr(app, 'config', None) if app else None
        if config is None:
            config = getattr(self, 'config', None)
        if config is None:
            return None
        from .command_blocks import CommandBlockStore
        self.command_block_store = CommandBlockStore(config)
        return self.command_block_store

    def _ensure_command_blocks_panel(self) -> Optional[CommandBlocksPanel]:
        """Build the floating command-block panel on first open."""
        if self.command_blocks_panel is not None:
            return self.command_blocks_panel
        overlay = getattr(self, '_command_content_overlay', None)
        if overlay is None:
            return None
        store = self._ensure_command_block_store()
        if store is None:
            return None
        from .command_blocks import CommandBlocksPanel
        from .search_popup import Position, SearchPopup
        self.command_blocks_panel = CommandBlocksPanel(self, store)
        self._command_panel_home = Gtk.Revealer()
        self._command_panel_home.set_child(self.command_blocks_panel)
        self._command_popup = SearchPopup(
            overlay,
            self._command_panel_home,
            self.command_blocks_panel,
            self._command_popup_target_width,
            on_hidden=self._on_command_popup_hidden,
            focus_func=lambda: (
                self.command_blocks_panel.focus_search(), None
            )[1],
        )
        self._command_popup.set_position(Position.RIGHT)
        self._command_popup.set_margins(end=4, top=4, bottom=4)
        self._command_popup.add_css_class('command-popup')
        self._configure_command_popup_layout(
            getattr(self.command_blocks_panel, '_view_layout', 'list')
        )
        logger.debug("Command blocks panel created")
        return self.command_blocks_panel

    def _configure_command_popup_layout(self, _layout: str) -> None:
        """Use one centered command palette shell for either inner layout."""
        popup = self._command_popup
        if popup is None:
            return
        from .search_popup import Backdrop, Position
        try:
            width = self._command_content_overlay.get_width() or 1000
            height = self._command_content_overlay.get_height() or 720
        except Exception:
            width, height = 1000, 720
        popup.set_position(Position.CENTER)
        popup.set_size(
            width=max(560, min(900, int(width * 0.72))),
            height=max(360, min(640, int(height * 0.72))),
        )
        popup.set_margins()
        popup.set_backdrop(Backdrop.NONE)
        popup.set_transparent(True)
        popup.add_css_class('command-popup-centered')

    def _on_command_view_layout_changed(self, layout: str) -> None:
        """Resize/reposition the visible command popup after its view changes."""
        self._configure_command_popup_layout(layout)
        if self._command_popup is not None and self._command_popup.visible:
            self._command_popup.refresh_layout()

    def _command_popup_target_width(self) -> int:
        """Size the floating commands panel like the former split sidebar."""
        try:
            width = int((self._command_content_overlay.get_width() or 1280) * 0.28)
        except Exception:
            width = 360
        return max(240, min(400, width))

    def _on_command_popup_hidden(self) -> None:
        """Keep the header toggle synchronized after Escape/click-outside."""
        self._command_sidebar_visible = False
        if self.command_blocks_panel is not None:
            self.command_blocks_panel.target_terminal = None
        if self._cmd_blocks_toggle_btn is not None:
            self._updating_cmd_toggle = True
            self._cmd_blocks_toggle_btn.set_active(False)
            self._updating_cmd_toggle = False

    def _toggle_command_blocks_panel(self, visible: bool | None = None) -> None:
        """Show or hide the floating command-block panel.

        Works whether or not the header bar button is shown, and without a
        terminal: the panel then asks for a host to run a snippet on.
        """
        try:
            if visible is None:
                visible = not bool(
                    self._command_popup and self._command_popup.visible
                )
            if visible:
                if self._ensure_command_blocks_panel() is None:
                    return
                self._close_search_if_open()
                self._configure_command_popup_layout(
                    getattr(self.command_blocks_panel, '_view_layout', 'list')
                )
                self._command_popup.refresh_layout()
                self._command_popup.show()
            elif self._command_popup is not None:
                self._command_popup.hide()
            self._command_sidebar_visible = visible
            if self._cmd_blocks_toggle_btn is not None:
                self._updating_cmd_toggle = True
                self._cmd_blocks_toggle_btn.set_active(visible)
                self._updating_cmd_toggle = False
            if not visible:
                terminal = self._get_active_terminal_widget()
                if terminal is not None:
                    self._focus_terminal_widget(terminal)
        except Exception as exc:
            logger.debug("_toggle_command_blocks_panel: %s", exc)

    def show_snippets_for_terminal(self, terminal) -> None:
        """Open the snippets panel; what is picked goes to *terminal*."""
        if self._ensure_command_blocks_panel() is None:
            return
        self._toggle_command_blocks_panel(True)
        self.command_blocks_panel.target_terminal = terminal

    def create_menu(self):
        """Create application menu"""
        menu = Gio.Menu()

        theme_section = Gio.Menu()
        theme_item = Gio.MenuItem()
        theme_item.set_attribute_value(
            'custom', GLib.Variant('s', 'theme-selector')
        )
        theme_section.append_item(theme_item)
        menu.append_section(None, theme_section)

        new_section = Gio.Menu()
        new_section.append(_('New Connection'), 'app.new-connection')
        new_section.append(_('New Group'), 'win.create-group')
        new_section.append(_('New Connection - Advanced'), 'win.new-host-rule')
        new_section.append(_('New Local Terminal'), 'app.local-terminal')
        new_section.append(_('New Split View'), 'win.new-split-view')
        menu.append_section(None, new_section)

        server_section = Gio.Menu()
        server_section.append(_('Copy Key to Server'), 'app.new-key')
        server_section.append(_('Broadcast Command'), 'app.broadcast-command')
        server_section.append(_('Command Snippets'), 'win.toggle-command-blocks')
        server_section.append(_('Manage Files'), 'win.open-file-manager')
        menu.append_section(None, server_section)

        ssh_section = Gio.Menu()
        ssh_section.append(_('SSH Config Editor'), 'app.edit-ssh-config')
        ssh_section.append(_('Advanced Configuration'), 'app.advanced-ssh-config')
        ssh_section.append(_('Known Hosts Editor'), 'win.edit-known-hosts')
        ssh_section.append(_('Login Profiles'), 'win.manage-login-profiles')
        ssh_section.append(_('Manage Local authorized_keys…'), 'win.manage-local-authorized-keys')
        menu.append_section(None, ssh_section)

        submenu_section = Gio.Menu()

        sessions_menu = Gio.Menu()
        sessions_menu.append(_('Save Session…'), 'win.save-session')
        sessions_menu.append(_('Open Session…'), 'win.open-session')
        sessions_menu.append(_('Manage Sessions…'), 'win.manage-sessions')
        submenu_section.append_submenu(_('Sessions'), sessions_menu)

        import_export_menu = Gio.Menu()
        import_export_menu.append(_('Backup'), 'win.export-config')
        import_export_menu.append(_('Restore'), 'win.import-config')
        submenu_section.append_submenu(_('Backup/Restore'), import_export_menu)

        view_menu = Gio.Menu()
        view_menu.append(_('Toggle Full Screen'), f'win.{TOGGLE_FULLSCREEN_ACTION}')
        for action_name, label, _key, _default in (
            VIEW_VISIBILITY_ACTIONS + HEADERBAR_VISIBILITY_ACTIONS
        ):
            view_menu.append(_(label), f'win.{action_name}')
        submenu_section.append_submenu(_('View'), view_menu)

        # Plugin-contributed pages live in the Tools submenu. The section
        # object is shared/mutable, so items the plugin host appends after
        # this menu is built still appear.
        plugins_section = getattr(self, '_plugins_menu_section', None)
        if plugins_section is not None:
            tools_menu = Gio.Menu()
            tools_menu.append_section(None, plugins_section)
            submenu_section.append_submenu(_('Tools'), tools_menu)

        menu.append_section(None, submenu_section)

        settings_section = Gio.Menu()
        settings_section.append(_('Settings'), 'app.preferences')
        menu.append_section(None, settings_section)

        help_section = Gio.Menu()
        # Help submenu with platform-aware keyboard shortcuts overlay
        help_menu = Gio.Menu()
        help_menu.append(_('Keyboard Shortcuts'), 'app.shortcuts')
        help_menu.append(_('Documentation'), 'app.help')
        help_menu.append(_('Check for Updates'), 'win.check-for-updates')
        help_menu.append(_('View Logs…'), 'win.view-logs')
        help_menu.append(_('Report a Problem…'), 'win.report-problem')
        help_menu.append(_('Export Diagnostics…'), 'win.export-diagnostics')
        help_section.append_submenu(_('Help'), help_menu)
        help_section.append(_('About'), 'app.about')
        menu.append_section(None, help_section)

        quit_section = Gio.Menu()
        quit_section.append(_('Quit'), 'app.quit')
        menu.append_section(None, quit_section)

        return menu

    def setup_connections(self):
        """Load and display existing connections with grouping"""
        self.rebuild_connection_list()

        # Select first connection if available
        connections = self.connection_manager.get_connections()
        if connections:
            first_row = self.connection_list.get_row_at_index(0)
            if first_row:
                self._select_only_row(first_row)
                # Defer focus to the list to ensure keyboard navigation works immediately
                GLib.idle_add(self._focus_connection_list_first_row)

    def _finish_rebuild(
        self,
        scroll_position,
        selected_connection_rows=(),
    ) -> None:
        """Common tail for every rebuild_connection_list() exit path.

        Freshly-built rows reserve their row actions; a narrow sidebar sheds
        them. Then restore scroll and selection.
        """
        self._attach_staged_connection_rows()
        if getattr(self, '_connection_rows_split', False):
            # Scroll was captured before the build began, and the user may
            # have scrolled since: leave the scroll position alone.
            self._connection_rows_split = False
            scroll_position = None
        self._ungrouped_area_row = None
        # Command/settings results in the popup are parked until the welcome-page
        # omnisearch lands — re-enable by calling self._append_command_matches().
        # Fresh rows reserve their row actions; a narrow sidebar sheds them.
        self._apply_sidebar_row_actions(force=True)
        for connection_uuid, group_id in selected_connection_rows:
            connection = self.connection_manager.get_connection_by_uuid(
                connection_uuid
            )
            for row in self.connection_rows.get(connection, ()):
                if getattr(row, '_group_id', None) == group_id:
                    self.connection_list.select_row(row)
                    break
        if scroll_position is not None and hasattr(self, 'connection_scrolled') and self.connection_scrolled:
            vadj = self.connection_scrolled.get_vadjustment()
            if vadj and not getattr(self, "_sidebar_reveal_tick", None):
                request = self._sidebar_scroll_request = object()

                def restore_scroll():
                    if self._sidebar_scroll_request is request:
                        vadj.set_value(scroll_position)
                    return GLib.SOURCE_REMOVE

                GLib.idle_add(restore_scroll)

    def _append_command_matches(self) -> None:
        """When the search popup is open with a query, append in-app commands
        (settings/utilities) below the connection results — see
        command_palette.py."""
        popup = getattr(self, '_search_popup', None)
        if popup is None or not popup.visible:
            return
        entry = getattr(self, 'search_entry', None)
        query = entry.get_text().strip() if entry else ''
        if not query:
            return
        from .command_palette import append_command_rows
        append_command_rows(self, query)

    def rebuild_connection_list(self, first_rows: Optional[int] = None):
        """Rebuild the connection list with groups.

        With ``first_rows``, only about that many rows are added before
        returning: ``first_rows`` visible ones, or twice as many in all when
        most are hidden under collapsed groups. The rest are built from short
        idle callbacks *off* the list and attached in one pass once the last
        is built (see :meth:`_build_remaining_connection_rows`), so GTK lays
        out and styles the list once rather than after every slice. Every
        group and section has applied its final visibility by then, so a
        header toggled meanwhile is honoured. Any later rebuild drops the
        pending rows; :meth:`complete_pending_connection_rows` builds them at
        once.
        """
        self._cancel_pending_connection_rows()
        self._connection_rows_split = False
        # The configuration may have changed: the Configuration view, if
        # it is the one shown, reads it again.
        try:
            from .sidebar_views import refresh_sections
            refresh_sections(self)
        except Exception:
            logger.debug("Could not refresh the sidebar rules", exc_info=True)
        # Accent Bars square the rows, so a group colour change restyles
        # the list itself as well as its rows.
        try:
            from .sidebar import _apply_sidebar_list_corner_class
            _apply_sidebar_list_corner_class(self.connection_list, self.config)
        except Exception:
            logger.debug("Failed to apply sidebar corner class", exc_info=True)
        steps = self._rebuild_connection_list_steps()
        if first_rows is None:
            for _visible in steps:
                pass
            return
        visible_rows = built_rows = 0
        for visible in steps:
            built_rows += 1
            if visible:
                visible_rows += 1
            if (visible_rows >= first_rows
                    or built_rows >= first_rows * _SPLIT_BUILD_HIDDEN_FACTOR):
                break
        else:
            self._on_connection_rows_completed()
            return
        # _finish_rebuild does this for every row once the rest are attached.
        self._apply_sidebar_row_actions(force=True)
        self._connection_rows_split = True
        self._staged_connection_rows = []
        self._pending_connection_rows = steps
        self._pending_connection_rows_source = GLib.idle_add(
            self._build_remaining_connection_rows
        )

    def _build_remaining_connection_rows(self):
        """Idle step of a split rebuild: build rows for a fraction of a frame."""
        steps = getattr(self, '_pending_connection_rows', None)
        if steps is None:
            return GLib.SOURCE_REMOVE
        if getattr(self, '_is_quitting', False):
            self._cancel_pending_connection_rows()
            return GLib.SOURCE_REMOVE
        deadline = time.perf_counter() + _DEFERRED_ROWS_SLICE_SECONDS
        try:
            for _visible in steps:
                if time.perf_counter() >= deadline:
                    return GLib.SOURCE_CONTINUE
        except Exception:
            self._abandon_failed_connection_rows()
            raise
        self._pending_connection_rows = None
        self._pending_connection_rows_source = None
        self._on_connection_rows_completed()
        return GLib.SOURCE_REMOVE

    def _abandon_failed_connection_rows(self):
        """Clean up after a split rebuild's remaining steps raised.

        Not a completed sidebar: drop what is pending and let the caller
        re-raise, as a rebuild that is not split does. Also make one later,
        synchronous attempt: the failure may have come from transient model
        state, and a stable partial sidebar is worse. Shared by the idle
        builder and :meth:`complete_pending_connection_rows`.
        """
        self._take_pending_connection_rows()
        self._staged_connection_rows = None
        self._connection_rows_split = False
        if (
            not getattr(self, '_is_quitting', False)
            and not getattr(self, '_connection_rows_recovery_pending', False)
        ):
            self._connection_rows_recovery_pending = True
            GLib.idle_add(self._recover_failed_connection_rows)

    def _recover_failed_connection_rows(self):
        """Make one full rebuild attempt after a deferred slice failed."""
        self._connection_rows_recovery_pending = False
        if getattr(self, '_is_quitting', False):
            return GLib.SOURCE_REMOVE
        try:
            self.rebuild_connection_list()
        except Exception:
            logger.exception("Sidebar recovery rebuild failed")
        return GLib.SOURCE_REMOVE

    def _take_pending_connection_rows(self):
        """Detach a split rebuild's remaining steps (``None`` if there are none)."""
        steps = getattr(self, '_pending_connection_rows', None)
        source = getattr(self, '_pending_connection_rows_source', None)
        self._pending_connection_rows = None
        self._pending_connection_rows_source = None
        if source is not None:
            GLib.source_remove(source)
        return steps

    def _cancel_pending_connection_rows(self):
        """Forget the rows a split rebuild has not attached yet."""
        steps = self._take_pending_connection_rows()
        self._staged_connection_rows = None
        self._staged_sidebar_display_dirty = False
        if steps is not None:
            steps.close()

    def complete_pending_connection_rows(self):
        """Build and attach the rows a split rebuild still has pending, now."""
        steps = self._take_pending_connection_rows()
        if steps is None:
            return
        try:
            for _visible in steps:
                pass
        except Exception:
            self._abandon_failed_connection_rows()
            raise
        self._on_connection_rows_completed()

    def _append_list_row(self, row, connection=None) -> None:
        """Add a row to the list, or stage it while a split rebuild builds."""
        staged = getattr(self, '_staged_connection_rows', None)
        if staged is not None:
            staged.append((row, connection))
            return
        self.connection_list.append(row)
        if connection is not None:
            # A connection can appear under multiple groups: keep every row.
            self.connection_rows.setdefault(connection, []).append(row)

    def _attach_staged_connection_rows(self) -> None:
        """Attach a split rebuild's off-list rows in one pass, in order."""
        staged = getattr(self, '_staged_connection_rows', None)
        self._staged_connection_rows = None
        for row, connection in staged or ():
            self.connection_list.append(row)
            if connection is not None:
                self.connection_rows.setdefault(connection, []).append(row)
                # Built off the list: catch state and presentation changes
                # that callbacks applied only to attached rows meanwhile.
                update_status = getattr(row, 'update_status', None)
                if callable(update_status):
                    update_status()
                update_forwarding = getattr(row, '_update_forwarding_indicators', None)
                if callable(update_forwarding):
                    update_forwarding()
                apply_hide_hosts = getattr(row, 'apply_hide_hosts', None)
                if callable(apply_hide_hosts):
                    apply_hide_hosts(getattr(self, '_hide_hosts', False))

    def _initial_sidebar_row_budget(self) -> int:
        """How many connection rows fill the sidebar's visible height."""
        height = 0
        scrolled = getattr(self, 'connection_scrolled', None)
        if scrolled is not None:
            try:
                height = scrolled.get_height()
            except Exception:
                height = 0
        if height <= 0:
            try:
                height = self.get_height() or self.get_default_size()[1]
            except Exception:
                height = 0
        if height <= 0:
            height = 1200
        return height // _MIN_CONNECTION_ROW_HEIGHT + 2

    def _rebuild_connection_list_steps(self):
        """Rebuild the list; yields after each connection row (its visibility)."""
        self._connection_list_rebuild_count = (
            getattr(self, '_connection_list_rebuild_count', 0) + 1
        )
        reset_connection_list_drag_session(self)
        self._apply_connection_sort_to_projection()

        # Save current scroll position
        scroll_position = None
        if hasattr(self, 'connection_scrolled') and self.connection_scrolled:
            vadj = self.connection_scrolled.get_vadjustment()
            if vadj:
                scroll_position = vadj.get_value()
        selected_connection_rows = []
        get_selected_rows = getattr(
            self.connection_list,
            'get_selected_rows',
            None,
        )
        get_selected_row = getattr(
            self.connection_list,
            'get_selected_row',
            None,
        )
        if callable(get_selected_rows):
            selected_rows = list(get_selected_rows())
        elif callable(get_selected_row):
            selected = get_selected_row()
            selected_rows = [selected] if selected is not None else []
        else:
            selected_rows = []
        for row in selected_rows:
            connection = getattr(row, 'connection', None)
            connection_id = getattr(connection, 'id', None) or getattr(connection, 'nickname', None)
            if connection_id:
                selected_connection_rows.append(
                    (connection_id, getattr(row, '_group_id', None))
                )

        # Clear existing rows
        child = self.connection_list.get_first_child()
        while child:
            next_child = child.get_next_sibling()
            self.connection_list.remove(child)
            child = next_child
        self.connection_rows.clear()

        # Get all connections
        connections = self.connection_manager.get_connections()
        # Attach tags so the search filter and freshly built rows see them.
        for conn in connections:
            try:
                object.__setattr__(
                    conn,
                    "tags",
                    effective_tags(
                        self.connection_manager.get_metadata(conn.nickname).get("tags", []),
                        getattr(conn, "protocol", None),
                    ),
                )
            except Exception:
                object.__setattr__(
                    conn, 'tags', effective_tags([], getattr(conn, 'protocol', None))
                )
        self._attach_sidebar_forwarding_rules(connections)
        self._schedule_sidebar_forwarding_refresh()
        connections_dict = {conn.nickname: conn for conn in connections}
        connections_dict.update(
            {
                conn.id: conn
                for conn in connections
                if getattr(conn, 'id', None)
            }
        )
        search_text = ''
        if hasattr(self, 'search_entry') and self.search_entry:
            search_text = self.search_entry.get_text().strip().lower()

        tag_filter = getattr(self, '_tag_filter', None)

        # Pin a local-terminal row at the top of every list shape (grouped,
        # flat search, tag filter). Search filters it like any other row.
        self._add_local_terminal_row_if_visible(search_text)

        # When the search popup asks for a flat list (no group headers), show a
        # plain connection list honouring the active search/tag filters.
        popup = getattr(self, '_search_popup', None)
        if popup is not None and popup.visible and not popup.show_groups:
            matches = [
                c for c in connections
                if (not tag_filter or tag_filter in {str(t).casefold()
                    for t in (getattr(c, 'tags', None) or [])})
                and (not search_text or connection_matches(c, search_text))
            ]
            for conn in sorted(matches, key=lambda c: c.nickname.lower()):
                self.add_connection_row(conn)
                yield True
            self._finish_rebuild(scroll_position, selected_connection_rows)
            return

        if tag_filter:
            matches = [
                c for c in connections
                if tag_filter in {str(t).casefold() for t in (getattr(c, 'tags', None) or [])}
                and (not search_text or connection_matches(c, search_text))
            ]
            for conn in sorted(matches, key=lambda c: c.nickname.lower()):
                self.add_connection_row(conn)
                yield True
            self._finish_rebuild(scroll_position, selected_connection_rows)
            return

        if search_text:
            displayed_connections = set()

            matched_groups: List[Dict[str, Any]] = []
            try:
                for group_info in self.group_manager.get_all_groups():
                    group_name = group_info.get('name', '')
                    if search_text in group_name.lower():
                        group_id = group_info.get('id')
                        if group_id and group_id in getattr(self.group_manager, 'groups', {}):
                            matched_groups.append(
                                copy.deepcopy(self.group_manager.groups[group_id])
                            )
            except Exception as error:
                logger.error(f"Error gathering matching groups: {error}")
                matched_groups = []

            for group_info in matched_groups:
                group_row = GroupRow(group_info, self.group_manager, connections_dict)
                group_row.connect('group-toggled', self._on_group_toggled)
                self._append_list_row(group_row)
                yield True

                for conn_nickname in group_info.get('connections', []):
                    if conn_nickname in connections_dict:
                        conn = connections_dict[conn_nickname]
                        self.add_connection_row(
                            conn,
                            indent_level=1,
                            display_group_id=group_info.get('id'),
                        )
                        displayed_connections.add(conn.id)
                        yield True

            matches = [
                c for c in connections
                if connection_matches(c, search_text)
                and c.id not in displayed_connections
            ]
            for conn in sorted(matches, key=lambda c: c.nickname.lower()):
                self.add_connection_row(conn)
                displayed_connections.add(conn.id)
                yield True
            self._finish_rebuild(scroll_position, selected_connection_rows)
            return


        # Get group hierarchy
        hierarchy = self.group_manager.get_group_hierarchy()

        # Dimmed section headers only when groups exist — a flat ungrouped list
        # needs no Groups/Ungrouped chrome.
        groups_header = None
        if hierarchy:
            groups_header = SectionHeaderRow("groups", _("Groups"), self.config)
            groups_header.connect("section-toggled", self._on_section_toggled)
            self._append_list_row(groups_header)

        # Build the list with groups
        group_rows = yield from self._build_grouped_list_steps(
            hierarchy, connections_dict, 0, _section_expanded(groups_header)
        )
        if groups_header is not None:
            for group_row in group_rows:
                groups_header.add_child_row(group_row)
            groups_header.apply_descendant_visibility()

        # Add ungrouped connections at the end. A connection is only ungrouped
        # when it does not belong to any group (it may belong to several).
        ungrouped_nicks = [
            conn.id for conn in connections
            if not self.group_manager.get_connection_groups(conn.id)
        ]

        if ungrouped_nicks:
            # Only label Ungrouped when Groups is also present; otherwise the
            # whole list is root connections and a section header is noise.
            ungrouped_header = None
            if hierarchy:
                ungrouped_header = SectionHeaderRow(
                    "ungrouped", _("Ungrouped"), self.config
                )
                ungrouped_header.connect(
                    "section-toggled", self._on_section_toggled
                )
                self._append_list_row(ungrouped_header)
            ungrouped_visible = _section_expanded(ungrouped_header)

            # Root order is daemon-owned; render from the snapshot and append
            # any not-yet-projected ungrouped connections without local writes.
            ungrouped_set = set(ungrouped_nicks)
            seen = set()
            for nick in self.group_manager.root_connections:
                if nick not in ungrouped_set:
                    continue
                conn = connections_dict.get(nick)
                if conn:
                    row = self.add_connection_row(conn)
                    if row is not None and ungrouped_header is not None:
                        ungrouped_header.add_child_row(row)
                        row.set_visible(ungrouped_visible)
                    yield ungrouped_visible
                    seen.add(nick)
            for nick in ungrouped_nicks:
                if nick in seen:
                    continue
                conn = connections_dict.get(nick)
                if conn:
                    row = self.add_connection_row(conn)
                    if row is not None and ungrouped_header is not None:
                        ungrouped_header.add_child_row(row)
                        row.set_visible(ungrouped_visible)
                    yield ungrouped_visible
            if ungrouped_header is not None:
                ungrouped_header.apply_descendant_visibility()


        self._finish_rebuild(scroll_position, selected_connection_rows)

    def _build_grouped_list(self, hierarchy, connections_dict, level):
        """Recursively build the grouped connection list.

        Returns the list of top-level GroupRows created at this level so the
        caller can register them as children for in-place expand/collapse.
        """
        steps = self._build_grouped_list_steps(hierarchy, connections_dict, level)
        while True:
            try:
                next(steps)
            except StopIteration as done:
                return done.value

    def _build_grouped_list_steps(
        self, hierarchy, connections_dict, level, parent_visible=True
    ):
        """:meth:`_build_grouped_list`, yielding after each connection row.

        ``parent_visible`` is whether the enclosing section or group shows
        its rows; every row is added with the visibility it ends up with.
        """
        created_rows = []
        for group_info in hierarchy:
            # Add group row
            group_row = GroupRow(group_info, self.group_manager, connections_dict)
            group_row.connect('group-toggled', self._on_group_toggled)
            if hasattr(group_row, "set_indentation"):
                group_row.set_indentation(level)
            group_row.set_visible(parent_visible)
            self._append_list_row(group_row)
            yield parent_visible
            members_visible = parent_visible and bool(
                group_info.get("expanded", True)
            )

            # Build direct connection rows once, then let expand/collapse toggle
            # their visibility in place to avoid full-list flicker.
            for conn_nickname in group_info.get('connections', []):
                if conn_nickname in connections_dict:
                    conn = connections_dict[conn_nickname]
                    row = self.add_connection_row(
                        conn,
                        level + 1,
                        display_group_id=group_info.get('id'),
                    )
                    if row is not None and hasattr(group_row, "add_member_row"):
                        group_row.add_member_row(row)
                    if row is not None:
                        row.set_visible(members_visible)
                    yield members_visible

            # Recursively add child groups and register them directly so a
            # parent collapse hides nested subgroups in place.
            if group_info.get('children'):
                child_group_rows = yield from self._build_grouped_list_steps(
                    group_info['children'], connections_dict, level + 1,
                    members_visible,
                )
                if hasattr(group_row, "add_child_group_row"):
                    for child_row in child_group_rows:
                        group_row.add_child_group_row(child_row)

            if hasattr(group_row, "apply_descendant_visibility"):
                group_row.apply_descendant_visibility(parent_visible)

            created_rows.append(group_row)
        return created_rows

    def _on_group_toggled(self, group_row, group_id, expanded):
        """Handle group expand/collapse"""
        # A parent may not know about a child group until the recursive
        # generator returns. Finish that wiring before applying the toggle.
        self.complete_pending_connection_rows()
        if hasattr(group_row, "apply_descendant_visibility"):
            group_row.apply_descendant_visibility(True)

        # Reselect the toggled group so focus doesn't jump to another row
        for row in self.connection_list:
            if hasattr(row, "group_id") and row.group_id == group_id:
                self._select_only_row(row)
                break

    def _on_section_toggled(self, _header, _section_id, _expanded):
        """Finish deferred rows so a section toggle covers every child."""
        self.complete_pending_connection_rows()

    def _add_local_terminal_row_if_visible(self, search_text: str = '') -> None:
        """Prepend the pinned local-terminal row when it matches the search."""
        from .sidebar import LocalTerminalRow, local_terminal_row_matches

        if not bool(self.config.get_setting('ui.sidebar_show_local_terminal', False)):
            return
        if search_text and not local_terminal_row_matches(search_text):
            return
        row = LocalTerminalRow(self.config)
        self._append_list_row(row)

    def add_connection_row(
        self,
        connection: Connection,
        indent_level: int = 0,
        display_group_id: Optional[str] = None,
        in_tag_section: bool = False,
    ):
        """Add a connection row to the list with optional indentation"""
        runtime_status = getattr(self, 'connection_runtime_status', None)
        status_resolver = (
            runtime_status.status_for if runtime_status is not None else None
        )
        row = ConnectionRow(
            connection,
            self.group_manager,
            self.config,
            file_manager_callback=self._open_manage_files_for_connection,
            dashboard_callback=self._open_dashboard_for_connection,
            status_resolver=status_resolver,
            display_group_id=display_group_id,
            in_tag_section=in_tag_section,
        )

        # Apply indentation preference for grouped connections
        row.set_indentation(indent_level)

        self._append_list_row(row, connection)

        # Apply current hide-hosts setting to new row. The row was built
        # before it had a window, so it already shows hosts; only hiding
        # them needs another pass.
        hide_hosts = getattr(self, '_hide_hosts', False)
        if hide_hosts and hasattr(row, 'apply_hide_hosts'):
            row.apply_hide_hosts(hide_hosts)

        popup = getattr(self, "_search_popup", None)
        searching = bool(self.search_entry.get_text().strip())
        if searching or (popup is not None and popup.visible and not popup.show_groups):
            from .search_groups import make_group_context_label
            context = make_group_context_label(self.group_manager, connection)
            if context is not None:
                row._info_box.append(context)

        return row

    def _on_runtime_connection_status_changed(self, connection_id, _status):
        """Refresh every row representing a changed daemon connection status."""
        connection = self.connection_manager.get_connection_by_id(connection_id)
        if connection is None:
            return
        for row in self._rows_for_connection(connection):
            row.update_status()
            row.queue_draw()

    def on_search_changed(self, entry):
        """Handle search text changes and update connection list."""
        self.rebuild_connection_list()
        first_row = self.connection_list.get_row_at_index(0)
        if first_row and entry.get_text().strip():
            self._select_only_row(first_row)

    def on_search_stopped(self, entry):
        """Handle search stop (Esc key)."""
        entry.set_text('')
        self.rebuild_connection_list()
        # Hide the search container
        if hasattr(self, 'search_container') and self.search_container:
            self.search_container.set_visible(False)
        self._restore_sidebar_after_search()
        # Return focus to connection list
        if hasattr(self, 'connection_list') and self.connection_list:
            self.connection_list.grab_focus()

    def _on_search_entry_key_pressed(self, controller, keyval, keycode, state):
        """Handle key presses in search entry."""
        if keyval == Gdk.KEY_Down:
            # Move focus into the connection list and select the first result so
            # the user can navigate matches with the arrow keys. (Arrow Up from
            # the first result returns here — see _on_connection_list_nav_key.)
            if hasattr(self, 'connection_list') and self.connection_list:
                first_row = self.connection_list.get_row_at_index(0)
                if first_row:
                    self._select_only_row(first_row)
                    # Focus the row directly (not the container) so GTK4
                    # ListBox arrow-key navigation works immediately.
                    first_row.grab_focus()
                else:
                    self.connection_list.grab_focus()
            return True
        elif keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            # Enter connects to the first matching host. Picking a different
            # match is done with the arrow keys.
            row = self._first_connection_row()
            if row is not None:
                self._select_only_row(row)
                self._return_to_tab_view_if_welcome()
                self._cycle_connection_tabs_or_open(row.connection)
            return True
        return False

    def setup_signals(self):
        """Connect to manager signals"""
        # Connection manager signals - use connect_after to avoid conflict with GObject.connect
        self.connection_manager.connect_after('connection-added', self.on_connection_added)
        self.connection_manager.connect_after('connection-removed', self.on_connection_removed)
        self.connection_manager.connect_after('projection-reset', self.on_projection_reset)
        self.connection_manager.connect_after('connection-status-changed', self.on_connection_status_changed)

        # Config signals
        self.config.connect('setting-changed', self.on_setting_changed)


    # --- Fullscreen: the window owns the state; everything else delegates ---

    def _update_fullscreen_button_tooltip(self) -> None:
        """Label the button with whatever accelerator is configured.

        Mirrors the sidebar toggle: a hard-coded "F11" would be wrong on macOS
        (Control+Command+F) and wrong for anyone who rebound it.
        """
        button = getattr(self, 'fullscreen_button', None)
        if button is None:
            return
        try:
            accels = self._get_safe_current_shortcuts().get(
                TOGGLE_FULLSCREEN_ACTION
            ) or []
            labels = ', '.join(
                label for label in (_accelerator_label(a) for a in accels) if label
            )
            label_icon_button(
                button,
                _('Exit Fullscreen'),
                tooltip=(
                    _('Exit Fullscreen ({accels})').format(accels=labels)
                    if labels else _('Exit Fullscreen')
                ),
            )
        except Exception:
            logger.debug('Failed to build fullscreen button tooltip', exc_info=True)

    def _update_shortcut_button_tooltips(self) -> None:
        """Broadcast and Command Snippets show the shortcut in force, if any."""
        shortcuts = self._get_safe_current_shortcuts()
        for attr, action, name in (
            ('_broadcast_toggle_btn', 'broadcast-command', _('Broadcast Command')),
            ('_cmd_blocks_toggle_btn', 'toggle-command-blocks', _('Command Snippets')),
        ):
            button = getattr(self, attr, None)
            if button is None:
                continue
            labels = ', '.join(
                _accelerator_label(accel) for accel in shortcuts.get(action) or [] if accel
            )
            label_icon_button(
                button, name, tooltip=f'{name} ({labels})' if labels else name
            )

    def toggle_fullscreen(self) -> None:
        """Toggle window fullscreen (F11). Works with or without terminals."""
        controller = getattr(self, 'fullscreen_controller', None)
        if controller is not None:
            controller.toggle()

    def is_fullscreen_active(self) -> bool:
        controller = getattr(self, 'fullscreen_controller', None)
        return bool(controller is not None and controller.active)

    def _is_start_tab_page(self, page) -> bool:
        return page is not None and page is getattr(self, '_start_tab_page', None)

    def has_user_tabs(self) -> bool:
        try:
            return any(
                not self._is_start_tab_page(page)
                for page in self.tab_view.get_pages()
            )
        except Exception:
            return False

    def is_start_tab_selected(self) -> bool:
        try:
            page = self.tab_view.get_selected_page()
            return self._is_start_tab_page(page)
        except Exception:
            return False

    def _create_start_tab(self) -> None:
        """Add the Start tab (WelcomePage) if it is not already present.

        The Start tab exists only while no other tab is open: the first user
        tab removes it (``_remove_start_tab``) and closing the last one brings
        it back. The WelcomePage widget is kept and reused across both.
        """
        if getattr(self, '_start_tab_page', None) is not None:
            try:
                if self._start_tab_page in list(self.tab_view.get_pages()):
                    return
            except Exception:
                pass

        recreated = getattr(self, 'welcome_view', None) is not None
        if not recreated:
            self.welcome_view = WelcomePage(self)
        self._start_tab_page = self.tab_view.prepend(self.welcome_view)
        self._start_tab_page.set_title(_('Start'))
        try:
            from sshpilot import icon_utils
            self._start_tab_page.set_icon(
                icon_utils.new_gicon_from_icon_name('go-home-symbolic')
            )
        except Exception:
            pass
        auto_selected = self.tab_view.get_selected_page() is self._start_tab_page
        self.tab_view.set_selected_page(self._start_tab_page)
        if recreated and auto_selected:
            # prepend() into an empty view selected the page before
            # _start_tab_page pointed at it, so on_tab_selected missed the
            # Start transition (focus, omni attention); replay it.
            self.on_tab_selected(self.tab_view)
        self._update_content_theme_for_selected_tab()

    def _remove_start_tab(self) -> None:
        """Drop the Start tab once a user tab is open."""
        page = getattr(self, '_start_tab_page', None)
        if page is None or not self.has_user_tabs():
            return
        try:
            if page not in list(self.tab_view.get_pages()):
                return
        except Exception:
            return
        self._closing_start_tab = True
        try:
            self.tab_view.close_page(page)
        except Exception:
            logger.debug("Could not remove Start tab", exc_info=True)
        finally:
            self._closing_start_tab = False
        try:
            if page not in list(self.tab_view.get_pages()):
                self._start_tab_page = None
        except Exception:
            pass

    def _update_content_theme_for_selected_tab(self) -> None:
        """Use terminal background only when a non-Start tab is selected."""
        if not hasattr(self, 'tab_view'):
            return
        try:
            if self.is_start_tab_selected():
                self.tab_view.remove_css_class('terminal-bg')
            else:
                self.tab_view.add_css_class('terminal-bg')
        except Exception:
            logger.debug("Failed to update tab content theme", exc_info=True)

    def show_start_tab(self) -> None:
        """Show the Start tab (only while no user tab is open)."""
        if self.has_user_tabs():
            self.show_tab_view()
            return
        self._create_start_tab()
        try:
            self.tab_view.set_selected_page(self._start_tab_page)
        except Exception:
            pass
        self._update_content_theme_for_selected_tab()
        self._update_command_snippets_button_visibility()
        self._schedule_start_tab_focus()

        try:
            if (self.config.get_setting('ui.sidebar_show_when_no_tabs', False)
                    and not self.has_user_tabs()):
                self._apply_sidebar_visible(True)
        except Exception:
            logger.debug("sidebar show-when-no-tabs failed", exc_info=True)

        logger.info("Showing Start tab")

    def show_welcome_view(self):
        """Show the Start tab (legacy name)."""
        self.show_start_tab()

    def show_tab_view(self):
        """Select the first user tab, or keep the current selection."""
        if self.has_user_tabs() and self.is_start_tab_selected():
            try:
                for page in self.tab_view.get_pages():
                    if not self._is_start_tab_page(page):
                        self.tab_view.set_selected_page(page)
                        break
            except Exception:
                pass
        self._update_content_theme_for_selected_tab()
        self._update_layout_toggle_state()
        self._update_command_snippets_button_visibility()
        logger.info("Showing tab view")

    def _connection_list_is_focusable(self) -> bool:
        """True when the connection list exists and is a usable focus target.

        The omni-search popup takes precedence over the sidebar while it is up,
        so every focus path here bails out for it.
        """
        omni = getattr(self, '_omni_search', None)
        if omni is not None and omni.popup.visible:
            return False
        connection_list = getattr(self, 'connection_list', None)
        if connection_list is None:
            return False
        return bool(connection_list.get_parent())

    def _first_selected_connection_list_row(self) -> Optional[Gtk.ListBoxRow]:
        """Return the first selected row of any kind, or None when nothing is selected."""
        connection_list = getattr(self, 'connection_list', None)
        if connection_list is None:
            return None
        try:
            selected_rows = list(connection_list.get_selected_rows())
        except Exception:
            selected_row = connection_list.get_selected_row()
            selected_rows = [selected_row] if selected_row else []
        return selected_rows[0] if selected_rows else None

    def _startup_first_row_focus_allowed(self) -> bool:
        """True only while first-row focusing is still a startup behavior.

        Startup is over once ``_on_startup_complete`` has fired *and* the
        connection store has populated the sidebar at least once. Both halves
        matter: the daemon attaches asynchronously, so the initial store
        projection legitimately lands after the 500 ms timer, and that
        projection is the real "focus the first row on startup" moment (see
        ``on_projection_reset``). After that, moving focus to row 0 would drag
        the sidebar back to the top behind the user's back (issue #1175).
        """
        if not getattr(self, '_startup_complete', False):
            return True
        return not getattr(self, '_initial_connection_list_focus_done', True)

    def _focus_first_row_without_tabs(self):
        """The Start page's startup focus; pinned tabs may have replaced it."""
        if not self.has_user_tabs():
            self._focus_connection_list_first_row()
        return False

    def _focus_connection_list_first_row(self):
        """Focus the first connection row so arrow-key navigation works immediately.

        Startup-only. Runtime transitions back to the Start tab go through
        ``_focus_start_tab_sidebar`` instead, which never touches row 0.
        """
        try:
            if not self._startup_first_row_focus_allowed():
                return False
            if not self._connection_list_is_focusable():
                return False

            first_row = self.connection_list.get_row_at_index(0)

            # During startup: auto-select first row if nothing is selected yet.
            if not getattr(self, '_startup_complete', False):
                if self._first_selected_connection_list_row() is None and first_row:
                    self._select_only_row(first_row)

            # Focus the first row directly — not just the ListBox container.
            # GTK4 ListBox arrow-key navigation only works when a *row* has
            # focus; grab_focus() on the container leaves no row focused.
            if first_row:
                first_row.grab_focus()
            else:
                self.connection_list.grab_focus()
        except Exception as e:
            logger.debug(f"Focus connection list failed: {e}")
        return False

    def _schedule_start_tab_focus(self) -> None:
        """Queue the single Start-tab focus pass, coalescing duplicate requests.

        Selecting the Start tab reaches here twice — once from
        ``show_start_tab`` and once from the ``notify::selected-page`` handler
        — so collapse both into one idle callback.
        """
        if getattr(self, '_start_tab_focus_idle_id', None):
            return
        try:
            self._start_tab_focus_idle_id = GLib.idle_add(self._focus_start_tab_sidebar)
        except Exception:
            logger.debug("Failed to schedule Start tab focus", exc_info=True)

    def _focus_start_tab_sidebar(self):
        """Sole owner of sidebar focus when the Start tab becomes current.

        On startup this is the first-row focus that makes arrow keys live
        immediately. Afterwards — typically returning to Start because the last
        session tab closed, which destroys the widget that held focus — it hands
        the keyboard back to the row the user already has selected. It never
        falls back to row 0, so the sidebar keeps its scroll position (#1175).
        """
        self._start_tab_focus_idle_id = None
        # This runs at PRIORITY_DEFAULT_IDLE, below GTK's event dispatch, so the
        # user can leave Start again before it fires. Re-check the selection or
        # a stale pass would pull focus out of the tab they switched to.
        if not self.is_start_tab_selected():
            return False
        if self._startup_first_row_focus_allowed():
            return self._focus_connection_list_first_row()
        try:
            if not self._connection_list_is_focusable():
                return False
            # Focus already lives in the sidebar (e.g. the user switched tabs
            # from the row list): leave it exactly where it is.
            if self._focus_is_in_connection_list():
                return False
            selected_row = self._first_selected_connection_list_row()
            if selected_row is not None:
                selected_row.grab_focus()
        except Exception as e:
            logger.debug(f"Start tab sidebar focus failed: {e}")
        return False

    def focus_connection_list(self):
        """Focus the connection list and show a toast notification."""
        try:
            if hasattr(self, 'connection_list') and self.connection_list:
                # If sidebar is hidden, show it first
                self._reveal_sidebar()

                # Close the search bar (if open) and clear the filter so the
                # full connection list is shown when focus moves here.
                if (
                    getattr(self, 'search_container', None)
                    and self.search_container.get_visible()
                ):
                    if getattr(self, 'search_entry', None):
                        self.search_entry.set_text('')
                    self.rebuild_connection_list()
                    self.search_container.set_visible(False)
                    self._restore_sidebar_after_search()

                # Ensure a row is selected before focusing
                target_row = self._first_selected_connection_list_row()
                logger.debug(f"Focus connection list - current selection: {target_row}")
                if target_row is None:
                    # Select the first row regardless of type
                    target_row = self.connection_list.get_row_at_index(0)
                    logger.debug(f"Focus connection list - first row: {target_row}")
                    if target_row:
                        self._select_only_row(target_row)
                        logger.debug(f"Focus connection list - selected first row: {target_row}")

                # Focus the row directly (not the ListBox container): GTK4
                # arrow-key navigation only works when a row holds focus, and
                # after a rebuild the container won't delegate focus to a row.
                if target_row is not None:
                    target_row.grab_focus()
                else:
                    self.connection_list.grab_focus()


                # Show toast notification
                toast = Adw.Toast.new(
                    _("Switched to connection list — ↑/↓ navigate, Enter open, {modifier}+Enter new tab").format(
                        modifier=get_primary_modifier_label())
                )
                toast.set_timeout(3)  # seconds
                if hasattr(self, 'toast_overlay'):
                    self.toast_overlay.add_toast(toast)
        except Exception as e:
            logger.error(f"Error focusing connection list: {e}")

    def _expand_sidebar_for_search(self, sidebar_hidden: bool = False):
        """Give search room when the sidebar is unavailable as a full pane.

        Detaches the sidebar into the floating popup (looks like the expanded
        sidebar, floats over the content) rather than expanding the split view —
        so the terminal never resizes. Applies when the sidebar was manually
        hidden with F9. Remembered so it re-attaches on close.
        """
        self._search_popup = self._ensure_search_popup()
        self._search_expanded_sidebar = bool(sidebar_hidden)
        if self._command_popup is not None and self._command_popup.visible:
            self._command_popup.hide()
        if self._search_expanded_sidebar:
            popup = getattr(self, '_search_popup', None)
            if popup is not None:
                popup.show()

    def _restore_sidebar_after_search(self):
        """Re-attach the sidebar if opening search is what detached it."""
        if getattr(self, '_search_expanded_sidebar', False):
            self._search_expanded_sidebar = False
            popup = getattr(self, '_search_popup', None)
            if popup is not None:
                popup.hide()

    def _close_search_if_open(self):
        """Dismiss the search bar (clear filter, rebuild, restore the sidebar).

        A no-op when search isn't showing, so it can be called from every
        connection-open path to make executing a result stop the search.
        """
        if not (getattr(self, 'search_container', None) and self.search_container.get_visible()):
            return
        if getattr(self, 'search_entry', None):
            self.search_entry.set_text('')
        self.search_container.set_visible(False)
        self._restore_sidebar_after_search()
        self.rebuild_connection_list()

    def activate_search_entry(self):
        """Show (if hidden) and focus the connection search entry.

        Bound to the Ctrl/Cmd+F shortcut. It only ever turns search *on* and
        focuses it so the user can always press the shortcut and start typing.
        Hiding the search bar is done exclusively via the toolbar search button
        (``focus_search_entry``)."""
        try:
            if not (hasattr(self, 'search_entry') and self.search_entry):
                return

            sidebar_hidden = self._sidebar_hidden_by_toggle()

            was_visible = True
            if hasattr(self, 'search_container') and self.search_container:
                was_visible = self.search_container.get_visible()
                if not was_visible or sidebar_hidden:
                    self._expand_sidebar_for_search(sidebar_hidden)
                    self.search_container.set_visible(True)

            # Always focus and select any existing text so typing replaces it
            self.search_entry.grab_focus()
            text = self.search_entry.get_text()
            if text:
                self.search_entry.select_region(0, len(text))

            # Only show the hint toast when search was just revealed
            if not was_visible:
                toast = Adw.Toast.new(
                    _("Search mode — Type to filter connections, Esc to clear and hide")
                )
                toast.set_timeout(3)  # seconds
                if hasattr(self, 'toast_overlay'):
                    self.toast_overlay.add_toast(toast)
        except Exception as e:
            logger.error(f"Failed to activate search entry: {e}")

    def _ensure_search_popup(self):
        popup = getattr(self, '_search_popup', None)
        if popup is None and not getattr(self, '_is_quitting', False):
            if hasattr(self, '_content_overlay') and hasattr(self, '_sidebar_toolbar_view') and hasattr(self, '_sidebar_box'):
                from .search_popup import SearchPopup
                self._search_popup = SearchPopup(
                    self._content_overlay,
                    self._sidebar_toolbar_view,
                    self._sidebar_box,
                    getattr(self, '_popup_target_width', 300),
                    on_shown=self._on_search_popup_shown,
                    on_hidden=self._on_search_popup_hidden,
                    on_dismiss=self._dismiss_search_popup,
                    focus_func=lambda: getattr(self, 'search_entry', None),
                )
                popup = self._search_popup
        return popup

    def _ensure_omni_search(self):
        omni = getattr(self, '_omni_search', None)
        if omni is None and not getattr(self, '_is_quitting', False):
            if hasattr(self, '_global_overlay') and hasattr(self, 'welcome_view') and self.welcome_view is not None:
                from .omni_search import OmniSearchController
                self._omni_search = OmniSearchController(
                    self,
                    self._global_overlay,
                    self.welcome_view.omni_home,
                )
                if hasattr(self._omni_search, 'request_attention'):
                    self._omni_search.request_attention()
                omni = self._omni_search
        return omni

    def activate_omni_search(self):
        """Show and focus the global omni-search."""
        omni = self._ensure_omni_search()
        if omni is not None:
            omni.show()

    def _setup_omnisearch_shortcut(self) -> None:
        """Install the window-level double-Shift gesture detector."""
        self._omnisearch_double_shift = DoubleShiftDetector()
        controller = Gtk.EventControllerKey()
        controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        controller.connect('key-pressed', self._on_omnisearch_key_pressed)
        controller.connect('key-released', self._on_omnisearch_key_released)
        self.add_controller(controller)
        self._omnisearch_key_controller = controller

        # The detector is otherwise keyboard-only, so it cannot tell a
        # Shift+drag selection from the first tap of the gesture. Observe
        # every button press (CAPTURE, never claiming the sequence) so the
        # pointer can cancel a pending double-tap. CAPTURE is required, not
        # incidental: VTE claims the pointer sequence as soon as its own
        # drag-select starts, so a BUBBLE observer on the window never sees
        # a press that landed in a terminal -- the only place this matters.
        # Denying from the capture phase leaves VTE's selection and its
        # mouse reports untouched.
        pointer = Gtk.GestureClick()
        pointer.set_button(0)
        pointer.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        pointer.connect('pressed', self._on_omnisearch_pointer_pressed)
        self.add_controller(pointer)
        self._omnisearch_pointer_controller = pointer

    def _setup_latin_fallback_shortcuts(self) -> None:
        """Install the window-level rescue for accelerators under a non-Latin layout.

        GTK matches ``<primary><shift>`` letter accelerators against the active
        keyboard group only, so every one of them -- New Connection, Terminal
        Search, Close Tab -- silently stopped working under Cyrillic, Persian
        or any other non-Latin layout (GH #1249). CAPTURE, because the keys
        would otherwise reach the focused terminal as raw input.
        """
        controller = Gtk.EventControllerKey()
        controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        controller.connect('key-pressed', self._on_latin_fallback_key)
        self.add_controller(controller)
        self._latin_fallback_key_controller = controller

    def _terminal_claims_latin_fallback(self, event, candidates, state) -> bool:
        """Whether the focused terminal binds one of these keys itself."""
        widget = self.get_focus()
        while widget is not None:
            bindings = getattr(widget, '_latin_fallback_bindings', None)
            if bindings:
                return any(
                    accel_matches_latin_fallback(event, accel, candidates, state)
                    for accel, _callback in bindings
                )
            widget = widget.get_parent()
        return False

    def _on_latin_fallback_key(self, controller, keyval, keycode, state) -> bool:
        app = self.get_application()
        if app is None or not getattr(app, 'accelerators_enabled', True):
            return False
        # Bails out before touching the keymap whenever the active layout gave
        # the key an ASCII keyval, so a Latin keyboard pays nothing for this.
        candidates = latin_fallback_keyvals(self.get_display(), keyval, keycode)
        if not candidates:
            return False
        event = controller.get_current_event()
        # A focused terminal owns its own accelerators on the Latin path, where
        # its LOCAL shortcut controller runs before the window's managed
        # accels. Keep that precedence rather than inverting it here for a
        # rebind that collides -- an app action assigned Ctrl+Shift+C, say.
        if self._terminal_claims_latin_fallback(event, candidates, state):
            return False
        try:
            names = app.get_registered_action_order()
        except Exception:
            return False
        for name in names:
            if app.is_custom_shortcut(name):
                continue
            try:
                accels = app.get_effective_shortcuts(name) or []
            except Exception:
                continue
            for accel in accels:
                if not accel_matches_latin_fallback(
                    event, accel, candidates, state
                ):
                    continue
                # Activate through the owning action map rather than a
                # "app."/"win." prefixed name: the window implements
                # Gio.ActionGroup, so Widget.activate_action() is shadowed by
                # ActionGroup.activate_action(), which looks up the literal
                # prefixed string, finds nothing and reports no error.
                owner = app if app.lookup_action(name) is not None else self
                action = owner.lookup_action(name)
                if action is None or not action.get_enabled():
                    continue
                logger.debug(
                    "Activating %s: %s matched through the Latin group",
                    name,
                    accel,
                )
                try:
                    owner.activate_action(name, None)
                except Exception:
                    logger.debug(
                        "Latin fallback could not activate %s", name, exc_info=True
                    )
                return True
        return False

    def _on_omnisearch_pointer_pressed(self, gesture, _n_press, _x, _y) -> None:
        self._on_omnisearch_pointer_activity()
        # Purely an observer: deny the sequence so this gesture never competes
        # with the terminal's own selection handling.
        try:
            gesture.set_state(Gtk.EventSequenceState.DENIED)
        except Exception:
            logger.debug("Omnisearch pointer observer could not deny sequence",
                         exc_info=True)

    def _on_omnisearch_pointer_activity(self) -> None:
        detector = getattr(self, '_omnisearch_double_shift', None)
        if detector is not None:
            detector.pointer_activity()

    def _omnisearch_uses_double_shift(self) -> bool:
        app = self.get_application()
        if app is None or not getattr(app, 'accelerators_enabled', True):
            return False
        try:
            shortcuts = app.get_effective_shortcuts('omnisearch') or []
        except Exception:
            return False
        return DOUBLE_SHIFT_SHORTCUT in shortcuts

    @staticmethod
    def _is_shift_key(keyval: int) -> bool:
        return keyval in (Gdk.KEY_Shift_L, Gdk.KEY_Shift_R)

    @staticmethod
    def _shortcut_event_time() -> float:
        return GLib.get_monotonic_time() / 1_000_000

    def _on_omnisearch_key_pressed(
        self, _controller, keyval, _keycode, _state
    ) -> bool:
        detector = self._omnisearch_double_shift
        if not self._omnisearch_uses_double_shift():
            detector.reset()
            return False
        detector.key_pressed(
            self._is_shift_key(keyval), self._shortcut_event_time()
        )
        # Shift itself must continue to the focused widget, especially VTE.
        return False

    def _on_omnisearch_key_released(
        self, _controller, keyval, _keycode, _state
    ) -> None:
        detector = self._omnisearch_double_shift
        if not self._omnisearch_uses_double_shift():
            detector.reset()
            return
        if detector.key_released(
            self._is_shift_key(keyval), self._shortcut_event_time()
        ):
            self.activate_omni_search()

    def open_omni_transfer_intent(self, intent, connection=None):
        """Route command-like transfer searches to their existing GUI flows."""
        if intent == 'sftp':
            self._open_builtin_file_manager(connection)
            return
        if intent == 'ssh-copy-id':
            if connection is None:
                self.show_connection_selection_for_ssh_copy()
            elif self.key_manager is None:
                self._show_key_service_unavailable()
            else:
                from .sshcopyid_window import SshCopyIdWindow
                SshCopyIdWindow(
                    self, connection, self.key_manager, self.connection_manager,
                )
            return
        if intent != 'scp':
            return
        if connection is None and not self.connection_manager.get_connections():
            self.get_application().activate_action('new-connection')
            return
        # The transfer chooser has its own built-in server picker, so it
        # handles a missing connection itself — no separate host selector.
        self.scp_controller.open_for_connection(connection)

    def focus_search_entry(self):
        """Toggle search on/off and show appropriate toast notification."""
        # In the Configuration view the search is of its blocks.
        try:
            from .sidebar_views import focus_sections_search
            if focus_sections_search(self):
                return
        except Exception:
            logger.debug("Could not focus the configuration search", exc_info=True)
        try:
            if hasattr(self, 'search_entry') and self.search_entry:
                sidebar_hidden = self._sidebar_hidden_by_toggle()

                # Toggle search container visibility
                if hasattr(self, 'search_container') and self.search_container:
                    is_visible = self.search_container.get_visible()
                    if not is_visible:
                        self._expand_sidebar_for_search(sidebar_hidden)
                    self.search_container.set_visible(not is_visible)

                    if not is_visible:
                        # Search was hidden, now showing it
                        # Focus the search entry
                        self.search_entry.grab_focus()

                        # Select all text if there's any
                        text = self.search_entry.get_text()
                        if text:
                            self.search_entry.select_region(0, len(text))

                        # Show toast notification
                        toast = Adw.Toast.new(
                            _("Search mode — Type to filter connections, Esc to clear and hide")
                        )
                        toast.set_timeout(3)  # seconds
                        if hasattr(self, 'toast_overlay'):
                            self.toast_overlay.add_toast(toast)
                    else:
                        # Search was visible, now hiding it
                        # Clear search text
                        self.search_entry.set_text('')
                        self.rebuild_connection_list()
                        self._restore_sidebar_after_search()

                        # Return focus to connection list
                        if hasattr(self, 'connection_list') and self.connection_list:
                            self.connection_list.grab_focus()

                        # Show toast notification
                        toast = Adw.Toast.new(
                            _("Search hidden — {modifier}+F to search again").format(
                                modifier=get_primary_modifier_label())
                        )
                        toast.set_timeout(2)  # seconds
                        if hasattr(self, 'toast_overlay'):
                            self.toast_overlay.add_toast(toast)
        except Exception as e:
            logger.error(f"Failed to toggle search entry: {e}")

    def _return_to_tab_view_if_welcome(self):
        """Switch to a user tab when an action fires while Start is selected."""
        try:
            if not self.is_start_tab_selected():
                return
            if not self.has_user_tabs():
                return
            logger.debug("Leaving Start tab due to user interaction")
            self.show_tab_view()
        except Exception as exc:
            logger.debug(f"Failed to return to tab view: {exc}")

    def show_connection_dialog(
            self,
            connection: Connection = None,
            *,
            skip_group_warning: bool = False,
            force_split_from_group: bool = False,
            split_group_source: Optional[str] = None,
            split_original_nickname: Optional[str] = None,
            as_new: bool = False,
    ):
        """Show connection dialog for adding/editing connections"""
        logger.info(f"Show connection dialog for: {connection}")

        # Refresh connection from disk to ensure latest auth method
        if connection is not None and not as_new:
            try:
                self.connection_manager.refresh()
                refreshed = self.connection_manager.find_connection_by_nickname(connection.nickname)
                if refreshed:
                    connection = refreshed
            except Exception:
                pass

        split_source_for_dialog = split_group_source or (getattr(connection, 'source', None) if connection else None)
        original_token = split_original_nickname or (connection.nickname if connection else None)

        # Create connection dialog (imported lazily to keep it off startup path)
        from .connection_dialog import ConnectionDialog
        dialog = ConnectionDialog(
            self,
            connection,
            self.connection_manager,
            force_split_from_group=force_split_from_group,
            split_group_source=split_source_for_dialog,
            split_original_nickname=original_token,
            as_new=as_new,
        )
        dialog.connect('connection-saved', self.on_connection_saved)
        dialog.connect('save-finished', self._on_connection_dialog_save_finished)

        # Read-only SSH config (Home Manager link into /nix/store): open the
        # editor view-only with the reason up front. An existing connection
        # carries its own file's state; a new or duplicated one is appended
        # to the root config.
        from .gtk.ssh_config_access_messages import is_config_read_only
        if connection is None or as_new:
            try:
                read_only = bool(getattr(
                    self.connection_manager.snapshot(),
                    'ssh_config_read_only',
                    False,
                ))
            except Exception:
                read_only = False
        else:
            read_only = is_config_read_only(connection)
        # Nothing saves while the SSH config can't be read, whatever the
        # protocol: the daemon refuses every change rather than guess.
        unavailable = bool(getattr(self, '_ssh_config_unavailable', None))
        if read_only or unavailable:
            dialog.set_config_read_only(True, unavailable=unavailable)

        # The authoritative daemon editor snapshot gates existing SSH edits.  A
        # blank/new connection (``connection is None`` or ``as_new``) needs no
        # generation and must never enter the load-failed state; an existing
        # edit is populated (and Save enabled) only once the daemon DTO
        # arrives.
        if connection is None or as_new:
            dialog._daemon_generation = 0
            dialog.set_editor_source('local')
        elif getattr(connection, 'protocol', 'ssh') == 'ssh':
            # The loader owns the daemon-unavailable case: an absent transport
            # enters its retry loop like any other transport churn, and only a
            # terminal failure disables Save (with an error and a Retry).
            dialog.set_editor_source('daemon')
            dialog.set_daemon_editor_loading()
            self._fetch_daemon_editor_generation(dialog, connection)
        else:
            # Plugin protocols: list rows are ConnectionSummary (no FieldSpec
            # values). Reuse the daemon loading gate so Save stays off until
            # ConnectionDetails.plugin_data arrives — otherwise a quick Save
            # persists blank FieldSpecs and undoes the round-trip fix.  The
            # hydrate owns the daemon-unavailable case itself, so an
            # unavailable daemon lands in the same failed state as a fetch
            # error (Save disabled, error shown, Retry offered).
            dialog.set_editor_source('daemon')
            dialog.set_daemon_editor_loading()
            self._hydrate_plugin_connection_editor(dialog, connection)

        dialog.present()

    def _plugin_editor_load_failed(self, dialog, connection) -> None:
        """Terminal plugin-hydrate failure: block Save and offer Retry."""
        dialog.set_daemon_editor_load_failed()
        try:
            dialog.show_daemon_editor_load_error(
                on_retry=lambda: self._retry_plugin_editor_hydrate(
                    dialog, connection
                )
            )
        except Exception:
            pass

    def _hydrate_plugin_connection_editor(self, dialog, connection) -> None:
        """Load non-SSH FieldSpec values from daemon details into the dialog.

        Sidebar rows are ``ConnectionSummary`` projections without ``plugin_data``.
        Fetching ``get_connection`` fills serial/docker/k8s/mosh fields that
        would otherwise reopen as blanks (and silently reset on save).

        Exactly one of success, terminal failure, or dialog cancellation ends
        the chain; any late callback is ignored.  Every terminal failure —
        including an unavailable daemon, which Retry can hit again — leaves
        Save disabled with an error and a working Retry, never a dialog
        wedged in the loading state.
        """
        from .api.connection_identity import connection_id_for
        from .connection_dialog import _editor_details_to_connection

        try:
            connection_id = connection_id_for(connection)
        except Exception:
            # Reachable only for a record with no durable identity.  Report it
            # in the dialog rather than raising out of the open-editor action,
            # which would leave the click doing nothing at all.
            logger.warning(
                "Cannot hydrate a plugin editor without a durable identity",
                exc_info=True,
            )
            self._plugin_editor_load_failed(dialog, connection)
            return
        state: Dict[str, Any] = {
            'finished': False,
            'request': None,
        }

        def _finished() -> bool:
            return bool(state['finished'])

        def _apply(details):
            if _finished():
                return
            state['finished'] = True
            state['request'] = None
            try:
                # The adapter object below replaces ``dialog.connection`` for
                # form population, but it is not the sidebar's live record:
                # keep that one so the save handler can still refresh its rows
                # and tags instead of rebuilding the whole list.
                dialog._plugin_source_connection = connection
                dialog.connection = _editor_details_to_connection(details)
                dialog.is_editing = True
                # Must mark loaded before load_connection_data — daemon mode
                # skips population while the gate is still closed.
                dialog.set_daemon_editor_loaded(
                    int(getattr(details, 'generation', 0) or 0)
                )
                dialog.load_connection_data()
            except Exception:
                logger.warning(
                    "Failed to hydrate plugin editor for %s",
                    connection_id,
                    exc_info=True,
                )
                self._plugin_editor_load_failed(dialog, connection)

        def _failed(error):
            if _finished():
                return
            state['finished'] = True
            state['request'] = None
            logger.warning(
                "Could not load plugin connection fields for %s type=%s",
                connection_id,
                type(error).__name__,
            )
            self._plugin_editor_load_failed(dialog, connection)

        def _cancel(_dialog=None):
            if state['finished']:
                return
            state['finished'] = True
            request = state['request']
            state['request'] = None
            if request is not None:
                try:
                    cancel = getattr(request, 'cancel', None)
                    if callable(cancel):
                        cancel()
                except Exception:
                    pass

        connect = getattr(dialog, 'connect', None)
        if callable(connect):
            for signal_name in ('closed', 'destroy'):
                try:
                    connect(signal_name, _cancel)
                except Exception:
                    pass

        # Re-resolve the live client and bridge here rather than trusting an
        # earlier readiness check: Retry is offered precisely when the daemon
        # was unavailable, so it can fire while it still is.  A missing
        # transport must reach ``_failed`` (error + Retry), never escape as an
        # AttributeError that leaves the dialog stuck in the loading state
        # with Save disabled and no way out.
        bridge = self.client_bridge
        client = self.client
        if bridge is None or client is None:
            _failed(RuntimeError("The daemon connection is unavailable"))
            return
        try:
            state['request'] = bridge.submit(
                lambda: client.get_connection(connection_id),
                on_success=_apply,
                on_error=_failed,
            )
        except Exception as error:
            _failed(error)

    def _retry_plugin_editor_hydrate(self, dialog, connection) -> None:
        """Re-attempt a failed plugin FieldSpec hydrate (Retry action)."""
        dialog.set_daemon_editor_loading()
        self._hydrate_plugin_connection_editor(dialog, connection)

    def _fetch_daemon_editor_generation(self, dialog, connection):
        """Load the authoritative daemon editor snapshot (non-blocking).

        Fetches ``ConnectionEditorDetails`` through the GTK client bridge so
        the form is populated from, and ``expected_generation`` derives from,
        the same daemon response.  Transport churn is retried with a short
        delay — every retry re-resolves ``self.client`` and
        ``self.client_bridge`` at call time, so a reconnected client is used
        once the daemon is back.

        The chain has explicit ownership: exactly one of success, terminal
        failure, or dialog cancellation terminates it; any late callback is
        ignored.  Save stays gated on ``dialog._daemon_editor_loaded``: a
        terminal failure disables Save rather than silently degrading
        stale-editor protection, and pending is never treated as a real
        generation (``_daemon_generation`` stays None until loaded).
        """
        from .api import ErrorCode, SshPilotError
        from .api.models.common import ConnectionId

        # Defensive entry guard: this loader only exists for active daemon
        # edits.  A missing connection is a hard failure with nothing to retry
        # (Save stays off); leaving daemon mode mid-flight is left to the
        # caller's gating.  An unavailable daemon is NOT handled here — it is
        # ``_submit_fetch``'s ``_TransportUnavailable``, so Retry against a
        # daemon that is still down re-enters the retry loop and ends in a
        # reported failure instead of wedging the dialog in ``loading``.
        if connection is None:
            dialog.set_daemon_editor_load_failed()
            try:
                dialog.show_daemon_editor_load_error(on_retry=None)
            except Exception:
                pass
            return

        class _TransportUnavailable(Exception):
            pass

        state: Dict[str, Any] = {
            'finished': False,
            'closed': False,
            'request': None,
            'timeout_source': None,
            'remaining_retries': 3,
        }

        def _finished():
            return state['finished']

        def _clear_timer():
            source = state['timeout_source']
            if source is not None:
                try:
                    GLib.source_remove(source)
                except Exception:
                    pass
                state['timeout_source'] = None

        def _on_success(editor):
            if _finished():
                return
            state['finished'] = True
            state['request'] = None
            _clear_timer()
            try:
                dialog.populate_from_editor_details(editor)
            except Exception as error:
                # A populate failure must never wedge Save or smuggle a zero
                # generation into the stale-editor check.  Report it so the
                # empty form is not left unexplained.
                logger.warning(
                    "Failed to populate editor from daemon snapshot type=%s",
                    type(error).__name__,
                )
                dialog.set_daemon_editor_load_failed()
                try:
                    dialog.show_daemon_editor_load_error(on_retry=None)
                except Exception:
                    pass

        def _handle_error(error):
            if _finished():
                return
            state['request'] = None
            retryable = isinstance(error, _TransportUnavailable) or (
                isinstance(error, SshPilotError)
                and (
                    error.retryable
                    or error.code
                    in (ErrorCode.TRANSPORT_CLOSED, ErrorCode.TRANSPORT_TIMEOUT)
                )
            )
            if retryable and state['remaining_retries'] > 0:
                state['remaining_retries'] -= 1
                state['timeout_source'] = GLib.timeout_add(500, _schedule_retry)
                return
            state['finished'] = True
            _clear_timer()
            logger.debug("Could not fetch daemon editor snapshot: %s", error)
            dialog.set_daemon_editor_load_failed()
            try:
                dialog.show_daemon_editor_load_error(
                    on_retry=lambda: self._retry_daemon_editor_load(dialog, connection)
                )
            except Exception:
                pass

        def _schedule_retry():
            state['timeout_source'] = None
            _submit_fetch()
            return False

        def _submit_fetch():
            if _finished():
                return
            # Re-resolve the live client and bridge on every attempt so a
            # reconnect between retries is picked up immediately.
            bridge = self.client_bridge
            client = self.client
            if bridge is None or client is None:
                _handle_error(_TransportUnavailable('daemon transport unavailable'))
                return
            try:
                state['request'] = bridge.submit(
                    lambda: client.get_connection_editor(
                        ConnectionId(connection.nickname)
                    ),
                    on_success=_on_success,
                    on_error=_handle_error,
                )
            except RuntimeError as exc:
                # A bridge that raises on submit() is mid-shutdown/replacement —
                # the transport-churn case this retry loop exists for.  Classify
                # it as retryable so the replacement bridge is picked up on the
                # next attempt; the message is logged, never shown to the user.
                state['request'] = None
                _handle_error(_TransportUnavailable(str(exc)))

        def _cancel(_dialog=None):
            if state['finished']:
                return
            state['closed'] = True
            state['finished'] = True
            _clear_timer()
            request = state['request']
            state['request'] = None
            if request is not None:
                try:
                    cancel = getattr(request, 'cancel', None)
                    if callable(cancel):
                        cancel()
                except Exception:
                    pass

        # Hook the real close lifecycle.  Adw.Dialog exposes `closed`; our
        # dialog is an Adw.Window, so fall back to `destroy`.  Connecting an
        # unknown signal raises under real GTK, hence the defensive wiring.
        connect = getattr(dialog, 'connect', None)
        if callable(connect):
            for signal_name in ('closed', 'destroy'):
                try:
                    connect(signal_name, _cancel)
                except Exception:
                    pass

        _submit_fetch()

    def _retry_daemon_editor_load(self, dialog, connection):
        """Re-attempt a failed daemon editor snapshot load (Retry action).

        Resets the dialog to the loading state and starts a fresh fetch; the
        new chain re-resolves the current client and bridge.
        """
        dialog.set_daemon_editor_loading()
        self._fetch_daemon_editor_generation(dialog, connection)

    def open_cli_connect(self, ssh_tokens):
        """Resolve CLI tokens and open a tab, or refuse without starting SSH.

        Prefer :meth:`open_cli_connect_resolved` when the caller already
        resolved (so failure can exit before any connection is started).
        """
        from .cli_connect import describe_cli_error, resolve_cli_connect

        try:
            resolved = resolve_cli_connect(ssh_tokens, self.connection_manager)
        except ValueError as exc:
            message = describe_cli_error(exc)
            print(f'sshpilot: {message}', file=sys.stderr)
            logger.warning('CLI connect refused: %s', message)
            return False
        return self.open_cli_connect_resolved(resolved)

    def open_cli_connect_resolved(self, resolved, sftp=False):
        """Open an already-resolved CLI target: file manager if *sftp*, else a tab."""
        from .cli_connect import transient_remote_command

        if resolved.existing:
            if sftp:
                self._open_manage_files_for_connection(resolved.connection)
            else:
                self.terminal_manager.connect_to_host(
                    resolved.connection, force_new=True)
            return True
        # An unsaved destination: the daemon opens connections by id only.
        return self.open_transient_connection(
            resolved.connection,
            remote_command=transient_remote_command(resolved.connection),
            sftp=sftp,
        )

    # --- rail views and unsaved targets, for plugins (plugins/host.py) ----

    def add_rail_view(self, name, title, icon, build, *, plugin_id=None):
        from .sidebar_views import add_view
        return add_view(self, name, title, icon, build, plugin_id=plugin_id)

    def remove_rail_view(self, name):
        from .sidebar_views import remove_view
        remove_view(self, name)

    def open_rail_view(self, name):
        from .sidebar_views import open_view
        return open_view(self, name)

    def open_unsaved_connection_data(self, data, *, files=False):
        """Open connection data as an unsaved target (a plugin's host): a
        terminal, or with *files* the file manager."""
        from .connection_model import Connection
        return self.open_transient_connection(Connection(dict(data)), sftp=bool(files))

    def open_split_view_targets(self, targets, title=None):
        """One split view, a pane per target (a plugin's host): a saved
        connection's nickname, or connection data for an unsaved target,
        registered first as ``open_transient_connection`` does. A large
        batch asks first, as opening a group does. False when nothing could
        be prepared."""
        from .connection_model import Connection
        from .cli_connect import transient_request_data

        manager = getattr(self, 'connection_manager', None)
        connections = []
        unsaved = []
        for target in targets or ():
            if isinstance(target, str):
                found = manager.find_connection_by_nickname(target) if manager else None
                if found is None:
                    logger.warning("open_split_view: no connection named %r", target)
                    continue
                connections.append(found)
            else:
                connection = Connection(dict(target))
                connections.append(connection)
                unsaved.append(connection)
        if not connections:
            return False
        if not unsaved:
            self._open_connection_batch(connections, title)
            return True
        bridge = getattr(self, 'client_bridge', None)
        if getattr(self, 'client', None) is None or bridge is None:
            self._show_daemon_unavailable_dialog()
            return False
        left = [len(unsaved)]
        dropped = []

        def _one_done():
            left[0] -= 1
            if left[0]:
                return
            ready = [c for c in connections if c not in dropped]
            if ready:
                self._open_connection_batch(ready, title)

        for connection in unsaved:
            data = transient_request_data(getattr(connection, 'data', None) or {})

            def _registered(details, connection=connection):
                try:
                    object.__setattr__(connection, 'transient_connection_id', str(details.id))
                except Exception:
                    connection.transient_connection_id = str(details.id)
                _one_done()

            def _failed(error, connection=connection):
                logger.warning("Could not register unsaved target %r: %s",
                               getattr(connection, 'nickname', ''), error)
                dropped.append(connection)
                _one_done()

            try:
                bridge.submit(
                    lambda data=data: self.plugin_connection_services.open_transient_from_data(data),
                    on_success=_registered, on_error=_failed,
                )
            except RuntimeError as error:
                _failed(error)
        return True

    def open_files_for_nickname(self, nickname):
        """The file manager on a saved connection (a plugin's host), as the
        sidebar's Manage Files opens it. False if no connection has that
        nickname."""
        manager = getattr(self, 'connection_manager', None)
        connection = manager.find_connection_by_nickname(nickname) if manager else None
        if connection is None:
            return False
        self._open_manage_files_for_connection(connection)
        return True

    def open_transient_connection(self, connection, *, remote_command=None,
                                  sftp=False):
        """Open a target that is not saved: ``ssh user@host``, ``mosh host``...

        The daemon registers it without writing anything, then it opens like a
        saved connection. ``connection`` keeps its nickname for the tab title
        and the save prompt; the daemon id travels separately.
        """
        from .cli_connect import transient_request_data

        bridge = getattr(self, 'client_bridge', None)
        if getattr(self, 'client', None) is None or bridge is None:
            self._show_daemon_unavailable_dialog()
            return False
        data = transient_request_data(getattr(connection, 'data', None) or {})

        def _register():
            return self.plugin_connection_services.open_transient_from_data(data)

        def _registered(details):
            try:
                object.__setattr__(
                    connection, 'transient_connection_id', str(details.id)
                )
            except Exception:
                connection.transient_connection_id = str(details.id)
            self._return_to_tab_view_if_welcome()
            if sftp:
                self._open_manage_files_for_connection(connection)
                return
            self.terminal_manager.connect_to_host(
                connection, force_new=True, remote_command=remote_command,
            )

        def _failed(error):
            logger.warning("Could not register unsaved target: %s", error)
            self._error_dialog(
                _("Could not open the connection"),
                _("SSH Pilot could not prepare this destination. "
                  "Check the address and try again."),
                detail=getattr(error, "message", None) or str(error),
            )

        try:
            bridge.submit(_register, on_success=_registered, on_error=_failed)
        except RuntimeError as error:
            _failed(error)
            return False
        return True

    def _open_ssh_config_editor(self, parent=None, on_saved=None):
        """Open the SSH config text editor backed by the daemon.

        GTK never decides which SSH config file is active and never writes it:
        the daemon resolves the root (normal or isolated mode), serves the
        text, performs the hardened atomic write, and reloads connection
        state. This reuses the existing raw text editor UI unchanged.

        *parent* is a modal window the editor is opened from (the connection
        dialog). A window transient for this one could not be used while that
        dialog is open, so the editor is then modal over *parent* instead.
        *on_saved* runs after each save. Returns the editor, or None.
        """
        try:
            from .text_editor import RemoteFileEditorWindow
            from .ssh_config_editor_service import DaemonSshConfigTextService

            client = getattr(self, 'client', None)
            try:
                supports_config = client is not None and client.get_capabilities().supports(
                    ApiCapability.CONNECTIONS_CONFIG_READ
                )
            except Exception:
                supports_config = False
            if not supports_config:
                self.show_toast(_(
                    "SSH config editing requires the background service. "
                    "Start it and try again."
                ))
                return None

            def saved():
                # A corrected line or a moved block changes no connection, so
                # no store refresh follows: look at the notices again here.
                schedule = getattr(self, '_schedule_config_syntax_check', None)
                if callable(schedule):
                    schedule()
                if callable(on_saved):
                    on_saved()

            service = DaemonSshConfigTextService(client)
            editor = RemoteFileEditorWindow(
                parent=parent or self,
                file_path="",  # the daemon resolves the active config file
                file_name=_("SSH Config"),
                is_local=False,
                daemon_file_service=service,
                file_manager_window=None,
                language_id="sshconfig",
                show_outline=True,
                on_saved=saved,
            )
            if parent is not None:
                editor.set_modal(True)

            # Window/taskbar title; the header title shows the daemon-resolved
            # display name as the subtitle automatically.
            editor.set_title(_("Edit SSH Config"))
            if hasattr(editor, 'set_editor_title'):
                editor.set_editor_title(_("SSH Config"))

            editor.present()
            return editor
        except Exception as e:
            logger.error(f"Failed to open SSH config editor: {e}")
            self.show_toast(_("Could not open the SSH config editor."))
            return None

    def open_advanced_config(self, *, host='', line=0, option='', file='',
                             pin=False, over=None, on_saved=None,
                             new_block=None, own_window=False):
        """Open Advanced Configuration at a place of the SSH configuration.

        The one way in for the rest of the app (and, through the
        ``app.advanced-ssh-config-at`` action, for whoever holds no window):
        see docs/architecture/advanced-configuration-navigation.md.

        *host*, *line*, *option*, *file* and *pin* say where, as
        ``AdvancedConfigWindow.go_to`` takes them; with none of them the
        window opens as from the menu. *on_saved* runs after each save made
        there. *over* is the modal window the call comes from, if any (the
        connection editor): the window is its own, in a window group of its
        own, so it can be used while that dialog is up, and is not a child
        of it (a modal child cannot be maximized).

        *new_block* is ``(Host line, [(keyword, value), ...])``: a block to
        begin there, unsaved (``AdvancedConfigWindow.start_block``). The
        connection editor passes a pattern, or several names, typed where a
        connection's name goes.

        It is shown in the main window, as the Configuration view
        (``sidebar_views``), unless the call comes from a dialog that stays
        up over it (*over* without *new_block*: the connection editor's
        dialog closes once it has handed a new block over), or the view rail
        is not on screen (Settings ▸ Sidebar ▸ View Rail): the view needs it
        to lead back to the connections. *own_window* asks for the window
        whatever the rail: the menu's Advanced Configuration (the
        ``app.advanced-ssh-config`` action) does.

        Returns the window or the view, or None when it could not be opened.
        """
        window = None
        from .sidebar_views import opens_in_window
        if (over is None or new_block) and not own_window and not opens_in_window(self):
            try:
                from .sidebar_views import open_sections
                view = open_sections(
                    self, host=host, line=line, option=option, file=file,
                    pin=pin, new_block=new_block,
                )
            except Exception:
                logger.debug("Could not show the Configuration view", exc_info=True)
                view = None
            if view is not None:
                if callable(on_saved):
                    view.add_saved_listener(on_saved)
                return view
        window = self._open_advanced_config()
        if window is None:
            return None
        if callable(on_saved):
            window.add_saved_listener(on_saved)
        if host or line or file:
            window.go_to(host=host, line=line, option=option, file=file, pin=pin)
        if new_block:
            window.start_block(new_block[0], new_block[1])
        return window

    def _open_advanced_config(self):
        """Open Advanced Configuration: the SSH configuration as blocks,
        with what OpenSSH resolves for a target host.

        Like the SSH Config Editor it works on the daemon-selected file and
        never touches it from GTK. One window at a time: opening again
        presents the one that is open. It is an ordinary window (it can be
        maximized) in a window group of its own: a modal dialog of the main
        window, the connection editor above all, stops input to the windows
        of its own group and no others, so this one stays usable while the
        dialog that opened it is up. Returns the window, or None.
        """
        existing = getattr(self, '_advanced_config_window', None)
        if existing is not None:
            existing.present()
            return existing
        try:
            from .advanced_config_window import AdvancedConfigWindow

            client = getattr(self, 'client', None)
            try:
                supported = client is not None and client.get_capabilities().supports(
                    ApiCapability.CONNECTIONS_CONFIG_READ
                ) and callable(getattr(client, 'evaluate_ssh_config_draft', None))
            except Exception:
                supported = False
            if not supported:
                self.show_toast(_(
                    "SSH config editing requires the background service. "
                    "Start it and try again."
                ))
                return None

            def saved():
                schedule = getattr(self, '_schedule_config_syntax_check', None)
                if callable(schedule):
                    schedule()
                # The read-only sections of the main window show the file.
                from .sidebar_views import refresh_sections
                refresh_sections(self)

            # Of the main window, as when opened from the menu (which is the
            # case known to maximize): not of the dialog that asked for it.
            window = AdvancedConfigWindow(self, client, on_saved=saved)
            # Kept on the window: a group lives as long as someone holds it.
            window._window_group = Gtk.WindowGroup()
            window._window_group.add_window(window)
            self._advanced_config_window = window
            # Forgotten when it closes, so that the next opening makes a
            # new one. Told by the window itself: "destroy" does not come
            # while this very attribute still holds the window.
            window.add_closed_listener(
                lambda: setattr(self, '_advanced_config_window', None)
            )
            window.present()
            return window
        except Exception as e:
            logger.error(f"Failed to open Advanced Configuration: {e}", exc_info=True)
            self.show_toast(_("Could not open Advanced Configuration."))
            return None

    def on_advanced_config_for_connection_action(self, *_args):
        """Context menu: show the connection's block in Advanced Configuration."""
        connection = getattr(self, '_context_menu_connection', None)
        if connection is None:
            row = self.connection_list.get_selected_row()
            connection = getattr(row, 'connection', None) if row else None
        if connection is None:
            return
        self.open_advanced_config(
            host=getattr(connection, 'nickname', '') or '',
            file=getattr(connection, 'source', '') or '',
        )

    def show_connection_selection_for_ssh_copy(self):
        """Open the ssh-copy-id dialog with no server preselected; its
        embedded server picker handles the choice."""
        if not self.connection_manager.get_connections():
            # No connections available, show new connection dialog instead
            logger.info("No connections available, showing new connection dialog")
            self.show_connection_dialog()
            return
        if self.key_manager is None:
            self._show_key_service_unavailable()
            return
        try:
            from .sshcopyid_window import SshCopyIdWindow
            SshCopyIdWindow(self, None, self.key_manager, self.connection_manager)
        except Exception as e:
            logger.error(f"Failed to show SSH key copy dialog: {e}")

    # --- Helpers (use your existing ones if already present) ---------------------

    def _error_dialog(self, heading: str, body: str, detail: str = ""):
        try:
            msg = Adw.MessageDialog(transient_for=self, modal=True,
                                    heading=heading, body=(body + (f"\n\n{detail}" if detail else "")))
            msg.add_response("ok", _("OK"))
            msg.set_default_response("ok")
            msg.set_close_response("ok")
            msg.present()
        except Exception:
            pass

    def _show_daemon_unavailable_dialog(self, detail=None) -> None:
        detail_text = getattr(detail, "message", None) if detail is not None else None
        if not detail_text and detail is not None:
            detail_text = str(detail)
        self._error_dialog(
            _("Daemon unavailable"),
            _("Connect to the SSH Pilot daemon and retry this operation."),
            detail=detail_text or "",
        )

    def _show_operation_mode_rejection(self, detail=None) -> None:
        """Explain a daemon-confirmed rejection without calling it unavailable."""
        detail_text = getattr(detail, "message", None) if detail is not None else None
        if not detail_text and detail is not None:
            detail_text = str(detail)
        self._error_dialog(
            _("Operation mode change rejected"),
            _("SSH Pilot could not change the active SSH configuration scope."),
            detail=detail_text or "The daemon kept the confirmed active mode.",
        )

    def _show_operation_mode_recovery(self, detail=None) -> None:
        """Explain a mode transaction that needs restart/manual recovery."""
        detail_text = getattr(detail, "message", None) if detail is not None else None
        if not detail_text and detail is not None:
            detail_text = str(detail)
        self._error_dialog(
            _("Operation mode recovery required"),
            _(
                "The daemon could not restore a consistent SSH configuration mode. "
                "Do not start new operations until the daemon is restarted or the "
                "reported state is repaired."
            ),
            detail=detail_text or "",
        )

    def _info_dialog(self, heading: str, body: str):
        try:
            msg = Adw.MessageDialog(transient_for=self, modal=True,
                                    heading=heading, body=body)
            msg.add_response("ok", _("OK"))
            msg.set_default_response("ok")
            msg.set_close_response("ok")
            msg.present()
        except Exception:
            pass


    # --- Single, simplified key generator (no copy-to-server inside) ------------

    def _show_key_service_unavailable(self) -> None:
        """Recovery message when the daemon (and therefore keys) is unavailable."""
        try:
            dialog = Adw.AlertDialog.new(
                _("Key Service Unavailable"),
                _(
                    "SSH keys require the background service. "
                    "Restart the service and try again."
                ),
            )
            dialog.add_response("ok", _("OK"))
            dialog.set_default_response("ok")
            dialog.set_close_response("ok")
            dialog.present(self)
        except Exception:
            logger.warning("Unable to show key service unavailable dialog", exc_info=True)

    def show_key_dialog(self, on_success=None):
        """
        Single key generation dialog (Adw). Optional passphrase.
        No copy-to-server in this dialog. If provided, `on_success(key)` is called.
        """
        if self.key_manager is None:
            self._show_key_service_unavailable()
            return None
        try:
            dlg = Adw.Dialog.new()
            dlg.set_title(_("Generate SSH Key"))

            tv = Adw.ToolbarView()
            hb = Adw.HeaderBar()
            hb.set_title_widget(Gtk.Label(label=_("New SSH Key")))
            tv.add_top_bar(hb)

            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            content.set_margin_top(18); content.set_margin_bottom(18)
            content.set_margin_start(18); content.set_margin_end(18)
            content.set_size_request(500, -1)

            form = Adw.PreferencesGroup()

            name_row = Adw.EntryRow()
            name_row.set_title(_("Key file name"))
            name_row.set_text("id_ed25519")

            # Add real-time validation
            def on_name_changed(entry):
                key_name = (entry.get_text() or "").strip()
                if key_name and not key_name.startswith(".") and "/" not in key_name:
                    entry.remove_css_class("error")
                    entry.set_title(_("Key file name"))
                else:
                    entry.add_css_class("error")
                    entry.set_title(_("Key file name"))

            name_row.connect("changed", on_name_changed)
            form.add(name_row)

            type_row = Adw.ComboRow()
            type_row.set_title(_("Key type"))
            types = Gtk.StringList.new(["ed25519", "rsa"])
            type_row.set_model(types)
            type_row.set_selected(0)
            form.add(type_row)

            pass_switch = Adw.SwitchRow()
            pass_switch.set_title(_("Encrypt with passphrase"))
            pass_switch.set_active(False)
            form.add(pass_switch)

            # Buttons
            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            btn_box.set_halign(Gtk.Align.END)
            btn_cancel = Gtk.Button.new_with_label(_("Cancel"))
            btn_primary = Gtk.Button.new_with_label(_("Generate"))
            try:
                btn_primary.add_css_class("suggested-action")
            except Exception:
                pass
            btn_box.append(btn_cancel); btn_box.append(btn_primary)

            # Compose
            content.append(form)
            content.append(btn_box)
            tv.set_content(content)
            dlg.set_child(tv)

            def close_dialog(*args):
                try:
                    dlg.force_close()
                except Exception:
                    pass

            btn_cancel.connect("clicked", close_dialog)

            def do_generate(*args):
                dialogs = None
                try:
                    key_name = (name_row.get_text() or "").strip()
                    if not key_name:
                        raise ValueError(_("Enter a key file name (e.g. id_ed25519)"))
                    if "/" in key_name or key_name.startswith("."):
                        raise ValueError(_("Key file name must not contain '/' or start with '.'"))

                    # Existence check against the daemon inventory — never the filesystem.
                    existing_names = {
                        key.name for key in (self.key_manager.discover_keys() or [])
                    }
                    if key_name in existing_names:
                        base_name = key_name
                        counter = 1
                        while f"{base_name}_{counter}" in existing_names:
                            counter += 1
                        suggestion = f"{base_name}_{counter}"

                        raise ValueError(_("A key named '{name}' already exists. Try '{suggestion}' instead.").format(name=key_name, suggestion=suggestion))

                    kt = "ed25519" if type_row.get_selected() == 0 else "rsa"

                    encrypted = bool(pass_switch.get_active())
                    interaction_scope_id = None
                    if encrypted:
                        from .api.models import SessionId
                        from .daemon_interaction_dialogs import DaemonInteractionDialogs
                        from .runtime_identity import new_operation_id

                        interaction_scope_id = SessionId(
                            f"key-{new_operation_id()}"
                        )
                        dialogs = DaemonInteractionDialogs(
                            self.client,
                            self.client_bridge,
                            self,
                        )
                        dialogs.set_session(interaction_scope_id)

                    btn_primary.set_sensitive(False)

                    def _generate():
                        return self.key_manager.generate_key(
                            key_name=key_name,
                            key_type=kt,
                            key_size=3072 if kt == "rsa" else 0,
                            comment=None,
                            encrypted=encrypted,
                            interaction_scope_id=interaction_scope_id,
                        )

                    def _generated(new_key):
                        if dialogs is not None:
                            dialogs.close()
                        btn_primary.set_sensitive(True)
                        if not new_key:
                            _failed(RuntimeError("Key generation failed"))
                            return
                        logger.info("SSH key generated")
                        if on_success:
                            on_success(new_key)
                        close_dialog()

                    def _failed(error):
                        if dialogs is not None:
                            dialogs.close()
                        btn_primary.set_sensitive(True)
                        if getattr(dialogs, "cancelled", False) is True:
                            return
                        logger.error(
                            "Key generation failed type=%s",
                            type(error).__name__,
                        )
                        self._error_dialog(
                            _("Key Generation Failed"),
                            str(error) or _("Could not generate the SSH key."),
                        )

                    self.client_bridge.submit(
                        _generate,
                        on_success=_generated,
                        on_error=_failed,
                    )

                except Exception as e:
                    if dialogs is not None:
                        dialogs.close()
                    logger.error("Key generation failed: %s", type(e).__name__)
                    try:
                        self._error_dialog(
                            _("Key Generation Failed"),
                            str(e) or _("Could not generate the SSH key."),
                        )
                    except Exception:
                        logger.debug("Unable to show key generation error dialog", exc_info=True)

            btn_primary.connect("clicked", do_generate)
            dlg.present()
            return dlg
        except Exception as e:
            logger.error("Failed to present key generator: %s", e)


    # --- Integrate generator into ssh-copy-id chooser ---------------------------

    def on_copy_key_to_server_clicked(self, _button):
        logger.info("Main window: ssh-copy-id button clicked")
        logger.debug("Main window: Starting ssh-copy-id process")

        selected_row = self.connection_list.get_selected_row()
        if not selected_row or not getattr(selected_row, "connection", None):
            logger.warning("Main window: No connection selected for ssh-copy-id")
            # Show message dialog
            try:
                error_dialog = Adw.MessageDialog(
                    transient_for=self,
                    modal=True,
                    heading=_("No Server Selected"),
                    body=_("Select a server first!")
                )
                error_dialog.add_response('ok', _('OK'))
                error_dialog.present()
            except Exception as e:
                logger.error(f"Failed to show error dialog: {e}")
            return
        connection = selected_row.connection
        if PluginCapability.KEY_DEPLOYMENT not in capabilities_for(connection):
            logger.debug("ssh-copy-id unavailable: protocol %r has no key deployment",
                         getattr(connection, 'protocol', 'ssh'))
            return
        if self.key_manager is None:
            self._show_key_service_unavailable()
            return
        logger.info(f"Main window: Selected connection: {getattr(connection, 'nickname', 'unknown')}")
        logger.debug(f"Main window: Connection details - host: {getattr(connection, 'hostname', getattr(connection, 'host', 'unknown'))}, "
                    f"username: {getattr(connection, 'username', 'unknown')}, "
                    f"port: {getattr(connection, 'port', 22)}")

        try:
            logger.info("Main window: Creating SshCopyIdWindow")
            logger.debug("Main window: Initializing SshCopyIdWindow with key_manager and connection_manager")
            from .sshcopyid_window import SshCopyIdWindow
            win = SshCopyIdWindow(self, connection, self.key_manager, self.connection_manager)
            logger.info("Main window: SshCopyIdWindow created successfully, presenting")
            win.present()
        except Exception as e:
            logger.error(f"Main window: ssh-copy-id window failed: {e}")
            logger.debug(f"Main window: Exception details: {type(e).__name__}: {e!s}")
            # Fallback error if window cannot be created
            try:
                md = Adw.MessageDialog(transient_for=self, modal=True,
                                       heading=_("Error"),
                                       body=_("Could not open the Copy Key window.\n\n{error}").format(error=e))
                md.add_response("ok", _("OK"))
                md.present()
            except Exception:
                pass

    def toggle_list_focus(self):
        """Toggle focus between connection list and terminal"""
        # Use the focus-ancestry check (not connection_list.has_focus()): after
        # focusing, a child *row* holds focus, so has_focus() on the ListBox
        # itself is False and the toggle would never return to the terminal.
        if self._focus_is_in_connection_list():
            # Focus the active terminal. Use the split-view-aware lookup so this
            # also returns focus to the active pane of a SplitViewTab (a
            # SplitViewTab owns a child terminal container.
            terminal = self._get_active_terminal_widget()
            if terminal is not None:
                self._focus_terminal_widget(terminal)
        else:
            # Focus connection list with toast notification
            self.focus_connection_list()


    # Signal handlers
    def on_connection_activated(self, list_box, row):
        """Handle connection activation (Enter key)"""
        if row is not None and getattr(row, 'is_local_terminal_row', False):
            self._dismiss_search_popup()
            self._cycle_local_terminal_tabs_or_open()
            return
        if row is not None and getattr(row, 'is_section_header', False):
            row._toggle_expand()
            return
        if row is not None and hasattr(row, 'command_action'):
            # Close the popup first (restores the sidebar), then run the command
            # so the dialog/page it opens isn't fighting the popup for the overlay.
            action, target = row.command_action, row.command_target
            self._dismiss_search_popup()
            Gtk.Widget.activate_action(self, action, target)
            return
        self._return_to_tab_view_if_welcome()
        logger.debug(f"Connection activated - row: {row}, has connection: {hasattr(row, 'connection') if row else False}")
        if row and hasattr(row, 'connection'):
            self._cycle_connection_tabs_or_open(row.connection)
        elif row and hasattr(row, 'group_id'):
            # Handle group row activation - toggle expand/collapse
            logger.debug(f"Group row activated - toggling expand/collapse for group: {row.group_id}")
            row._toggle_expand()



    def on_connection_activate(self, list_box, row):
        """Handle connection activation (Enter key or double-click)"""
        self._return_to_tab_view_if_welcome()
        if row and getattr(row, 'is_local_terminal_row', False):
            self._cycle_local_terminal_tabs_or_open()
            return True
        if row and hasattr(row, 'connection'):
            self._cycle_connection_tabs_or_open(row.connection)
            return True  # Stop event propagation
        return False

    def on_activate_connection(self, action, param):
        """Handle the activate-connection action"""
        self._return_to_tab_view_if_welcome()
        row = self.connection_list.get_selected_row()
        if row and getattr(row, 'is_local_terminal_row', False):
            self._cycle_local_terminal_tabs_or_open()
            return
        if row and hasattr(row, 'connection'):
            self._cycle_connection_tabs_or_open(row.connection)

    def toggle_terminal_search_overlay(self, select_all: bool = False) -> None:
        """Toggle the search overlay for the currently focused terminal tab."""
        terminal = self._get_active_terminal_widget()
        if terminal is None:
            return

        revealer = getattr(terminal, 'search_revealer', None)
        is_revealed = False
        if revealer is not None:
            try:
                is_revealed = bool(revealer.get_reveal_child())
            except Exception as exc:
                logger.debug('Failed to query terminal search revealer state: %s', exc)

        try:
            if is_revealed and hasattr(terminal, '_hide_search_overlay'):
                terminal._hide_search_overlay()
            elif hasattr(terminal, '_show_search_overlay'):
                terminal._show_search_overlay(select_all=select_all)
        except Exception as exc:
            logger.debug('Failed to toggle terminal search overlay: %s', exc)

    def on_connection_selected(self, list_box, row):
        """Handle connection list selection change"""
        try:
            connection_rows = self._get_selected_connection_rows()
            group_rows = self._get_selected_group_rows()
        except Exception:
            connection_rows = []
            group_rows = []

        has_connections = bool(connection_rows)
        has_groups = bool(group_rows)

        if has_connections and not has_groups:
            self._set_sidebar_selection_toolbar('connection')

            multiple_connections = len(connection_rows) > 1
            selected_conn = getattr(connection_rows[0], 'connection', None)
            caps = capabilities_for(selected_conn) if (not multiple_connections and selected_conn) else frozenset()
            self.edit_button.set_sensitive(not multiple_connections)
            if hasattr(self, 'copy_key_button'):
                self.copy_key_button.set_sensitive(
                    not multiple_connections and PluginCapability.KEY_DEPLOYMENT in caps
                )
            if hasattr(self, 'scp_button'):
                self.scp_button.set_sensitive(
                    not multiple_connections and PluginCapability.FILE_TRANSFER in caps
                )
            self.manage_files_button.set_sensitive(
                not multiple_connections
                and PluginCapability.FILE_TRANSFER in caps
            )
            if hasattr(self, 'system_terminal_button') and self.system_terminal_button:
                # System terminal uses a daemon-prepared launch specification.
                self.system_terminal_button.set_sensitive(
                    not multiple_connections
                    and getattr(selected_conn, 'protocol', 'ssh') == 'ssh'
                )
            self.delete_button.set_sensitive(True)
            self.rename_group_button.set_sensitive(False)
            self.delete_group_button.set_sensitive(False)
        elif has_groups and not has_connections:
            self._set_sidebar_selection_toolbar('group')

            # Rename works for tag groups too (renames the tag) but takes one
            # row; delete takes any number of real groups. A tag row mixed into
            # the selection disables delete rather than being silently skipped.
            allow_single_group = len(group_rows) == 1
            allow_group_delete = not any(
                getattr(row, 'is_tag_group', False) for row in group_rows
            )
            self.delete_button.set_sensitive(False)
            if hasattr(self, 'copy_key_button'):
                self.copy_key_button.set_sensitive(False)
            if hasattr(self, 'scp_button'):
                self.scp_button.set_sensitive(False)
            self.manage_files_button.set_sensitive(False)
            if hasattr(self, 'system_terminal_button') and self.system_terminal_button:
                self.system_terminal_button.set_sensitive(False)
            self.rename_group_button.set_sensitive(allow_single_group)
            self.delete_group_button.set_sensitive(allow_group_delete)
        else:
            self._set_sidebar_selection_toolbar('empty')
            self.delete_button.set_sensitive(False)
            if hasattr(self, 'copy_key_button'):
                self.copy_key_button.set_sensitive(False)
            if hasattr(self, 'scp_button'):
                self.scp_button.set_sensitive(False)
            self.manage_files_button.set_sensitive(False)
            if hasattr(self, 'system_terminal_button') and self.system_terminal_button:
                self.system_terminal_button.set_sensitive(False)
            self.rename_group_button.set_sensitive(False)
            self.delete_group_button.set_sensitive(False)

    def _set_sidebar_selection_toolbar(self, name: str) -> None:
        """Switch toolbar contents without changing the sidebar's natural size."""
        stack = getattr(self, '_sidebar_selection_toolbar', None)
        if stack is not None:
            stack.set_visible_child_name(name)
            return

        # Defensive fallback for partially constructed/test windows.
        self.connection_toolbar.set_visible(name == 'connection')
        self.group_toolbar.set_visible(name == 'group')

    def on_add_connection_clicked(self, button):
        """Handle add connection button click"""
        self.show_connection_dialog()

    def on_edit_connection_clicked(self, button):
        """Handle edit connection button click"""
        selected_row = self.connection_list.get_selected_row()
        if selected_row:
            if hasattr(selected_row, 'connection'):
                self.show_connection_dialog(selected_row.connection)
            else:
                logger.debug("Cannot edit group row")

    def on_sidebar_toggle(self, button):
        """Handle sidebar toggle button click (flat Gtk.Button, Planify-style)."""
        try:
            if self._sidebar_collapsed():
                self._toggle_sidebar_overlay()
                return
            is_visible = not bool(getattr(self, '_sidebar_visible', True))
            self._toggle_sidebar_visibility(is_visible)
            # A manual toggle cancels any pending "hide on terminal open" delay.
            self._cancel_pending_sidebar_hide()
            self._sync_sidebar_toggle_button(is_visible)
        except Exception as e:
            logger.error(f"Failed to toggle sidebar: {e}")

    # --- Sidebar behavior (Settings ▸ Sidebar ▸ Sidebar behavior) ------------
    def set_sidebar_overlay(self, overlay: bool) -> None:
        """Switch the sidebar between its two reusable presentation modes.

        - ``False`` (default): side-by-side — the sidebar takes its own column
          and the content is laid out beside it.
        - ``True`` (overlay): the sidebar is drawn as an overlay *above* the
          content (covering it) with a dimming scrim; the content keeps the full
          width underneath.

        This is a pure presentation switch — sidebar visibility is untouched, so
        it composes with show/hide. A true overlay needs
        the ``AdwOverlaySplitView`` backend; the resizable ``Gtk.Paned`` the
        window now uses is always a side-by-side column, so the request is
        recorded but the layout does not change. The floating sidebar popup
        (``search_popup.SearchPopup``) is the over-the-content presentation.
        """
        overlay = bool(overlay)
        self._sidebar_overlay = overlay
        sv = getattr(self, 'split_view', None)
        if sv is None:
            return
        if getattr(self, '_split_variant', '') == 'overlay' and hasattr(sv, 'set_collapsed'):
            try:
                sv.set_collapsed(overlay)
            except Exception:
                logger.debug("set_sidebar_overlay failed", exc_info=True)

    # --- Search popup owner callbacks (see search_popup.SearchPopup) ---------
    def _popup_target_width(self) -> int:
        """Panel width for the search popup: the width the expanded sidebar
        rests at, so the panel matches the sidebar the user sized."""
        sv = getattr(self, 'split_view', None)
        try:
            if sv is not None and hasattr(sv, 'get_resting_sidebar_width'):
                return max(self._measure_sidebar_content_min(),
                           int(sv.get_resting_sidebar_width()))
        except Exception:
            logger.debug("popup target width failed", exc_info=True)
        return DEFAULT_SIDEBAR_MAX_WIDTH

    def _on_search_popup_shown(self) -> None:
        """Detached: start below the header bar, and honour search-only modes
        (spotlight hides the list)."""
        top, bottom = self._sidebar_popup_vertical_insets()
        self._search_popup.set_margins(top=top, bottom=bottom)
        if getattr(self, 'connection_scrolled', None):
            self.connection_scrolled.set_visible(not self._search_popup.search_only)
        # The sidebar header bar stays behind; bring its actions along.
        from sshpilot.sidebar import set_sidebar_header_actions_floating
        set_sidebar_header_actions_floating(self, True)
        if self._sidebar_collapsed():
            self._sync_sidebar_toggle_button(True)

    def _on_search_popup_hidden(self) -> None:
        """Re-attached: restore the connection list and header actions."""
        if getattr(self, 'connection_scrolled', None):
            self.connection_scrolled.set_visible(True)
        from sshpilot.sidebar import set_sidebar_header_actions_floating
        set_sidebar_header_actions_floating(self, False)
        if self._sidebar_collapsed():
            # Esc / click outside closed the floating sidebar.
            self._sync_sidebar_toggle_button(False)

    def _dismiss_search_popup(self) -> None:
        """Esc / click-outside: route through search teardown when search is
        active (cleans the filter/entry) so the popup also closes."""
        if getattr(self, 'search_container', None) and self.search_container.get_visible():
            self._close_search_if_open()
        else:
            popup = getattr(self, '_search_popup', None)
            if popup is not None:
                popup.hide()

    def _in_sidebar_toggle_zone(self, x: float, y: float) -> bool:
        """Whether overlay point (x, y) is on the header bar's leading run up
        to and including the sidebar toggle: the button, the window controls
        before it and the padding around it, over the header's full height."""
        button = getattr(self, 'sidebar_toggle_button', None)
        header = getattr(self, 'header_bar', None)
        overlay = getattr(self, '_content_overlay', None)
        if button is None or header is None or overlay is None:
            return False
        if not (button.get_mapped() and header.get_mapped()):
            return False
        ok_b, b = button.compute_bounds(overlay)
        ok_h, h = header.compute_bounds(overlay)
        if not (ok_b and ok_h):
            return False
        if not h.get_y() <= y <= h.get_y() + h.get_height():
            return False
        if overlay.get_direction() == Gtk.TextDirection.RTL:
            return x >= b.get_x()
        return x <= b.get_x() + b.get_width()

    def _sidebar_popup_top_inset(self) -> int:
        """Height to keep clear above the sidebar popup: the content header
        bar, so its sidebar toggle stays clickable while the popup is up."""
        header = getattr(self, 'header_bar', None)
        overlay = getattr(self, '_content_overlay', None)
        if header is None or overlay is None or not header.get_mapped():
            return 0
        ok, h = header.compute_bounds(overlay)
        return max(0, int(h.get_y() + h.get_height())) if ok else 0

    def _sidebar_popup_vertical_insets(self) -> tuple:
        """(top, bottom) insets for the sidebar popup: the visible terminal
        cards' outer edges when any are showing, so the popup lines up with
        the terminal rather than its surrounding margin; else below the
        header."""
        top = self._sidebar_popup_top_inset()
        overlay = getattr(self, '_content_overlay', None)
        if overlay is None:
            return top, 0
        edges = []
        for card in self._visible_terminal_cards():
            try:
                ok, bounds = card.compute_bounds(overlay)
            except Exception:
                ok = False
            if ok:
                edges.append((bounds.get_y(), bounds.get_y() + bounds.get_height()))
        if not edges:
            return top, 0
        card_top = int(min(edge[0] for edge in edges))
        card_bottom = int(max(edge[1] for edge in edges))
        return max(top, card_top), max(0, overlay.get_height() - card_bottom)

    def _visible_terminal_cards(self) -> list:
        """Mapped ``.terminal-card`` widgets in the selected tab (one per
        split pane)."""
        try:
            page = self.tab_view.get_selected_page()
            pending = [page.get_child()] if page is not None else []
        except Exception:
            return []
        cards = []
        while pending:
            widget = pending.pop()
            if widget is None or not widget.get_mapped():
                continue
            if widget.has_css_class('terminal-card'):
                cards.append(widget)
                continue
            child = widget.get_first_child()
            while child is not None:
                pending.append(child)
                child = child.get_next_sibling()
        return cards

    def _sidebar_hidden_by_toggle(self) -> bool:
        """True while the sidebar is not docked: hidden via the header
        control / F9, or collapsed because the window is too narrow. Either
        way the floating popup is how it is shown (search, hover reveal)."""
        return (not bool(getattr(self, '_sidebar_visible', True))
                or self._sidebar_collapsed())

    # --- Collapsed sidebar (window too narrow to dock it) --------------------
    # Mirrors AdwOverlaySplitView's collapsed mode in GNOME apps (Files): the
    # sidebar leaves the layout, the header toggle shows it over the content,
    # and it docks again once the window is wide enough. The user's own
    # shown/hidden choice (_sidebar_visible) is left untouched throughout.
    def _sidebar_collapsed(self) -> bool:
        sv = getattr(self, 'split_view', None)
        if sv is None or getattr(self, '_split_variant', '') != 'paned':
            return False
        try:
            return bool(sv.get_collapsed())
        except Exception:
            return False

    def _sidebar_overlay_shown(self) -> bool:
        popup = getattr(self, '_search_popup', None)
        return bool(popup is not None and popup.visible)

    def _sidebar_shown(self) -> bool:
        """Whether the user can see the sidebar, docked or floating."""
        if self._sidebar_collapsed():
            return self._sidebar_overlay_shown()
        return bool(getattr(self, '_sidebar_visible', True))

    def _toggle_sidebar_overlay(self) -> None:
        """Header toggle / F9 while collapsed: float the sidebar or put it away.

        Resting on the toggle on the way to clicking it hover-reveals the
        popup first; that click means "show", so it keeps the popup open
        instead of closing it again."""
        hover = getattr(self, '_sidebar_hover_reveal', None)
        if hover is not None and hover.revealed:
            pass
        elif self._sidebar_overlay_shown():
            self._dismiss_search_popup()
        else:
            popup = self._ensure_search_popup()
            if popup is not None:
                popup.show()
        if hover is not None:
            hover.claim()
        self._cancel_pending_sidebar_hide()
        self._sync_sidebar_toggle_button(self._sidebar_shown())

    def _reveal_sidebar(self) -> None:
        """Make the sidebar visible for something the user asked to see in it."""
        if self._sidebar_collapsed():
            if not self._sidebar_overlay_shown():
                self._toggle_sidebar_overlay()
        elif self._sidebar_hidden_by_toggle():
            self._apply_sidebar_visible(True)

    def _dismiss_sidebar_overlay(self) -> None:
        """A connection was opened: put a floating collapsed sidebar away, as a
        GNOME overlay sidebar does once an item in it is picked."""
        if self._sidebar_collapsed() and self._sidebar_overlay_shown():
            popup = getattr(self, '_search_popup', None)
            if popup is not None:
                popup.hide()
            self._sync_sidebar_toggle_button(False)

    def _on_sidebar_collapsed_changed(self, collapsed: bool) -> None:
        from .sidebar_views import sync_rail_visibility
        sync_rail_visibility(self)
        if not collapsed:
            popup = getattr(self, '_search_popup', None)
            if popup is not None and popup.visible:
                if getattr(self, '_sidebar_visible', True):
                    # Wide enough again: dock it (the popup would otherwise
                    # keep the sidebar's widgets and leave the docked pane
                    # empty).
                    self._search_expanded_sidebar = False
                    popup.hide(animate=False)
                elif not getattr(self, '_search_expanded_sidebar', False):
                    # Hidden by the user: it only floated because it could
                    # not dock. A search keeps it, as with F9.
                    popup.hide()
        self._sync_sidebar_toggle_button(self._sidebar_shown())

    def _sync_sidebar_toggle_button(self, visible: bool) -> None:
        """Update the flat sidebar button tooltip for the current visibility."""
        button = getattr(self, 'sidebar_toggle_button', None)
        if button is None:
            return
        try:
            from sshpilot import icon_utils
            icon_utils.set_button_icon(button, 'sidebar-show-symbolic')
            if visible:
                button.set_tooltip_text(
                    _('Hide Sidebar (F9, {modifier}+B)').format(
                        modifier=get_primary_modifier_label())
                )
            else:
                # Second line advertises the hover reveal (sidebar_hover_reveal).
                button.set_tooltip_text(
                    _('Show Sidebar (F9, {modifier}+B)').format(
                        modifier=get_primary_modifier_label())
                    + '\n' + _('Hover to peek at the sidebar')
                )
        except Exception:
            logger.debug("sync sidebar toggle button failed", exc_info=True)

    def _apply_sidebar_visible(self, visible: bool) -> None:
        """Programmatically show/hide the sidebar and keep the header button in
        sync (used by the behavior hooks)."""
        try:
            self._toggle_sidebar_visibility(visible)
            # Collapsed, the choice is only recorded (it docks so once the
            # window widens); the button shows what is actually on screen.
            self._sync_sidebar_toggle_button(self._sidebar_shown())
        except Exception:
            logger.debug("apply_sidebar_visible failed", exc_info=True)

    def _cancel_pending_sidebar_hide(self) -> None:
        tid = getattr(self, '_sidebar_hide_timer_id', None)
        if tid:
            try:
                GLib.source_remove(tid)
            except Exception:
                pass
        self._sidebar_hide_timer_id = None

    def _hide_sidebar_after_terminal(self) -> bool:
        """Deferred hide so a freshly-opened terminal settles before the sidebar
        slides away (smoother than hiding instantly)."""
        self._sidebar_hide_timer_id = None
        try:
            self._apply_sidebar_visible(False)
        except Exception:
            logger.debug("hide_sidebar_after_terminal failed", exc_info=True)
        return GLib.SOURCE_REMOVE

    def _sidebar_on_terminal_open(self) -> str:
        """What to do to the sidebar when a session opens: 'none'|'hide'.

        Falls back to the legacy boolean settings for configs saved before the
        options were merged into one selector. Icon-strip ``minimize`` is
        retired and treated as ``none``.
        """
        try:
            value = self.config.get_setting('ui.sidebar_on_terminal_open', None)
        except Exception:
            value = None
        if value == 'minimize':
            return 'none'
        if value in ('none', 'hide'):
            return value
        # Legacy fallback.
        try:
            if self.config.get_setting('ui.sidebar_hide_on_terminal_open', False):
                return 'hide'
        except Exception:
            pass
        return 'none'

    def _toggle_sidebar_visibility(self, is_visible):
        """Helper method to toggle sidebar visibility"""
        try:
            if is_visible and not self._sidebar_collapsed():
                # Re-dock a sidebar that is floating in the popup first, or
                # the pane comes back empty. Collapsed it cannot dock, so a
                # floating one stays where the user put it.
                popup = getattr(self, '_search_popup', None)
                if popup is not None:
                    self._search_expanded_sidebar = False
                    popup.hide(animate=False)
            logger.debug(f"Toggle sidebar visibility requested: {is_visible}, split variant: {getattr(self, '_split_variant', 'unknown')}")
            if getattr(self, '_split_variant', '') == 'paned':
                self._sidebar_visible = bool(is_visible)
                self.split_view.set_show_sidebar(is_visible)
                logger.debug(f"Set paned sidebar visibility to: {is_visible}")
            elif HAS_OVERLAY_SPLIT and getattr(self, '_split_variant', '') == 'overlay':
                # For OverlaySplitView
                self.split_view.set_show_sidebar(is_visible)
                logger.debug(f"Set OverlaySplitView sidebar visibility to: {is_visible}")
            elif HAS_NAV_SPLIT and getattr(self, '_split_variant', '') == 'navigation':
                # NavigationSplitView doesn't have set_show_sidebar method
                # Use collapsed property to hide/show sidebar
                # When collapsed=True and show-content=False, sidebar is visible
                # When collapsed=True and show-content=True, content is visible
                # When collapsed=False, both are visible side by side
                self._sidebar_visible = is_visible
                if is_visible:
                    # Show sidebar: un-collapse or show sidebar
                    try:
                        self.split_view.set_collapsed(False)
                    except Exception:
                        # If un-collapsing fails, try showing sidebar via show-content
                        try:
                            self.split_view.set_show_content(False)
                        except Exception:
                            pass
                else:
                    # Hide sidebar: collapse and show content
                    try:
                        self.split_view.set_collapsed(True)
                        self.split_view.set_show_content(True)
                    except Exception:
                        pass
                logger.debug(f"NavigationSplitView sidebar visibility set to: {is_visible}")
            else:
                # For Gtk.Paned fallback
                sidebar_widget = self.split_view.get_start_child()
                if sidebar_widget:
                    sidebar_widget.set_visible(is_visible)
                    logger.debug(f"Set Gtk.Paned sidebar visibility to: {is_visible}")
        except Exception as e:
            logger.error(f"Failed to toggle sidebar visibility: {e}")
        from .sidebar_views import sync_rail_visibility
        sync_rail_visibility(self)


    def on_scp_button_clicked(self, button):
        return self.scp_controller.on_scp_button_clicked(button)

    def on_manage_files_button_clicked(self, button):
        """Handle manage files button click from toolbar"""
        try:
            selected_row = self.connection_list.get_selected_row()
            if not selected_row:
                return
            connection = getattr(selected_row, 'connection', None)
            if not connection:
                return

            self._open_manage_files_for_connection(connection)
        except Exception as e:
            logger.error(f"Manage files button click failed: {e}")

    def on_system_terminal_button_clicked(self, button):
        """Handle system terminal button click from toolbar"""
        try:
            selected_row = self.connection_list.get_selected_row()
            if not selected_row:
                return
            connection = getattr(selected_row, 'connection', None)
            if not connection:
                return

            # Use the same logic as the context menu action
            self.open_in_system_terminal(connection)
        except Exception as e:
            logger.error(f"System terminal button click failed: {e}")

    def _show_ssh_copy_id_terminal_using_main_widget(
        self, connection, ssh_key, force=False, public_key=None
    ):
        return self.sshcopyid_runner.run(
            connection, ssh_key, force, public_key=public_key
        )

    def on_delete_connection_clicked(self, button):
        """Handle delete connection button click"""
        target_rows = self._get_target_connection_rows()
        if not target_rows:
            logger.debug("Delete requested without any connection selection")
            return

        connections = self._connections_from_rows(target_rows)
        neighbor_row = self._determine_neighbor_connection_row(target_rows)

        self._prompt_delete_connections(connections, neighbor_row)

    def on_rename_group_clicked(self, button):
        """Handle rename group button click"""
        selected_row = self.connection_list.get_selected_row()
        if selected_row and getattr(selected_row, 'is_tag_group', False):
            self.on_rename_tag_action(selected_row)
        elif selected_row and hasattr(selected_row, 'group_id'):
            # Pin the context row to the selection so a stale context-menu
            # row (possibly a tag row) can't divert the action.
            self._context_menu_group_row = selected_row
            self.on_edit_group_action(None, None)

    def on_delete_group_clicked(self, button):
        """Handle delete group button click"""
        rows = [
            row for row in self._get_selected_group_rows()
            if not getattr(row, 'is_tag_group', False)
        ]
        if not rows:
            return
        # Drop any leftover context-menu target (possibly a tag row, possibly
        # a stale multi-selection snapshot) so the button acts on exactly what
        # is selected now.
        self._context_menu_group_row = None
        self._context_menu_group_rows = None
        self.on_delete_group_action(None, None)

    def on_delete_connection_response(self, dialog, response, payload):
        """Handle delete connection dialog response"""
        try:
            connections: List[Connection]

            if isinstance(payload, dict):
                connections = payload.get('connections', []) or []
            elif isinstance(payload, (list, tuple)):
                connections = list(payload)
            else:
                connections = [payload] if payload else []

            if response not in {'delete', 'close_remove'}:
                return
            self._delete_connections_via_client(
                connections,
                close_terminals=response == 'close_remove',
            )
        except Exception as e:
            self._deleting_connections_batch = False
            logger.error(f"Failed to delete connections: {e}")

    def _delete_connections_via_client(
        self,
        connections,
        *,
        close_terminals=False,
    ) -> None:
        """Delete daemon-owned connections without optimistic rows.

        Several connections go to the daemon as one ``delete_connections``
        request: one SSH config write, one store change and one sidebar
        rebuild, and either all of them are deleted or none is. A client or
        daemon without that method deletes them one at a time instead.
        """

        from .api import ErrorCode, SshPilotError
        from .api.models import DeleteConnectionRequest, DeleteConnectionsRequest

        bridge = getattr(self, 'client_bridge', None)
        if bridge is None:
            self._deleting_connections_batch = False
            if not self._is_quitting:
                self._error_dialog(
                    _("Daemon unavailable"),
                    _("Connect to the SSH Pilot daemon and retry the deletion."),
                )
            return
        targets = [connection for connection in connections if connection]
        pending = iter(targets)
        self._deleting_connections_batch = True

        def _finish():
            self._deleting_connections_batch = False
            if self._is_quitting:
                return
            try:
                self.connection_manager.refresh()
                self.rebuild_connection_list()
            except Exception as error:
                logger.warning(
                    "Post-delete connection refresh failed type=%s",
                    type(error).__name__,
                )

        def _failure(error):
            self._deleting_connections_batch = False
            if isinstance(error, SshPilotError):
                logger.warning(
                    "Daemon connection delete failed code=%s",
                    error.code.value,
                )
            else:
                logger.error(
                    "Daemon connection delete failed type=%s",
                    type(error).__name__,
                )
            if not self._is_quitting:
                from .gtk.ssh_config_access_messages import (
                    is_read_only_error,
                    read_only_body,
                    read_only_heading,
                )
                if is_read_only_error(error):
                    unavailable = bool(getattr(self, '_ssh_config_unavailable', None))
                    self._error_dialog(
                        read_only_heading(unavailable), read_only_body(unavailable)
                    )
                    return
                # The host is written in more than one place (a Host line
                # of its own, and one in another file that a wildcard
                # covers): say so, not just "could not". The other refusals'
                # wording is about the edit dialog.
                from .api.errors import MutationRefusal
                from .gtk.connection_save_messages import (
                    save_failure_text,
                    save_refusal,
                )
                multiple = save_refusal(error) is MutationRefusal.MULTIPLE_DECLARATIONS
                self._error_dialog(
                    _("Failed to delete connection"),
                    (save_failure_text(error) if multiple else "") or _(
                        "The connection could not be deleted. "
                        "No list changes were applied."
                    ),
                )

        def _delete_next():
            if self._is_quitting:
                self._deleting_connections_batch = False
                return
            try:
                connection = next(pending)
            except StopIteration:
                _finish()
                return
            request = DeleteConnectionRequest(
                connection_id=connection_id_for(connection)
            )

            def _success(_result):
                if close_terminals:
                    self._disconnect_connection_terminals(connection)
                _delete_next()

            try:
                bridge.submit(
                    lambda: self.client.delete_connection(request),
                    on_success=_success,
                    on_error=_failure,
                )
            except RuntimeError:
                _failure(RuntimeError("client bridge closed"))

        delete_many = getattr(self.client, 'delete_connections', None)
        if len(targets) < 2 or not callable(delete_many):
            _delete_next()
            return

        batch = DeleteConnectionsRequest(
            connection_ids=tuple(
                dict.fromkeys(connection_id_for(item) for item in targets)
            )
        )

        def _batch_success(_result):
            if close_terminals:
                for connection in targets:
                    self._disconnect_connection_terminals(connection)
            _finish()

        def _batch_failure(error):
            if (
                isinstance(error, SshPilotError)
                and error.code is ErrorCode.UNSUPPORTED_METHOD
            ):
                logger.info("Daemon has no batch delete; deleting one at a time")
                _delete_next()
                return
            _failure(error)

        try:
            bridge.submit(
                lambda: delete_many(batch),
                on_success=_batch_success,
                on_error=_batch_failure,
            )
        except RuntimeError:
            _failure(RuntimeError("client bridge closed"))

    def on_connection_added(self, manager, connection):
        """Handle new connection added"""
        # Membership and root order come from the daemon snapshot; refresh
        # the presentation adapter then rebuild — never persist groups here.
        self.group_manager.bind_connections(self.connection_manager.connections)
        self.rebuild_connection_list()

    def on_projection_reset(self, manager, _connection=None):
        """Rebuild presentation state after an authoritative store refresh.

        Group bindings follow the store at once; the sidebar rebuild, which
        tears down and recreates every row, waits for an idle callback. A
        burst of resets -- one per store event, plus the refresh a group
        mutation runs when it finishes -- then costs a single rebuild.
        """
        self.group_manager.bind_connections(manager.connections)
        self._sync_ssh_config_link_notice(manager)
        schedule = getattr(self, '_schedule_config_syntax_check', None)
        if callable(schedule):
            schedule()
        # A rebuild that runs after this reset, before the idle one, already
        # shows this state; the idle callback then has nothing left to do.
        self._projection_rebuild_mark = getattr(
            self, '_connection_list_rebuild_count', 0
        )
        attach_generation = getattr(self, '_attach_rows_generation', None)
        if attach_generation is not None:
            self._attach_rows_generation = None
            if attach_generation == self._sidebar_store_generation():
                # The reset the first client attach queued: its rows are
                # already built (_apply_startup_client_selection). No mark
                # matches the rebuild count, so the idle callback only does
                # the startup focus.
                self._projection_rebuild_mark = None
        if getattr(self, '_projection_rebuild_pending', False):
            return
        self._projection_rebuild_pending = True
        GLib.idle_add(self._flush_projection_rebuild)

    def _mark_sidebar_populated(self):
        """Record the first sidebar built from daemon data (startup timing)."""
        if any(
            item["name"] == "sidebar_rows_built"
            for item in startup_timing.milestones()
        ):
            return
        pending = getattr(self, '_staged_connection_rows', None) is not None
        startup_timing.mark(
            "sidebar_rows_built",
            f"{len(getattr(self, 'connection_rows', {}) or {})} connection rows"
            + (" on screen, the rest pending" if pending else ""),
        )
        if not startup_timing.profile_path():
            return
        # Profiling harness: wait for the first screenful to be painted, then
        # for the whole list, then hand the milestones over and quit.
        self._profile_awaiting_rows = True
        self._after_next_paint(self._profile_first_screen_painted)

    def _profile_first_screen_painted(self):
        startup_timing.mark("sidebar_painted")
        if getattr(self, '_staged_connection_rows', None) is None:
            self._profile_all_rows_painted()

    def _profile_all_rows_painted(self):
        if not getattr(self, '_profile_awaiting_rows', False):
            return
        self._profile_awaiting_rows = False
        startup_timing.mark("sidebar_all_rows_painted")
        startup_timing.write_profile()
        app = self.get_application()
        if app is not None:
            GLib.idle_add(lambda: (app.quit(), False)[1])

    def _on_connection_rows_completed(self):
        """A split (or short) startup rebuild has every row in the list."""
        startup_timing.mark(
            "sidebar_rows_completed",
            f"{len(getattr(self, 'connection_rows', {}) or {})} connection rows",
        )
        if getattr(self, '_staged_sidebar_display_dirty', False):
            self._staged_sidebar_display_dirty = False
            self.update_sidebar_display()
        if getattr(self, '_profile_awaiting_rows', False) and any(
            item["name"] == "sidebar_painted"
            for item in startup_timing.milestones()
        ):
            self._after_next_paint(self._profile_all_rows_painted)
        self._run_after_first_paint(self._schedule_preferences_preload)

    def _run_after_first_paint(self, callback) -> None:
        """Run a one-shot callback at low priority after the first window frame."""
        if getattr(self, '_first_window_painted', False):
            GLib.idle_add(
                lambda: (callback(), GLib.SOURCE_REMOVE)[1],
                priority=GLib.PRIORITY_LOW,
            )
            return
        callbacks = getattr(self, '_after_first_paint_callbacks', None)
        if callbacks is None:
            callbacks = []
            self._after_first_paint_callbacks = callbacks
        if callback not in callbacks:
            callbacks.append(callback)
        if not getattr(self, '_first_paint_fallback_source', 0):
            # A window that never paints (e.g. started minimized) must still
            # get its deferred startup work.
            self._first_paint_fallback_source = GLib.timeout_add(
                _FIRST_PAINT_FALLBACK_MS, self._on_first_paint_fallback
            )

    def _on_first_paint_fallback(self) -> bool:
        self._first_paint_fallback_source = 0
        if not getattr(self, '_first_window_painted', False):
            logger.debug("No first frame after %d ms; releasing deferred startup work",
                         _FIRST_PAINT_FALLBACK_MS)
            self._release_after_first_paint_callbacks()
        return GLib.SOURCE_REMOVE

    def _on_first_window_painted(self) -> None:
        """Mark first paint and release startup work that is invisible initially."""
        startup_timing.mark("window_first_painted")
        self._release_after_first_paint_callbacks()

    def _release_after_first_paint_callbacks(self) -> None:
        if getattr(self, '_first_window_painted', False):
            return
        self._first_window_painted = True
        source = getattr(self, '_first_paint_fallback_source', 0)
        if source:
            GLib.source_remove(source)
            self._first_paint_fallback_source = 0
        callbacks = list(getattr(self, '_after_first_paint_callbacks', ()) or ())
        self._after_first_paint_callbacks = []
        for callback in callbacks:
            self._run_after_first_paint(callback)

    def _after_next_paint(self, callback):
        """Call ``callback()`` once, after the window's next painted frame."""
        handler = []

        def _on_paint(frame_clock):
            frame_clock.disconnect(handler.pop())
            callback()

        def _hook_frame_clock(*_args):
            if handler:
                # Rows built before the first present: wait for realization.
                self.disconnect(handler.pop())
            clock = self.get_frame_clock()
            if clock is None:
                callback()
                return
            handler.append(clock.connect("after-paint", _on_paint))
            self.queue_draw()

        if self.get_frame_clock() is None and not self.get_realized():
            handler.append(self.connect("realize", _hook_frame_clock))
            return
        _hook_frame_clock()

    def _flush_projection_rebuild(self):
        """Run the one sidebar rebuild owed to the latest projection resets."""
        self._projection_rebuild_pending = False
        if getattr(self, '_is_quitting', False):
            # The reset arrived while the window was closing; rebuilding or
            # moving focus now would act on a window that is going away.
            return GLib.SOURCE_REMOVE
        if getattr(self, '_connection_list_rebuild_count', 0) == getattr(
            self, '_projection_rebuild_mark', 0
        ):
            self.rebuild_connection_list()
        if getattr(self, 'client', None) is not None:
            self._mark_sidebar_populated()
        if not self._initial_connection_list_focus_done:
            # The daemon-backed client attaches asynchronously (client_bridge
            # selection + connection store fetch), so this reset — not window
            # construction — is the first point the connection list actually
            # has rows. The fixed 100ms/700ms startup timers in __init__ can
            # fire before the daemon responds and find nothing to focus; this
            # is what makes "focus the first row on startup" work regardless
            # of how long that took. Only the first reset ever counts, so a
            # later reconnect/refresh never steals focus from the user.
            startup_behavior = 'welcome'
            try:
                startup_behavior = self.config.get_setting(
                    'app-startup-behavior', 'welcome'
                )
            except Exception:
                pass
            if startup_behavior != 'terminal':
                # Runs before the flag flips: this call *is* the startup
                # first-row focus, and _startup_first_row_focus_allowed()
                # keys off that same flag once the 500 ms timer has passed.
                self._focus_connection_list_first_row()
            self._initial_connection_list_focus_done = True
        return GLib.SOURCE_REMOVE

    def on_connection_removed(self, manager, connection):
        """Handle connection removed from the connection manager"""
        logger.info(f"Connection removed: {connection.nickname}")
        self.complete_pending_connection_rows()

        # Save current scroll position before any UI changes
        scroll_position = None
        if hasattr(self, 'connection_scrolled') and self.connection_scrolled:
            vadj = self.connection_scrolled.get_vadjustment()
            if vadj:
                scroll_position = vadj.get_value()

        # Remove from UI if it exists (a connection may have several rows)
        if connection in self.connection_rows:
            for row in self._rows_for_connection(connection):
                self.connection_list.remove(row)
            del self.connection_rows[connection]

        # Group membership is daemon-owned; re-project from the snapshot
        # instead of mutating/persisting local group state.
        self.group_manager.bind_connections(self.connection_manager.connections)
        self._refresh_group_rows_after_connection_removed(connection)

        # Close all terminals for this connection and clean up maps
        terminals = list(self.connection_to_terminals.get(connection, []))
        # Suppress confirmation while we programmatically close pages
        self._suppress_close_confirmation = True
        try:
            for term in terminals:
                try:
                    page = self._page_for_child(term)
                    if page:
                        self.tab_view.close_page(page)
                except Exception:
                    pass
                try:
                    if hasattr(term, 'disconnect'):
                        term.disconnect()
                except Exception:
                    pass
                # Remove reverse map entry for each terminal
                try:
                    if term in self.terminal_to_connection:
                        del self.terminal_to_connection[term]
                except Exception:
                    pass
        finally:
            self._suppress_close_confirmation = False
        if connection in self.connection_to_terminals:
            del self.connection_to_terminals[connection]
        if connection in self.active_terminals:
            del self.active_terminals[connection]

        # Restore scroll position without auto-selecting any row
        def _restore_scroll_only():
            if scroll_position is not None and hasattr(self, 'connection_scrolled') and self.connection_scrolled:
                vadj = self.connection_scrolled.get_vadjustment()
                if vadj:
                    vadj.set_value(scroll_position)
            return False

        # Use idle_add to restore scroll position after UI updates complete
        GLib.idle_add(_restore_scroll_only)

    def _refresh_group_rows_after_connection_removed(self, connection):
        """Refresh visible group counts after an incremental row removal."""
        connections_dict = {
            conn.nickname: conn
            for conn in self.connection_manager.get_connections()
        }
        connections_dict.update(
            {
                conn.id: conn
                for conn in self.connection_manager.get_connections()
                if getattr(conn, 'id', None)
            }
        )
        row = self.connection_list.get_first_child()
        while row:
            if isinstance(row, GroupRow):
                if getattr(row, 'is_tag_group', False):
                    row.group_info['connections'] = [
                        nickname
                        for nickname in row.group_info.get('connections', [])
                        if nickname != connection.nickname
                    ]
                else:
                    current_group = self.group_manager.groups.get(row.group_id)
                    if current_group is not None:
                        row.group_info['connections'] = list(
                            current_group.get('connections', [])
                        )

                row.connections_dict = connections_dict
                if hasattr(row, '_member_rows'):
                    row._member_rows = [
                        member
                        for member in row._member_rows
                        if getattr(member, 'connection', None) is not connection
                    ]
                row._update_display()
            row = row.get_next_sibling()

    def _recompute_connection_state(self, connection):
        """Aggregate per-terminal state into the connection's authoritative state.

        This is the single place the OR-across-terminals rule lives (moved out of
        the sidebar renderer): a connection is CONNECTED while any of its
        terminals is connected, and only drops to DISCONNECTED when the last one
        goes down. A richer "down" state already set on the connection (FAILED)
        is preserved rather than being flattened to DISCONNECTED.

        The daemon-derived ``connection_runtime_status`` projection is what the
        sidebar actually reads, and the DTOs it renders are frozen — so the push
        below only lands on a legacy mutable manager, and the repaint is what
        makes this call worth anything in daemon mode. Guarding the push matters:
        unguarded it raised AttributeError on every call against
        ConnectionPresentationStore, and the repaint never ran.
        """
        try:
            terminals = []
            if hasattr(self, 'connection_to_terminals'):
                terminals = list(self.connection_to_terminals.get(connection, []) or [])
            # Fall back to the most-recent terminal map for edge cases where the
            # comprehensive map hasn't been populated yet (mirrors prior renderer).
            if not terminals and hasattr(self, 'active_terminals'):
                recent = self.active_terminals.get(connection)
                if recent is not None:
                    terminals = [recent]

            def _term_state(t):
                s = getattr(t, 'connection_state', None)
                if isinstance(s, ConnectionState):
                    return s
                return (
                    ConnectionState.CONNECTED
                    if getattr(t, 'is_connected', False)
                    else ConnectionState.DISCONNECTED
                )

            states = [_term_state(t) for t in terminals]

            # Priority across a connection's terminals: any live tab wins, then a
            # tab still connecting, then a failed attempt (keep its reason), else
            # disconnected.
            reason = ''
            if any(s == ConnectionState.CONNECTED for s in states):
                state = ConnectionState.CONNECTED
            elif any(s == ConnectionState.CONNECTING for s in states):
                state = ConnectionState.CONNECTING
            elif any(s == ConnectionState.FAILED for s in states):
                state = ConnectionState.FAILED
                for t in terminals:
                    if _term_state(t) == ConnectionState.FAILED:
                        reason = getattr(t, 'connection_state_reason', '') or ''
                        break
            elif terminals:
                state = ConnectionState.DISCONNECTED
            else:
                # No terminals at all (every tab for this connection is closed):
                # there is nothing to report, so go neutral and hide the
                # indicator rather than showing a red "Disconnected"/"failed"
                # icon for what is an intentional close.
                state = ConnectionState.UNKNOWN

            update_connection_state = getattr(
                self.connection_manager, 'update_connection_state', None
            )
            if callable(update_connection_state):
                update_connection_state(connection, state, reason)

            for row in self._rows_for_connection(connection):
                row.update_status()
                row.queue_draw()
        except Exception as e:
            logger.error(f"Failed to recompute connection state: {e}")

    def on_connection_status_changed(self, manager, connection, is_connected):
        """Handle connection status change (render-only — state is authoritative)."""
        logger.debug(f"Connection status changed: {connection.nickname} - {'Connected' if is_connected else 'Disconnected'}")
        rows = self._rows_for_connection(connection)
        if rows:
            for row in rows:
                # Render each row from the connection's authoritative state.
                row.update_status()
                row.queue_draw()

        # If this was a controlled reconnect and we are now connected, reset the flag
        if is_connected and getattr(self, '_is_controlled_reconnect', False):
            self._is_controlled_reconnect = False

        # Use the same reliable status to control terminal banners
        try:
            for term in self.connection_to_terminals.get(connection, []) or []:
                if hasattr(term, '_set_disconnected_banner_visible'):
                    if is_connected:
                        term._set_disconnected_banner_visible(False)
                    else:
                        # Do not force-show here to avoid duplicate messages; terminals handle showing on failure/loss
                        pass
        except Exception:
            pass

    def on_setting_changed(self, config, key, value):
        """Handle configuration setting change"""
        logger.debug(f"Setting changed: {key} = {value}")

        # Apply relevant changes
        if key == 'ui.view_rail':
            from .sidebar_views import on_rail_setting_changed
            on_rail_setting_changed(self)
        if key.startswith('terminal.'):
            # Update terminal themes/fonts
            for terms in self.connection_to_terminals.values():
                for terminal in terms:
                    terminal.apply_theme()
                    if key == 'terminal.scrollback_lines':
                        terminal.apply_scrollback_lines()

    def on_window_size_changed(self, window, param):
        """Handle window size change"""
        width = self.get_default_size()[0]
        height = self.get_default_size()[1]
        sidebar_width = self._get_remembered_sidebar_width()

        self.config.save_window_geometry(width, height, sidebar_width)

    def simple_close_handler(self, window):
        """Handle window close - distinguish between tab close and window close"""
        logger.info("")

        try:
            # Check if we have any tabs open
            n_pages = self.tab_view.get_n_pages()
            logger.info(f" Number of tabs: {n_pages}")

            # If we have tabs, close all tabs first and then quit
            if n_pages > 0:
                logger.info(" CLOSING ALL TABS FIRST")
                # Close all tabs
                while self.tab_view.get_n_pages() > 0:
                    page = self.tab_view.get_nth_page(0)
                    self.tab_view.close_page(page)

            # Now quit the application
            logger.info(" QUITTING APPLICATION")
            app = self.get_application()
            if app:
                app.quit()

        except Exception as e:
            logger.error(f" ERROR IN WINDOW CLOSE: {e}")
            # Force quit even if there's an error
            app = self.get_application()
            self.show_quit_confirmation_dialog()
            return False  # Don't quit yet, let dialog handle it

        # No active connections, safe to quit
        self._do_quit()
        return True  # Safe to quit

    def on_close_request(self, window):
        """Handle window close request - MAIN ENTRY POINT"""
        from . import self_update

        # "Restart to Update" quits like any other quit. Withdrawn while a
        # question is up and put back when the quit goes on, so that staying
        # in the app also calls the update off.
        update = None if self._is_quitting else self_update.take_restart_request()

        if not self._is_quitting:
            def _close_again():
                self_update.request_restart(update)
                self.close()

            # Unsaved changes of the SSH configuration (the Configuration
            # view) are asked about first; discarding closes again.
            try:
                from .sidebar_views import confirm_quit
                if confirm_quit(self, _close_again):
                    return True
            except Exception:
                logger.debug("Could not ask about unsaved configuration", exc_info=True)
        if self._is_quitting:
            self._teardown_ssh_config_monitor()
            self._invalidate_api_window_callbacks()
            # Drop the window-global fullscreen CSS provider and controllers.
            try:
                controller = getattr(self, 'fullscreen_controller', None)
                if controller is not None:
                    controller.shutdown()
            except Exception:
                logger.debug('Fullscreen controller shutdown failed', exc_info=True)
            self._mark_transfers_quit_committed()
            return False  # Already quitting, allow close

        # Capture the currently-open tabs so they can be restored next launch
        # when the user has chosen the "previous session" startup behavior.
        if getattr(self, 'session_manager', None) is not None:
            self._save_session_on_quit()

        # File transfers still running in any file manager (tab or window):
        # quitting cancels them, so ask first.
        # The answer covers the one quit it was given for. That quit may
        # still be called off (the question about open terminals), and the
        # transfers are then as worth asking about as before.
        transfers_answered = bool(getattr(self, '_transfers_quit_answered', False))
        self._transfers_quit_answered = False
        if not transfers_answered:
            from . import file_manager_window as fmw
            count = fmw.running_transfer_count_everywhere()
            if count:
                def _quit_anyway():
                    self._transfers_quit_answered = True
                    self_update.request_restart(update)
                    app = self.get_application()
                    if app is not None:
                        app.quit()
                    else:
                        self.close()

                fmw.confirm_cancel_transfers(
                    self, count, quitting=True, on_confirm=_quit_anyway,
                )
                return True

        # From here only the question about open terminals can stop the quit,
        # and its Cancel withdraws the request.
        self_update.request_restart(update)

        # Check for active connections across all tabs
        actually_connected = {}
        local_terminals = []
        ssh_terminals = []

        for conn, terms in self.connection_to_terminals.items():
            for term in terms:
                if getattr(term, 'is_connected', False):
                    actually_connected.setdefault(conn, []).append(term)
                    # Categorize terminals
                    if hasattr(term, '_is_local_terminal') and term._is_local_terminal():
                        local_terminals.append(term)
                    else:
                        ssh_terminals.append(term)

        # A remote desktop in an embedded RDP tab is held in this process, not
        # in a terminal, and quitting ends it just the same.
        from .daemon_quit_policy import count_embedded_rdp_sessions

        # If there are SSH terminals, always show warning
        if ssh_terminals or count_embedded_rdp_sessions(self):
            self.show_quit_confirmation_dialog()
            return True  # Prevent close, let dialog handle it

        # If there are only local terminals, check their job status
        if local_terminals:
            # Check if any local terminal has an active job
            has_active_jobs = False
            for term in local_terminals:
                if hasattr(term, 'has_active_job') and term.has_active_job():
                    has_active_jobs = True
                    break

            # If any local terminal has an active job, show warning
            if has_active_jobs:
                self.show_quit_confirmation_dialog()
                return True  # Prevent close, let dialog handle it

        # No active connections, or only idle local terminals. Nothing needs
        # confirming — but a daemon still has to be torn down and *verified*
        # gone before the process exits, so this closes through the same
        # gated path rather than simply allowing the window to go away.
        if getattr(self, "client", None) is not None:
            self._teardown_ssh_config_monitor()
            self._proceed_with_confirmed_quit()
            return True  # Hold the window until teardown is verified.

        self._teardown_ssh_config_monitor()
        self._invalidate_api_window_callbacks()
        self._mark_transfers_quit_committed()
        return False  # Allow close

    @staticmethod
    def _mark_transfers_quit_committed() -> None:
        """The quit goes ahead: file managers close without asking again."""
        try:
            from . import file_manager_window as fmw
            fmw.set_quit_confirmed(True)
        except Exception:
            logger.debug("Could not mark the quit for file managers", exc_info=True)

    def _proceed_with_confirmed_quit(self) -> None:
        """Quit through the verified-teardown path whenever a daemon exists.

        Every exit that owns runtime resources goes through
        ``apply_terminate_all``: it stops the daemon, reaps what it owned, and
        only calls ``cleanup_and_quit`` once verification proves nothing
        sshPilot started is still running. Without a daemon there is nothing
        to verify and the plain shutdown applies.
        """
        if getattr(self, "client", None) is not None:
            from .daemon_quit_policy import apply_terminate_all

            apply_terminate_all(self)
            return
        shutdown.cleanup_and_quit(self)

    def _invalidate_api_window_callbacks(self) -> None:
        """Detach this window without closing the application-owned client."""

        welcome = getattr(self, 'welcome_view', None)
        if welcome is not None:
            welcome.close()
        request = getattr(self, '_api_client_selection_request', None)
        self._api_client_selection_request = None
        if request is not None:
            request.cancel()

    def prompt_ssh_presence(self, prompt: str = "", register_close=None) -> bool:
        """Show a FIDO/security-key touch reminder (no typed secret).

        Used for ``SSH_ASKPASS_PROMPT=none``. Returns True when the user
        dismisses with Close (reminder acknowledged); False on unexpected
        failure. Touch itself happens on the hardware — this is only UI.
        *register_close* (when given) receives a zero-arg callable that closes
        the dialog programmatically.
        """
        parent = self
        present_for_modal_dialog(parent)
        body = (prompt or "").strip() or _(
            "Touch your security key to continue."
        )
        dialog = Adw.AlertDialog()
        dialog.set_heading(_("Security Key"))
        dialog.set_body(
            body + "\n\n" + _("Touch your security key when it blinks.")
        )
        dialog.add_response("ok", _("Close"))
        dialog.set_default_response("ok")
        dialog.set_close_response("ok")
        result = [True]
        closed = [False]

        def _on_response(_d, _response):
            closed[0] = True
            loop.quit()

        dialog.connect("response", _on_response)
        loop = GLib.MainLoop()
        dialog.present(parent)
        if register_close is not None:
            def _force_close():
                if not closed[0]:
                    try:
                        dialog.close()
                    except Exception:
                        loop.quit()
            try:
                register_close(_force_close)
            except Exception:
                pass
        try:
            loop.run()
        except Exception:
            result[0] = False
        return result[0]

    def prompt_ssh_confirm(self, prompt: str = "") -> bool:
        """Yes/No confirm for ``SSH_ASKPASS_PROMPT=confirm`` (e.g. ssh-add -c)."""
        parent = self
        present_for_modal_dialog(parent)
        dialog = Adw.AlertDialog()
        dialog.set_heading(_("Confirm"))
        dialog.set_body(
            (prompt or "").strip() or _("Allow this key operation?")
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("ok", _("Allow"))
        dialog.set_response_appearance(
            "ok", Adw.ResponseAppearance.SUGGESTED
        )
        dialog.set_default_response("ok")
        dialog.set_close_response("cancel")
        allowed = [False]

        def _on_response(_d, response):
            allowed[0] = response == "ok"
            loop.quit()

        dialog.connect("response", _on_response)
        loop = GLib.MainLoop()
        dialog.present(parent)
        try:
            loop.run()
        except Exception:
            allowed[0] = False
        return allowed[0]

    def prompt_ssh_password(
        self,
        *,
        display_name: str = "",
        host: Optional[str] = None,
        username: Optional[str] = None,
        heading: Optional[str] = None,
        body: Optional[str] = None,
    ) -> Optional[str]:
        """Show an SSH password prompt as a modal child of the main window.

        Thin wrapper around :func:`show_ssh_password_dialog` for callers that
        already have the :class:`MainWindow` instance (e.g. future in-app actions).
        """
        return show_ssh_password_dialog(
            parent_window=self,
            display_name=display_name,
            host=host,
            username=username,
            heading=heading,
            body=body,
        )

    def show_quit_confirmation_dialog(self):
        """Show confirmation dialog when quitting with active connections.

        Quit always tears the daemon and its work down; the app-close policy
        only decides whether that is confirmed first (ASK) or immediate
        (TERMINATE). Local-terminal jobs keep their own Cancel / Quit Anyway
        prompt.
        """
        try:
            unminimize_window(self)
        except Exception as e:
            logger.debug(f"Failed to unminimize window: {e}")
        try:
            self.present()
        except Exception as e:
            logger.debug(f"Failed to bring window to foreground: {e}")

        from . import self_update
        from .daemon_quit_policy import (
            DaemonQuitDecision,
            apply_terminate_all,
            has_daemon_active_work,
            present_daemon_quit_dialog,
            resolve_quit_decision_from_policy,
        )

        daemon_work = has_daemon_active_work(self)
        auto = None
        if daemon_work:
            auto = resolve_quit_decision_from_policy(getattr(self, "config", None))
            # ASK (None) → confirm dialog; TERMINATE applies immediately.
            if auto is DaemonQuitDecision.TERMINATE_ALL:
                apply_terminate_all(self)
                return
            if auto is None:
                app = self.get_application()
                if app is not None:
                    app.hold()

                def _on_daemon_decision(decision: DaemonQuitDecision) -> None:
                    try:
                        if decision is DaemonQuitDecision.TERMINATE_ALL:
                            apply_terminate_all(self)
                        else:
                            self_update.take_restart_request()
                            try:
                                unminimize_window(self)
                            except Exception:
                                pass
                            try:
                                self.present()
                            except Exception:
                                pass
                    finally:
                        if app is not None:
                            app.release()

                present_daemon_quit_dialog(self, on_decision=_on_daemon_decision)
                return

        # Local terminals / no daemon work: Cancel / Quit Anyway.
        connected_items = []
        local_terminals = []
        ssh_terminals = []

        for conn, terms in self.connection_to_terminals.items():
            for term in terms:
                if getattr(term, 'is_connected', False):
                    connected_items.append((conn, term))
                    if hasattr(term, '_is_local_terminal') and term._is_local_terminal():
                        local_terminals.append((conn, term))
                    else:
                        ssh_terminals.append((conn, term))

        active_count = len(connected_items)

        if ssh_terminals:
            message = ngettext(
                "You have {count} open terminal tab.",
                "You have {count} open terminal tabs.",
                active_count,
            ).format(count=active_count)
            if active_count == 1:
                detail = _("Closing the application will disconnect this connection.")
            else:
                detail = _("Closing the application will disconnect all connections.")
        else:
            message = ngettext(
                "You have {count} local terminal with an active job.",
                "You have {count} local terminals with active jobs.",
                active_count,
            ).format(count=active_count)
            if active_count == 1:
                detail = _("Closing the application will terminate the running process.")
            else:
                detail = _("Closing the application will terminate all running processes.")

        # Gtk.AlertDialog: own top-level window so Wayland still maps it when
        # the main window is in the background (Adw.AlertDialog stays inside
        # the background surface). Daemon path above uses Adw because the
        # main window was just presented.
        dialog = Gtk.AlertDialog()
        dialog.set_modal(True)
        dialog.set_message(_("Quit SSH Pilot?"))
        dialog.set_detail("{message}\n\n{detail}".format(message=message, detail=detail))
        dialog.set_buttons([_('Cancel'), _('Quit Anyway')])
        dialog.set_cancel_button(0)
        dialog.set_default_button(1)

        app = self.get_application()
        if app is not None:
            app.hold()

        # Gtk.AlertDialog keeps its window to itself, so the only way to mark
        # "Quit Anyway" as the Enter key's target is to find the toplevel it
        # adds. Without this the two buttons look identical (GH #1231).
        before_toplevels = capture_toplevels()
        dialog.choose(self, None, self._on_quit_alert_chosen)
        mark_new_dialog_default_visible(before_toplevels)

    def _on_quit_alert_chosen(self, dialog, result):
        """Handle the quit confirmation Gtk.AlertDialog result."""
        app = self.get_application()
        try:
            try:
                index = dialog.choose_finish(result)
            except GLib.Error:
                # Dismissed via Escape / window close -> treat as Cancel.
                index = -1
            if index == 1:  # "Quit Anyway"
                self._proceed_with_confirmed_quit()
            else:
                from . import self_update

                self_update.take_restart_request()
                # Cancel / dismissed: the user is staying in the app, so bring
                # the main window to the front. The button click provided a
                # valid activation token, so present() is honored on Wayland.
                try:
                    unminimize_window(self)
                except Exception as e:
                    logger.debug(f"Failed to unminimize window: {e}")
                try:
                    self.present()
                except Exception as e:
                    logger.debug(f"Failed to bring window to foreground: {e}")
        finally:
            if app is not None:
                app.release()


    def on_manage_local_authorized_keys_action(self, action, param=None):
        """Open the daemon-owned local authorized_keys editor."""
        if self.client is None:
            logger.debug("Local authorized_keys editor requires the daemon")
            return
        try:
            from .authorized_keys_window import AuthorizedKeysWindow
            window = AuthorizedKeysWindow(
                parent=self,
                client=self.client,
                local=True,
                key_manager=getattr(self, "key_manager", None),
            )
            window.present()
        except Exception as exc:
            logger.error("Failed to open local authorized_keys editor: %s", type(exc).__name__)

    def on_manage_authorized_keys_action(self, action, param=None):
        """Open the daemon-owned authorized_keys editor for the selected connection."""
        if self.client is None:
            return
        connection = getattr(self, "_context_menu_connection", None)
        if connection is None:
            return
        if PluginCapability.KEY_DEPLOYMENT not in capabilities_for(connection):
            return

        def _open():
            dialogs = None
            try:
                from .authorized_keys_window import AuthorizedKeysWindow
                from .api.models import SessionId
                from .api.models.operations import OpenSftpRequest
                from .api.connection_identity import connection_id_for
                bridge = getattr(self, "client_bridge", None)
                if bridge is not None:
                    # Attach the interaction presenter before opening the service
                    # so a password/host-key prompt during the handshake is never
                    # missed (same ordering as the daemon SFTP backend).
                    from .daemon_interaction_dialogs import DaemonInteractionDialogs
                    dialogs = DaemonInteractionDialogs(self.client, bridge, self)
                service = self.client.open_sftp(OpenSftpRequest(connection_id=connection_id_for(connection)))
                if dialogs is not None:
                    dialogs.set_session(SessionId(str(service.id)))
                window = AuthorizedKeysWindow(
                    parent=self,
                    client=self.client,
                    service_id=service.id,
                    connection=connection,
                    key_manager=getattr(self, "key_manager", None),
                    interaction_dialogs=dialogs,
                )
                if dialogs is not None:
                    # Prompts must stack above the editor window, not the main one.
                    dialogs.set_parent(window)
                window.present()
            except Exception as exc:
                if dialogs is not None:
                    dialogs.close()
                logger.error("Failed to open authorized_keys editor: %s", type(exc).__name__)

        # A locked session-backed vault has no stored credential for the
        # daemon to hand off, so unlock it first the same way opening the
        # file manager does (TerminalManager._maybe_unlock_secrets_then) -
        # otherwise the daemon falls back to a raw host-password prompt
        # when it opens the SFTP service above.
        terminal_manager = getattr(self, "terminal_manager", None)
        if terminal_manager is not None and terminal_manager._maybe_unlock_secrets_then(_open):
            return
        _open()

    def on_edit_connection_action(self, action, param=None):
        """Handle edit connection action from context menu"""
        try:
            connection = getattr(self, '_context_menu_connection', None)
            if connection is None:
                # Fallback to selected row if any
                row = self.connection_list.get_selected_row()
                connection = getattr(row, 'connection', None) if row else None
            if connection is None:
                return
            self.show_connection_dialog(connection)
        except Exception as e:
            logger.error(f"Failed to edit connection: {e}")

    def on_copy_ssh_command_action(self, action=None, param=None):
        """Copy the SSH command this connection actually runs to the clipboard.

        The command is composed by the daemon, which owns launch preparation —
        GTK never rebuilds it, so what lands on the clipboard is the same argv
        the session is started with. It carries no secrets; the private askpass
        transport is added later by the interaction broker and is process-local.
        """
        connection = getattr(self, '_context_menu_connection', None)
        if connection is None:
            row = self.connection_list.get_selected_row()
            connection = getattr(row, 'connection', None) if row else None
        if connection is None:
            return
        if not self._daemon_ready():
            self._show_daemon_unavailable_dialog()
            return

        def _on_success(spec):
            try:
                self.get_clipboard().set(shlex.join(tuple(spec.argv)))
                self._show_copy_ssh_command_toast()
            except Exception:
                logger.debug("Failed to copy SSH command", exc_info=True)

        try:
            self.client_bridge.submit(
                lambda: self.client.get_launch_command(
                    connection_id_for(connection)
                ),
                on_success=_on_success,
                on_error=self._on_copy_ssh_command_error,
            )
        except Exception as error:
            self._on_copy_ssh_command_error(error)

    def _show_copy_ssh_command_toast(self) -> None:
        """Confirm the copy; the clipboard gives no other feedback."""
        try:
            if not getattr(self, 'toast_overlay', None):
                return
            self.toast_overlay.add_toast(Adw.Toast.new(_("SSH command copied")))
        except Exception:
            logger.debug("Could not show copy confirmation", exc_info=True)

    def _on_copy_ssh_command_error(self, error) -> None:
        from .api import ErrorCode

        if getattr(error, "code", None) is ErrorCode.UNSUPPORTED_CAPABILITY:
            self._error_dialog(
                _("SSH command unavailable"),
                _("This daemon cannot prepare the SSH command for this connection."),
            )
            return
        logger.debug("Daemon launch-command lookup failed: %s", error)
        self._error_dialog(
            _("SSH command unavailable"),
            _("The SSH command for this connection could not be prepared."),
        )

    def on_delete_connection_action(self, action, param=None):
        """Handle delete connection action from context menu"""
        try:
            target_rows = self._get_target_connection_rows(prefer_context=True)
            if not target_rows:
                return

            connections = self._connections_from_rows(target_rows)
            neighbor_row = self._determine_neighbor_connection_row(target_rows)

            self._prompt_delete_connections(connections, neighbor_row)
        except Exception as e:
            logger.error(f"Failed to delete connection: {e}")

    def on_machine_info_action(self, action=None, param=None):
        connection = getattr(self, '_context_menu_connection', None)
        if connection is None:
            row = self.connection_list.get_selected_row()
            connection = getattr(row, 'connection', None) if row else None
        if connection is None:
            return
        self._open_dashboard_for_connection(connection)

    def _open_dashboard_for_connection(self, connection):
        """Open the Dashboard tab for ``connection``."""
        from .host_info_tab import open_host_info_tab
        from .machine_info_dialog import open_machine_info_tab

        # Prefer the GTK Host Info tab; fall back to the WebKit HTML shell.
        if open_machine_info_tab(self, connection):
            return
        open_host_info_tab(self, connection)

    def on_open_in_system_terminal_action(self, action, param=None):
        """Handle open in system terminal action from context menu"""
        try:
            connection = getattr(self, '_context_menu_connection', None)
            if connection is None:
                # Fallback to selected row if any
                row = self.connection_list.get_selected_row()
                connection = getattr(row, 'connection', None) if row else None
            if connection is None:
                return

            self.open_in_system_terminal(connection)
        except Exception as e:
            logger.error(f"Failed to open in system terminal: {e}")

    def on_run_command_action(self, action=None, param=None):
        """Open the command picker for the right-clicked connection(s) or group."""
        panel = self._ensure_command_blocks_panel()
        if panel is None:
            return
        anchor = getattr(self, '_context_menu_row', None) or self
        # Copy the multi-select snapshot by value: it is cleared when the
        # context menu closes, but the picker popover outlives it.
        connections = list(getattr(self, '_context_menu_connections', None) or [])
        connection = getattr(self, '_context_menu_connection', None)
        group_row = getattr(self, '_context_menu_group_row', None)

        # Only target connections whose protocol can run remote commands.
        connections = [
            c for c in connections
            if PluginCapability.REMOTE_COMMAND in capabilities_for(c)
        ]
        if connection is not None and PluginCapability.REMOTE_COMMAND not in capabilities_for(connection):
            connection = None

        if len(connections) > 1:
            panel.show_command_picker_for_target(anchor, connections=connections)
        elif connection is not None:
            panel.show_command_picker_for_target(anchor, connection=connection)
        elif group_row is not None:
            gm = getattr(self, 'group_manager', None)
            if gm is None:
                return
            group = gm.groups.get(group_row.group_id)
            if group:
                panel.show_command_picker_for_target(anchor, group=group)

    def _open_tag_group_split(self, tag_row):
        """Open a tag group's connections in split view (context menu path)."""
        try:
            self._context_menu_group_row = tag_row
            self.on_open_group_in_split_view_action(None, None)
        except Exception as e:
            logger.error(f"Failed to open tag group in split view: {e}")

    def on_move_to_ungrouped_action(self, action, param=None):
        """Handle move to ungrouped / remove from group action.

        When the action is triggered from a connection shown under a specific
        group and that connection belongs to several groups, only the
        membership for that group is removed. Otherwise the connection is fully
        ungrouped (removed from every group).
        """
        try:
            connections = self._get_target_connections(prefer_context=True)
            if not connections:
                return

            controller = getattr(self.group_manager, 'controller', None)
            if controller is None:
                self._simple_dialog(
                    _("Service unavailable"),
                    _("Connect to the SSH Pilot daemon before moving connections."),
                )
                return

            context_row = getattr(self, '_context_menu_row', None)
            context_group_id = getattr(context_row, '_group_id', None)

            from sshpilot.api.models.connection_store import (
                ConnectionId, ConnectionPlacementMode, GroupId,
                MoveConnectionsRequest, RemoveConnectionFromGroupRequest,
            )

            operation = None
            nicknames = [
                getattr(connection, 'nickname', None) for connection in connections
            ]
            nicknames = [nickname for nickname in nicknames if nickname]
            if len(nicknames) == 1:
                nickname = nicknames[0]
                member_groups = self.group_manager.get_connection_groups(nickname)
                if (
                    context_group_id
                    and context_group_id in member_groups
                    and len(member_groups) > 1
                ):
                    request = RemoveConnectionFromGroupRequest(
                        connection_id=ConnectionId(nickname),
                        group_id=GroupId(context_group_id),
                    )
                    operation = lambda: (
                        controller.client.remove_connection_from_group(request)
                    )
                else:
                    operation = lambda: (
                        controller.client.assign_connection_to_group(nickname, "")
                    )
            else:
                # One placement for the whole selection: one daemon commit and
                # one sidebar rebuild. Connections already ungrouped are left
                # where they are, as one-by-one ungrouping would leave them;
                # the rest go to the end of the ungrouped list in order.
                grouped = tuple(dict.fromkeys(
                    nickname for nickname in nicknames
                    if self.group_manager.get_connection_groups(nickname)
                ))
                if grouped:
                    request = MoveConnectionsRequest(
                        connection_ids=tuple(ConnectionId(n) for n in grouped),
                        mode=ConnectionPlacementMode.EXCLUSIVE,
                    )
                    operation = lambda: controller.client.move_connections(request)
            if operation is not None:
                controller.run(
                    operation,
                    on_success=lambda _r: self.rebuild_connection_list(),
                    on_error=lambda e: self._simple_dialog(
                        _("Error"),
                        _("Failed to move connection: {error}").format(error=str(e)),
                    ),
                )

        except Exception as e:
            logger.error(f"Failed to move connection to ungrouped: {e}")

    def move_connection_to_group(self, connection_nickname: str, target_group_id: Optional[str] = None):
        """Move a connection to a specific group"""
        try:
            controller = getattr(self.group_manager, 'controller', None)
            if controller is None:
                self._simple_dialog(
                    _("Service unavailable"),
                    _("Connect to the SSH Pilot daemon before moving connections."),
                )
                return
            controller.run(
                lambda: controller.client.assign_connection_to_group(
                    connection_nickname, target_group_id or ""
                ),
                on_success=lambda _r: self.rebuild_connection_list(),
                on_error=lambda e: self._simple_dialog(
                    _("Error"),
                    _("Failed to move connection: {error}").format(error=str(e)),
                ),
            )
        except Exception as e:
            logger.error(f"Failed to move connection {connection_nickname} to group: {e}")

    def _find_connection_id_for_nickname(self, nickname: str):
        """Find the daemon connection ID for a connection by nickname."""
        for conn in self.connection_manager.connections:
            if getattr(conn, 'nickname', '') == nickname:
                return connection_id_for(conn)
        return None

    def get_available_groups(self) -> List[Dict]:
        """Get list of available groups for selection"""
        return self.group_manager.get_all_groups()

    def open_in_system_terminal(self, connection):
        """Open a daemon-prepared connection in the selected terminal."""
        if getattr(connection, 'protocol', 'ssh') != 'ssh':
            logger.debug("System terminal unavailable for protocol %r",
                         getattr(connection, 'protocol', 'ssh'))
            return
        if not self._daemon_ready():
            self._show_daemon_unavailable_dialog()
            return

        def on_success(spec):
            use_external = self.config.get_setting('use-external-terminal', False)
            terminal_command = (
                get_user_preferred_terminal(self.config)
                if use_external else get_default_terminal_command()
            ) or find_any_terminal()
            self._launch_external_terminal_spec(spec, terminal_command)

        def _submit():
            self._submit_external_terminal_launch(connection, on_success)

        # A locked session-backed vault has no stored credential for the
        # daemon to hand off, so unlock it first the same way opening a
        # terminal tab does (TerminalManager._maybe_unlock_secrets_then) -
        # otherwise the daemon falls back to a raw host-password prompt.
        terminal_manager = getattr(self, "terminal_manager", None)
        if terminal_manager is not None and terminal_manager._maybe_unlock_secrets_then(_submit):
            return
        _submit()

    def _open_connection_in_external_terminal(self, connection):
        """Open a daemon-prepared connection in the preferred terminal."""
        if not self._daemon_ready():
            self._show_daemon_unavailable_dialog()
            return
        terminal = get_user_preferred_terminal(self.config) or get_default_terminal_command()
        self._submit_external_terminal_launch(
            connection,
            lambda spec: self._launch_external_terminal_spec(spec, terminal),
        )

    def _submit_external_terminal_launch(self, connection, on_success) -> None:
        bridge = getattr(self, "client_bridge", None)
        client = getattr(self, "client", None)
        if bridge is None or client is None:
            self._show_daemon_unavailable_dialog()
            return
        try:
            if not client.get_capabilities().supports(
                ApiCapability.EXTERNAL_TERMINAL_LAUNCH
            ):
                self._error_dialog(
                    _("External terminal unavailable"),
                    _("This daemon cannot prepare an external SSH launch."),
                )
                return
            bridge.submit(
                lambda: client.prepare_external_terminal_launch(
                    connection_id_for(connection)
                ),
                on_success=on_success,
                on_error=lambda error: self._on_external_terminal_launch_error(error),
            )
        except Exception as error:
            self._on_external_terminal_launch_error(error)

    def _launch_external_terminal_spec(self, spec, terminal_command) -> None:
        if not terminal_command:
            self._show_terminal_error_dialog()
            return
        try:
            ssh_command = shlex.join(tuple(spec.argv))
            if not open_system_terminal(
                terminal_command,
                ssh_command,
                environment=dict(spec.environment),
                argv=tuple(spec.argv),
            ):
                self._show_terminal_error_dialog()
        except Exception as error:
            logger.error("Failed to open daemon-prepared external terminal: %s", error)
            self._show_terminal_error_dialog()

    def _on_external_terminal_launch_error(self, error) -> None:
        from .api import ErrorCode, SshPilotError

        code = getattr(error, "code", None)
        if code is ErrorCode.UNSUPPORTED_CAPABILITY:
            self._error_dialog(
                _("External terminal unavailable"),
                _("This daemon cannot prepare an external SSH launch."),
            )
        elif code is ErrorCode.CONNECTION_NOT_FOUND:
            self._error_dialog(
                _("Connection unavailable"),
                _("The selected connection no longer exists in the daemon."),
            )
        elif isinstance(error, SshPilotError) and code in {
            ErrorCode.DAEMON_UNAVAILABLE,
            ErrorCode.TRANSPORT_CLOSED,
            ErrorCode.TRANSPORT_TIMEOUT,
        }:
            self._show_daemon_unavailable_dialog(error)
        else:
            logger.error(
                "Daemon could not prepare external terminal launch: %s",
                type(error).__name__,
            )
            self._error_dialog(
                _("External terminal unavailable"),
                _("The daemon could not prepare this SSH launch."),
            )

    def _show_terminal_error_dialog(self):
        """Show error dialog when no terminal is found"""
        try:
            dialog = Adw.MessageDialog(
                transient_for=self,
                modal=True,
                heading=_("No Terminal Found"),
                body=(
                    _("Could not find a suitable terminal application. Please install Windows Terminal or PowerShell.")
                    if is_windows() else
                    _("Could not find a suitable terminal application. Please install a terminal like gnome-terminal, konsole, or xterm.")
                )
            )

            dialog.add_response("ok", _("OK"))
            dialog.set_default_response("ok")
            dialog.set_close_response("ok")
            dialog.present()

        except Exception as e:
            logger.error(f"Failed to show terminal error dialog: {e}")

    def _show_manage_files_error(self, connection_name: str, error_message: str):
        """Show error dialog for manage files failure"""
        try:
            # Determine error type for appropriate messaging
            is_ssh_error = "ssh connection" in error_message.lower() or "connection failed" in error_message.lower()
            is_timeout_error = "timeout" in error_message.lower()

            if is_ssh_error or is_timeout_error:
                heading = _("SSH Connection Failed")
                body = _("Could not establish SSH connection to the server. Please check:")

                suggestions = [
                    _("• Server is running and accessible"),
                    _("• SSH service is enabled on the server"),
                    _("• Firewall allows SSH connections"),
                    _("• Your SSH keys or credentials are correct"),
                    _("• Network connectivity to the server")
                ]
            else:
                heading = _("File Manager Error")
                body = _("Failed to open file manager for remote server.")
                suggestions = [
                    _("• Try again in a moment"),
                    _("• Check if the server is accessible"),
                    _("• Ensure you have proper permissions")
                ]

            # Create suggestions box
            suggestions_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            suggestions_box.set_margin_top(12)

            for suggestion in suggestions:
                label = Gtk.Label(label=suggestion)
                label.set_halign(Gtk.Align.START)
                label.set_wrap(True)
                suggestions_box.append(label)

            msg = Adw.MessageDialog(
                transient_for=self,
                modal=True,
                heading=heading,
                body=body
            )
            msg.set_extra_child(suggestions_box)

            # Add technical details if available
            if error_message and error_message.strip():
                detail_label = Gtk.Label(label=error_message)
                detail_label.add_css_class("dim-label")
                detail_label.set_wrap(True)
                detail_label.set_margin_top(8)
                suggestions_box.append(detail_label)

            msg.add_response("ok", _("OK"))
            msg.set_default_response("ok")
            msg.set_close_response("ok")
            msg.present()

        except Exception as e:
            logger.error(f"Failed to show manage files error dialog: {e}")

    def _do_quit(self):
        """Actually quit the application - FINAL STEP"""
        try:
            logger.info("Quitting application")

            # Close all file manager windows first
            if hasattr(self, '_internal_file_manager_windows'):
                count = len(self._internal_file_manager_windows)
                logger.info(f"Closing {count} file manager windows")
                if count > 0:
                    for window in list(self._internal_file_manager_windows):
                        try:
                            logger.info(f"Closing file manager window: {window}")
                            # Try to clean up the manager first
                            if hasattr(window, '_manager') and window._manager is not None:
                                logger.info("Closing file manager backend in file manager window")
                                window._manager.close()
                                window._manager = None
                                logger.info("File manager backend closed")
                            # Close the window
                            if hasattr(window, 'close'):
                                window.close()
                            elif hasattr(window, 'destroy'):
                                window.destroy()
                        except Exception as exc:
                            logger.error(f"Error closing file manager window: {exc}", exc_info=True)
                self._internal_file_manager_windows.clear()
                logger.info("All file manager windows closed")

            # Also check all application windows for file manager windows (defensive)
            try:
                app = self.get_application()
                if app:
                    all_windows = list(app.get_windows())
                    for window in all_windows:
                        # Check if it's a file manager window that wasn't tracked
                        if hasattr(window, '_manager') and hasattr(window, '_on_close_request'):
                            if not hasattr(self, '_internal_file_manager_windows') or window not in self._internal_file_manager_windows:
                                logger.info(f"Found untracked file manager window, closing: {window}")
                                try:
                                    if hasattr(window, '_manager') and window._manager is not None:
                                        logger.info("Closing file manager backend in untracked window")
                                        window._manager.close()
                                        window._manager = None
                                except Exception as exc:
                                    logger.error(f"Error closing untracked file manager window: {exc}", exc_info=True)
            except Exception as exc:
                logger.debug(f"Error checking for untracked file manager windows: {exc}")

            # Save window geometry
            self._save_window_state()

            # Get the application and quit
            app = self.get_application()
            if app:
                app.quit()
            else:
                # Fallback: close the window directly
                self.close()

        except Exception as e:
            logger.error(f"Error during final quit: {e}")
            # Force exit as last resort
            import sys
            sys.exit(0)

        return False  # Don't repeat timeout

    def _save_window_state(self):
        """Save window state before quitting"""
        try:
            width, height = self.get_default_size()
            sidebar_width = self._get_remembered_sidebar_width()
            self.config.save_window_geometry(width, height, sidebar_width)
            logger.debug(f"Saved window geometry: {width}x{height}, sidebar: {sidebar_width}")
        except Exception as e:
            logger.error(f"Failed to save window state: {e}")

    def _apply_saved_connection_meta(self, nickname, meta):
        """Persist the dialog's WoL/tags metadata after a successful save.

        Returns whether it was stored; the caller reports a failure.
        """
        if not nickname or not isinstance(meta, dict):
            return True
        try:
            values = {}
            if "tags" in meta:
                values["tags"] = list(meta.get("tags") or [])
            values.update(
                {
                    key: meta[key]
                    for key in (
                        "wol_mac", "wol_broadcast_ip", "wol_port", "wol_on_connect",
                        *PRE_COMMAND_METADATA_KEYS,
                    )
                    if key in meta
                }
            )
            if values:
                self.client.update_connection_metadata(nickname, values)
            return True
        except Exception:
            # The connection itself saved; only the app-side metadata failed.
            logger.warning("Connection saved, but its WoL/tags metadata could not "
                           "be persisted for '%s'", nickname, exc_info=True)
            return False

    def _on_plugin_connection_saved(self, dialog, connection_data, complete=None,
                                    pending_meta=None):
        """Persist a plugin-protocol connection (JSON store, no ssh_config).

        The daemon calls run on the client bridge, as the SSH save does, so a
        slow or busy daemon never freezes the window; rows are updated back on
        the main loop.
        """
        def _done(ok):
            if callable(complete):
                complete(bool(ok))

        created = []
        editing = dialog.is_editing and dialog.connection is not None
        # A hydrated plugin editor points ``dialog.connection`` at a daemon
        # DTO adapter; the sidebar keys its rows by the live record, so
        # prefer that when the editor stashed it.
        old_connection = (
            (getattr(dialog, '_plugin_source_connection', None) or dialog.connection)
            if editing else None
        )
        nickname = connection_data.get('nickname') or (
            old_connection.nickname if old_connection is not None else None
        )
        services = self.plugin_connection_services

        def _persist():
            if editing:
                saved = services.update_connection(old_connection, connection_data)
            else:
                saved = services.add_connection_from_data(connection_data)
            if not saved:
                return False, True
            if not editing:
                created.append(saved)
            # Meta goes in before rows re-read tags. The ID is immutable, so
            # there is no group/metadata migration to follow.
            return True, self._apply_saved_connection_meta(
                nickname, pending_meta
            )

        def _saved(outcome):
            ok, meta_ok = outcome
            if not ok:
                logger.error("Failed to %s plugin connection",
                             "update" if editing else "save")
                _done(False)
                return
            if editing:
                try:
                    object.__setattr__(
                        old_connection,
                        "tags",
                        effective_tags(
                            self.connection_manager.get_metadata(nickname).get("tags", []),
                            getattr(old_connection, "protocol", None),
                        ),
                    )
                except Exception:
                    pass
                rows = self._rows_for_connection(old_connection)
                if rows:
                    for row in rows:
                        row.update_display()
                else:
                    self.rebuild_connection_list()
                logger.info(f"Updated plugin connection: {old_connection.nickname}")
            else:
                self.rebuild_connection_list()
                logger.info(f"Created new plugin connection: {nickname}")
            if not meta_ok:
                # As for an SSH save: the dialog stays open and says so, and
                # nothing is launched with the old pre-connection settings.
                if created:
                    from .connection_dialog import _editor_details_to_connection
                    dialog.adopt_created_connection(
                        _editor_details_to_connection(created[0])
                    )
                if callable(complete):
                    complete(False, None, _(
                        "Saved, but tags/Wake-on-LAN settings could not be stored."
                    ))
                return
            _done(True)

        def _failed(error):
            logger.error("Failed to save plugin connection: %s", error)
            _done(False)
            self._error_dialog(_("Failed to save connection"), str(error))

        bridge = getattr(self, 'client_bridge', None)
        if bridge is None:
            try:
                outcome = _persist()
            except Exception as error:
                _failed(error)
                return
            _saved(outcome)
            return
        try:
            bridge.submit(_persist, on_success=_saved, on_error=_failed)
        except RuntimeError as error:
            _failed(error)

    def _daemon_ready(self) -> bool:
        """Return whether typed daemon transport is currently usable.

        This is a readiness check, never a backend-selection switch. SSH
        persistence and remote operations remain daemon-owned when it returns
        false; callers must report unavailable/recovery instead of choosing a
        local implementation.
        """
        return self.client is not None and self.client_bridge is not None

    @staticmethod
    def _normalise_daemon_editor_value(value):
        if isinstance(value, (list, tuple)):
            return tuple(
                MainWindow._normalise_daemon_editor_value(item)
                for item in value
            )
        if isinstance(value, dict):
            return tuple(
                sorted(
                    (
                        str(key),
                        MainWindow._normalise_daemon_editor_value(item),
                    )
                    for key, item in value.items()
                )
            )
        return value

    def prepare_connection_save_for_client(self, dialog, connection_data):
        """Reject daemon edits the v1 secret-free write DTO cannot represent."""

        if connection_data.get('protocol', 'ssh') != 'ssh':
            # Plugins remain owned by their local persistence backend even
            # while SSH connections are routed through the daemon.
            return None

        # An unchanged pre-filled password must never enter the mutation
        # request or trigger local secret storage after a daemon write.
        connection_data['password'] = ''

        return None

    def _save_connection_via_client(
        self,
        dialog,
        connection_data,
        complete_save,
        pending_meta=None,
    ) -> None:
        from .api import SshPilotError
        from .api.models.connections import ConnectionMutationResult

        bridge = self.client_bridge
        if bridge is None:
            complete_save(False)
            return

        # A later metadata/secret stage may be retried after the config
        # mutation has committed.  Keep the authoritative mutation result on
        # the dialog so retry never repeats create/update/rename/split.
        resumable = bool(getattr(dialog, '_resumable_save_active', False))
        checkpoint = (getattr(dialog, '_daemon_save_checkpoint', None)
                      if resumable else None)
        config_fingerprint = self._normalise_daemon_editor_value({
            key: value for key, value in connection_data.items()
            if not key.startswith('__')
        })
        metadata_fingerprint = self._normalise_daemon_editor_value(pending_meta or {})
        if checkpoint is not None and getattr(
            dialog, '_daemon_config_fingerprint', None
        ) != config_fingerprint:
            checkpoint = None
            for name in ('_daemon_metadata_saved',
                         '_daemon_metadata_fingerprint'):
                try:
                    delattr(dialog, name)
                except AttributeError:
                    pass

        # Daemon edits may never save against a pending/failed snapshot: the
        # dialog disables Save in that state, but the signal path (accelerator,
        # programmatic) is gated here too.
        is_daemon_editor = getattr(dialog, 'is_daemon_editor', None)
        if (
            callable(is_daemon_editor)
            and is_daemon_editor()
            and not getattr(dialog, '_daemon_editor_loaded', False)
        ):
            complete_save(False)
            return

        delta_available = '__changed_fields' in connection_data
        changed_fields = set(connection_data.pop('__changed_fields', ()) or ())
        # Sticky per save operation: a resumed/retried partial save must keep
        # the origin of the first attempt — the config commit flips
        # dialog.is_editing to True, so a retried create would otherwise look
        # like an edit and surface the reconnect offer for a new connection.
        was_editing = getattr(dialog, '_save_started_as_edit', None)
        if was_editing is None:
            was_editing = bool(getattr(dialog, 'is_editing', False))
            dialog._save_started_as_edit = was_editing

        from . import connection_save_request as save_request

        def _build_config_patch():
            return save_request.config_patch(connection_data, changed_fields)

        try:
            if dialog.is_editing:
                connection_id = getattr(dialog, '_saved_connection_id', None)
                if not connection_id:
                    connection_id = connection_id_for(dialog.connection)
                if delta_available and not changed_fields:
                    # Nothing in the config changed.  A password/passphrase or
                    # metadata-only save still needs an authoritative
                    # connection_id, so feed a synthetic result through the
                    # normal success pipeline.  This persists metadata without
                    # submitting an empty connection update.
                    unchanged_result = ConnectionMutationResult(
                        connection_id=str(connection_id),
                        nickname=(connection_data.get('nickname')
                                  or getattr(dialog.connection, 'nickname', '')
                                  or str(connection_id)),
                        generation=int(getattr(dialog, '_daemon_generation', None) or 0),
                        changed=False,
                        changed_fields=(),
                    )
                    if checkpoint is None:
                        checkpoint = unchanged_result
                else:
                    config_patch = _build_config_patch()

                    # The editor generation is always the daemon snapshot loaded
                    # when the dialog opened. There is no local generation source.
                    current_generation = getattr(dialog, '_daemon_generation', None)

                    # Pop split params — they drive a dedicated RPC, not
                    # the normal update_connection path.
                    split_from_group = connection_data.pop('__split_from_group', None)
                    split_source = connection_data.pop('__split_source', None)
                    split_original = connection_data.pop('__split_original_nickname', None)
                    # The editor's word that this save is for every host of a
                    # Host line the connection shares.
                    shared_block = bool(connection_data.pop('__shared_block', False))

                    if split_from_group:
                        from .api.models.connections import SplitConnectionRequest
                        split_req = SplitConnectionRequest(
                            connection_id=connection_id,
                            original_host_token=split_original or connection_data.get('nickname', ''),
                            source_config_path=split_source or '',
                            nickname=connection_data.get('nickname'),
                            hostname=connection_data.get('hostname'),
                            username=connection_data.get('username'),
                            port=connection_data.get('port'),
                            config_patch=config_patch,
                            expected_generation=current_generation,
                        )
                        operation = lambda: self.client.split_connection(split_req)
                    else:
                        request = save_request.update_request(
                            connection_data,
                            delta_available=delta_available,
                            changed_fields=changed_fields,
                            expected_generation=current_generation,
                            shared_block=shared_block,
                        )
                        operation = lambda: self.client.update_connection(
                            connection_id,
                            request,
                        )
            else:
                config_patch = _build_config_patch()
                request = save_request.create_request(connection_data)
                operation = lambda: self.client.create_connection(request)
        except (ValueError, TypeError) as build_err:
            logger.error(
                "Failed to build connection request: %s",
                build_err,
                exc_info=True,
            )
            complete_save(False)
            return

        # Login profile link chosen in the dialog: (mode, profile_id), where
        # mode None means "custom" (unlink). Unlinking runs before the config
        # write so edited auth fields are never mistaken for drift; linking
        # runs after it commits so the profile renders onto the saved block,
        # and so does unlinking when there is no config write.
        profile_change = getattr(dialog, '_login_profile_change', None)
        if (
            profile_change is not None
            and profile_change[0] is None
            and was_editing
            and checkpoint is None
            and not getattr(dialog, '_login_profile_applied', False)
        ):
            from .api.models.login_profiles import AssignLoginProfileRequest

            unlink_id = str(getattr(getattr(dialog, 'connection', None), 'nickname', '') or '')
            config_operation = operation

            def operation():
                if unlink_id:
                    self.client.assign_login_profile(
                        AssignLoginProfileRequest((unlink_id,), None, None)
                    )
                dialog._login_profile_applied = True
                try:
                    return config_operation()
                except Exception:
                    # Nothing was saved, so the profile stays too.
                    saved_link = getattr(dialog, 'saved_login_profile_link', None)
                    previous = saved_link() if callable(saved_link) else None
                    if unlink_id and previous is not None:
                        try:
                            self.client.assign_login_profile(
                                AssignLoginProfileRequest((unlink_id,), *previous)
                            )
                            dialog._login_profile_applied = False
                        except Exception as error:
                            logger.warning(
                                "Restoring the login profile link failed type=%s",
                                type(error).__name__,
                            )
                    raise

        def _success(_details):
            if self._is_quitting:
                complete_save(False, None)
                return
            
            try:
                new_conn_id = _details.connection_id
                new_generation = _details.generation
            except AttributeError:
                logger.error("Daemon mutation succeeded but returned invalid details")
                complete_save(False, None)
                return

            # The config mutation is committed. Transition immediately, before
            # metadata/secrets can fail, so every retry addresses the returned
            # identity and generation and can never repeat create/split.
            dialog.is_editing = True
            dialog._saved_connection_id = new_conn_id
            dialog._daemon_generation = int(new_generation)
            dialog._config_stage_complete = True
            dialog._save_mutation_result = _details
            dialog._daemon_save_checkpoint = _details
            dialog._daemon_config_fingerprint = config_fingerprint
            dialog.force_split_from_group = False

            def _finish_save_flow(meta_error=None):
                complete_save(True, _details, meta_error=meta_error)
                try:
                    is_daemon_editor = getattr(dialog, 'is_daemon_editor', None)
                    if callable(is_daemon_editor) and is_daemon_editor():
                        dialog._daemon_generation = int(new_generation)
                except Exception:
                    pass
                if was_editing:
                    try:
                        new_connection = self._rebind_terminals_after_save(
                            dialog,
                            new_conn_id,
                            connection_data.get('nickname'),
                        )
                        self._offer_reconnect_after_edit_save(
                            dialog, new_connection
                        )
                    except Exception:
                        pass
                
                try:
                    self.connection_manager.refresh()
                    self.rebuild_connection_list()
                except Exception as error:
                    logger.warning(
                        "Post-mutation connection refresh failed type=%s",
                        type(error).__name__,
                    )

            finish_config_flow = _finish_save_flow

            def _finish_save_flow(meta_error=None):
                change = getattr(dialog, '_login_profile_change', None)
                if (
                    change is None
                    or getattr(dialog, '_login_profile_applied', False)
                ):
                    finish_config_flow(meta_error)
                    return
                from .api.models.login_profiles import AssignLoginProfileRequest

                mode, profile_id = change

                def _applied(_result):
                    dialog._login_profile_applied = True
                    finish_config_flow(meta_error)

                def _not_applied(error):
                    logger.warning(
                        "Applying the login profile failed type=%s",
                        type(error).__name__,
                    )
                    finish_config_flow(
                        meta_error
                        or _("Saved, but the login profile could not be applied.")
                    )

                try:
                    bridge.submit(
                        lambda: self.client.assign_login_profile(
                            AssignLoginProfileRequest((new_conn_id,), mode, profile_id)
                        ),
                        on_success=_applied,
                        on_error=_not_applied,
                    )
                except RuntimeError as error:
                    _not_applied(error)

            pending_meta_local = pending_meta or {}
            metadata_saved = getattr(dialog, '_daemon_metadata_saved', False)
            if metadata_saved and getattr(
                dialog, '_daemon_metadata_fingerprint', None
            ) == metadata_fingerprint:
                _finish_save_flow()
                return
            if pending_meta_local and new_conn_id:
                def _meta_success(result):
                    if result is not True:
                        _meta_failure(RuntimeError(
                            "Metadata persistence returned false"
                        ))
                        return
                    dialog._daemon_metadata_saved = True
                    dialog._daemon_metadata_fingerprint = metadata_fingerprint
                    _finish_save_flow()
                def _meta_failure(error):
                    logger.debug("Metadata update via daemon RPC failed: %s", error)
                    complete_save(
                        False, _details,
                        meta_error=_("Saved, but tags/Wake-on-LAN settings could not be stored."),
                    )
                try:
                    bridge.submit(
                        lambda: self.client.update_connection_metadata(new_conn_id, pending_meta_local),
                        on_success=_meta_success,
                        on_error=_meta_failure,
                    )
                    return
                except RuntimeError:
                    complete_save(False, _details, meta_error=_("Saved, but tags/Wake-on-LAN settings could not be stored."))
                    return
                    
            _finish_save_flow()

        def _failure(error):
            if isinstance(error, SshPilotError):
                logger.warning(
                    "Daemon connection mutation failed code=%s retryable=%s message=%s",
                    error.code.value,
                    error.retryable,
                    error.message,
                )
            else:
                logger.error(
                    "Daemon connection mutation failed type=%s",
                    type(error).__name__,
                    exc_info=error,
                )
            from .gtk.ssh_config_access_messages import (
                is_read_only_error,
                read_only_body,
            )
            if is_read_only_error(error):
                # The file turned read-only after the editor opened (or the
                # daemon's access check disagreed): say why, not "failed".
                complete_save(
                    False,
                    None,
                    meta_error=read_only_body(
                        bool(getattr(self, '_ssh_config_unavailable', None))
                    ),
                )
                return
            # A refusal the daemon named: say which, not "could not be saved".
            from .gtk.connection_save_messages import save_failure_text
            reason = save_failure_text(error)
            if reason:
                complete_save(False, None, meta_error=reason)
                return
            complete_save(False)

        if checkpoint is not None:
            _success(checkpoint)
            return

        def _checkpoint_success(details):
            _success(details)

        try:
            bridge.submit(
                operation,
                on_success=_checkpoint_success,
                on_error=_failure,
            )
        except RuntimeError:
            complete_save(False)

    def _rebind_terminals_after_save(
        self,
        dialog,
        connection_id,
        nickname,
    ) -> Optional["ConnectionSummary"]:
        """Refresh the presentation store and atomically re-key every terminal
        that was opened with the pre-save snapshot to the authoritative
        post-save ConnectionSummary.

        Connection ids are nickname-derived, so after a rename the daemon only
        knows the new alias while ``terminal.connection`` still carries the old
        one.  Re-keying the terminal state (``terminal.connection`` and the
        ``active_terminals`` / ``terminal_to_connection`` /
        ``connection_to_terminals`` maps) at save time keeps every later use of
        the terminal — reconnection, tab focus, sidebar status — on the exact
        identity the daemon holds, instead of stashing one post-save id.

        Returns the authoritative post-save ConnectionSummary, or None when it
        cannot be resolved (in which case terminal state is left untouched and
        the caller offers no reconnection).
        """
        try:
            self.connection_manager.refresh()
        except Exception as error:
            logger.warning(
                "Post-save connection refresh failed type=%s",
                type(error).__name__,
            )
            return None
        saved_id = str(connection_id) if connection_id else ''
        if not saved_id:
            return None
        try:
            new_connection = self.connection_manager.get_connection_by_id(saved_id)
        except Exception:
            new_connection = None
        if new_connection is None:
            logger.warning(
                "Cannot resolve authoritative post-save connection %r", saved_id
            )
            return None

        def _identity_ids(connection):
            return {
                str(value)
                for value in (
                    getattr(connection, 'id', None),
                    getattr(connection, 'connection_id', None),
                    getattr(connection, 'uuid', None),
                )
                if value is not None
            }

        original = getattr(dialog, 'connection', None)
        original_ids = _identity_ids(original) if original is not None else set()
        original_nickname = (
            str(getattr(original, 'nickname', '') or '')
            if original is not None else ''
        )
        if not (original_ids or original_nickname):
            original_ids = {saved_id}
            original_nickname = str(nickname or '')

        def _matches_original(candidate):
            if candidate is None:
                return False
            if original is not None and candidate is original:
                return True
            candidate_ids = _identity_ids(candidate)
            if original_ids and candidate_ids & original_ids:
                return True
            if original_nickname and (
                str(getattr(candidate, 'nickname', '') or '') == original_nickname
            ):
                return True
            return False

        targets = []
        seen = set()
        for old_key, terminals in tuple(self.connection_to_terminals.items()):
            if not _matches_original(old_key):
                continue
            for terminal in terminals:
                if id(terminal) not in seen:
                    targets.append((terminal, old_key))
                    seen.add(id(terminal))
        for old_key, terminal in tuple(self.active_terminals.items()):
            if _matches_original(old_key) and id(terminal) not in seen:
                targets.append((terminal, old_key))
                seen.add(id(terminal))
        for terminal, old_key in tuple(self.terminal_to_connection.items()):
            if _matches_original(old_key) and id(terminal) not in seen:
                targets.append((terminal, old_key))
                seen.add(id(terminal))

        for terminal, old_key in targets:
            self._rekey_terminal(terminal, old_key, new_connection)

        return new_connection

    def _on_connection_dialog_save_finished(self, dialog) -> None:
        """Select the saved connection; open it after Save and Connect.

        Deferred to idle: the dialog reports success from inside the save
        flow, before the window has rebuilt the connection list.
        """
        connection_id = getattr(dialog, '_saved_connection_id', None)
        connect = bool(getattr(dialog, 'connect_after_save', False))
        if not connection_id:
            return
        GLib.idle_add(
            self._after_connection_dialog_save, str(connection_id), connect,
            getattr(dialog, 'unsaved_source', None),
        )

    def _saved_connection_for_id(self, connection_id):
        """The saved connection ``connection_id``, as the sidebar holds it.

        Open terminals are not consulted: an unsaved session can carry the
        same nickname and still point at another host.
        """
        for connection in list(getattr(self, 'connection_rows', {}) or {}):
            if connection_id in {
                str(getattr(connection, 'id', '') or ''),
                str(getattr(connection, 'nickname', '') or ''),
            }:
                return connection
        try:
            found = self.connection_manager.get_connection_by_id(connection_id)
            if found is None:
                # Just created, and the daemon's event is still on its way.
                self.connection_manager.refresh()
                found = self.connection_manager.get_connection_by_id(connection_id)
                if found is not None:
                    self.rebuild_connection_list()
            return found
        except Exception:
            logger.debug("Could not look up the saved connection", exc_info=True)
            return None

    def _open_terminal_for_saved(self, connection, unsaved_source=None):
        """``(terminal, its key)`` to reuse for a just-saved connection.

        That is the connection's own terminal, whatever record it was opened
        with, or the unsaved session the connection was saved from.
        """
        saved_id = str(connection_id_for(connection))

        def _belongs(key):
            if unsaved_source is not None and key is unsaved_source:
                return True
            if getattr(key, 'is_local_shell', False):
                return False
            try:
                return str(connection_id_for(key)) == saved_id
            except Exception:
                return False

        for key, terminal in tuple(self.active_terminals.items()):
            if _belongs(key):
                return terminal, key
        for key, terminals in tuple(self.connection_to_terminals.items()):
            if terminals and _belongs(key):
                return terminals[-1], key
        return None, None

    def _after_connection_dialog_save(self, connection_id, connect,
                                      unsaved_source=None) -> bool:
        if self._is_quitting:
            return False
        connection = self._saved_connection_for_id(connection_id)
        if connection is None:
            return False
        if not connect:
            self._select_opened_connection(connection, focus=True)
            return False
        terminal, key = self._open_terminal_for_saved(connection, unsaved_source)
        if terminal is not None:
            # Reconnecting goes by the terminal's connection, so it must be
            # the saved one before anything is launched.
            self._rekey_terminal(terminal, key, connection)
            self.active_terminals[connection] = terminal
            # The tab shows the saved name.
            self.terminal_manager.on_terminal_title_changed(terminal, "")
        if str(getattr(connection, 'protocol', '') or '') == 'rdp':
            self._select_opened_connection(connection)
            self.terminal_manager.reopen_rdp(connection)
        elif terminal is not None:
            self._select_opened_connection(connection)
            self.terminal_manager.reconnect_now(connection)
        else:
            self._cycle_connection_tabs_or_open(connection)
        return False

    def _rekey_terminal(self, terminal, old_key, connection) -> None:
        """Make ``terminal``, filed under ``old_key``, belong to ``connection``."""
        try:
            terminal.connection = connection
        except Exception:
            pass
        terms = self.connection_to_terminals.get(old_key)
        if terms and terminal in terms:
            terms.remove(terminal)
            if not terms:
                del self.connection_to_terminals[old_key]
        self.connection_to_terminals.setdefault(connection, []).append(terminal)
        self.terminal_to_connection[terminal] = connection
        if self.active_terminals.get(old_key) is terminal:
            del self.active_terminals[old_key]
            self.active_terminals[connection] = terminal

    def _offer_reconnect_after_edit_save(self, dialog, connection) -> None:
        """Offer to reconnect an active terminal after a successful edit save.

        ``connection`` is the authoritative post-save ConnectionSummary: the
        save flow resolved it from the refreshed presentation store and
        atomically re-keyed every terminal opened with the pre-save snapshot to
        it, so reconnecting reopens the session under exactly the alias the
        daemon holds.  The daemon save path emits ``connection-updated`` to
        every open terminal (which logs "waiting for user confirmation to
        reconnect") but, unlike the local save path, never surfaces a prompt —
        present the same reconnect confirmation here.

        Idempotent per save operation: a resumed or retried partial save that
        completes the same user Save never offers the prompt a second time.
        """
        if self._is_quitting:
            return
        status_bar = getattr(self, 'host_status_bar', None)
        if status_bar is not None:
            status_bar.connection_edited(connection)
        if getattr(dialog, '_reconnect_prompt_offered', False):
            return
        if connection is None or connection not in self.active_terminals:
            return
        # Save and Connect reconnects without asking, once the save is done.
        if getattr(dialog, 'connect_after_save', False):
            return
        dialog._reconnect_prompt_offered = True
        self.terminal_manager.prompt_reconnect(connection)

    def on_connection_saved(self, dialog, connection_data, pending_meta=None,
                            secret_plan=None, save_completion=None):
        """Handle connection saved from dialog"""
        claim = getattr(save_completion, 'claim', None)
        if callable(claim):
            claim()
        # Compatibility for third-party/plugin emitters using the pre-v2
        # one-object signal.  Values are removed before any persistence call.
        if save_completion is None:
            save_completion = connection_data.pop('__save_completion', None)
        if pending_meta is None:
            pending_meta = connection_data.pop('__meta', None)
        # The signal contract keeps these objects separate by construction.
        # Assert at the persistence boundary as defence in depth.
        if '__secret_plan' in connection_data:
            logger.error("Rejected connection payload containing a secret plan")
            if callable(save_completion):
                save_completion(False)
            return

        def _complete_save(ok, result=None, meta_error=None):
            if callable(save_completion):
                try:
                    save_completion(bool(ok), result, meta_error)
                except TypeError:
                    # Compatibility only for legacy third-party signal handlers;
                    # ConnectionDialog.SaveRequest has one fixed signature.
                    try:
                        save_completion(bool(ok), result)
                    except TypeError:
                        save_completion(bool(ok))
            if ok:
                self._apply_dialog_group_change(dialog, connection_data)
            has_secret_work = bool(
                secret_plan and (
                    secret_plan.get('password_changed')
                    or secret_plan.get('passphrase_operations')
                )
            )
            if ok and not meta_error and not has_secret_work:
                for name in ('_daemon_save_checkpoint', '_daemon_metadata_saved',
                             '_daemon_config_fingerprint',
                             '_daemon_metadata_fingerprint',
                             '_resumable_save_active',
                             '_reconnect_prompt_offered',
                             '_save_started_as_edit'):
                    try:
                        delattr(dialog, name)
                    except AttributeError:
                        pass

        try:
            if connection_data.get('protocol', 'ssh') != 'ssh':
                self._on_plugin_connection_saved(
                    dialog, connection_data, _complete_save, pending_meta)
                return
            dialog._resumable_save_active = True
            self._save_connection_via_client(
                dialog,
                connection_data,
                _complete_save,
                pending_meta=pending_meta,
            )
            return

        except Exception as e:
            logger.error(f"Failed to save connection: {e}")
            _complete_save(False)
            self._error_dialog(_("Failed to save connection"), str(e))

    def _apply_dialog_group_change(self, dialog, connection_data):
        """Move a just-saved connection into the group picked in the dialog."""
        get_change = getattr(dialog, 'get_group_change', None)
        target = get_change() if callable(get_change) else None
        nickname = (connection_data.get('nickname') or '').strip()
        if target is None or not nickname:
            return
        # A resumed save completes again; move only once.
        dialog._initial_group_id = target
        self.move_connection_to_group(nickname, target or None)

    def _rebuild_connections_list(self):
        """Rebuild the sidebar connections list from manager state, avoiding duplicates."""
        try:
            self.rebuild_connection_list()
        except Exception:
            pass
