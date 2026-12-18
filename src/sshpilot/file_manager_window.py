"""In-app two-pane SFTP file manager window.

This module provides a libadwaita based window that mimics a traditional
file manager experience while running entirely inside sshPilot.  It exposes
two panes that can each browse an independent remote path.  All filesystem
operations are executed on background worker threads to keep the UI
responsive and results are marshalled back to the main GTK loop using
``GLib.idle_add``.  The implementation intentionally favours clarity over raw
performance – the goal is to provide a dependable fallback for situations
where a native GVFS/GIO based file manager is not available (e.g. Flatpak
deployments).

The window follows the GNOME HIG by composing libadwaita widgets such as
``Adw.ToolbarView`` and ``Adw.HeaderBar``.  Each pane exposes both list and
grid representations of directory contents, navigation controls, progress
indicators and toast based feedback.
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import posixpath
import shutil
import threading
import time
import types
import weakref
from concurrent.futures import Future, CancelledError
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from gettext import gettext as _, ngettext


from gi.repository import Adw, Gio, GLib, GObject, Gdk, Gtk, Pango

# Try to import GtkSourceView for syntax highlighting.
# Probe a type so a missing shared library (incomplete bundle) disables GtkSource
# instead of failing later with a cryptic GI error.
try:
    import gi
    gi.require_version('GtkSource', '5')
    from gi.repository import GtkSource
    _gtksource_probe = GtkSource.View  # noqa: F841 — force shared-library load
    _HAS_GTKSOURCE = True
except Exception:  # noqa: BLE001 — ImportError/ValueError/GError/TypeError
    _HAS_GTKSOURCE = False
    GtkSource = None

from .platform.fs import rename_local_file
from .platform_utils import is_flatpak
from .text_editor import RemoteFileEditorWindow
from .file_manager import (
    create_file_manager_backend,
    FileEntry,
    opens_as_folder,
    FilePane,
    SFTPProgressDialog,
    TransferCancelledException,
    _HAS_ALERT_DIALOG,
    _load_first_doc_path,
    _load_grant_for_host,
    _sandbox_path_for_host,
    _is_reachable_local_path,
    safe_display_text,
)
from .file_manager.folder_watch import FolderWatch
from .file_manager.format_utils import filename_extension_offset
from .api.errors import SshPilotError
from .api.models.transfers import TransferDirection
from .file_manager.transfer_progress import (
    aggregate_batch_bytes,
    progress_key_for_future,
)
from .gtk.sftp_error_messages import format_direct_sftp_error
from .gtk.transfer_error_messages import format_transfer_start_error
from .api.connection_identity import file_manager_connection_id

import logging


logger = logging.getLogger(__name__)


def rebind_file_manager_windows(client: Any, bridge: Any = None) -> None:
    """Move every open file manager to a replacement daemon client.

    Called by the main window after a lost daemon transport is replaced, so
    open panes and the editors they launched keep working instead of failing
    every request with "The daemon transport is closed".
    """
    for window in list(_file_manager_windows_registry):
        rebind = getattr(window, "rebind_daemon_client", None)
        if not callable(rebind):
            continue
        try:
            rebind(client, bridge)
        except Exception:
            logger.warning("Failed to move a file manager to the new daemon client", exc_info=True)


def _sftp_session_ready(manager) -> bool:
    """True when *manager* has a usable remote SFTP session.

    ``DaemonSftpManager._client`` is the daemon IPC connection and stays set
    after the SFTP service fails. Probe ``is_connected()`` / ``_sftp`` instead.
    """
    if manager is None:
        return False
    is_connected = getattr(manager, "is_connected", None)
    if callable(is_connected):
        try:
            return bool(is_connected())
        except Exception:
            return False
    return getattr(manager, "_sftp", None) is not None


# Set once the user agreed to cancel running transfers to quit, so the file
# manager windows closing as part of that quit do not ask again.
_quit_confirmed = False

# How long a closing file manager waits for cancelled transfers to wind down
# (the daemon removes their partial files) before it closes the connection.
_TRANSFER_DRAIN_SECONDS = 30.0


def running_transfer_count_everywhere() -> int:
    """Transfers running in every open file manager (tabs and windows)."""
    total = 0
    for window in list(_file_manager_windows_registry):
        if getattr(window, "_is_disposed", False):
            continue
        count = getattr(window, "running_transfer_count", None)
        if callable(count):
            try:
                total += count()
            except Exception:
                continue
    return total


def set_quit_confirmed(confirmed: bool = True) -> None:
    global _quit_confirmed
    _quit_confirmed = bool(confirmed)


def confirm_cancel_transfers(
    parent, count: int, *, quitting: bool = False,
    on_confirm: Callable[[], None], on_keep: Optional[Callable[[], None]] = None,
) -> None:
    """Ask before closing (or quitting) cancels running transfers.

    Cancelling is what keeps the server clean: closed mid-transfer, the
    connection used to go away under the transfer and left its partial file
    on the server.
    """
    if quitting:
        heading = _("Quit and Cancel Transfers?")
        body = ngettext(
            "{count} file transfer is still running. Quitting cancels it.",
            "{count} file transfers are still running. Quitting cancels them.",
            count,
        ).format(count=count)
        confirm_label = _("Cancel Transfers and Quit")
    else:
        heading = _("Close and Cancel Transfers?")
        body = ngettext(
            "{count} file transfer is still running in this file manager. Closing it cancels the transfer.",
            "{count} file transfers are still running in this file manager. Closing it cancels them.",
            count,
        ).format(count=count)
        confirm_label = _("Cancel Transfers and Close")
    dialog = Adw.AlertDialog.new(heading, body)
    dialog.add_response("keep", _("Keep Transferring"))
    dialog.add_response("cancel-transfers", confirm_label)
    dialog.set_response_appearance("cancel-transfers", Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.set_default_response("keep")
    dialog.set_close_response("keep")

    def _on_response(_dialog, response: str) -> None:
        # Act once the dialog is gone: a window does not close while one of
        # its own dialogs is still up (the detached and standalone file
        # manager windows close themselves from here).
        callback = on_confirm if response == "cancel-transfers" else on_keep
        if callback is not None:
            GLib.idle_add(lambda: (callback(), False)[1])

    dialog.connect("response", _on_response)
    dialog.present(parent)


class _ProgressRun:
    """One copy, move or delete run and its dialog (see _show_progress_dialog).

    Each run keeps its own futures, byte counts and progress listeners, so a
    newer run taking the window's dialog slot neither freezes an older one's
    progress nor decides its outcome. A run ends once every future it
    registered has been settled on the main loop, not merely when they are
    done: each settle records the file it finished, and deciding earlier
    could report success before a later failure was counted.
    """

    def __init__(self, dialog, manager) -> None:
        self.dialog = dialog
        self.manager = manager
        self.handler_ids: list = []
        self.futures: list = []
        self.settled: set = set()
        self.cancelled = 0
        self.future_to_filename: dict = {}
        self.batch_expected: Dict[str, Optional[int]] = {}
        self.batch_active_bytes: Dict[str, Tuple[int, int]] = {}
        self.batch_settled_bytes: Dict[str, Tuple[int, int]] = {}
        self.batch_file_meta: Dict[str, Tuple[str, Optional[str], Optional[str]]] = {}
        self.batch_focused_key: Optional[str] = None

    def running(self) -> bool:
        return len(self.settled) < len(self.futures)

    def disconnect(self) -> None:
        for handler_id in self.handler_ids:
            try:
                self.manager.disconnect(handler_id)
            except (TypeError, RuntimeError, AttributeError):
                pass
        self.handler_ids = []


# Global registry to track live file manager windows. Used to ensure
# managers are cleaned up even if the application does not hold references.
_file_manager_windows_registry: weakref.WeakSet = weakref.WeakSet()


@Gtk.Template(resource_path="/io/github/mfat/sshpilot/ui/file_manager_window.ui")
class FileManagerWindow(Adw.Window):
    """Top-level window hosting two :class:`FilePane` instances."""

    __gtype_name__ = "SshPilotFileManagerWindow"

    toolbar_view = Gtk.Template.Child()
    toast_overlay = Gtk.Template.Child()
    panes = Gtk.Template.Child()

    def __init__(
        self,
        application: Adw.Application,
        *,
        host: str,
        username: str,
        port: int = 22,
        initial_path: str = "~",
        nickname: Optional[str] = None,
        connection: Any = None,
        connection_manager: Any = None,
        ssh_config: Optional[Dict[str, Any]] = None,
        daemon_client: Any = None,
        bridge: Any = None,
        connection_id: Any = None,
        config: Any = None,
    ) -> None:
        super().__init__(application=application, title="")
        # Register this window in the global registry for cleanup
        _file_manager_windows_registry.add(self)
        self._host = host
        self._username = username
        self._port = port or 22
        self._nickname = nickname
        self._connection = connection
        self._connection_manager = connection_manager
        self._ssh_config = dict(ssh_config) if ssh_config else None
        self._daemon_client = daemon_client
        self._bridge = bridge
        self._connection_id = connection_id
        self.config = config
        # Set default and minimum sizes following GNOME HIG
        self.set_default_size(1000, 640)
        # Set minimum size to ensure usability (GNOME HIG recommends minimum 360px width)
        self.set_size_request(600, 400)
        # Ensure window is resizable (this is the default, but being explicit)
        self.set_resizable(True)
        # Ensure window decorations are shown (minimize, maximize, close buttons)
        self.set_decorated(True)
        
        # Progress state
        self._current_future: Optional[Future] = None

        # Auth recovery: stale saved passwords are autofilled once by askpass
        # (NumberOfPasswordPrompts=1). Offer a retype dialog a few times.
        self._password_dialog_shown = False
        self._password_retry_count = 0
        self._max_password_retries = 3
        self._is_disposed: bool = False
        self._manager = None
        self._manager_signal_handlers: list = []
        # The left pane shows this computer unless a server is picked for it;
        # then it has its own backend, connected like the right pane's.
        self._left_manager = None
        self._left_manager_signal_handlers: list = []
        self._left_connection = None
        self._left_connection_error_reported = False

        # Use ToolbarView like other Adw.Window instances
        # Container skeleton (ToolbarView/ToastOverlay/Paned) lives in the
        # template; alias the template children to the names the class uses.
        toolbar_view = self._toolbar_view = self.toolbar_view
        self._embedded_parent: Optional[Gtk.Widget] = None
        
        # Create header bar with window controls
        header_bar = Adw.HeaderBar()
        self._header_bar = header_bar
        title_parts = []
        if nickname and nickname.strip():
            title_parts.append(str(nickname).strip())
        base_identity = f"{username}@{host}"
        if not title_parts or title_parts[0] != base_identity:
            title_parts.append(base_identity)
        header_bar.set_title_widget(Gtk.Label(label=" ".join(title_parts)))
        # The window title too: taskbars and window switchers read that, not
        # the header label, and showed an empty entry.
        self.set_title(" ".join(title_parts))
        # Enable window controls (minimize, maximize, close) following GNOME HIG
        header_bar.set_show_start_title_buttons(True)
        header_bar.set_show_end_title_buttons(True)
        
        # Toast overlay lives in the template.
        self._toast_overlay = self.toast_overlay
        # Batch-transfer dialogs, one per upload/download selection; several
        # can run at once. _progress_dialog is the newest of them.
        self._transfer_dialogs: List[SFTPProgressDialog] = []
        self._progress_dialog: Optional[SFTPProgressDialog] = None
        # The dialog the multi-future path (copy/move/delete) aggregates into.
        self._aggregate_dialog: Optional[SFTPProgressDialog] = None
        self._connection_error_reported = False

        # Apply custom styling to toasts
        css_provider = Gtk.CssProvider()
        toast_css = """
        toast {
            /* Frosted glass effect */
            background-color: alpha(black, 0.6);

            /* Pill shape */
            border-radius: 99px; /* A large value creates the pill shape */

            /* Clean typography */
            color: white;
            font-weight: 500; /* Medium weight for a modern feel */
            font-size: 1.05em;

            /* Subtle details */
            padding: 8px 20px;
            margin: 10px;
            border: 1px solid alpha(white, 0.1);
            box-shadow: 0 5px 15px alpha(black, 0.2);
        }
        
        toast label {
            /* Style toast labels */
            color: white;
            font-weight: 500;
        }
        
        toast button {
            /* Style toast buttons if any */
            color: white;
            background-color: alpha(white, 0.2);
            border: 1px solid alpha(white, 0.3);
            border-radius: 6px;
            padding: 4px 8px;
        }
        
        toast button.circular.flat {
            /* Style close button */
            color: white;
            background-color: alpha(black, 0.6);
            border: 1px solid alpha(white, 0.1);
        }
        
        /* Drop target styling */
        .drop-target-active {
            background-color: alpha(@accent_color, 0.1);
            border: 2px dashed @accent_color;
            border-radius: 8px;
        }
        
        /* Each pane's toolbar and file list share one Adwaita card (see
           FilePane); no forced background/border here so it shows through. */

        /* Pane divider styling */
        paned {
            background-color: @window_bg_color;
        }
        
        paned separator {
            background-color: @borders;
            border: none;
            min-width: 1px;
            min-height: 1px;
        }
        
        paned.horizontal separator {
            min-width: 1px;
        }
        
        paned.vertical separator {
            min-height: 1px;
        }
        
        /* Bottom action bars are framed as Adwaita cards (see FilePane); no
           forced background/border here so the card styling shows through. */
        """
        css_provider.load_from_data(toast_css.encode())
        self._toast_overlay.get_style_context().add_provider(
            css_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
        )
        
        # Apply CSS only to this window, not globally, to avoid affecting sidebar toolbar
        # Use a unique CSS name for the file manager window to scope the styles
        self.add_css_class("filemanagerwindow")
        self.get_style_context().add_provider(
            css_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
        )
        
        toolbar_view.add_top_bar(header_bar)

        # The main content Paned lives in the template (props set there).
        panes = self.panes
        # The framed pane cards make the paned separator line redundant; the
        # separator is painted invisible (fm-panes rule in file_manager.pane)
        # but keeps its size and hit area, so drag-resizing is unaffected.
        panes.add_css_class('fm-panes')
        # Connect to size changes to maintain proportional split
        self.connect("notify::default-width", self._on_window_resize)
        # Also connect to the panes widget size changes
        panes.connect("notify::width-request", self._on_panes_size_changed)
        # Double-clicking the divider evens the two panes out. This hooks the
        # paned's own drag gesture: it claims presses on the handle (so a
        # GestureClick there never sees n_press == 2), it only goes active
        # inside the handle's grab area, which is wider than the painted line,
        # and the second press has to deny it or any pointer jitter drags the
        # divider straight back under the pointer.
        self._separator_last_press_time = 0
        controllers = panes.observe_controllers()
        for index in range(controllers.get_n_items()):
            controller = controllers.get_item(index)
            if type(controller) is Gtk.GestureDrag:
                controller.connect("drag-begin", self._on_panes_separator_drag_begin)
                break


        self._left_pane = FilePane("Local")
        self._right_pane = FilePane("Remote")
        self._left_pane.set_file_manager_window(self)
        self._right_pane.set_file_manager_window(self)
        self._left_pane.set_partner_pane(self._right_pane)
        self._right_pane.set_partner_pane(self._left_pane)
        panes.set_start_child(self._left_pane)
        # Overlay so a host-picker placeholder can cover the remote pane when
        # the window is opened without a server.
        self._right_overlay = Gtk.Overlay()
        self._right_overlay.set_child(self._right_pane)
        # Between the panes: one button sends the left selection across,
        # the other the right one (the same transfer as each pane's bottom
        # bar button).
        self._transfer_arrows = self._build_transfer_arrows()
        right_side = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        right_side.append(self._transfer_arrows)
        self._right_overlay.set_hexpand(True)
        right_side.append(self._right_overlay)
        panes.set_end_child(right_side)
        self._install_remote_host_button()
        self._install_left_location_button()
        self._install_layout_bar()
        self._install_single_pane_shortcut()

        # Seed each pane with the persisted list and grid zoom levels. Each pane
        # tracks its own level from here on (zooming one does not affect the
        # other); the last pane zoomed persists its level so new file manager
        # windows pick up the most recent choice.
        list_level, grid_level = FilePane._load_saved_icon_levels()
        for pane in (self._left_pane, self._right_pane):
            pane.set_icon_levels(list_level, grid_level)

        
        # Store reference to panes for resize handling
        self._panes = panes
        self._last_split_width = 0

        # Connect to size-allocate to maintain proportional split
        self.connect("notify::default-width", self._on_window_resize)

        # Set initial proportional split
        GLib.idle_add(self._set_initial_split_position)

        # Initialize panes: left is LOCAL home, right is REMOTE home (~)
        self._pending_paths: Dict[FilePane, Optional[str]] = {
            self._left_pane: None,
            self._right_pane: initial_path,
        }
        self._pending_highlights: Dict[FilePane, Optional[str]] = {
            self._left_pane: None,
            self._right_pane: None,
        }
        # Track which panes are being refreshed (to show success toast)
        self._refreshing_panes: set = set()
        # Track loading toast timeouts per pane (to cancel them if loading completes quickly)
        self._loading_toast_timeouts: Dict[FilePane, Optional[int]] = {
            self._left_pane: None,
            self._right_pane: None,
        }

        for pane in (self._left_pane, self._right_pane):
            initial_show_hidden = getattr(pane, "_show_hidden", False)
            if hasattr(pane, "set_show_hidden"):
                pane.set_show_hidden(initial_show_hidden, preserve_selection=True)


        self._clipboard_entries: List[FileEntry] = []
        self._clipboard_directory: Optional[str] = None
        self._clipboard_source_pane: Optional[FilePane] = None
        self._clipboard_operation: Optional[str] = None


        # Schedule initial local directory load on the idle loop so widget
        # instantiation in __init__ returns immediately without blocking on disk I/O.
        #
        # Under Flatpak, sandbox ``~`` is not a host grant — loading it after a
        # portal restore (or instead of one) empties the local pane and forces
        # the user to re-grant every time the file manager opens. Resolve the
        # start path once via ``_initial_local_path`` (portal grant or host ``~``).
        def _deferred_load_local():
            if not self._is_local_pane(self._left_pane):
                return False
            try:
                local_path = self._initial_local_path()
                if local_path:
                    self._load_local(local_path)
                    self._left_pane.push_history(local_path)
                elif is_flatpak():
                    logger.info(
                        "No Flatpak folder grant yet; local pane awaits Request Access"
                    )
            except Exception as exc:
                self._left_pane.show_toast(_("Failed to load local home: {error}").format(error=exc))
            return False

        GLib.idle_add(_deferred_load_local, priority=GLib.PRIORITY_LOW)

        # Connect pane signals
        for pane in (self._left_pane, self._right_pane):
            pane.connect("path-changed", self._on_path_changed, pane)
            pane.connect("request-operation", self._on_request_operation, pane)
            pane.connect("directory-shown", self._on_directory_shown, pane)
            pane.set_can_paste(False)

        # Connect close-request and destroy handlers to clean up resources
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

        # No host yet → cover the remote pane with a host picker instead of
        # connecting; picking a server starts the connection.
        self._manager = None
        if self._host:
            self._start_connection()
        else:
            self._show_host_picker_placeholder()

    def _start_connection(self) -> None:
        """Create the SFTP backend for the current host and connect."""
        # A fresh attempt supersedes any load-error state on the remote pane.
        self._right_pane._clear_load_error()
        self._password_dialog_shown = False
        self._password_retry_count = 0
        connection = self._connection
        username = self._username
        host = self._host

        # The daemon owns SSH/SFTP authentication and interaction state.
        # Do not read a password from the projection or a compatibility manager.
        initial_password = None
        daemon_client = self._daemon_client
        bridge = self._bridge
        connection_id = self._connection_id
        if connection_id is None and connection is not None:
            connection_id = file_manager_connection_id(connection)
        self._manager = create_file_manager_backend(
            host,
            username,
            self._port,
            password=initial_password,
            connection=connection,
            connection_manager=self._connection_manager,
            ssh_config=self._ssh_config,
            daemon_client=daemon_client,
            bridge=bridge,
            connection_id=connection_id,
            parent_widget=self,
            config=self.config,
        )

        # Connect signals with error handling & track handlers for disconnect on teardown
        self._manager_signal_handlers = self._connect_backend_signals(self._manager)

        # Show initial progress before connecting
        try:
            self._show_progress(0.1, _("Connecting…"))
        except Exception as exc:
            logger.exception("Error showing progress: %s", exc)

        # Spinner + status in the remote pane while the connection is set up
        try:
            target = (str(self._nickname).strip() if self._nickname else '') or host
            self._right_pane.show_connecting(_("Connecting to {host}…").format(host=target))
        except (AttributeError, RuntimeError, GLib.Error):
            pass

        # The daemon owns the SFTP service and all authentication interaction.
        # Password/MFA prompts are delivered through the daemon interaction UI.
        try:
            self._connect_sftp()
        except Exception as exc:
            logger.exception("Error connecting to server: %s", exc)

    def _connect_backend_signals(self, manager) -> list:
        """Wire a backend's signals to the window; returns the handler ids.

        Both panes' backends share these handlers: each one routes by the
        sender to the pane that backend serves.
        """
        handlers = []
        for signal_name, handler in [
            ("connected", self._on_connected),
            ("connection-error", self._on_connection_error),
            ("progress", self._on_progress),
            ("operation-error", self._on_operation_error),
            ("directory-loaded", self._on_directory_loaded),
            ("directory-counts", self._on_directory_counts),
        ]:
            try:
                handlers.append((signal_name, manager.connect(signal_name, handler)))
            except Exception as exc:
                logger.exception("Failed to connect file-manager signal %s: %s", signal_name, exc)
        return handlers

    # -- the left pane: this computer, or a server of its own ------------

    def _install_left_location_button(self) -> None:
        """Replace the left pane's "Local" title with a picker: this
        computer, or any saved server (#1356)."""
        toolbar = getattr(self._left_pane, "toolbar", None)
        label = getattr(toolbar, "_pane_label", None)
        parent = label.get_parent() if label is not None else None
        if parent is None:
            return
        btn = Gtk.Button()
        btn.add_css_class("flat")
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._left_location_icon = Gtk.Image.new_from_icon_name("computer-symbolic")
        self._left_location_icon.set_pixel_size(16)
        box.append(self._left_location_icon)
        self._left_location_label = Gtk.Label()
        self._left_location_label.set_css_classes(["title"])
        self._left_location_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._left_location_label.set_max_width_chars(14)
        box.append(self._left_location_label)
        self._left_connected_dot = self._new_connected_dot()
        box.append(self._left_connected_dot)
        caret = Gtk.Image.new_from_icon_name("pan-down-symbolic")
        caret.set_pixel_size(12)
        box.append(caret)
        btn.set_child(box)
        btn.connect("clicked", self._on_left_location_clicked)
        label.set_visible(False)
        parent.insert_child_after(btn, label)
        self._left_location_button = btn
        self._update_left_location_button()

    def _update_left_location_button(self) -> None:
        label = getattr(self, "_left_location_label", None)
        if label is None:
            return
        connection = self.__dict__.get("_left_connection")
        if connection is None:
            text = _("This Computer")
            tooltip = _("Choose what this pane shows")
            icon = "computer-symbolic"
        else:
            text = self._connection_display_name(connection)
            tooltip = text
            icon = "folder-remote-symbolic"
        label.set_text(text)
        # Ellipsizing lets a tight toolbar shrink the label to "…"; keep
        # short names whole and cut long ones at the same 10 characters as
        # the right pane's host button.
        label.set_width_chars(min(len(text), 14))
        try:
            self._left_location_button.set_tooltip_text(tooltip)
            self._left_location_icon.set_from_icon_name(icon)
        except AttributeError:
            pass

    # -- connected state: the dot on the location button, the idle bar --

    @staticmethod
    def _new_connected_dot() -> Gtk.Widget:
        dot = Gtk.Box()
        dot.add_css_class("fm-connected-dot")
        dot.set_valign(Gtk.Align.CENTER)
        dot.set_tooltip_text(_("Connected"))
        dot.set_visible(False)
        return dot

    def _mark_pane_connected(self, pane, connected: bool) -> None:
        """Remember whether *pane*'s server is connected: the location
        button shows a dot, the idle bar says who is connected."""
        if pane is None:
            return
        states = self.__dict__.setdefault("_pane_connected", {})
        states[pane] = bool(connected)
        dot = None
        if pane is getattr(self, "_left_pane", None):
            dot = self.__dict__.get("_left_connected_dot")
        elif pane is getattr(self, "_right_pane", None):
            dot = self.__dict__.get("_remote_connected_dot")
        if dot is not None:
            dot.set_visible(bool(connected))
        update = getattr(pane, "_update_status_text", None)
        if callable(update):
            try:
                update()
            except Exception:
                logger.debug("Idle bar update failed", exc_info=True)

    def pane_connection_identity(self, pane) -> Optional[str]:
        """``user@host`` (or the host alone) of the server *pane* is
        connected to, or None for this computer or while not connected."""
        if not self.__dict__.get("_pane_connected", {}).get(pane):
            return None
        from .connection_display import get_connection_host
        if pane is getattr(self, "_left_pane", None):
            connection = self.__dict__.get("_left_connection")
            if connection is None:
                return None
            user = getattr(connection, "username", "") or ""
            host = get_connection_host(connection) or getattr(connection, "host", "") or ""
        else:
            user = getattr(self, "_username", "") or ""
            host = getattr(self, "_host", "") or ""
        if not host:
            return None
        return f"{user}@{host}" if user else host

    @staticmethod
    def _connection_display_name(connection) -> str:
        from .connection_display import get_connection_alias, get_connection_host
        nickname = getattr(connection, "nickname", None)
        if nickname and str(nickname).strip():
            return str(nickname).strip()
        return get_connection_alias(connection) or get_connection_host(connection) or ""

    def _on_left_location_clicked(self, btn) -> None:
        from .host_picker import show_host_picker
        cm = self._connection_manager
        show_host_picker(
            None, btn, self._set_left_remote,
            connections=cm.get_connections() if cm else [],
            include_local_terminal=True,
            on_select_local=self._set_left_local,
            local_title=_("This Computer"),
            local_subtitle=_("Browse local files"),
            local_icon="computer-symbolic",
        )

    def _set_left_remote(self, connection) -> None:
        """Browse *connection* in the left pane, on a backend of its own."""
        if connection is None:
            return
        if connection is self._left_connection and self._left_manager is not None:
            return
        from .connection_display import get_connection_alias, get_connection_host
        host = get_connection_host(connection) or get_connection_alias(connection) or ""
        if not host:
            self._left_pane.show_toast(_("Connection has no host"), timeout=5000)
            return
        self._watch_local_folder(None)
        self._teardown_left_backend()
        self._drop_clipboard_from(self._left_pane)
        self._left_connection = connection
        pane = self._left_pane
        pane.set_remote(True)
        pane.clear_history()
        self._pending_paths[pane] = "~"
        self._pending_highlights[pane] = None
        self._update_left_location_button()
        self._sync_pane_roles()
        self._start_left_connection()

    def _set_left_local(self) -> None:
        """Show this computer in the left pane again."""
        if self._left_connection is None and self._is_local_pane(self._left_pane):
            return
        self._teardown_left_backend()
        self._drop_clipboard_from(self._left_pane)
        self._left_connection = None
        pane = self._left_pane
        pane.set_remote(False)
        pane.clear_history()
        self._pending_paths[pane] = None
        self._pending_highlights[pane] = None
        self._update_left_location_button()
        self._sync_pane_roles()
        try:
            local_path = self._initial_local_path()
            if local_path:
                self._load_local(local_path)
                pane.push_history(local_path)
        except Exception as exc:
            pane.show_toast(_("Failed to load local home: {error}").format(error=exc))

    def _start_left_connection(self) -> None:
        connection = self._left_connection
        if connection is None:
            return
        pane = self._left_pane
        pane._clear_load_error()
        self._left_connection_error_reported = False
        from .connection_display import get_connection_alias, get_connection_host
        host = get_connection_host(connection) or get_connection_alias(connection) or ""
        try:
            port = int(getattr(connection, "port", 22) or 22)
        except (TypeError, ValueError):
            port = 22
        manager = create_file_manager_backend(
            host,
            getattr(connection, "username", "") or "",
            port,
            password=None,
            connection=connection,
            connection_manager=self._connection_manager,
            ssh_config=None,
            daemon_client=self._daemon_client,
            bridge=self._bridge,
            connection_id=file_manager_connection_id(connection),
            parent_widget=self,
            config=self.config,
        )
        self._left_manager = manager
        self._left_manager_signal_handlers = self._connect_backend_signals(manager)
        try:
            pane.show_connecting(
                _("Connecting to {host}…").format(
                    host=self._connection_display_name(connection) or host
                )
            )
        except (AttributeError, RuntimeError, GLib.Error):
            pass
        try:
            manager.connect_to_server()
        except Exception as exc:
            logger.exception("Error connecting the left pane: %s", exc)

    def _teardown_left_backend(self) -> None:
        manager = self.__dict__.get("_left_manager")
        handlers = getattr(self, "_left_manager_signal_handlers", None) or []
        self._left_manager = None
        self._left_manager_signal_handlers = []
        self._left_connection_error_reported = False
        self._mark_pane_connected(getattr(self, "_left_pane", None), False)
        if manager is None:
            return
        for _signal_name, handler_id in handlers:
            try:
                manager.disconnect(handler_id)
            except Exception:
                pass
        # A transfer from the left pane's server goes on after the pane
        # moves elsewhere; its connection closes once it ends.
        self._close_backend_when_idle(manager)

    def _reconnect_left(self) -> None:
        self._teardown_left_backend()
        if self._left_connection is not None:
            self._start_left_connection()

    def _reconnect_pane(self, pane) -> None:
        """Retry the connection *pane* browses with."""
        if pane is self._left_pane:
            self._reconnect_left()
        else:
            self._reconnect()

    def _sync_pane_roles(self) -> None:
        """Re-derive what each pane offers once the left pane's role changed:
        transfer buttons need this computer on one side, a pane terminal
        needs the tab's own connection or this computer."""
        for pane in (self._left_pane, self._right_pane):
            refresh = getattr(pane, "refresh_transfer_actions", None)
            if callable(refresh):
                refresh()
        can_toggle = callable(
            getattr(self._embedded_parent, "toggle_file_manager_terminal", None)
        )
        for pane in (self._left_pane, self._right_pane):
            pane.set_terminal_toggle_visible(
                can_toggle and self._terminal_side(pane) is not None
            )

    def _drop_clipboard_from(self, pane) -> None:
        """Entries copied from *pane* name paths on what it showed before."""
        if getattr(self, "_clipboard_source_pane", None) is pane:
            self._clear_clipboard()

    def _connect_sftp(self) -> None:
        """Connect the PTY-less SFTP backend with headless askpass auth.

        Rides an existing ControlMaster when a terminal (or other surface)
        already opened one; otherwise authenticates via askpass on the
        worker itself — no MasterSession.
        """
        self._manager.connect_to_server()

    def _dialog_parent(self) -> Gtk.Widget:
        """The widget to present dialogs against — the embedded tab parent when
        this file manager runs inside a tab, else the window (or its transient
        parent). Mirrors the resolution used for the overwrite-conflict dialog;
        Adw dialogs presented against the bare `self` never map when embedded."""
        if self._embedded_parent is not None:
            return self._embedded_dialog_parent()
        try:
            transient = self.get_transient_for()
            if transient is not None:
                return transient
        except Exception:
            pass
        return self

    # -- remote host-picker button (same pattern as the Docker Console) --

    def _install_remote_host_button(self) -> None:
        """Replace the right pane's static "Remote" title with a host-picker
        button: icon + current host + caret, opening the shared picker."""
        toolbar = getattr(self._right_pane, 'toolbar', None)
        label = getattr(toolbar, '_pane_label', None)
        parent = label.get_parent() if label is not None else None
        if parent is None:
            return
        btn = Gtk.Button()
        btn.add_css_class('flat')
        btn.set_tooltip_text(_("Choose remote host"))
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        icon = Gtk.Image.new_from_icon_name('sshpilot-connection-symbolic')
        icon.set_pixel_size(16)
        box.append(icon)
        self._remote_host_label = Gtk.Label()
        self._remote_host_label.set_css_classes(['title'])
        # Long hostnames must not blow up the button (it shares the toolbar
        # with the address bar): ellipsize past ~10 chars, keeping the button
        # about the size of the left pane's "Local" label. Full name stays
        # readable via the button tooltip.
        self._remote_host_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._remote_host_label.set_max_width_chars(10)
        box.append(self._remote_host_label)
        self._remote_connected_dot = self._new_connected_dot()
        box.append(self._remote_connected_dot)
        caret = Gtk.Image.new_from_icon_name('pan-down-symbolic')
        caret.set_pixel_size(12)
        box.append(caret)
        btn.set_child(box)
        btn.connect('clicked', self._on_remote_host_button_clicked)
        label.set_visible(False)
        parent.insert_child_after(btn, label)
        self._remote_host_button = btn
        self._update_remote_host_button()

    def _update_remote_host_button(self) -> None:
        text = ((str(self._nickname).strip() if self._nickname else '')
                or self._host or _("Select host"))
        self._remote_host_label.set_text(text)
        # The label ellipsizes past ~10 chars; the tooltip carries the full name.
        try:
            self._remote_host_button.set_tooltip_text(text)
        except AttributeError:
            pass

    def _on_remote_host_button_clicked(self, btn) -> None:
        from .host_picker import show_host_picker
        cm = self._connection_manager
        connections = cm.get_connections() if cm else []
        if not connections:
            self._right_pane.show_toast(_("No connections available"))
            return
        show_host_picker(None, btn, self._switch_remote_host,
                         connections=connections)

    def _teardown_backend(self) -> None:
        """Close the current SFTP backend and reset auth/error state."""
        manager = getattr(self, "_manager", None)
        if isinstance(manager, (types.FunctionType, types.MethodType)):
            manager = None
        handlers = getattr(self, "_manager_signal_handlers", None)
        self._manager_signal_handlers = []
        self._manager = None
        if manager is not None and isinstance(handlers, (list, tuple)):
            for signal_name, handler_id in handlers:
                try:
                    manager.disconnect(handler_id)
                except Exception:
                    pass
        if manager is not None:
            self._close_backend_when_idle(manager)
        self._connection_error_reported = False
        self._mark_pane_connected(getattr(self, "_right_pane", None), False)

    def _reconnect(self) -> None:
        """Retry the connection to the current host from scratch."""
        self._teardown_backend()
        if self._host:
            self._start_connection()

    def _switch_remote_host(self, connection) -> None:
        """Point the remote pane at another host: tear down the current
        backend and reconnect via the shared pick handler."""
        if connection is self._connection and self._manager is not None:
            return
        self._teardown_backend()
        # Land in the new host's home, not the old host's last path, and
        # drop the old host's navigation history.
        self._pending_paths[self._right_pane] = "~"
        self._right_pane.clear_history()
        self._on_placeholder_host_picked(connection)

    # -- no-server host picker (same picker as empty split-view panes) ---

    def _show_host_picker_placeholder(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)

        icon = Gtk.Image.new_from_icon_name("folder-remote-symbolic")
        icon.set_pixel_size(48)
        icon.add_css_class("dim-label")
        box.append(icon)

        lbl = Gtk.Label(label=_("No server selected"))
        lbl.add_css_class("dim-label")
        lbl.add_css_class("title-3")
        box.append(lbl)

        btn = Gtk.Button(label=_("Select host"))
        btn.add_css_class("suggested-action")
        btn.add_css_class("pill")
        btn.set_halign(Gtk.Align.CENTER)

        def _on_clicked(_b):
            from .host_picker import show_host_picker
            cm = self._connection_manager
            show_host_picker(
                None, btn, self._on_placeholder_host_picked,
                connections=cm.get_connections() if cm else [],
            )

        btn.connect("clicked", _on_clicked)
        box.append(btn)

        self._host_picker_placeholder = box
        self._right_overlay.add_overlay(box)

    def _on_placeholder_host_picked(self, connection) -> None:
        from .connection_display import get_connection_host, get_connection_alias
        host = get_connection_host(connection) or get_connection_alias(connection) or ''
        if not host:
            self._right_pane.show_toast(_("Connection has no host"), timeout=5000)
            return
        self._host = host
        self._username = getattr(connection, 'username', '') or ''
        try:
            self._port = int(getattr(connection, 'port', 22) or 22)
        except (TypeError, ValueError):
            self._port = 22
        self._nickname = getattr(connection, 'nickname', None)
        # The daemon opens SFTP by connection id: a tab opened for another
        # server kept its id here, so picking a new host reconnected to the
        # old one under the new name.
        if self._connection is not connection:
            self._connection_id = file_manager_connection_id(connection)
            self._ssh_config = None
        self._connection = connection

        placeholder = getattr(self, '_host_picker_placeholder', None)
        if placeholder is not None:
            self._right_overlay.remove_overlay(placeholder)
            self._host_picker_placeholder = None

        title_parts = []
        if self._nickname and str(self._nickname).strip():
            title_parts.append(str(self._nickname).strip())
        base_identity = f"{self._username}@{host}"
        if not title_parts or title_parts[0] != base_identity:
            title_parts.append(base_identity)
        self._header_bar.set_title_widget(Gtk.Label(label=" ".join(title_parts)))
        self.set_title(" ".join(title_parts))
        self._update_remote_host_button()

        callback = getattr(self, '_host_picked_callback', None)
        if callback is not None:
            try:
                callback(connection)
            except Exception:
                logger.debug("host-picked callback failed", exc_info=True)

        self._start_connection()

    def detach_for_embedding(self, parent: Optional[Gtk.Widget] = None) -> Gtk.Widget:
        """Detach the window content for embedding in another container."""

        self._embedded_parent = parent
        content = getattr(self, '_toolbar_view', None)
        if content is None:
            raise RuntimeError("File manager UI is not initialised")

        enable_embedding_mode = getattr(self, 'enable_embedding_mode', None)
        if callable(enable_embedding_mode):
            enable_embedding_mode()

        try:
            current_child = self.get_content()
        except Exception:
            current_child = None

        if current_child is content:
            try:
                self.set_content(None)
            except Exception:
                # Fallback to unparent if set_content is unavailable
                try:
                    content.unparent()
                except Exception:
                    pass

        # Embedded in a tab, each pane can show a terminal below it.
        can_toggle = callable(getattr(parent, "toggle_file_manager_terminal", None))
        for pane in (self._left_pane, self._right_pane):
            pane.set_terminal_toggle_visible(
                can_toggle and self._terminal_side(pane) is not None
            )
        return content

    def enable_embedding_mode(self) -> None:
        """Adjust the window chrome for embedded usage."""

        if getattr(self, '_embedded_mode', False):
            return

        self._embedded_mode = True

        try:
            self.set_decorated(False)
        except Exception:  # pragma: no cover - defensive
            pass

        header_bar = getattr(self, '_header_bar', None)
        if header_bar is not None:
            try:
                header_bar.set_show_start_title_buttons(False)
                header_bar.set_show_end_title_buttons(False)
                header_bar.set_visible(False)
            except Exception:  # pragma: no cover - defensive UI cleanup
                try:
                    header_bar.hide()
                except Exception:
                    pass

        toolbar_view = getattr(self, '_toolbar_view', None)
        if toolbar_view is not None:
            try:
                toolbar_view.add_css_class('embedded')
            except Exception:  # pragma: no cover - optional styling
                pass

    # -- signal handlers ------------------------------------------------



    def _open_transfer_dialogs(self) -> List[SFTPProgressDialog]:
        """The tracked batch-transfer dialogs (created on first use)."""
        dialogs = self.__dict__.get("_transfer_dialogs")
        if not isinstance(dialogs, list):
            dialogs = []
            self._transfer_dialogs = dialogs
        return dialogs

    def _clear_progress_toast(self) -> None:
        """Close every progress dialog safely."""
        dialogs = list(self._open_transfer_dialogs())
        dialogs.append(getattr(self, "_aggregate_dialog", None))
        for dialog in dialogs:
            if dialog is None:
                continue
            try:
                dialog.close()
            except (AttributeError, RuntimeError, GLib.Error):
                # Dialog might be destroyed or invalid, ignore
                pass
        self._transfer_dialogs = []
        self._progress_dialog = None
        self._aggregate_dialog = None


    def _show_progress(self, fraction: float, message: str) -> None:
        """Update the copy/move/delete dialog if active.

        Unkeyed progress never goes to a batch-transfer dialog: that one
        follows its own transfer's keyed signals only.
        """
        dialog = getattr(self, "_aggregate_dialog", None)
        if dialog is not None:
            try:
                dialog.update_progress(fraction, message)
            except (AttributeError, RuntimeError, GLib.Error):
                # Dialog might be destroyed or invalid, ignore
                pass

    # -- single pane view -----------------------------------------------

    _SINGLE_PANE_KEY = "file_manager.single_pane"

    def _install_layout_bar(self) -> None:
        """A full-width toolbar above the panes, holding the one/two pane
        switch as a segmented pair (#1356).

        It sits in the content, not the header bar, which a file manager
        opened as a tab hides. A new file manager starts as Settings says
        (file_manager.single_pane); this switch, F3 and the tab menu change
        only this one, as in Dolphin.
        """
        bar = Gtk.CenterBox()
        bar.add_css_class("toolbar")
        bar.set_vexpand(False)
        bar.set_margin_start(8)
        bar.set_margin_end(8)

        shortcut = Gtk.accelerator_get_label(Gdk.KEY_F3, Gdk.ModifierType(0))
        one_tip = _("Show One Pane ({shortcut})").format(shortcut=shortcut)
        two_tip = _("Show Both Panes ({shortcut})").format(shortcut=shortcut)
        self._syncing_layout = False
        group = None
        if hasattr(Adw, "ToggleGroup") and hasattr(Adw, "Toggle"):
            # libadwaita 1.7+; the README's floor is 1.5 (Ubuntu 24.04).
            try:
                group = Adw.ToggleGroup()
                for name, icon, tip in (
                    ("one", "view-single-pane-symbolic", one_tip),
                    ("two", "view-dual-symbolic", two_tip),
                ):
                    group.add(Adw.Toggle(name=name, icon_name=icon, tooltip=tip))
                group.connect("notify::active-name", self._on_layout_group_changed)
            except AttributeError:
                group = None
        if group is not None:
            self._layout_toggle = group
            bar.set_center_widget(group)
        else:
            # libadwaita before 1.7: linked radio-style toggle buttons.
            from sshpilot import icon_utils
            linked = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
            linked.add_css_class("linked")
            one = Gtk.ToggleButton()
            two = Gtk.ToggleButton()
            two.set_group(one)
            for button, icon, tip in ((one, "view-single-pane-symbolic", one_tip),
                                      (two, "view-dual-symbolic", two_tip)):
                icon_utils.set_button_icon(button, icon)
                button.set_tooltip_text(tip)
                linked.append(button)
            one.connect("toggled", self._on_layout_buttons_changed)
            self._layout_toggle = (one, two)
            bar.set_center_widget(linked)

        # Transfers run in the background. They show in a strip under the
        # panes while they run, and in full in a side panel ("All Transfers");
        # the indicator keeps the list and tells the tab's icon.
        from .file_manager.transfer_indicator import TransferIndicator, TransferStrip
        self._transfer_indicator = TransferIndicator(
            on_details=self._show_transfer_details,
            on_failed=self._on_transfer_failed,
            on_finished=self._on_transfer_finished,
            on_face=self._update_tab_indicator,
            panel_mode=True,
            on_change=self._on_transfers_changed,
        )
        self._transfer_indicator.set_panel_open_query(self.is_transfers_panel_open)
        bar.set_end_widget(self._transfer_indicator)
        self._transfer_strip = TransferStrip(
            on_open_panel=lambda: self.set_transfers_panel_open(True)
        )
        self._transfer_panel = self._build_transfer_panel()

        # The panes' own view menus switch between one and two panes (F3 too),
        # so the bar that held the switch stays out of sight.
        bar.set_visible(False)

        # The bar and the panes share the toast overlay's child.
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._toast_overlay.set_child(None)
        content.append(bar)
        middle = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        middle.set_vexpand(True)
        self.panes.set_vexpand(True)
        self.panes.set_hexpand(True)
        middle.append(self.panes)
        middle.append(self._transfer_panel)
        content.append(middle)
        content.append(self._transfer_strip)
        self._toast_overlay.set_child(content)
        self._layout_bar = bar

        self._single_pane = self._load_single_pane_preference()
        self._apply_single_pane(self._single_pane)

    # -- the transfer buttons between the panes ------------------------

    def _build_transfer_arrows(self) -> Gtk.Widget:
        """The strip between the panes: the two arrow buttons in its middle,
        and, everywhere else in it, the handle that resizes the panes (the
        paned's own handle is the hairline at its left edge, which is not
        where anyone reaches for it)."""
        from sshpilot import icon_utils

        strip = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        strip.add_css_class("fm-transfer-arrows")
        strip.set_vexpand(True)
        strip.set_cursor_from_name("col-resize")
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        column.set_valign(Gtk.Align.CENTER)
        column.set_vexpand(True)
        column.set_margin_start(2)
        column.set_margin_end(2)
        self._arrow_buttons = {}
        for side, icon in (("left", "go-next-symbolic"), ("right", "go-previous-symbolic")):
            button = Gtk.Button()
            icon_utils.set_button_icon(button, icon)
            button.add_css_class("circular")
            button.set_sensitive(False)
            button.set_cursor_from_name("default")
            button.connect("clicked", lambda _b, s=side: self._on_transfer_arrow(s))
            column.append(button)
            self._arrow_buttons[side] = button
        strip.append(column)

        drag = Gtk.GestureDrag()
        drag.set_button(Gdk.BUTTON_PRIMARY)
        drag.connect("drag-begin", self._on_arrow_strip_drag_begin)
        drag.connect("drag-update", self._on_arrow_strip_drag_update)
        strip.add_controller(drag)
        self._arrow_strip_press_time = 0
        return strip

    def _strip_x_in_panes(self, panes, x: float, y: float):
        """A point of the arrow strip in the paned's coordinates. The strip
        moves with the divider while it is dragged, so offsets measured in
        its own coordinates jump back after every move (the divider
        shook); the paned stays put."""
        from gi.repository import Graphene
        strip = self.__dict__.get("_transfer_arrows")
        if strip is None:
            return None
        ok, point = strip.compute_point(panes, Graphene.Point().init(x, y))
        return point.x if ok else None

    def _on_arrow_strip_drag_begin(self, gesture: Gtk.GestureDrag, x: float, y: float) -> None:
        panes = getattr(self, "_panes", None) or getattr(self, "panes", None)
        self._arrow_strip_drag_origin = panes.get_position() if panes is not None else None
        self._arrow_strip_drag_start_x = (
            self._strip_x_in_panes(panes, x, y) if panes is not None else None
        )
        # A double-click evens the panes out, as on the paned's own handle.
        now = gesture.get_current_event_time()
        settings = Gtk.Settings.get_default()
        double_click_time = settings.props.gtk_double_click_time if settings else 400
        last = self._arrow_strip_press_time
        if last and 0 <= now - last <= double_click_time and panes is not None:
            self._arrow_strip_press_time = 0
            self._arrow_strip_drag_origin = None
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            width = panes.get_width()
            if width > 0:
                panes.set_position(width // 2)
            return
        self._arrow_strip_press_time = now

    def _on_arrow_strip_drag_update(self, gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        origin = getattr(self, "_arrow_strip_drag_origin", None)
        start_x = getattr(self, "_arrow_strip_drag_start_x", None)
        panes = getattr(self, "_panes", None) or getattr(self, "panes", None)
        if origin is None or start_x is None or panes is None:
            return
        ok, begin_x, begin_y = gesture.get_start_point()
        if not ok:
            return
        # Where the pointer is now, in the paned's (fixed) coordinates.
        now_x = self._strip_x_in_panes(panes, begin_x + offset_x, begin_y + offset_y)
        if now_x is None:
            return
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        moved = now_x - start_x
        if panes.get_direction() == Gtk.TextDirection.RTL:
            moved = -moved
        position = max(0, int(round(origin + moved)))
        if position != panes.get_position():
            panes.set_position(position)

    @staticmethod
    def _pane_transfer_action(pane):
        action_of = getattr(pane, "transfer_action", None)
        try:
            return action_of() if callable(action_of) else None
        except Exception:
            logger.debug("Transfer action lookup failed", exc_info=True)
            return None

    def _on_transfer_arrow(self, side: str) -> None:
        pane = getattr(self, "_left_pane" if side == "left" else "_right_pane", None)
        action = self._pane_transfer_action(pane)
        if action is not None:
            action[1]()

    def sync_transfer_arrows(self) -> None:
        """Each arrow sends its pane's selection to the other pane: enabled,
        with where it goes as its tooltip ("Upload to bastion"), while that
        pane has a selection that can go across."""
        buttons = self.__dict__.get("_arrow_buttons") or {}
        for side, arrow in buttons.items():
            pane = getattr(self, "_left_pane" if side == "left" else "_right_pane", None)
            action = self._pane_transfer_action(pane)
            text = action[0] if action is not None else ""
            arrow.set_sensitive(action is not None)
            arrow.set_tooltip_text(text or None)
            arrow.update_property(
                [Gtk.AccessibleProperty.LABEL], [text or _("Send Selection to Other Pane")]
            )

    # -- transfers panel -----------------------------------------------

    def _build_transfer_panel(self) -> Gtk.Revealer:
        """The list of transfers at the right of the panes, opened from the
        strip's "All Transfers" (or a transfer toast's Details)."""
        from sshpilot import icon_utils

        revealer = Gtk.Revealer()
        revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_LEFT)
        revealer.set_reveal_child(False)
        # The list's empty page expands; that must not pull free width away
        # from the panes while the panel is closed.
        revealer.set_hexpand(False)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for css in ("card", "view", "frame", "fm-transfer-panel"):
            card.add_css_class(css)
        card.set_overflow(Gtk.Overflow.HIDDEN)
        card.set_size_request(340, -1)
        card.set_margin_top(8)
        card.set_margin_bottom(8)
        card.set_margin_end(8)
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.add_css_class("toolbar")
        title = Gtk.Label(label=_("Transfers"), xalign=0)
        title.add_css_class("heading")
        title.set_hexpand(True)
        title.set_margin_start(8)
        header.append(title)
        clear = getattr(self._transfer_indicator, "clear_button", None)
        if clear is not None:
            clear.add_css_class("flat")
            clear.set_valign(Gtk.Align.CENTER)
            header.append(clear)
        close = Gtk.Button()
        close.add_css_class("flat")
        icon_utils.set_button_icon(close, "sshpilot-close-symbolic")
        close.set_tooltip_text(_("Close"))
        close.connect("clicked", lambda *_a: self.set_transfers_panel_open(False))
        header.append(close)
        card.append(header)
        card.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        content = getattr(self._transfer_indicator, "panel_content", None)
        if content is not None:
            content.set_vexpand(True)
            card.append(content)
        revealer.set_child(card)
        return revealer

    def is_transfers_panel_open(self) -> bool:
        panel = self.__dict__.get("_transfer_panel")
        return bool(panel is not None and panel.get_reveal_child())

    def set_transfers_panel_open(self, open_: bool) -> None:
        panel = self.__dict__.get("_transfer_panel")
        if panel is None:
            return
        panel.set_reveal_child(bool(open_))
        indicator = self.__dict__.get("_transfer_indicator")
        if indicator is not None:
            try:
                indicator.panel_opened()
            except Exception:
                logger.debug("Transfer panel refresh failed", exc_info=True)

    def toggle_transfers_panel(self) -> None:
        self.set_transfers_panel_open(not self.is_transfers_panel_open())

    def _on_transfers_changed(self, indicator) -> None:
        strip = self.__dict__.get("_transfer_strip")
        if strip is not None:
            try:
                strip.update(indicator, panel_open=self.is_transfers_panel_open())
            except Exception:
                logger.debug("Transfer strip update failed", exc_info=True)
        # This runs on every progress tick; the header only needs to hear
        # when the overall state changes (it walks every tab's widgets).
        rows = indicator.shown_rows() if hasattr(indicator, "shown_rows") else []
        states = {getattr(row, "last_state", None) for row in rows}
        state = "running" if "running" in states else "failed" if "failed" in states else "idle"
        if state != self.__dict__.get("_header_transfer_state"):
            self._header_transfer_state = state
            self._tell_header_about_transfers()

    def _tell_header_about_transfers(self) -> None:
        """The app window's Transfers button follows this file manager's
        transfers (it shows on other tabs while one runs)."""
        content = getattr(self, "_toolbar_view", None)
        try:
            root = content.get_root() if content is not None else None
        except Exception:
            root = None
        update = getattr(root, "update_transfers_header_button", None)
        if callable(update):
            try:
                update()
            except Exception:
                logger.debug("Header transfers button update failed", exc_info=True)

    def _on_layout_group_changed(self, group, _pspec) -> None:
        if not self._syncing_layout:
            self.set_single_pane(group.get_active_name() == "one")

    def _on_layout_buttons_changed(self, one_button) -> None:
        if not self._syncing_layout:
            self.set_single_pane(bool(one_button.get_active()))

    def _sync_layout_toggle(self, single: bool) -> None:
        control = self.__dict__.get("_layout_toggle")
        if control is None:
            return
        self._syncing_layout = True
        try:
            if isinstance(control, tuple):
                one, two = control
                (one if single else two).set_active(True)
            else:
                control.set_active_name("one" if single else "two")
        finally:
            self._syncing_layout = False

    def _settings(self):
        config = getattr(self, "config", None)
        if config is not None:
            return config
        try:
            from .config import Config
            return Config()
        except Exception:
            return None

    def _load_single_pane_preference(self) -> bool:
        getter = getattr(self._settings(), "get_setting", None)
        if not callable(getter):
            return False
        try:
            return bool(getter(self._SINGLE_PANE_KEY, False))
        except Exception:
            return False

    def _apply_single_pane(self, single: bool) -> None:
        self._left_pane.set_visible(not single)
        arrows = self.__dict__.get("_transfer_arrows")
        if arrows is not None:
            arrows.set_visible(not single)
        # The app's header bar carries a one/two pane switch for this tab.
        self._tell_header_about_transfers()
        self._sync_layout_toggle(single)
        # Each pane's view menu has a "Two Panes" check.
        for pane in (getattr(self, "_left_pane", None), getattr(self, "_right_pane", None)):
            sync = getattr(pane, "sync_two_panes", None)
            if callable(sync):
                try:
                    sync(not single)
                except Exception:
                    logger.debug("Two Panes check sync failed", exc_info=True)

    def _install_single_pane_shortcut(self) -> None:
        """F3 shows or hides the left pane, as in Dolphin.

        On the file manager's own content, not the tab: the terminals below
        it are siblings of that content, so programs there keep F3.
        """
        controller = Gtk.ShortcutController()
        controller.set_scope(Gtk.ShortcutScope.LOCAL)
        action = Gtk.CallbackAction.new(lambda *_args: self._toggle_single_pane())
        controller.add_shortcut(
            Gtk.Shortcut.new(
                Gtk.KeyvalTrigger.new(Gdk.KEY_F3, Gdk.ModifierType(0)), action
            )
        )
        self._toolbar_view.add_controller(controller)

    def _toggle_single_pane(self) -> bool:
        self.set_single_pane(not self.is_single_pane())
        return True

    def is_single_pane(self) -> bool:
        """True while the left pane is hidden."""
        single = self.__dict__.get("_single_pane")
        if single is not None:
            return bool(single)
        return not self._left_pane.get_visible()

    def set_single_pane(self, single: bool) -> None:
        """Hide or show the left pane; the layout switch, F3 and the tab
        menu all come through here. Settings is left as it is."""
        single = bool(single)
        self._single_pane = single
        self._apply_single_pane(single)

    # -- which pane is where ---------------------------------------------

    def _is_local_pane(self, pane) -> bool:
        """True when *pane* shows this computer's files.

        Only the left pane can; it does until a server is picked for it.
        """
        if pane is None or pane is not getattr(self, "_left_pane", None):
            return False
        return self.__dict__.get("_left_connection") is None

    def pane_location(self, pane) -> Tuple[str, str]:
        """``(key, name)`` for what *pane* shows: ``("local", "This
        Computer")`` or a server's ``user@host:port`` key and its name.

        The key files the pane's favorites and recent folders; the name goes
        on the other pane's transfer button ("Upload to bastion")."""
        from .file_manager.locations import LOCAL_KEY, host_key

        if pane is getattr(self, "_left_pane", None):
            connection = self.__dict__.get("_left_connection")
            if connection is None:
                return LOCAL_KEY, _("This Computer")
            from .connection_display import get_connection_host
            host = get_connection_host(connection) or getattr(connection, "host", "") or ""
            key = host_key(
                getattr(connection, "username", "") or "",
                host,
                getattr(connection, "port", 22) or 22,
            )
            return key, self._connection_display_name(connection) or host
        host = getattr(self, "_host", "") or ""
        name = (str(self._nickname).strip() if getattr(self, "_nickname", None) else "") or host
        return host_key(getattr(self, "_username", ""), host, getattr(self, "_port", 22)), name

    def pane_location_key(self, pane) -> str:
        return self.pane_location(pane)[0]

    def _local_pane(self):
        """The pane showing this computer, or None when both show servers."""
        left = getattr(self, "_left_pane", None)
        return left if self._is_local_pane(left) else None

    def _manager_for(self, pane):
        """The SFTP backend a remote *pane* browses with (None for local)."""
        if pane is not None and pane is getattr(self, "_left_pane", None):
            if self.__dict__.get("_left_connection") is None:
                return None
            return self.__dict__.get("_left_manager")
        return getattr(self, "_manager", None)

    def _managers(self) -> List[Any]:
        managers = [getattr(self, "_manager", None), self.__dict__.get("_left_manager")]
        return [m for m in managers if m is not None]

    def _panes_of_sender(self, sender) -> List[FilePane]:
        """The panes a backend signal belongs to.

        A signal without a sender (direct calls) belongs to the right pane's
        backend, as it did when there was only one.
        """
        left_manager = self.__dict__.get("_left_manager")
        right = getattr(self, "_right_pane", None)
        left = getattr(self, "_left_pane", None)
        if sender is None:
            if getattr(self, "_manager", None) is None:
                return []
            return [right] if right is not None else []
        if sender is getattr(self, "_manager", None):
            return [right] if right is not None else []
        if left_manager is not None and sender is left_manager:
            return [left] if left is not None else []
        return []

    def _same_server(self, first_pane, second_pane) -> bool:
        """True when two remote panes browse the same saved connection."""
        def _connection(pane):
            if pane is getattr(self, "_left_pane", None):
                return self.__dict__.get("_left_connection")
            return getattr(self, "_connection", None)

        a, b = _connection(first_pane), _connection(second_pane)
        if a is None or b is None:
            return False
        if a is b:
            return True
        try:
            return file_manager_connection_id(a) == file_manager_connection_id(b)
        except Exception:
            return False

    def _on_connected(self, sender=None, *_args) -> None:
        """Handle successful connection and load directories."""
        if getattr(self, "_is_disposed", False):
            logger.debug("Ignoring late connected event after file manager teardown")
            return
        left_manager = self.__dict__.get("_left_manager")
        if left_manager is not None and sender is left_manager:
            pane = self._left_pane
            self._mark_pane_connected(pane, True)
            try:
                pane.set_connecting_status(_("Connected — loading files…"))
            except Exception:
                pass
            pending = self._pending_paths.get(pane)
            if pending:
                left_manager.listdir(pending)
            return
        manager = getattr(self, "_manager", None)
        if manager is None or callable(manager):
            logger.debug("Ignoring late connected event after file manager teardown")
            return
        if sender is not None and not callable(sender) and sender is not manager:
            logger.debug("Ignoring late connected event from stale backend")
            return
        self._password_retry_count = 0
        self._password_dialog_shown = False
        self._mark_pane_connected(getattr(self, "_right_pane", None), True)
        self._show_progress(0.4, _("Connected"))
        try:
            self._right_pane.set_connecting_status(_("Connected — loading files…"))
        except Exception:
            pass
        for pane, pending in self._pending_paths.items():
            # A left pane on a server of its own lists through that backend.
            if pending and self._manager_for(pane) is manager:
                manager.listdir(pending)


    def _on_progress(self, sender, fraction: float, message: str) -> None:
        if sender is not None and sender not in self._managers():
            return
        # While a transfer dialog owns the progress handlers, skip the legacy
        # path so per-file fractions cannot overwrite the batch aggregate.
        if any(run.running() for run in self.__dict__.get("_progress_runs") or []):
            return
        self._show_progress(fraction, message)

    def _on_operation_error(self, sender, message: str) -> None:
        """Handle operation error with toast."""
        if getattr(self, "_is_disposed", False):
            logger.debug("Ignoring late operation-error event after file manager teardown")
            return
        sender_panes = self._panes_of_sender(sender)
        if not sender_panes:
            return
        logger.warning("File manager operation error: %s", message)
        message = (
            _("File operation failed: {error}").format(error=safe_display_text(message))
            if message else _("File operation failed")
        )
        # Cancel any pending loading toast timeouts since operation failed
        for pane, timeout_id in self._loading_toast_timeouts.items():
            if timeout_id is not None:
                GLib.source_remove(timeout_id)
                self._loading_toast_timeouts[pane] = None
                # Dismiss any loading toast that might be showing
                try:
                    pane.dismiss_toasts()
                except (AttributeError, RuntimeError, GLib.Error):
                    pass
        
        # A pane with a pending path means this error came from a directory
        # load — show the in-pane error state with Retry instead of a toast.
        target = next(
            (
                p for p, pending in self._pending_paths.items()
                if pending is not None and p in sender_panes
            ),
            None,
        )
        if target is not None:
            failed_path = self._pending_paths[target]
            self._pending_paths[target] = None
            self._refresh_queue().discard(target)
            logger.debug(
                "File manager directory load error on %s path=%r: %s",
                "right" if target is getattr(self, "_right_pane", None) else "left",
                failed_path,
                message,
            )
            try:
                target.dismiss_toasts()
            except (AttributeError, RuntimeError, GLib.Error):
                pass
            target.show_load_error(failed_path, message)
            return

        from .file_manager.pane import present_error_alert, toast_overflows
        message = safe_display_text(message)
        if toast_overflows(message):
            present_error_alert(self._toast_overlay, message)
            return
        try:
            toast = Adw.Toast.new(message)
            if hasattr(toast, "set_use_markup"):
                toast.set_use_markup(False)
            toast.set_priority(Adw.ToastPriority.HIGH)
            self._toast_overlay.add_toast(toast)
        except (AttributeError, RuntimeError, GLib.Error):
            # Overlay might be destroyed or invalid, ignore
            pass

    def _on_connection_error(self, sender, message: str) -> None:
        """Handle connection / authentication failure with toast or alert."""
        left_manager = self.__dict__.get("_left_manager")
        if left_manager is not None and sender is left_manager:
            self._on_left_connection_error(sender, message)
            return
        manager = getattr(self, "_manager", None)
        if getattr(self, "_is_disposed", False) or manager is None:
            logger.debug("Ignoring late connection-error event after file manager teardown")
            return
        if sender is not None and sender is not manager:
            return
        logger.warning("File manager connection error: %s", message)
        self._mark_pane_connected(getattr(self, "_right_pane", None), False)
        if getattr(self, "_connection_error_reported", False):
            return
        self._connection_error_reported = True

        def show_error():
            try:
                current = getattr(self, "_manager", None)
                if (
                    getattr(self, "_is_disposed", False)
                    or current is None
                    or current is not sender
                ):
                    return False
                self._clear_progress_toast()
                display_message = (
                    _("Connection failed: {error}").format(error=safe_display_text(message))
                    if message else _("Connection failed")
                )

                # Show the in-pane error state (with Retry) on the remote pane
                # so the failure can't be mistaken for an empty directory, and
                # drop the persistent "Loading remote directory..." toast.
                if hasattr(self, '_right_pane') and self._right_pane:
                    timeout_id = self._loading_toast_timeouts.get(self._right_pane)
                    if timeout_id is not None:
                        GLib.source_remove(timeout_id)
                        self._loading_toast_timeouts[self._right_pane] = None
                    try:
                        self._right_pane.dismiss_toasts()
                    except (AttributeError, RuntimeError, GLib.Error):
                        pass
                    failed_path = (
                        self._pending_paths.get(self._right_pane)
                        or getattr(self._right_pane, "_current_path", None)
                        or "~"
                    )
                    self._right_pane.show_load_error(
                        failed_path,
                        display_message,
                    )
                elif hasattr(self, '_toast_overlay') and self._toast_overlay:
                    toast = Adw.Toast.new(display_message)
                    if hasattr(toast, "set_use_markup"):
                        toast.set_use_markup(False)
                    toast.set_priority(Adw.ToastPriority.HIGH)
                    self._toast_overlay.add_toast(toast)
            except (AttributeError, RuntimeError, GLib.Error, TypeError) as exc:
                # Overlay might be destroyed or invalid, ignore
                logger.debug(f"Error showing connection error toast: {exc}")
            return False  # Don't repeat

        GLib.idle_add(show_error)

    def _on_left_connection_error(self, sender, message: str) -> None:
        """The left pane's own server failed: show it there, with Retry."""
        if getattr(self, "_is_disposed", False):
            return
        logger.warning("File manager left pane connection error: %s", message)
        if self._left_manager is sender:
            self._mark_pane_connected(self._left_pane, False)
        if self._left_connection_error_reported:
            return
        self._left_connection_error_reported = True

        def show_error():
            if getattr(self, "_is_disposed", False) or self._left_manager is not sender:
                return False
            pane = self._left_pane
            display_message = (
                _("Connection failed: {error}").format(error=safe_display_text(message))
                if message else _("Connection failed")
            )
            timeout_id = self._loading_toast_timeouts.get(pane)
            if timeout_id is not None:
                GLib.source_remove(timeout_id)
                self._loading_toast_timeouts[pane] = None
            try:
                pane.dismiss_toasts()
            except (AttributeError, RuntimeError, GLib.Error):
                pass
            failed_path = (
                self._pending_paths.get(pane)
                or getattr(pane, "_current_path", None)
                or "~"
            )
            pane.show_load_error(failed_path, display_message)
            return False

        GLib.idle_add(show_error)

    def rebind_daemon_client(self, client: Any, bridge: Any = None) -> None:
        """Follow the app onto a replacement daemon client (see module helper)."""
        if client is None:
            return
        self._daemon_client = client
        if bridge is not None:
            self._bridge = bridge
        for manager in self._managers():
            rebind = getattr(manager, "rebind_client", None)
            if callable(rebind):
                rebind(client, self._bridge)

    # -- transfers outliving the view ---------------------------------------

    def _running_transfers(self) -> list:
        indicator = self.__dict__.get("_transfer_indicator")
        if indicator is None:
            return []
        try:
            return indicator.running_transfers()
        except Exception:
            return []

    def running_transfer_count(self) -> int:
        """Transfers this file manager runs now (shown in the indicator or not)."""
        return len(self._running_transfers())

    def _close_backend_when_idle(self, manager) -> None:
        """Close *manager* once the transfers running now have ended.

        A transfer writes through the file manager's SFTP service. Closing
        the service under it killed the transfer, and its partial file stayed
        on the server, because the cleanup needs that very connection. The
        backend's transfer listener must stay open too: it is what learns the
        daemon finished (or cancelled) the transfer.
        """
        # While the file manager closes, wait for the futures taken before it
        # cancelled them: a cancelled transfer no longer reads as running,
        # but the daemon is still removing its partial file.
        futures = self.__dict__.get("_draining_futures")
        if futures is None:
            futures = self._pending_transfer_futures(manager)
        futures = [future for future in futures if not future.done()]

        def _close() -> None:
            try:
                manager.close()
            except Exception:
                logger.debug("Error closing a file manager SFTP backend", exc_info=True)

        if not futures:
            _close()
            return
        logger.info(
            "Keeping a file manager connection until %d transfer(s) end", len(futures)
        )
        # Only a closing file manager stops waiting: it cancelled these
        # transfers and gives the daemon a while to wind them down. A pane
        # that merely moved to another server leaves them running, however
        # long they take.
        deadline: List[float] = []

        def _poll() -> bool:
            if all(future.done() for future in futures):
                _close()
                return False
            if self.__dict__.get("_cleanup_done"):
                if not deadline:
                    deadline.append(time.monotonic() + _TRANSFER_DRAIN_SECONDS)
                elif time.monotonic() >= deadline[0]:
                    _close()
                    return False
            return True

        GLib.timeout_add(100, _poll)

    def _pending_transfer_futures(self, manager=None) -> list:
        """Futures of the running transfers; with *manager*, only of those
        that go through that backend (a transfer that does not say which
        backends it uses counts for all of them)."""
        futures = []
        for transfer in self._running_transfers():
            backends = getattr(transfer, "_sshpilot_backends", None)
            if (
                manager is not None
                and isinstance(backends, list)
                and not any(backend is manager for backend in backends)
            ):
                continue
            futures.extend(
                future for future in getattr(transfer, "_futures", [])
                if future is not None and not future.done()
            )
        return futures

    @staticmethod
    def _note_transfer_backends(transfer, *managers) -> None:
        """Record which backends *transfer* goes through, so a pane leaving
        a server waits for the transfers on that server only."""
        if transfer is None:
            return
        try:
            backends = getattr(transfer, "_sshpilot_backends", None)
            if not isinstance(backends, list):
                backends = []
                transfer._sshpilot_backends = backends
            for manager in managers:
                if manager is not None and not any(b is manager for b in backends):
                    backends.append(manager)
        except Exception:
            logger.debug("Could not note a transfer's backends", exc_info=True)

    def cancel_running_transfers(self) -> int:
        """Cancel every running transfer; returns how many there were."""
        running = self._running_transfers()
        for transfer in running:
            try:
                transfer.cancel()
            except Exception:
                logger.debug("Cancelling a transfer failed", exc_info=True)
        return len(running)

    def _cleanup_manager(self) -> None:
        """Close the file manager backend and clear UI state.

        Transfers still running are cancelled, and the connections close only
        once the daemon has wound them down (removing their partial files).
        """
        if self.__dict__.get("_cleanup_done"):
            return
        self._cleanup_done = True
        self._draining_futures = self._pending_transfer_futures()
        self.cancel_running_transfers()
        self._is_disposed = True
        self._watch_local_folder(None)
        self._teardown_left_backend()
        indicator = self.__dict__.get("_transfer_indicator")
        manager = getattr(self, "_manager", None)
        if isinstance(manager, (types.FunctionType, types.MethodType)):
            manager = None
        handlers = getattr(self, "_manager_signal_handlers", None)
        if manager is not None and isinstance(handlers, (list, tuple)):
            for signal_name, handler_id in handlers:
                try:
                    manager.disconnect(handler_id)
                except Exception:
                    pass
            self._manager_signal_handlers = []

        if manager is not None:
            self._manager = None
            logger.info("Cleaning up file manager backend resources")
            self._close_backend_when_idle(manager)
        if indicator is not None:
            for transfer in indicator.transfers():
                try:
                    transfer.discard()
                except Exception:
                    pass
            indicator.shutdown()
        self._clear_progress_toast()
        try:
            _file_manager_windows_registry.discard(self)
        except Exception:
            pass

    def _on_close_request(self, window) -> bool:
        """Handle window close request - clean up resources.

        A standalone file manager window with transfers running asks first;
        closing cancels them cleanly.
        """
        count = self.running_transfer_count()
        if count and not _quit_confirmed and not self.__dict__.get("_close_confirmed"):
            def _confirmed() -> None:
                self._close_confirmed = True
                self.close()

            confirm_cancel_transfers(self, count, on_confirm=_confirmed)
            return True
        logger.info("FileManagerWindow close-request received, cleaning up")
        self._cleanup_manager()
        # Allow the window to close
        return False

    def _on_destroy(self, window) -> None:
        """Handle window destroy - ensure cleanup happens even if close-request wasn't called."""
        logger.info("FileManagerWindow destroy received, ensuring cleanup")
        self._cleanup_manager()

    def _on_directory_loaded(
        self, sender, path: str, entries: Iterable[FileEntry]
    ) -> None:
        if getattr(self, "_is_disposed", False):
            logger.debug("Ignoring late directory-loaded event after file manager teardown")
            return
        sender_panes = self._panes_of_sender(sender)
        if not sender_panes:
            return
        entries_list = list(entries)  # Convert to list for logging and reuse
        logger.debug(f"_on_directory_loaded: path={path}, entries_count={len(entries_list)}")
        
        # Prefer the pane explicitly waiting for this exact path; otherwise
        # assign to the next pane that still has a pending request. This makes
        # initial dual loads robust even if the backend normalizes paths.
        # Only the panes this backend serves can take its listing.
        target = next(
            (
                pane for pane, pending in self._pending_paths.items()
                if pending == path and pane in sender_panes
            ),
            None,
        )
        logger.debug(f"_on_directory_loaded: target pane found by exact path match: {target is not None}")
        
        if target is None:
            # Prefer whichever pane still has an outstanding remote refresh. If
            # no pane recorded the request (e.g. backend normalised the path
            # before we tracked it) default to the backend's own pane so
            # results are never routed to the local view.
            target = next(
                (
                    pane for pane, pending in self._pending_paths.items()
                    if pending is not None and pane in sender_panes
                ),
                None,
            )
            if target is None:
                target = sender_panes[0]
            logger.debug(f"_on_directory_loaded: fallback target pane: {(target == self._right_pane and 'remote') or 'local'}")
        
        # Clear the pending flag for the resolved pane
        logger.debug(f"_on_directory_loaded: clearing pending path for target pane")
        self._pending_paths[target] = None
        
        # Cancel loading toast timeout if still pending
        timeout_id = self._loading_toast_timeouts.get(target)
        if timeout_id is not None:
            GLib.source_remove(timeout_id)
            self._loading_toast_timeouts[target] = None
            logger.debug(f"_on_directory_loaded: cancelled loading toast timeout for target pane")

        logger.debug(f"_on_directory_loaded: calling show_entries on target pane")
        target.show_entries(path, entries_list)
        self._apply_pending_highlight(target)
        target.push_history(path)
        
        # Dismiss any loading toast after directory load is fully complete
        try:
            target.dismiss_toasts()
            logger.debug(f"_on_directory_loaded: dismissed loading toasts for target pane")
        except (AttributeError, RuntimeError, GLib.Error):
            # Method might not exist or overlay might be destroyed, ignore
            pass
        
        # Show success toast if this was a refresh
        if target in self._refreshing_panes:
            try:
                target.show_toast(_("Directory refreshed"), timeout=2)
                logger.debug(f"_on_directory_loaded: showed refresh success toast for {('remote' if target._is_remote else 'local')} pane")
            except (AttributeError, RuntimeError, GLib.Error):
                pass
            finally:
                self._refreshing_panes.discard(target)
        
        logger.debug(f"_on_directory_loaded: completed directory load for {path}")

        if target in self._refresh_queue():
            self._refresh_queue().discard(target)
            self._force_refresh_pane(target)

    def _on_directory_counts(self, sender, path: str, counts) -> None:
        """Background folder item-counts arrived; forward to whichever pane is
        currently showing this path (the pane also guards on its current path)."""
        for pane in self._panes_of_sender(sender):
            # Local folders are counted by _start_local_count_pass.
            if pane is None or not getattr(pane, "_is_remote", False):
                continue
            try:
                if getattr(pane, "_current_path", None) == path:
                    pane.update_item_counts(path, counts)
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("update_item_counts failed: %s", exc)

    # -- local filesystem helpers ---------------------------------------

    def _load_local(self, path: str) -> None:
        """Load local directory contents into the left pane.

        This is a synchronous operation using the local filesystem.
        """
        if self._local_pane() is None:
            # The left pane browses a server now; a late local refresh
            # must not paint this computer's files over it.
            return
        try:
            path = os.path.expanduser(path or "~")
            if not os.path.isabs(path):
                path = os.path.abspath(path)
            if not os.path.isdir(path):
                raise NotADirectoryError(_("Not a directory: {path}").format(path=path))

            # Watched before it is read, so nothing changes unseen in between.
            self._watch_local_folder(path)
            entries = self._scan_local(path)

            # Show results in the left pane
            self._left_pane.show_entries(path, entries)
            self._apply_pending_highlight(self._left_pane)
            self._start_local_count_pass(path, entries)
            
            # Show success toast if this was a refresh
            if self._left_pane in self._refreshing_panes:
                try:
                    self._left_pane.show_toast(_("Directory reloaded"), timeout=2)
                    logger.debug(f"_load_local: showed refresh success toast for local pane")
                except (AttributeError, RuntimeError, GLib.Error):
                    pass
                finally:
                    self._refreshing_panes.discard(self._left_pane)
        except Exception as exc:
            self._left_pane.show_toast(_("Failed to load directory: {error}").format(error=exc))
            # Clear refresh flag on error
            self._refreshing_panes.discard(self._left_pane)
            # The pane still shows the previous folder.
            self._watch_local_folder(getattr(self._left_pane, "_current_path", None))

    @staticmethod
    def _scan_local(path: str) -> List[FileEntry]:
        entries: List[FileEntry] = []
        with os.scandir(path) as it:
            for dirent in it:
                try:
                    stat = dirent.stat(follow_symlinks=False)
                    is_link = dirent.is_symlink()
                    entries.append(
                        FileEntry(
                            name=dirent.name,
                            is_dir=dirent.is_dir(follow_symlinks=False),
                            size=getattr(stat, "st_size", 0) or 0,
                            modified=getattr(stat, "st_mtime", 0.0) or 0.0,
                            is_link=is_link,
                            links_to_dir=is_link and os.path.isdir(dirent.path),
                            mode=getattr(stat, "st_mode", None),
                        )
                    )
                except Exception:
                    # Skip entries we cannot stat
                    continue
        return entries

    def _watch_local_folder(self, path: Optional[str]) -> None:
        """Keep the local pane current while it shows *path*; None stops."""
        watch = self.__dict__.get("_local_watch")
        if not path:
            if watch is not None:
                watch.stop()
            return
        if watch is None:
            watch = self._local_watch = FolderWatch(self._update_watched_local)
        watch.watch(path)

    def _update_watched_local(self, path: str) -> bool:
        """Show what changed in the local folder; False to be asked again."""
        pane = self._local_pane()
        if pane is None or getattr(self, "_is_disposed", False):
            self._watch_local_folder(None)
            return True
        if getattr(pane, "_current_path", None) != path:
            return True
        if not pane.can_update_entries():
            return False
        try:
            scanned = self._scan_local(path)
        except OSError as exc:
            # The folder itself went away: keep the last listing.
            logger.debug("Cannot read the watched folder %s: %s", path, exc)
            return True
        shown = {entry.name: entry for entry in pane._cached_entries}
        entries = []
        for entry in scanned:
            old = shown.get(entry.name)
            # item_count is filled in later and is not part of the scan.
            if old is not None and dataclasses.replace(old, item_count=None) == entry:
                entry = old
            entries.append(entry)
        if len(entries) == len(shown) and all(
            shown.get(entry.name) is entry for entry in entries
        ):
            return True
        pane.update_entries(entries)
        self._start_local_count_pass(
            path, [entry for entry in entries if entry.item_count is None]
        )
        return True

    def _start_local_count_pass(self, path: str, entries: List[FileEntry]) -> None:
        """Count each folder's items off the main thread, like the remote pane.

        Opening every subfolder while listing made a folder-heavy directory
        slow to show; the counts now fill in the Size column as they arrive.
        A newer listing supersedes the pass.
        """
        generation = getattr(self, "_local_count_generation", 0) + 1
        self._local_count_generation = generation
        folders = [entry.name for entry in entries if entry.is_dir]
        if not folders:
            return
        pane = self._left_pane

        def _deliver(counts: Dict[str, int]) -> bool:
            if generation == self._local_count_generation:
                pane.update_item_counts(path, counts)
            return False

        def _count() -> None:
            batch: Dict[str, int] = {}
            for name in folders:
                if generation != self._local_count_generation:
                    return
                try:
                    with os.scandir(os.path.join(path, name)) as dir_it:
                        batch[name] = sum(1 for _entry in dir_it)
                except OSError:
                    continue
                if len(batch) >= 64:
                    GLib.idle_add(_deliver, batch)
                    batch = {}
            if batch:
                GLib.idle_add(_deliver, batch)

        threading.Thread(target=_count, name="local-item-counts", daemon=True).start()

    def _on_path_changed(self, pane: FilePane, path: str, user_data=None) -> None:
        # Detect if this is a refresh (same path as current)
        current_path = getattr(pane, "_current_path", None)
        is_refresh = current_path and os.path.normpath(path) == os.path.normpath(current_path)
        
        # Route local vs remote browsing
        if self._is_local_pane(pane):
            # Local pane: expand ~ and navigate local filesystem
            local_path = os.path.expanduser(path) if path.startswith("~") else path
            if not local_path:
                local_path = os.path.expanduser("~")
            # Under Flatpak the path bar shows host paths; entering one must
            # reopen the granted folder, not its empty sandbox twin (#1376).
            local_path = _sandbox_path_for_host(local_path, current_path) or local_path
            if not _is_reachable_local_path(local_path):
                # Any other path is the sandbox's own empty copy: refuse it
                # and point at the portal grant instead.
                pane.show_no_access_toast()
                return
            is_refresh = bool(current_path) and os.path.normpath(local_path) == os.path.normpath(current_path)
            # Mark as refreshing if it's a refresh
            if is_refresh:
                self._refreshing_panes.add(pane)
            try:
                self._load_local(local_path)
                # Only push history if not triggered by Back
                if getattr(pane, "_suppress_history_push", False):
                    pane._suppress_history_push = False
                else:
                    pane.push_history(local_path)
            except Exception as exc:
                pane.show_toast(_("Failed to load directory: {error}").format(error=exc))
                # Clear refresh flag on error
                self._refreshing_panes.discard(pane)
        else:
            # Remote pane: use SFTP manager. Absent (picker mode) or
            # disconnected (failed connect / dead session) → remember the
            # path and, when a host is known, reconnect; listed on 'connected'.
            manager = self._manager_for(pane)
            if manager is None or not _sftp_session_ready(manager):
                self._pending_paths[pane] = path
                if manager is not None:
                    if pane is self._left_pane:
                        self._reconnect_left()
                    elif self._host:
                        self._reconnect()
                return
            self._pending_paths[pane] = path

            # Cancel any existing loading toast timeout for this pane
            timeout_id = self._loading_toast_timeouts.get(pane)
            if timeout_id is not None:
                GLib.source_remove(timeout_id)
                self._loading_toast_timeouts[pane] = None
            
            # Mark as refreshing if it's a refresh
            if is_refresh:
                self._refreshing_panes.add(pane)
            # Only push history if not triggered by Back
            if getattr(pane, "_suppress_history_push", False):
                pane._suppress_history_push = False
            else:
                pane.push_history(path)
            
            # Start a timeout to show loading toast if directory takes a while to load
            def show_loading_toast():
                """Show loading toast after delay if still loading."""
                # Check if this path is still pending (hasn't loaded yet)
                if self._pending_paths.get(pane) == path:
                    try:
                        pane.show_toast(_("Loading directory…"), timeout=-1)
                        logger.debug(f"Showing loading toast for pane at path: {path}")
                    except (AttributeError, RuntimeError, GLib.Error):
                        pass
                self._loading_toast_timeouts[pane] = None
                return False  # Don't repeat
            
            # Show loading toast after 500ms if directory hasn't loaded yet
            timeout_id = GLib.timeout_add(500, show_loading_toast)
            self._loading_toast_timeouts[pane] = timeout_id
            
            manager.listdir(path)

    @staticmethod
    def _initial_local_path() -> Optional[str]:
        """Return the path the local pane should open on first load.

        Outside Flatpak this is the real home directory. Inside the sandbox,
        ``~`` is not a usable host folder — only a previously granted document-
        portal path is. Prefer a grant of home, else the most recent grant.
        Returns ``None`` when Flatpak has no usable grant yet (Request Access).
        """
        if not is_flatpak():
            return os.path.expanduser("~")
        home = os.path.expanduser("~")
        portal_result = _load_grant_for_host(home) or _load_first_doc_path()
        if not portal_result:
            return None
        portal_path, doc_id, _entry = portal_result
        logger.debug("Using Flatpak grant for local pane: %s (doc_id=%s)", portal_path, doc_id)
        return portal_path

    def _restore_flatpak_folder(self) -> bool:
        """Open the local pane on a granted folder after window init.

        Kept as an idle-callback-compatible entry point for callers that still
        schedule restoration separately; new init uses ``_initial_local_path``.
        """
        try:
            portal_path = self._initial_local_path()
            if portal_path and is_flatpak():
                self._load_local(portal_path)
                self._left_pane.push_history(portal_path)
                logger.info("Successfully restored access to folder: %s", portal_path)
        except Exception as e:
            logger.warning(f"Failed to restore Flatpak folder access: {e}")
        return False  # Don't repeat this idle callback

    def _check_file_conflicts(self, files_to_transfer: List[Tuple[str, str]], operation_type: str, callback: Callable[..., None], *, remote_pane: Optional[FilePane] = None) -> None:
        """Check for file conflicts and show resolution dialog if needed.

        Args:
            files_to_transfer: List of (source, destination) tuples
            operation_type: "upload", "download", or "copy" (between two
                server panes; *remote_pane* is the destination's, and the
                callback also gets ``replace=``, whether the user chose to
                replace what is there, since a copy only replaces when told)
            callback: Function to call with resolved file list
        """
        if operation_type == "copy":
            resolved = callback

            def callback(items, *, _replace=False):
                resolved(items, replace=_replace)

        # The server side of the transfer: the right pane's, or the pane
        # given (a left pane browsing a server of its own).
        if remote_pane is None:
            remote_pane = getattr(self, "_right_pane", None)

        def _current_manager():
            return self._manager_for(remote_pane)

        logger.debug("=== CHECKING FILE CONFLICTS ===")
        logger.debug("Operation type: %s", operation_type)
        logger.debug("Files to transfer: %s", files_to_transfer)

        def _finalize_conflicts(conflicts: List[Tuple[str, str]]) -> None:
            logger.debug("Total conflicts found: %d", len(conflicts))

            if not conflicts:
                # No conflicts, proceed with all transfers
                # But first, verify connection is still valid for uploads
                if operation_type == "upload":
                    if _current_manager() is None:
                        logger.error("_finalize_conflicts: Manager is None, connection was closed during conflict check")
                        # Try to show error to user - find a pane to show toast
                        if remote_pane is not None:
                            remote_pane.show_toast(_("Connection lost. Please reconnect and try again."))
                        return
                    
                    try:
                        with _current_manager()._lock:
                            if _current_manager()._sftp is None:
                                logger.error("_finalize_conflicts: SFTP connection closed during conflict check")
                                # Try to show error to user - find a pane to show toast
                                if remote_pane is not None:
                                    remote_pane.show_toast(_("Connection lost. Please reconnect and try again."))
                                return
                    except Exception as e:
                        logger.error(f"_finalize_conflicts: Error checking connection: {e}")
                        if remote_pane is not None:
                            remote_pane.show_toast(_("Connection error: {error}").format(error=e))
                        return
                
                logger.debug("No conflicts, proceeding with transfers")
                callback(files_to_transfer)
                return

            # Check if manager is still available before showing conflict dialog (for uploads)
            if operation_type == "upload" and _current_manager() is None:
                logger.error("_finalize_conflicts: Manager is None, connection was closed during conflict check")
                if remote_pane is not None:
                    remote_pane.show_toast(_("Connection lost. Please reconnect and try again."))
                return
            
            # Show conflict resolution dialog
            conflict_count = len(conflicts)
            total_count = len(files_to_transfer)

            if conflict_count == 1:
                filename = safe_display_text(os.path.basename(conflicts[0][1]))
                message = _("'{filename}' already exists in the destination folder.").format(filename=filename)
            else:
                message = ngettext(
                    "{count} of {total} file already exists in the destination folder.",
                    "{count} of {total} files already exist in the destination folder.",
                    conflict_count,
                ).format(count=conflict_count, total=total_count)

            title = ngettext("File Already Exists", "Files Already Exist", conflict_count)

            dialog = Adw.AlertDialog.new(title, message)
            dialog.add_response("cancel", _("Cancel"))
            dialog.add_response("skip", _("Skip Existing"))
            dialog.add_response("replace", _("Replace All"))
            dialog.set_default_response("skip")
            dialog.set_close_response("cancel")

            def _on_conflict_response(_dialog, response: str) -> None:
                from sshpilot.core.transfers import OverwritePolicy, ui_conflict_response_to_policy

                dialog.close()

                if response == "cancel":
                    return
                
                # Check if manager is still available for uploads
                if operation_type == "upload" and _current_manager() is None:
                    logger.error("_on_conflict_response: Manager is None, connection was closed")
                    if remote_pane is not None:
                        remote_pane.show_toast(_("Connection lost. Please reconnect and try again."))
                    return

                policy = ui_conflict_response_to_policy(response)
                if policy is OverwritePolicy.SKIP:
                    # Only transfer files that don't conflict
                    non_conflicting = [item for item in files_to_transfer if item not in conflicts]
                    if non_conflicting:
                        callback(non_conflicting)
                        # Show toast about skipped files
                        if conflict_count == 1:
                            filename = os.path.basename(conflicts[0][1])
                            self._left_pane.show_toast(_("Skipped existing file: {filename}").format(filename=filename), informational=True)
                        else:
                            self._left_pane.show_toast(ngettext(
                                "Skipped {count} existing file",
                                "Skipped {count} existing files", conflict_count,
                            ).format(count=conflict_count))
                elif policy is OverwritePolicy.OVERWRITE:
                    # Transfer all files, replacing existing ones
                    if operation_type == "copy":
                        callback(files_to_transfer, _replace=True)
                    else:
                        callback(files_to_transfer)

            dialog.connect("response", _on_conflict_response)
            
            # Get the correct parent widget (handles both embedded tab and separate window cases)
            # Adw.AlertDialog.present() accepts a Gtk.Widget, so we can pass the embedded parent directly
            try:
                dialog_parent = self
                if self._embedded_parent is not None:
                    # Embedded: the window the tab is in now
                    dialog_parent = self._embedded_dialog_parent()
                else:
                    # If standalone window, try to get transient parent if any
                    try:
                        transient = self.get_transient_for()
                        if transient is not None:
                            dialog_parent = transient
                    except Exception:
                        pass
                
                dialog.present(dialog_parent)  # Present with correct parent to center properly
            except Exception as e:
                # Fallback: present without parent if there's an error
                logger.error(f"Failed to present conflict dialog with parent: {e}", exc_info=True)
                dialog.present()  # Present without parent as fallback

        def _idle_finalize(conflicts: List[Tuple[str, str]]) -> bool:
            _finalize_conflicts(conflicts)
            return False

        if operation_type == "download":
            conflicts: List[Tuple[str, str]] = []
            for source, dest in files_to_transfer:
                logger.debug("Checking: %s -> %s", source, dest)
                exists = os.path.exists(dest)
                logger.debug("  Local file exists: %s", exists)
                if exists:
                    conflicts.append((source, dest))
                    logger.debug("  CONFLICT DETECTED: %s", dest)

            _finalize_conflicts(conflicts)
            return

        if operation_type in ("upload", "copy"):
            if not files_to_transfer:
                _finalize_conflicts([])
                return

            if _current_manager() is None:
                logger.warning("Upload conflict check requested without an active SFTP manager")
                _finalize_conflicts([])
                return

            pending = {"remaining": len(files_to_transfer)}
            conflicts: List[Tuple[str, str]] = []

            for source, dest in files_to_transfer:
                logger.debug("Checking: %s -> %s", source, dest)

                def _on_result(fut: Future, pair: Tuple[str, str] = (source, dest)) -> None:
                    try:
                        exists = fut.result()
                    except Exception as exc:
                        error_str = str(exc).lower()
                        # Check if connection was closed
                        if "connection" in error_str and ("closed" in error_str or "dropped" in error_str):
                            logger.error("Connection closed during conflict check for %s: %s", pair[1], exc)
                            # Don't proceed with conflict resolution if connection is closed
                            # Check if manager is still available
                            if _current_manager() is None:
                                logger.error("Manager is None, aborting conflict check")
                                if remote_pane is not None:
                                    remote_pane.show_toast(_("Connection lost. Please reconnect and try again."))
                                return
                        else:
                            logger.warning("Failed to check remote path %s: %s", pair[1], exc)
                        exists = False

                    logger.debug("  Remote file exists: %s", exists)
                    if exists:
                        conflicts.append(pair)
                        logger.debug("  CONFLICT DETECTED: %s", pair[1])

                    pending["remaining"] -= 1
                    if pending["remaining"] == 0:
                        # Before finalizing, check if manager is still available for uploads
                        if operation_type == "upload" and _current_manager() is None:
                            logger.error("Manager is None when finalizing conflicts, connection was closed")
                            if remote_pane is not None:
                                remote_pane.show_toast(_("Connection lost. Please reconnect and try again."))
                            return
                        GLib.idle_add(_idle_finalize, list(conflicts))

                future = _current_manager().path_exists(dest)
                future.add_done_callback(_on_result)

            return

        # Unknown operation type, default to proceeding
        _finalize_conflicts([])

    def _on_request_operation(self, pane: FilePane, action: str, payload, user_data=None) -> None:
        if action in {"copy", "cut"} and isinstance(payload, dict):
            self._op_copy_cut(pane, action, payload)
        elif action == "paste":
            self._op_paste(pane, payload)
        elif action == "mkdir":
            self._op_mkdir(pane)
        elif action == "newfile":
            self._op_newfile(pane)
        elif action == "rename" and isinstance(payload, dict):
            self._op_rename(pane, payload)
        elif action == "delete" and isinstance(payload, dict):
            self._op_delete(pane, payload)
        elif action == "upload":
            self._op_upload(pane, payload, user_data)
        elif action == "download" and isinstance(payload, dict):
            self._op_download(pane, payload, user_data)
        elif action == "open-terminal" and isinstance(payload, dict):
            self._op_open_terminal(pane, payload)
        elif action == "toggle-terminal" and isinstance(payload, dict):
            self._op_toggle_terminal(pane, payload)
        else:
            logger.debug(
                "unknown file-manager action %r (payload_type=%s)",
                action,
                type(payload).__name__,
            )

    def can_open_terminal(self) -> bool:
        """Open in Terminal needs the main window this file manager is a tab
        (or a files panel) of; a standalone window has no terminal pane."""
        return self._connection is not None and callable(
            getattr(self._embedded_parent, "open_file_manager_terminal_at", None)
        )

    def _terminal_side(self, pane) -> Optional[str]:
        """Which terminal a pane opens: this computer's, the tab's server's,
        or none for a left pane on a server (the tab's terminal panels are
        one local, under the left pane, and one on the tab's connection)."""
        if pane is self._left_pane:
            return "local" if self._is_local_pane(pane) else None
        return "remote"

    def _op_open_terminal(self, pane, payload) -> None:
        """Open (or reuse) the pane's terminal and cd it into the folder."""
        opened = False
        if self.can_open_terminal() and self._terminal_side(pane) is not None:
            try:
                opened = self._embedded_parent.open_file_manager_terminal_at(
                    self._toolbar_view, payload.get("path") or "/",
                    self._terminal_side(pane),
                )
            except Exception as exc:
                logger.error("Open in terminal failed: %s", exc)
        if not opened:
            pane.show_toast(_("Terminal is not available"))

    def _op_toggle_terminal(self, pane, payload) -> None:
        """The pane's terminal button: show or hide the terminal below it."""
        toggle = getattr(self._embedded_parent, "toggle_file_manager_terminal", None)
        active = bool(payload.get("active"))
        done = False
        if callable(toggle) and self._terminal_side(pane) is not None:
            try:
                done = toggle(
                    self._toolbar_view, self._terminal_side(pane), active,
                    payload.get("path") or "/",
                )
            except Exception as exc:
                logger.error("Toggle terminal failed: %s", exc)
        if not done:
            pane.set_terminal_toggle_active(not active)
            if active:
                pane.show_toast(_("Terminal is not available"))

    def on_terminal_panels_changed(self, sides) -> None:
        """The embed opened or closed a terminal: sync the pane buttons."""
        for pane in (self._left_pane, self._right_pane):
            pane.set_terminal_toggle_active(self._terminal_side(pane) in sides)

    def _on_directory_shown(self, pane, path: str, user_data=None) -> None:
        """Follow Folder Navigation: hand the new folder to the terminal."""
        # The other pane's transfer button names this folder ("Copy to www").
        partner = getattr(pane, "_partner_pane", None)
        refresh = getattr(partner, "refresh_transfer_actions", None)
        if callable(refresh):
            try:
                refresh()
            except Exception:
                logger.debug("Partner pane refresh failed", exc_info=True)
        sync = getattr(self._embedded_parent, "sync_file_manager_terminal", None)
        if not callable(sync) or not path or self._terminal_side(pane) is None:
            return
        try:
            sync(self._toolbar_view, path, self._terminal_side(pane))
        except Exception as exc:
            logger.debug("Terminal sync failed: %s", exc)

    def _op_copy_cut(self, pane, action, payload) -> None:
        entries = list(payload.get("entries") or [])
        if not entries:
            pane.show_toast(_("Nothing selected"))
            return

        directory = payload.get("directory") or self._pane_directory_text(pane) or "/"
        if self._is_local_pane(pane):
            # Use the actual current path instead of the display path from path entry
            # This handles Flatpak portal paths correctly
            current_path = getattr(pane, '_current_path', None)
            if current_path:
                directory = current_path
            else:
                directory = self._normalize_local_path(directory)
        else:
            directory = directory or "/"

        self._clipboard_entries = [dataclasses.replace(entry) for entry in entries]
        self._clipboard_directory = directory
        self._clipboard_source_pane = pane
        self._clipboard_operation = action
        self._update_paste_targets()

        if len(entries) == 1:
            message = (
                _("Cut {name}") if action == "cut" else _("Copied {name}")
            ).format(name=entries[0].name)
        else:
            if action == "cut":
                template = ngettext("Cut {count} item", "Cut {count} items", len(entries))
            else:
                template = ngettext("Copied {count} item", "Copied {count} items", len(entries))
            message = template.format(count=len(entries))
        pane.show_toast(message, informational=True)

    def _op_paste(self, pane, payload) -> None:
        if not self._clipboard_entries or self._clipboard_source_pane is None:
            pane.show_toast(_("Clipboard is empty"))
            return

        destination = ""
        force_move = False
        if isinstance(payload, dict):
            destination = payload.get("directory") or self._pane_directory_text(pane) or "/"
            force_move = bool(payload.get("force_move"))
        
        # For local pane destinations, use actual current path instead of display path
        if self._is_local_pane(pane):
            current_path = getattr(pane, '_current_path', None)
            if current_path:
                destination = current_path
            else:
                destination = self._normalize_local_path(destination or pane.toolbar.path_entry.get_text() or "/")
        else:
            destination = destination or self._pane_directory_text(pane) or "/"

        move_requested = force_move or self._clipboard_operation == "cut"
        source_pane = self._clipboard_source_pane
        source_dir = self._clipboard_directory or "/"
        entries = list(self._clipboard_entries)

        def _on_clipboard_op_started() -> None:
            if move_requested:
                self._clear_clipboard()
            else:
                self._update_paste_targets()

        panes = (self._left_pane, self._right_pane)
        if source_pane not in panes or pane not in panes:
            pane.show_toast(_("Paste target is unavailable"))
            return
        source_local = self._is_local_pane(source_pane)
        destination_local = self._is_local_pane(pane)
        if source_local and destination_local:
            self._perform_local_clipboard_operation(
                entries, source_dir, destination, move_requested,
                on_started=_on_clipboard_op_started,
            )
        elif source_local:
            self._perform_local_to_remote_clipboard_operation(entries, source_dir, destination, move_requested)
            _on_clipboard_op_started()
        elif destination_local:
            self._perform_remote_to_local_clipboard_operation(entries, source_dir, destination, move_requested)
            _on_clipboard_op_started()
        elif source_pane is pane:
            self._perform_remote_clipboard_operation(
                entries, source_dir, destination, move_requested,
                on_started=_on_clipboard_op_started,
                pane=pane,
            )
        else:
            self._perform_pane_to_pane_remote_operation(
                entries, source_dir, destination, move_requested,
                source_pane=source_pane,
                destination_pane=pane,
                on_started=_on_clipboard_op_started,
            )
    def _op_mkdir(self, pane) -> None:
        dialog = Adw.AlertDialog.new(_("New Folder"), _("Enter a name for the new folder"))
        entry = Gtk.Entry()
        entry.set_text(_("New Folder"))
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("ok", _("Create"))
        dialog.set_default_response("ok")
        dialog.set_close_response("cancel")

        def _on_response(_dialog, response: str) -> None:
            if response == "ok":
                name = entry.get_text().strip()
                if name:
                    current_dir = self._pane_directory_text(pane) or "/"
                    if self._is_local_pane(pane):
                        target_dir = self._local_pane_directory(pane)
                        new_path = os.path.join(target_dir, name)
                    else:
                        new_path = posixpath.join(current_dir or "/", name)
                    if self._is_local_pane(pane):
                        try:
                            os.makedirs(new_path, exist_ok=False)
                        except FileExistsError:
                            pane.show_toast(_("Folder already exists"))
                        except Exception as exc:
                            pane.show_toast(_("Failed to create folder: {error}").format(error=exc))
                        else:
                            # Refresh local listing
                            self._pending_highlights[self._left_pane] = name
                            self._load_local(os.path.dirname(new_path) or "/")
                    else:
                        future = self._manager_for(pane).mkdir(new_path)
                        
                        # Simple direct refresh after operation completes
                        def _on_mkdir_done(completed_future):
                            try:
                                completed_future.result()  # Check for errors
                                logger.debug(f"mkdir completed successfully, refreshing pane")
                                # Direct refresh of the current directory
                                GLib.idle_add(lambda: self._force_refresh_pane(pane, highlight_name=name))
                            except Exception as e:
                                logger.error(f"mkdir failed: {e}")
                        
                        future.add_done_callback(_on_mkdir_done)
            dialog.close()

        def _focus_entry():
            entry.grab_focus()
            entry.select_region(0, -1)  # Select all text

        def _on_entry_activate(_entry):
            # Trigger the "ok" response when Enter is pressed
            _on_response(dialog, "ok")

        entry.connect("activate", _on_entry_activate)
        dialog.connect("response", _on_response)
        dialog.present()
        # Focus the entry after the dialog is shown
        GLib.idle_add(_focus_entry)

    def _op_newfile(self, pane) -> None:
        dialog = Adw.AlertDialog.new(_("New File"), _("Enter a name for the new file"))
        entry = Gtk.Entry()
        entry.set_text("untitled.txt")
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("ok", _("Create"))
        dialog.set_default_response("ok")
        dialog.set_close_response("cancel")

        def _on_response(_dialog, response: str) -> None:
            if response == "ok":
                name = entry.get_text().strip()
                if name:
                    current_dir = self._pane_directory_text(pane) or "/"
                    if self._is_local_pane(pane):
                        target_dir = self._local_pane_directory(pane)
                        new_path = os.path.join(target_dir, name)
                        try:
                            with open(new_path, "x"):
                                pass
                        except FileExistsError:
                            pane.show_toast(_("File already exists"))
                        except Exception as exc:
                            pane.show_toast(_("Failed to create file: {error}").format(error=exc))
                        else:
                            self._pending_highlights[self._left_pane] = name
                            self._load_local(os.path.dirname(new_path) or "/")
                            self._open_path_in_editor(pane, new_path, name)
                    else:
                        new_path = posixpath.join(current_dir or "/", name)
                        future = self._manager_for(pane).touch(new_path)

                        def _on_touch_done(completed_future, p=new_path, n=name) -> None:
                            try:
                                completed_future.result()
                            except FileExistsError:
                                GLib.idle_add(pane.show_toast, _("File already exists"))
                                return
                            except Exception as e:
                                GLib.idle_add(pane.show_toast, _("Failed to create file: {error}").format(error=e))
                                return

                            def _after() -> bool:
                                self._force_refresh_pane(pane, highlight_name=n)
                                self._open_path_in_editor(pane, p, n)
                                return False

                            GLib.idle_add(_after)

                        future.add_done_callback(_on_touch_done)
            dialog.close()

        def _focus_entry():
            entry.grab_focus()
            # Pre-select the base name (before the extension) for quick typing.
            text = entry.get_text()
            dot = text.rfind(".")
            entry.select_region(0, dot if dot > 0 else -1)

        def _on_entry_activate(_entry):
            _on_response(dialog, "ok")

        entry.connect("activate", _on_entry_activate)
        dialog.connect("response", _on_response)
        dialog.present()
        GLib.idle_add(_focus_entry)

    def _op_rename(self, pane, payload) -> None:
        entries = payload.get("entries") or []
        directory = payload.get("directory") or self._pane_directory_text(pane) or "/"
        if not entries:
            return

        entry = entries[0]

        if self._is_local_pane(pane):
            base_dir = self._normalize_local_path(directory)
            source = os.path.join(base_dir, entry.name)
            join = os.path.join
        else:
            base_dir = directory or "/"
            source = posixpath.join(base_dir, entry.name)
            join = posixpath.join

        display_name = safe_display_text(entry.name)
        dialog = Adw.AlertDialog.new(
            _("Rename Item"), _("Enter a new name for {name}").format(name=display_name)
        )
        name_entry = Gtk.Entry()
        name_entry.set_text(display_name)
        dialog.set_extra_child(name_entry)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("ok", _("Rename"))
        dialog.set_default_response("ok")
        dialog.set_close_response("cancel")

        def _on_rename(_dialog, response: str) -> None:
            if response != "ok":
                dialog.close()
                return
            new_name = name_entry.get_text().strip()
            if not new_name:
                pane.show_toast(_("Name cannot be empty"))
                dialog.close()
                return
            if new_name == entry.name:
                dialog.close()
                return
            target = join(base_dir, new_name)
            if self._is_local_pane(pane):
                try:
                    rename_local_file(source, target)
                except Exception as exc:
                    pane.show_toast(_("Failed to rename item: {error}").format(error=exc))
                else:
                    pane.show_toast(_("Renamed to {name}").format(name=new_name), informational=True)
                    self._pending_highlights[self._left_pane] = new_name
                    self._load_local(base_dir)
            else:
                future = self._manager_for(pane).rename(source, target)
                
                # Simple direct refresh after operation completes
                def _on_rename_done(completed_future):
                    try:
                        completed_future.result()  # Check for errors
                        logger.debug(f"rename completed successfully, refreshing pane")
                        # Direct refresh of the current directory
                        GLib.idle_add(lambda: self._force_refresh_pane(pane, highlight_name=new_name))
                    except Exception as e:
                        logger.error(f"rename failed: {e}")
                
                future.add_done_callback(_on_rename_done)
                pane.show_toast(_("Renaming to {name}…").format(name=new_name), informational=True)
            dialog.close()

        def _focus_entry():
            name_entry.grab_focus()
            # Like Nautilus, select a file's name but not its extension.
            end = -1 if opens_as_folder(entry) else filename_extension_offset(display_name)
            name_entry.select_region(0, end)

        def _on_entry_activate(_entry):
            # Trigger the "ok" response when Enter is pressed
            _on_rename(dialog, "ok")

        name_entry.connect("activate", _on_entry_activate)
        dialog.connect("response", _on_rename)
        dialog.present()
        # Focus the entry after the dialog is shown
        GLib.idle_add(_focus_entry)

    def _op_delete(self, pane, payload) -> None:
        entries = payload.get("entries") or []
        directory = payload.get("directory") or self._pane_directory_text(pane) or "/"
        if not entries:
            return

        if self._is_local_pane(pane):
            base_dir = self._normalize_local_path(directory)
        else:
            base_dir = directory or "/"

        count = len(entries)
        if count == 1:
            message = _("Delete {name}?").format(name=safe_display_text(entries[0].name))
        else:
            message = ngettext("Delete {count} item?", "Delete {count} items?", count).format(count=count)

        title = ngettext("Delete Item", "Delete Items", count)

        dialog = Adw.AlertDialog.new(title, message)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("ok", _("Delete"))
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_delete(_dialog, response: str) -> None:
            if response != "ok":
                dialog.close()
                return
            if self._is_local_pane(pane):
                deleted = 0
                errors: List[str] = []
                # Optimistic UI: drop rows immediately, then delete on disk.
                pane.remove_cached_entries(entry.name for entry in entries)
                for selected_entry in entries:
                    target_path = os.path.join(base_dir, selected_entry.name)
                    try:
                        if selected_entry.is_dir:
                            shutil.rmtree(target_path)
                        else:
                            os.remove(target_path)
                        deleted += 1
                    except FileNotFoundError:
                        errors.append(_("{name} no longer exists").format(name=selected_entry.name))
                    except Exception as exc:
                        errors.append(_("Failed to delete {name}: {error}").format(
                            name=selected_entry.name, error=exc
                        ))
                if deleted:
                    message = ngettext("Deleted {count} item", "Deleted {count} items", deleted).format(count=deleted)
                    pane.show_toast(message)
                if errors:
                    pane.show_toast(errors[0])
                # Relist when anything failed so surviving items return; on full
                # success the optimistic removal already matches disk.
                if errors or deleted < len(entries):
                    self._load_local(base_dir)
            else:
                # Batch the whole selection into one backend Future. Files use
                # the fast synchronous sftp.remove (recursive=False); only
                # directories pay the SFTP_REMOVE_TREE operation lifecycle.
                errors: List[str] = []
                total_count = len(entries)
                targets = [
                    (posixpath.join(base_dir, e.name), e.is_dir) for e in entries
                ]
                names = {path: e.name for path, e in zip([t[0] for t in targets], entries)}
                entry_names = [e.name for e in entries]

                logger.debug("Deleting %d remote entries", total_count)

                # FileZilla-style: drop selected rows from the listing cache so
                # the UI feels instant while pipelined removes run. Holding the
                # names keeps a listing requested before the delete from
                # putting them back until it finishes.
                held_path = getattr(pane, "_current_path", None)
                pane.remove_cached_entries(entry_names, hold=True)

                def _on_batch_done(future_result: Future) -> None:
                    success_count = 0
                    try:
                        result = future_result.result()
                        if isinstance(result, tuple) and len(result) == 2:
                            # remove_many always resolves cancel as a partial
                            # (failures, completed) tuple — never an exception.
                            failures, success_count = result
                        else:
                            # Older shape: bare failure list
                            failures = result or []
                            success_count = max(0, total_count - len(failures))
                    except Exception as exc:
                        logger.error("Remote batch delete failed: %s", exc, exc_info=True)
                        errors.append(
                            _("Failed to delete {count} items: {error}").format(
                                count=total_count, error=exc
                            )
                        )
                        success_count = 0
                    else:
                        cancelled = success_count + len(failures) < total_count
                        if cancelled:
                            # First so _on_all_deletes_complete's errors[0] toast
                            # surfaces cancel even when some paths also failed.
                            logger.info("Remote batch delete cancelled")
                            errors.append(_("Delete was cancelled"))
                        for failed_path, exc in failures:
                            entry_name = names.get(failed_path, failed_path)
                            error_msg = _("Failed to delete {name}: {error}").format(
                                name=entry_name, error=exc
                            )
                            logger.error("Delete failed for '%s': %s", entry_name, error_msg)
                            errors.append(error_msg)
                    logger.debug(
                        "Remote batch delete finished (%d/%d ok)",
                        success_count,
                        total_count,
                    )
                    GLib.idle_add(
                        lambda sc=success_count: self._on_all_deletes_complete(
                            pane,
                            base_dir,
                            errors,
                            total_count,
                            success_count=sc,
                            used_progress_dialog=True,
                            held_names=entry_names,
                            held_path=held_path,
                        )
                    )

                try:
                    if len(targets) == 1:
                        path, recursive = targets[0]
                        future = self._manager_for(pane).remove(path, recursive=recursive)

                        def _on_single_done(future_result: Future, _path=path) -> None:
                            try:
                                future_result.result()
                            except Exception as exc:
                                entry_name = names.get(_path, _path)
                                error_msg = _("Failed to delete {name}: {error}").format(
                                    name=entry_name, error=exc
                                )
                                logger.error("Delete failed for '%s': %s", entry_name, error_msg)
                                errors.append(error_msg)
                            GLib.idle_add(
                                lambda: self._on_all_deletes_complete(
                                    pane,
                                    base_dir,
                                    errors,
                                    total_count,
                                    used_progress_dialog=True,
                                    held_names=entry_names,
                                    held_path=held_path,
                                )
                            )

                        self._show_progress_dialog(
                            "delete",
                            entry_names[0],
                            future,
                            total_files=1,
                            source_path=path,
                            manager=self._manager_for(pane),
                            source_pane=pane,
                        )
                        future.add_done_callback(_on_single_done)
                    else:
                        future = self._manager_for(pane).remove_many(targets)
                        self._show_progress_dialog(
                            "delete",
                            entry_names[0],
                            future,
                            total_files=total_count,
                            source_path=base_dir,
                            manager=self._manager_for(pane),
                            source_pane=pane,
                        )
                        future.add_done_callback(_on_batch_done)
                except Exception as exc:
                    logger.error("Failed to start remote delete: %s", exc, exc_info=True)
                    errors.append(
                        _("Failed to delete {count} items: {error}").format(
                            count=total_count, error=exc
                        )
                    )
                    GLib.idle_add(
                        lambda: self._on_all_deletes_complete(
                            pane,
                            base_dir,
                            errors,
                            total_count,
                            used_progress_dialog=False,
                            held_names=entry_names,
                            held_path=held_path,
                        )
                    )
            dialog.close()

        dialog.connect("response", _on_delete)
        
        # Get the correct parent widget (handles both embedded tab and separate window cases)
        # Adw.AlertDialog.present() accepts a Gtk.Widget, so we can pass the embedded parent directly
        try:
            dialog_parent = self
            if self._embedded_parent is not None:
                # Embedded: the window the tab is in now
                dialog_parent = self._embedded_dialog_parent()
            else:
                # If standalone window, try to get transient parent if any
                try:
                    transient = self.get_transient_for()
                    if transient is not None:
                        dialog_parent = transient
                except Exception:
                    pass
            
            dialog.present(dialog_parent)  # Present with correct parent to center properly
        except Exception as e:
            # Fallback: present without parent if there's an error
            logger.error(f"Failed to present delete dialog with parent: {e}", exc_info=True)
            dialog.present()  # Present without parent as fallback

    def _op_upload(self, pane, payload, user_data=None) -> None:
        # The local pane uploads to its partner; a pane on a server takes
        # uploads itself (files dropped in from another app, or the remote
        # pane's own upload request).
        if pane is self._left_pane:
            target_pane = self._right_pane if self._is_local_pane(pane) else pane
        elif pane is self._right_pane:
            target_pane = pane
        else:
            return

        remote_root = self._pane_directory_text(target_pane) or "/"
        raw_items: object | None = None

        move_sources: List[pathlib.Path] = []
        move_source_dir: Optional[str] = None
        if isinstance(user_data, dict):
            move_sources = list(user_data.get("move_sources") or [])
            move_source_dir = user_data.get("move_source_dir")
        move_sources_set = {path.resolve() for path in move_sources}

        if isinstance(payload, dict):
            destination = payload.get("destination")
            if isinstance(destination, pathlib.Path):
                remote_root = destination.as_posix()
            elif isinstance(destination, str) and destination:
                remote_root = destination
            raw_items = payload.get("paths")
        else:
            raw_items = payload

        paths: List[pathlib.Path] = []

        def _collect(item: object | None) -> None:
            if item is None:
                return
            if isinstance(item, (list, tuple, set, frozenset)):
                for value in item:
                    _collect(value)
                return
            if isinstance(item, pathlib.Path):
                paths.append(item)
            elif isinstance(item, Gio.File):
                local_path = item.get_path()
                if local_path:
                    paths.append(pathlib.Path(local_path))
            elif isinstance(item, str):
                paths.append(pathlib.Path(item))

        _collect(raw_items)

        if not paths:
            pane.show_toast(_("No files selected for upload"))
            return

        available_paths: List[pathlib.Path] = []
        missing: List[pathlib.Path] = []
        for candidate in paths:
            try:
                if candidate.exists():
                    available_paths.append(candidate)
                else:
                    missing.append(candidate)
            except OSError:
                missing.append(candidate)

        if missing and not available_paths:
            pane.show_toast(_("Selected items are not accessible"))
            return
        if missing and available_paths:
            pane.show_toast(_("Skipping inaccessible items: {name}").format(name=missing[0].name), informational=True)

        # Prepare list of files to transfer for conflict checking
        files_to_transfer = []
        for path_obj in available_paths:
            destination = posixpath.join(remote_root or "/", path_obj.name)
            files_to_transfer.append((str(path_obj), destination))
        
        # Check for conflicts and handle accordingly  
        def _proceed_with_upload(resolved_files: List[Tuple[str, str]]) -> None:
            if not resolved_files:
                logger.warning("_proceed_with_upload: No files to upload")
                return
            
            # Check if manager is still available and connected
            manager = self._manager_for(target_pane)
            if manager is None:
                pane.show_toast(_("Upload failed: Connection lost"))
                logger.error("_proceed_with_upload: Manager is None")
                return
            
            # Check if SFTP connection is still valid
            try:
                with manager._lock:
                    if manager._sftp is None:
                        pane.show_toast(_("Upload failed: Connection closed. Please reconnect."))
                        logger.error("_proceed_with_upload: SFTP connection is None")
                        return
            except Exception as e:
                logger.error(f"_proceed_with_upload: Error checking connection: {e}")
                pane.show_toast(_("Upload failed: {error}").format(error=e))
                return
            
            items = [
                (local_path_str, destination, pathlib.Path(local_path_str).is_dir())
                for local_path_str, destination in resolved_files
            ]
            try:
                future = self._start_transfer_batch(
                    "upload",
                    items,
                    refresh_remote=target_pane,
                    highlight_name=pathlib.Path(items[-1][0]).name,
                )
            except Exception as e:
                logger.error("_proceed_with_upload: could not start upload: %s", e, exc_info=True)
                pane.show_toast(_("Upload failed: {error}").format(error=e))
                return
            for index, (local_path_str, _remote, _recursive) in enumerate(items):
                path_obj = pathlib.Path(local_path_str)
                if move_sources_set and path_obj.resolve() in move_sources_set:
                    cleanup_dir = move_source_dir or str(path_obj.parent)
                    self._schedule_local_move_cleanup(future, path_obj, cleanup_dir, index=index)

        self._check_file_conflicts(
            files_to_transfer, "upload", _proceed_with_upload, remote_pane=target_pane
        )

    def _op_download(self, pane, payload, user_data=None) -> None:
        logger.debug("=== DOWNLOAD OPERATION CALLED ===")
        logger.debug("Payload: %s", payload)

        if self._is_local_pane(pane) and payload.get("entries"):
            remote_pane = getattr(self, "_right_pane", None)
            if isinstance(remote_pane, FilePane):
                pane = remote_pane
        # With a server in each pane (Save To…) the payload
        # names a folder that no pane shows, so there is no listing to refresh.
        shows_local = self._local_pane() is not None

        move_remote_sources: List[str] = []
        move_remote_pane: Optional[FilePane] = None
        if isinstance(user_data, dict):
            move_remote_sources = list(user_data.get("move_remote_sources") or [])
            move_remote_pane = user_data.get("move_remote_pane")
        move_remote_set = set(move_remote_sources)

        entries = payload.get("entries") or []
        directory = payload.get("directory")
        logger.debug("Entries to download: %s", [e.name for e in entries])
        logger.debug("Directory: %s", directory)
        if not directory:
            if pane is self._right_pane:
                directory = self._pane_directory_text(pane) or "/"
            else:
                remote_pane = getattr(self, "_right_pane", None)
                if isinstance(remote_pane, FilePane):
                    directory = self._pane_directory_text(remote_pane) or "/"
                else:
                    directory = "/"
        destination_base = payload.get("destination")

        if not entries or destination_base is None:
            pane.show_toast(_("Invalid download request"))
            return

        if not isinstance(destination_base, pathlib.Path):
            destination_base = pathlib.Path(destination_base)

        # Prepare list of files to transfer for conflict checking
        files_to_transfer = []
        for entry in entries:
            source = posixpath.join(directory or "/", entry.name)
            target_path = destination_base / entry.name
            files_to_transfer.append((source, str(target_path)))
        
        # Check for conflicts and handle accordingly
        def _proceed_with_download(resolved_files: List[Tuple[str, str]]) -> None:
            if not resolved_files:
                return
            dir_names = {entry.name for entry in entries if entry.is_dir}
            items = [
                (target_path_str, source, os.path.basename(source.rstrip("/")) in dir_names)
                for source, target_path_str in resolved_files
            ]
            try:
                future = self._start_transfer_batch(
                    "download",
                    items,
                    refresh_local_path=str(destination_base) if shows_local else None,
                    highlight_name=os.path.basename(items[-1][0]) if shows_local else None,
                    remote_pane=pane,
                )
            except Exception as e:
                logger.error("_proceed_with_download: could not start download: %s", e, exc_info=True)
                pane.show_toast(_("Download failed: {error}").format(error=e))
                return
            for index, (_local, source, _recursive) in enumerate(items):
                if move_remote_set and source in move_remote_set:
                    self._schedule_remote_move_cleanup(
                        future,
                        source,
                        move_remote_pane or pane,
                        index=index,
                    )

        self._check_file_conflicts(
            files_to_transfer, "download", _proceed_with_download, remote_pane=pane
        )



    def _on_window_resize(self, window, pspec) -> None:
        """Maintain proportional paned split when window is resized following GNOME HIG"""
        self._update_split_position()

    def _on_panes_separator_drag_begin(
        self, gesture: Gtk.GestureDrag, _x: float, _y: float
    ) -> None:
        """Reset the split to equal halves when the divider is double-clicked."""
        if not gesture.is_active():
            # The paned denied the press: it is not on the handle.
            self._separator_last_press_time = 0
            return

        now = gesture.get_current_event_time()
        settings = Gtk.Settings.get_default()
        double_click_time = settings.props.gtk_double_click_time if settings else 400
        last = self._separator_last_press_time
        if not (last and 0 <= now - last <= double_click_time):
            self._separator_last_press_time = now
            return

        self._separator_last_press_time = 0
        gesture.set_state(Gtk.EventSequenceState.DENIED)
        panes = gesture.get_widget()
        width = panes.get_width()
        if width > 0:
            panes.set_position(width // 2)

    def _on_content_size_allocate(self, _widget: Gtk.Widget, allocation: Gdk.Rectangle) -> None:
        """Adjust split position based on the actual allocated width of the content."""
        width = getattr(allocation, "width", 0) or 0
        if width <= 0:
            return
        self._update_split_position(width)

    def _on_panes_size_changed(self, panes: Gtk.Paned, pspec: GObject.ParamSpec) -> None:
        """Handle panes widget size changes to maintain proportional split."""
        # Get the current allocation width
        width = panes.get_allocated_width()
        if width > 0:
            self._update_split_position(width)

    def _set_initial_split_position(self) -> None:
        """Set the initial proportional split position after the widget is realized."""
        panes = getattr(self, "_panes", None)
        if panes is None:
            return
        
        # Wait for the widget to be allocated
        width = panes.get_allocated_width()
        if width > 0:
            self._update_split_position(width)
            return False  # Don't repeat
        else:
            return True  # Try again later

    def _compute_effective_split_width(self) -> int:
        """Determine the appropriate width to use when sizing the split view."""
        panes = getattr(self, "_panes", None)
        if panes is None:
            return 0

        if getattr(self, "_embedded_mode", False):
            overlay = getattr(self, "_toast_overlay", None)
            if overlay is not None:
                try:
                    width = overlay.get_allocated_width()
                except Exception:
                    width = 0
                if width:
                    return width

            try:
                width = panes.get_allocated_width()
            except Exception:
                width = 0
            if width:
                return width

        try:
            return self.get_width()
        except Exception:
            return 0

    def _update_split_position(self, width: Optional[int] = None) -> None:
        """Update the split position, preserving user adjustments where possible."""
        panes = getattr(self, "_panes", None)
        if panes is None:
            return

        if width is None or width <= 0:
            width = self._compute_effective_split_width()

        if not width:
            return

        last_width = getattr(self, "_last_split_width", 0)
        if width == last_width:
            return

        self._last_split_width = width

        try:
            panes.set_position(max(width // 2, 1))
        except Exception:
            pass

    def _attach_refresh(
        self,
        future: Optional[Future],
        *,
        refresh_remote: Optional[FilePane] = None,
        refresh_local_path: Optional[str] = None,
        highlight_name: Optional[str] = None,
    ) -> None:
        if future is None:
            logger.debug("_attach_refresh: future is None, skipping")
            return

        logger.debug(f"_attach_refresh: attaching refresh callback, refresh_remote={refresh_remote is not None}, highlight_name={highlight_name}")

        def _on_done(completed: Future) -> None:
            operation_succeeded = False
            apply_highlight = True
            try:
                result = completed.result()
                operation_succeeded = True
                # A cancelled batch still refreshes; what it was writing last isn't there.
                apply_highlight = not getattr(result, "cancelled", False)
                logger.debug("_attach_refresh: operation completed successfully")
            except TransferCancelledException:
                # Transfer was cancelled mid-stream. The partial file (if any)
                # was already cleaned up by the worker. Refresh the listing so
                # the user sees the directory's current state, but skip the
                # highlight — the file we were transferring isn't there.
                logger.debug("_attach_refresh: transfer cancelled — refresh without highlight")
                operation_succeeded = True
                apply_highlight = False
            except Exception as e:
                error_str = str(e).lower()
                # Check if it's a socket/connection closed error - upload might still have succeeded
                if "socket is closed" in error_str or ("connection" in error_str and "closed" in error_str):
                    logger.debug(f"_attach_refresh: operation completed but socket closed: {e}")
                    # Still try to refresh - the upload might have succeeded before socket closed
                    operation_succeeded = True
                else:
                    logger.debug(f"_attach_refresh: operation failed with {e}")
                    # For other errors, don't refresh
                    return

            # Only refresh if operation succeeded (or socket closed, which might mean success)
            if operation_succeeded:
                if highlight_name and apply_highlight:
                    if refresh_remote is not None:
                        self._pending_highlights[refresh_remote] = highlight_name
                        logger.debug(f"_attach_refresh: set pending highlight {highlight_name} for remote pane")
                    elif refresh_local_path is not None:
                        self._pending_highlights[self._left_pane] = highlight_name
                        logger.debug(f"_attach_refresh: set pending highlight {highlight_name} for local pane")
                if refresh_remote is not None:
                    logger.debug("_attach_refresh: scheduling remote refresh")
                    GLib.idle_add(self._refresh_remote_listing, refresh_remote)
                if refresh_local_path:
                    logger.debug(f"_attach_refresh: scheduling local refresh for {refresh_local_path}")
                    GLib.idle_add(self._refresh_local_listing, refresh_local_path)

        future.add_done_callback(_on_done)

    def _complete_delete_progress(self, future_result: Future, dialog=None) -> None:
        """Drive delete completion UI from a remove / remove_many future.

        ``remove_many`` resolves with ``(failures, completed)`` even on cancel,
        so a bare ``exception()`` check would always report success.
        *dialog* is the delete's own dialog when a newer operation has
        replaced it as the current one.
        """
        if dialog is None:
            dialog = self._aggregate_dialog
        if dialog is None or dialog.is_cancelled or getattr(dialog, "_closed", False):
            return
        try:
            result = future_result.result()
        except CancelledError:
            return
        except Exception as exc:
            msg = format_direct_sftp_error(exc) if isinstance(exc, SshPilotError) else (str(exc) or _("Unknown error"))
            dialog.show_completion(success=False, error_message=msg)
            return

        total = dialog.total_files or 1
        if isinstance(result, tuple) and len(result) == 2:
            failures, success_count = result
            dialog.files_completed = success_count
            processed = success_count + len(failures)
            if processed < total:
                dialog.show_completion(
                    success=False,
                    error_message=_("Delete was cancelled"),
                )
            elif failures:
                if success_count == 0:
                    first = failures[0]
                    first_err = first[1] if len(first) > 1 else None
                    if first_err is not None:
                        message = (
                            format_direct_sftp_error(first_err)
                            if isinstance(first_err, SshPilotError)
                            else (str(first_err) or _("Unknown error"))
                        )
                    else:
                        message = _("Unknown error")
                    dialog.show_completion(success=False, error_message=message)
                else:
                    dialog.show_completion(
                        success=False,
                        error_message=ngettext(
                            "{count} of {total} item failed",
                            "{count} of {total} items failed",
                            len(failures),
                        ).format(count=len(failures), total=total),
                    )
            else:
                dialog.show_completion(success=True)
            return

        # Single-path remove returns None on success.
        dialog.files_completed = max(dialog.files_completed, 1)
        dialog.show_completion(success=True)

    def _on_all_deletes_complete(
        self,
        pane: FilePane,
        base_dir: str,
        errors: List[str],
        total_count: int,
        *,
        success_count: Optional[int] = None,
        used_progress_dialog: bool = False,
        held_names: Iterable[str] = (),
        held_path: Optional[str] = None,
    ) -> None:
        """Handle completion of all delete operations.

        ``held_names`` are the rows a remote delete hid in ``held_path`` while
        it ran; they are released here and the pane relisted, since a listing
        requested before the delete may have landed in the meantime.
        """
        if success_count is None:
            success_count = max(0, total_count - len(errors))
        
        # Progress dialog already reports success; keep toasts for errors and
        # for paths that never opened a dialog (start failed, local deletes).
        if success_count > 0 and not used_progress_dialog:
            message = ngettext("Deleted {count} item", "Deleted {count} items", success_count).format(count=success_count)
            pane.show_toast(message)
        
        if errors:
            # Show first error
            pane.show_toast(errors[0])
            logger.error(f"Delete operation completed with {len(errors)} errors out of {total_count} items")
        
        if pane is self._right_pane:
            pane.release_removed_entries(held_names, held_path)
            # Always relist: the optimistic removal only covers rows, and a
            # listing that predates the delete can still be in flight. A
            # refresh arriving mid-listing is queued behind it, so this one
            # always reflects the finished delete.
            self._refresh_remote_listing(pane)
            return
        # Optimistic removal already matches a full local success. Relist only
        # when failures may have left surviving items that need restoring.
        if errors or success_count < total_count:
            self._load_local(base_dir)

    def _apply_pending_highlight(self, pane: FilePane) -> None:
        name = self._pending_highlights.get(pane)
        if not name:
            return
        self._pending_highlights[pane] = None
        pane.highlight_entry(name)

    def _refresh_queue(self) -> Set[FilePane]:
        """Remote panes whose refresh arrived while a listing of the same path
        was already in flight; one more listing runs when that one lands."""
        queue = self.__dict__.get("_queued_refreshes")
        if queue is None:
            queue = self._queued_refreshes = set()
        return queue

    def _force_refresh_pane(self, pane: FilePane, highlight_name: Optional[str] = None) -> None:
        """Force refresh a pane by directly calling listdir and updating UI"""
        # The path bar holds a *display* string, not a path: GLib collapses
        # $HOME to "~" and renders a directory whose name is not valid UTF-8 as
        # a percent-escaped file:// URI. Refresh against the pane's real path,
        # the way the other refresh/paste call sites already do.
        path = getattr(pane, '_current_path', None)
        if not path:
            path = pane.toolbar.path_entry.get_text() or "/"
            if not pane._is_remote:
                path = self._normalize_local_path(path)
        logger.debug(f"_force_refresh_pane: refreshing {('remote' if pane._is_remote else 'local')} pane for path: {path}")

        # Do not mark _refreshing_panes here. That flag is only for
        # user-initiated refresh (path-changed with the same path) and would
        # spam "Directory refreshed" after every upload/download/mkdir/rename.
        
        if highlight_name:
            self._pending_highlights[pane] = highlight_name
            logger.debug(f"_force_refresh_pane: set pending highlight {highlight_name}")
        
        if pane._is_remote:
            if self._pending_paths.get(pane) == path:
                # A listing of this path is already in flight but may predate
                # the change being refreshed for. Queue one more for when it
                # lands, so a burst of refreshes (one per uploaded file) costs
                # two listings instead of one each, all serialized ahead of the
                # user's next command.
                logger.debug("_force_refresh_pane: listing in flight, queueing one refresh")
                self._refresh_queue().add(pane)
                return
            # For remote pane, use SFTP
            self._pending_paths[pane] = path
            manager = self._manager_for(pane)
            if manager is None:
                return
            try:
                logger.debug(f"_force_refresh_pane: calling manager.listdir for {path}")
                manager.listdir(path)
            except Exception as e:
                # Nothing is in flight, so later refreshes must not queue
                # behind this one.
                if self._pending_paths.get(pane) == path:
                    self._pending_paths[pane] = None
                self._refresh_queue().discard(pane)
                error_str = str(e).lower()
                # Check if it's a socket/connection closed error
                if "socket is closed" in error_str or ("connection" in error_str and "closed" in error_str):
                    logger.warning(f"_force_refresh_pane: connection closed, attempting to reconnect and refresh")
                    # Try to reconnect and then refresh
                    # The connection should be automatically re-established on next operation
                    # For now, just show a message and let user manually refresh
                    pane.show_toast(_("Connection closed. Please refresh manually."), timeout=3)
                else:
                    logger.error(f"_force_refresh_pane: listdir failed: {e}")
                    pane.show_toast(_("Refresh failed: {error}").format(error=e))
                # Clear refresh flag on error
                self._refreshing_panes.discard(pane)
        else:
            # For local pane, refresh directly
            try:
                self._load_local(path)
            except Exception as e:
                logger.error(f"_force_refresh_pane: local refresh failed: {e}")
                pane.show_toast(_("Refresh failed: {error}").format(error=e))
                # Clear refresh flag on error
                self._refreshing_panes.discard(pane)

    def _refresh_remote_listing(self, pane: FilePane) -> bool:
        """Legacy method - use _force_refresh_pane instead"""
        self._force_refresh_pane(pane)
        return False

    def _refresh_local_listing(self, path: str) -> bool:
        if self._local_pane() is None:
            return False
        target = self._normalize_local_path(path)
        # Use the actual current path instead of the display path from path entry
        # This handles Flatpak portal paths correctly
        current_path = getattr(self._left_pane, '_current_path', None)
        if current_path:
            current = current_path
        else:
            current = self._normalize_local_path(self._left_pane.toolbar.path_entry.get_text())
        if target == current:
            self._load_local(target)
        else:
            self._pending_highlights[self._left_pane] = None
        return False

    def _update_paste_targets(self) -> None:
        can_paste = bool(self._clipboard_entries)
        for pane in (self._left_pane, self._right_pane):
            if isinstance(pane, FilePane):
                pane.set_can_paste(can_paste)

    def _clear_clipboard(self) -> None:
        self._clipboard_entries = []
        self._clipboard_directory = None
        self._clipboard_source_pane = None
        self._clipboard_operation = None
        self._update_paste_targets()

    def _resolve_local_entry_path(self, directory: str, entry: FileEntry) -> pathlib.Path:
        base = pathlib.Path(self._normalize_local_path(directory))
        return base / entry.name

    def _resolve_remote_entry_path(self, directory: str, entry: FileEntry) -> str:
        base = directory or "/"
        return posixpath.join(base, entry.name)

    @staticmethod
    def _is_path_into_itself(source_path: str, destination_path: str, *, posix: bool) -> bool:
        """True when *destination_path* is *source_path* or lives inside it.

        Mirrors Nautilus ``test_dir_is_parent`` used to block recursive
        copy/move into itself (folder A dropped onto A, or into a child of A).
        """
        norm = posixpath.normpath if posix else os.path.normpath
        sep = "/" if posix else os.sep
        source_norm = norm(source_path)
        dest_norm = norm(destination_path)
        if source_norm in {"", ".", sep}:
            return False
        if dest_norm == source_norm:
            return True
        prefix = source_norm.rstrip(sep)
        if not prefix or prefix == sep:
            return False
        return dest_norm.startswith(f"{prefix}{sep}")

    @staticmethod
    def _is_remote_descendant(source_path: str, destination_path: str) -> bool:
        """True when *destination_path* is the source or lives inside it."""
        return FileManagerWindow._is_path_into_itself(
            source_path, destination_path, posix=True
        )

    def _present_alert_dialog(self, dialog: Adw.AlertDialog) -> None:
        try:
            dialog.present(self._dialog_parent())
        except Exception as exc:
            logger.error("Failed to present dialog with parent: %s", exc, exc_info=True)
            dialog.present()

    def _confirm_into_itself_skip(
        self,
        *,
        move: bool,
        total_count: int,
        invalid_count: int,
        on_skip: Callable[[], None],
    ) -> None:
        """Ask whether to skip recursive into-itself items (Nautilus skip dialog).

        * Cancel aborts the whole job.
        * Skip / Skip All continue with the remaining valid items. Both are
          offered when the batch has more than one item, matching Nautilus
          ``show_skip_dialog``; with a pre-filtered batch they behave the same.
        """
        heading = (
            _("You cannot move a folder into itself.")
            if move
            else _("You cannot copy a folder into itself.")
        )
        body = _("The destination folder is inside the source folder.")
        dialog = Adw.AlertDialog.new(heading, body)
        dialog.add_response("cancel", _("Cancel"))
        if total_count > 1:
            dialog.add_response("skip", _("Skip"))
            if invalid_count > 1 or total_count > invalid_count:
                dialog.add_response("skip_all", _("Skip All"))
            dialog.set_default_response("skip")
        else:
            dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dialog, response: str) -> None:
            dialog.close()
            if response in ("skip", "skip_all"):
                on_skip()

        dialog.connect("response", _on_response)
        self._present_alert_dialog(dialog)

    def _partition_clipboard_entries(
        self,
        entries: List[FileEntry],
        source_dir: str,
        destination_dir: str,
        *,
        remote: bool,
    ) -> Tuple[List[Tuple[str, str, FileEntry]], List[FileEntry]]:
        """Split clipboard entries into transferable items and into-itself folders."""
        valid: List[Tuple[str, str, FileEntry]] = []
        invalid: List[FileEntry] = []
        for entry in entries:
            if remote:
                source_path = self._resolve_remote_entry_path(source_dir, entry)
                destination_path = self._resolve_remote_entry_path(destination_dir, entry)
            else:
                source_path = os.path.join(source_dir, entry.name)
                destination_path = os.path.join(destination_dir, entry.name)
            into_itself = opens_as_folder(entry) and self._is_path_into_itself(
                source_path, destination_path, posix=remote
            )
            if not into_itself and entry.is_dir and not remote:
                # The destination may lead back into the folder through a
                # link. shutil.move() compares the paths as text only: it
                # would copy the folder into itself, then delete it with the
                # copy. (The daemon resolves remote paths itself.)
                into_itself = self._is_path_into_itself(
                    os.path.realpath(source_path),
                    os.path.join(os.path.realpath(destination_dir), entry.name),
                    posix=False,
                )
            if into_itself:
                invalid.append(entry)
            else:
                valid.append((source_path, destination_path, entry))
        return valid, invalid

    def _perform_local_clipboard_operation(
        self,
        entries: List[FileEntry],
        source_dir: str,
        destination_dir: str,
        move: bool,
        on_started: Optional[Callable[[], None]] = None,
    ) -> None:
        source_dir_norm = self._normalize_local_path(source_dir)
        destination_dir_norm = self._normalize_local_path(destination_dir)
        valid, invalid = self._partition_clipboard_entries(
            entries, source_dir_norm, destination_dir_norm, remote=False
        )

        def _run(work_items: List[Tuple[str, str, FileEntry]]) -> None:
            if not work_items:
                return
            if on_started is not None:
                on_started()

            destination_base = pathlib.Path(destination_dir_norm)
            destination_base.mkdir(parents=True, exist_ok=True)

            completed = 0
            errors: List[str] = []

            for source_path, destination_path, entry in work_items:
                try:
                    if move:
                        shutil.move(source_path, destination_path)
                    else:
                        dest = pathlib.Path(destination_path)
                        if entry.is_dir:
                            if dest.exists():
                                raise FileExistsError(
                                    _("{name} already exists").format(name=entry.name)
                                )
                            shutil.copytree(source_path, destination_path)
                        else:
                            if dest.exists():
                                raise FileExistsError(
                                    _("{name} already exists").format(name=entry.name)
                                )
                            shutil.copy2(source_path, destination_path)
                    completed += 1
                except FileExistsError as exc:
                    errors.append(str(exc))
                except Exception as exc:
                    errors.append(f"{entry.name}: {exc}")

            if completed:
                if work_items:
                    self._pending_highlights[self._left_pane] = work_items[0][2].name
                GLib.idle_add(self._refresh_local_listing, destination_dir_norm)
                if move and destination_dir_norm != source_dir_norm:
                    GLib.idle_add(self._refresh_local_listing, source_dir_norm)
                message = (
                    ngettext("Moved {count} item", "Moved {count} items", completed)
                    if move
                    else ngettext(
                        "Copied {count} item", "Copied {count} items", completed
                    )
                ).format(count=completed)
                self._left_pane.show_toast(message)

            if errors:
                self._left_pane.show_toast(
                    _("Local copy or move failed: {error}").format(error=errors[0])
                )

        if not invalid:
            _run(valid)
            return

        self._confirm_into_itself_skip(
            move=move,
            total_count=len(entries),
            invalid_count=len(invalid),
            on_skip=lambda: _run(valid),
        )

    def _perform_remote_clipboard_operation(
        self,
        entries: List[FileEntry],
        source_dir: str,
        destination_dir: str,
        move: bool,
        on_started: Optional[Callable[[], None]] = None,
        pane: Optional[FilePane] = None,
    ) -> None:
        """Copy or move within the server *pane* (default: the right pane)
        browses, as cut/paste and drops inside one pane do."""
        if not entries:
            return
        if pane is None:
            pane = self._right_pane
        manager = self._manager_for(pane)
        if manager is None:
            pane.show_toast(_("Remote connection unavailable"))
            return

        valid, invalid = self._partition_clipboard_entries(
            entries, source_dir, destination_dir, remote=True
        )

        def _run(work_items: List[Tuple[str, str, FileEntry]]) -> None:
            if not work_items:
                return
            if on_started is not None:
                on_started()

            operation = "move" if move else "copy"
            total_files = len(work_items)

            for source_path, destination_path, entry in work_items:
                future = manager.copy_remote(
                    source_path,
                    destination_path,
                    recursive=entry.is_dir,
                    move=move,
                )
                self._show_progress_dialog(
                    operation,
                    entry.name,
                    future,
                    total_files=total_files,
                    source_path=source_path,
                    destination_path=destination_path,
                    **({"manager": manager, "source_pane": pane}
                       if pane is not self._right_pane else {}),
                )
                self._attach_refresh(
                    future,
                    refresh_remote=pane,
                    highlight_name=entry.name,
                )

        if not invalid:
            _run(valid)
            return

        self._confirm_into_itself_skip(
            move=move,
            total_count=len(entries),
            invalid_count=len(invalid),
            on_skip=lambda: _run(valid),
        )

    def _perform_pane_to_pane_remote_operation(
        self,
        entries: List[FileEntry],
        source_dir: str,
        destination_dir: str,
        move: bool,
        *,
        source_pane: FilePane,
        destination_pane: FilePane,
        on_started: Optional[Callable[[], None]] = None,
    ) -> None:
        """Copy or move between two panes that each browse a server (#1356).

        The daemon moves the bytes from one SFTP session to the other; when
        both panes browse the same server it copies there instead, so the
        server can copy for itself. When names already exist in the
        destination, the user chooses to skip or replace them, as for a
        download (#1431); replaced folders merge.
        """
        if not entries:
            return
        source_manager = self._manager_for(source_pane)
        destination_manager = self._manager_for(destination_pane)
        if source_manager is None or destination_manager is None:
            destination_pane.show_toast(_("Remote connection unavailable"))
            return

        if self._same_server(source_pane, destination_pane):
            valid, invalid = self._partition_clipboard_entries(
                entries, source_dir, destination_dir, remote=True
            )
        else:
            valid = [
                (
                    self._resolve_remote_entry_path(source_dir, entry),
                    posixpath.join(destination_dir or "/", entry.name),
                    entry,
                )
                for entry in entries
            ]
            invalid = []

        def _start(
            work_items: List[Tuple[str, str, FileEntry]], replace: bool
        ) -> None:
            if not work_items:
                return
            if on_started is not None:
                on_started()
            operation = "move" if move else "copy"
            for source_path, destination_path, entry in work_items:
                future = source_manager.copy_remote(
                    source_path,
                    destination_path,
                    recursive=entry.is_dir,
                    move=move,
                    destination_manager=destination_manager,
                    overwrite=replace,
                )
                self._show_progress_dialog(
                    operation,
                    entry.name,
                    future,
                    total_files=len(work_items),
                    source_path=source_path,
                    destination_path=destination_path,
                    manager=source_manager,
                    source_pane=source_pane,
                    destination_pane=destination_pane,
                )
                self._note_transfer_backends(
                    getattr(self, "_aggregate_dialog", None),
                    source_manager, destination_manager,
                )
                self._attach_refresh(
                    future,
                    refresh_remote=destination_pane,
                    highlight_name=entry.name,
                )
                if move:
                    self._attach_refresh(future, refresh_remote=source_pane)

        def _run(work_items: List[Tuple[str, str, FileEntry]]) -> None:
            if not work_items:
                return
            by_pair = {(item[0], item[1]): item for item in work_items}
            self._check_file_conflicts(
                list(by_pair),
                "copy",
                lambda pairs, *, replace: _start(
                    [by_pair[pair] for pair in pairs], replace
                ),
                remote_pane=destination_pane,
            )

        if not invalid:
            _run(valid)
            return

        self._confirm_into_itself_skip(
            move=move,
            total_count=len(entries),
            invalid_count=len(invalid),
            on_skip=lambda: _run(valid),
        )

    def _perform_local_to_remote_clipboard_operation(
        self,
        entries: List[FileEntry],
        source_dir: str,
        destination_dir: str,
        move: bool,
    ) -> None:
        source_dir_norm = self._normalize_local_path(source_dir)
        paths: List[pathlib.Path] = []
        for entry in entries:
            path = pathlib.Path(source_dir_norm) / entry.name
            if path.exists():
                paths.append(path)
        if not paths:
            self._left_pane.show_toast(_("Files are no longer available"))
            return

        payload = {"paths": paths, "destination": destination_dir}
        user_data = None
        if move:
            user_data = {
                "move_sources": paths,
                "move_source_dir": source_dir_norm,
            }
        self._on_request_operation(self._left_pane, "upload", payload, user_data=user_data)


    def _perform_remote_to_local_clipboard_operation(
        self,
        entries: List[FileEntry],
        source_dir: str,
        destination_dir: str,
        move: bool,
    ) -> None:
        """Paste copied/cut remote entries into the local pane by downloading
        them — reuses the existing ``download`` handler (files + directories,
        conflict checks, progress dialog, refresh, and cut → remote delete)."""
        if not entries:
            return
        if getattr(self, "_manager", None) is None:
            self._left_pane.show_toast(_("Remote connection unavailable"))
            return

        destination = pathlib.Path(self._normalize_local_path(destination_dir))
        payload = {
            "entries": entries,
            "directory": source_dir,
            "destination": destination,
        }
        user_data = None
        if move:
            sources = [self._resolve_remote_entry_path(source_dir, e) for e in entries]
            user_data = {
                "move_remote_sources": sources,
                "move_remote_pane": self._right_pane,
            }
        self._on_request_operation(self._right_pane, "download", payload, user_data=user_data)


    def _open_path_in_editor(self, pane: FilePane, path: str, name: str) -> None:
        """Open a (typically just-created) file in the text editor. Best-effort —
        the file already exists on disk/remote regardless of whether this opens."""
        try:
            is_local = self._is_local_pane(pane)
            daemon_file_service = None
            manager = None if is_local else self._manager_for(pane)
            if not is_local:
                make_service = getattr(manager, "make_file_editor_service", None) if manager else None
                if make_service is not None:
                    try:
                        daemon_file_service = make_service(path)
                    except Exception:
                        logger.debug("Could not build daemon file editor service", exc_info=True)
            editor = RemoteFileEditorWindow(
                parent=self,
                file_path=path,
                file_name=name,
                is_local=is_local,
                sftp_manager=manager,
                daemon_file_service=daemon_file_service,
                file_manager_window=self,
                # The local pane is refreshed by the editor itself.
                on_saved=None if is_local else lambda: self._force_refresh_pane(pane),
            )
            editor.present()
        except Exception as e:
            logger.debug("Failed to open new file in editor: %s", e)


    @staticmethod
    def _transfer_item_succeeded(completed: Future, index: Optional[int]) -> bool:
        """Whether *completed* (or item *index* of a batch transfer) succeeded."""
        try:
            result = completed.result()
        except Exception:
            return False
        succeeded = getattr(result, "succeeded", None)
        if index is not None and callable(succeeded):
            return bool(succeeded(index))
        return True

    def _schedule_local_move_cleanup(
        self,
        future: Future,
        source_path: pathlib.Path,
        source_dir: str,
        *,
        index: Optional[int] = None,
    ) -> None:
        def _cleanup(completed: Future, path: pathlib.Path = source_path, base_dir: str = source_dir) -> None:
            if not self._transfer_item_succeeded(completed, index):
                return
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except FileNotFoundError:
                pass
            except Exception as exc:
                GLib.idle_add(self._left_pane.show_toast, _("Failed to remove {name}: {error}").format(name=path.name, error=exc))
            GLib.idle_add(self._refresh_local_listing, base_dir)

        future.add_done_callback(_cleanup)

    def _schedule_remote_move_cleanup(
        self,
        future: Future,
        source_path: str,
        pane: FilePane,
        *,
        index: Optional[int] = None,
    ) -> None:
        # The server the files are on now. The transfer runs in the
        # background, and the pane may show another server by the time it
        # ends: the originals must never be removed there.
        source_manager = self._manager_for(pane)

        def _notice(completed):
            if getattr(completed, "_sshpilot_originals_kept_notice", False):
                return
            completed._sshpilot_originals_kept_notice = True
            GLib.idle_add(
                pane.show_toast,
                _("The move ended as a copy: the originals could not be removed"),
            )

        def _cleanup(completed: Future, path: str = source_path, target_pane: FilePane = pane) -> None:
            if not self._transfer_item_succeeded(completed, index):
                return
            # Move sources may be files or trees; recursive handles both. The
            # download dialog is still up for the rest of the batch, so keep
            # this background delete off the shared progress signal.
            manager = source_manager
            if manager is None:
                return
            current = self._manager_for(target_pane)
            if current is not manager:
                source_id = getattr(manager, "_connection_id", None)
                same_server = (
                    current is not None
                    and isinstance(source_id, str)
                    and getattr(current, "_connection_id", None) == source_id
                )
                if not same_server:
                    # The pane left that server and its connection is
                    # closing: the originals stay, the move ends as a copy.
                    logger.info(
                        "Not removing %s after the move: its pane shows another server now",
                        path,
                    )
                    _notice(completed)
                    return
                # Reconnected to the same server: remove them through the
                # connection the pane has now.
                manager = current
            try:
                cleanup_future = manager.remove(path, recursive=True, report_progress=False)
            except Exception:
                _notice(completed)
                return

            def _removed(result):
                try:
                    result.result()
                except Exception:
                    _notice(completed)

            cleanup_future.add_done_callback(_removed)
            self._attach_refresh(cleanup_future, refresh_remote=target_pane)

        future.add_done_callback(_cleanup)

    def _on_progress_dialog_closed(self, dialog) -> None:
        """Drop our reference when a finished transfer's details close.

        Closing a running transfer's details only hides them: it carries on
        in the background and the window keeps feeding it progress.
        """
        is_reusable = getattr(dialog, "is_reusable", None)
        if callable(is_reusable) and is_reusable():
            return
        if getattr(self, "_aggregate_dialog", None) is dialog:
            self._aggregate_dialog = None
        transfer_dialogs = self._open_transfer_dialogs()
        if dialog in transfer_dialogs:
            transfer_dialogs.remove(dialog)
        if getattr(self, "_progress_dialog", None) is dialog:
            self._progress_dialog = transfer_dialogs[-1] if transfer_dialogs else None

    @staticmethod
    def _format_transfer_size(num_bytes: float) -> str:
        """Match ``DaemonSftpManager._format_size`` for progress status text."""
        size = float(num_bytes)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024 or unit == "TB":
                return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
            size /= 1024
        return f"{size:.1f} TB"

    def _settle_run_future(self, run: "_ProgressRun", future_result: Future) -> None:
        """Account for one finished future of *run*; end the run with the last.

        Runs on the main loop, once per future. The outcome is decided only
        when every registered future has been accounted for here.
        """
        if future_result in run.settled:
            return
        run.settled.add(future_result)
        dialog = run.dialog
        last = not run.running()
        if last:
            run.disconnect()
        if dialog is None:
            return
        if dialog.operation_type == "delete":
            if not future_result.cancelled():
                self._complete_delete_progress(future_result, dialog)
            return
        try:
            exception = None if future_result.cancelled() else future_result.exception()
        except CancelledError:
            exception = None
        if future_result.cancelled() or isinstance(exception, TransferCancelledException):
            # The daemon confirmed a cancel (the backend reports it as an
            # error): neither a success nor a failure of that file.
            run.cancelled += 1
            self._settle_batch_transfer(future_result, success=False, run=run)
        elif exception is not None:
            self._settle_batch_transfer(future_result, success=False, run=run)
            filename = run.future_to_filename.get(future_result, "unknown file")
            logger.error("Transfer failed for %s: %s", filename, exception)
            failed = getattr(dialog, "_failed_files", None)
            if failed is not None:
                failed.append((filename, str(exception)))
        else:
            self._settle_batch_transfer(future_result, success=True, run=run)
            # Counted now, not on a later idle: the run's summary may be
            # written by this very call.
            dialog.set_files_completed(dialog.files_completed + 1)
        if not last or dialog.is_cancelled:
            return
        failed = list(getattr(dialog, "_failed_files", None) or [])
        if run.cancelled and not failed and dialog.files_completed == 0:
            # Every file was cancelled: the run was.
            dialog.mark_cancelled()
            return
        if not failed:
            dialog.show_completion(success=True)
            return
        total = max(dialog.total_files, len(run.futures))
        if len(failed) >= total:
            dialog.show_completion(success=False, error_message=failed[0][1])
            return
        dialog.show_completion(
            success=False,
            error_message=ngettext(
                "{count} of {total} file could not be transferred",
                "{count} of {total} files could not be transferred",
                total,
            ).format(count=len(failed), total=total),
        )

    def _reset_batch_progress_state(self) -> None:
        self._batch_expected: Dict[str, Optional[int]] = {}
        self._batch_active_bytes: Dict[str, Tuple[int, int]] = {}
        self._batch_settled_bytes: Dict[str, Tuple[int, int]] = {}
        # key -> (filename, source_path, destination_path)
        self._batch_file_meta: Dict[str, Tuple[str, Optional[str], Optional[str]]] = {}
        self._batch_focused_key: Optional[str] = None

    def _batch_state(self, run: Optional["_ProgressRun"]):
        """(dialog, expected, active, settled, meta) of *run*, or of the
        window's current batch when no run is given."""
        if run is not None:
            return (run.dialog, run.batch_expected, run.batch_active_bytes,
                    run.batch_settled_bytes, run.batch_file_meta)
        return (
            getattr(self, "_aggregate_dialog", None),
            getattr(self, "_batch_expected", None),
            getattr(self, "_batch_active_bytes", {}),
            getattr(self, "_batch_settled_bytes", {}),
            getattr(self, "_batch_file_meta", {}),
        )

    def _focus_batch_transfer(self, key: str, *, force: bool = False,
                              run: Optional["_ProgressRun"] = None) -> None:
        """Point the dialog's name / From / To labels at one batch member."""
        dialog, _expected, _active, _settled, metas = self._batch_state(run)
        meta = metas.get(key)
        if dialog is None or meta is None:
            return
        focused = run.batch_focused_key if run is not None else getattr(self, "_batch_focused_key", None)
        if not force and focused == key:
            return
        filename, source_path, destination_path = meta
        if run is not None:
            run.batch_focused_key = key
        else:
            self._batch_focused_key = key
        try:
            dialog.set_operation_details(
                total_files=dialog.total_files or 1,
                filename=filename,
            )
            if source_path or destination_path:
                dialog.set_paths(source_path, destination_path)
        except (AttributeError, RuntimeError, GLib.Error):
            pass

    def _focus_next_active_batch_transfer(self, exclude_key: Optional[str] = None,
                                          run: Optional["_ProgressRun"] = None) -> None:
        """After a file finishes, show another still-active transfer if needed."""
        _dialog, expected, active, settled, _meta = self._batch_state(run)
        focused = run.batch_focused_key if run is not None else getattr(self, "_batch_focused_key", None)
        if focused and focused != exclude_key and focused in active:
            return
        for key in active:
            if key != exclude_key:
                self._focus_batch_transfer(key, force=True, run=run)
                return
        # Nothing active yet — fall back to any unfinished expected key.
        for key in expected or {}:
            if key != exclude_key and key not in settled:
                self._focus_batch_transfer(key, force=True, run=run)
                return

    def _publish_batch_transfer_progress(self, run: Optional["_ProgressRun"] = None) -> None:
        """Push aggregated batch bytes + an honest status string into the dialog."""
        dialog, expected, active, settled, _meta = self._batch_state(run)
        if dialog is None or dialog.is_cancelled:
            return
        batch = aggregate_batch_bytes(
            expected=expected or {},
            active=active,
            settled=settled,
            files_completed=dialog.files_completed,
            total_files=dialog.total_files,
        )
        try:
            dialog.on_bytes(batch.bytes_done, batch.bytes_total or 0)
            if batch.bytes_total is not None and batch.bytes_total > 0:
                message = _("Transferred {done} of {total}").format(
                    done=self._format_transfer_size(batch.bytes_done),
                    total=self._format_transfer_size(batch.bytes_total),
                )
            else:
                message = _("Transferred {size}").format(
                    size=self._format_transfer_size(batch.bytes_done),
                )
            if batch.fraction is not None:
                dialog.update_progress(batch.fraction, message)
            else:
                dialog.update_progress(0.0, message)
        except (AttributeError, RuntimeError, GLib.Error):
            pass

    def _settle_batch_transfer(self, future_result: Future, *, success: bool,
                               run: Optional["_ProgressRun"] = None) -> None:
        """Move a finished transfer's bytes from active → settled for aggregation."""
        key = progress_key_for_future(future_result)
        _dialog, expected, active, settled, _meta = self._batch_state(run)
        if expected is None:
            return
        if key in settled:
            return
        if key in active:
            done, total = active.pop(key)
        else:
            done = 0
            total = 0
            if success:
                try:
                    result = future_result.result()
                    if isinstance(result, int) and result >= 0:
                        done = result
                except Exception:
                    pass
            exp = expected.get(key)
            if isinstance(exp, int) and exp > 0:
                total = exp
                if done <= 0 and success:
                    done = exp
        if success and done <= 0 and total > 0:
            done = total
        if done > 0 or total > 0:
            settled[key] = (done, total if total > 0 else done)
        self._focus_next_active_batch_transfer(exclude_key=key, run=run)
        self._publish_batch_transfer_progress(run=run)

    def _embedded_dialog_parent(self) -> Optional[Gtk.Widget]:
        """Where dialogs go while embedded: the window the tab is in now.

        A file manager tab can move into a window of its own (Open in New
        Window); its dialogs follow it there instead of opening over the
        main window. Before the content is rooted, the tab's main window.
        """
        if self._embedded_parent is None:
            return None
        content = getattr(self, "_toolbar_view", None)
        try:
            root = content.get_root() if content is not None else None
        except Exception:
            root = None
        if isinstance(root, Gtk.Window) and root is not self:
            return root
        return self._embedded_parent

    def _progress_dialog_parent(self) -> Gtk.Widget:
        if self._embedded_parent is not None:
            return self._embedded_dialog_parent()
        try:
            transient = self.get_transient_for()
            if transient is not None:
                return transient
        except Exception:
            pass
        return self

    def _pane_host_label(self, pane=None) -> str:
        """The server name a pane's dialogs show (default: the right pane's)."""
        left_connection = self.__dict__.get("_left_connection")
        if left_connection is not None and pane is getattr(self, "_left_pane", None):
            return self._connection_display_name(left_connection)
        return (str(self._nickname).strip() if self._nickname else '') or self._host

    def _present_progress_dialog(
        self,
        operation_type: str,
        *,
        total_files: int,
        filename: Optional[str],
        source_pane=None,
        destination_pane=None,
    ) -> SFTPProgressDialog:
        """Create and show a fresh progress dialog.

        *source_pane* names the server the operation reads from; a different
        *destination_pane* (a copy between two servers) names where it lands.
        """
        logger.debug("Creating progress dialog")
        dialog_parent = self._progress_dialog_parent()
        host_label = self._pane_host_label(source_pane)
        destination_label = (
            self._pane_host_label(destination_pane)
            if destination_pane is not None else None
        )
        dialog = SFTPProgressDialog(
            parent=dialog_parent, operation_type=operation_type, host_label=host_label,
            **({"destination_host_label": destination_label} if destination_label else {}),
        )
        dialog.connect("closed", self._on_progress_dialog_closed)
        dialog.set_operation_details(total_files=total_files, filename=filename)
        # Not presented: an Adw dialog is modal and locked the file manager
        # for the whole transfer. The toolbar's transfer indicator lists it;
        # its Details button presents this dialog on demand.
        indicator = self.__dict__.get("_transfer_indicator")
        if indicator is not None:
            indicator.add(dialog)
        else:
            self._present_transfer_dialog(dialog)
        return dialog

    def _present_transfer_dialog(self, dialog) -> None:
        dialog_parent = self._progress_dialog_parent()
        try:
            if _HAS_ALERT_DIALOG:
                dialog.present(dialog_parent)
            else:
                dialog.present()
        except Exception as exc:
            logger.debug("Failed to present the transfer details: %s", exc)

    def _show_transfer_details(self, dialog) -> None:
        """The indicator's Details: the transfer's progress dialog."""
        self._present_transfer_dialog(dialog)

    def _own_tab_page(self):
        """The tab this file manager is shown in, wherever it is now."""
        if self._embedded_parent is None:
            return None
        content = getattr(self, "_toolbar_view", None)
        try:
            tab_view = content.get_ancestor(Adw.TabView) if content is not None else None
            if tab_view is None:
                return None
            pages = tab_view.get_pages()
            for index in range(pages.get_n_items()):
                page = pages.get_item(index)
                child = page.get_child() if page is not None else None
                if child is not None and (child is content or content.is_ancestor(child)):
                    return page
        except Exception:
            logger.debug("Finding the file manager's tab failed", exc_info=True)
        return None

    # Marks a tab whose indicator shows this file manager's transfers.
    _TAB_FACE_ATTR = "_sshpilot_fm_transfer_face"

    def _update_tab_indicator(
        self, state: str, fraction: Optional[float], tooltip: Optional[str]
    ) -> bool:
        """Show the transfers on the tab too: it is what stays visible while
        another tab is in front. The same ring as the toolbar button, a
        spinner until a size is known, a warning after a failure.

        Returns whether the tab took it; the indicator tells again otherwise
        (the tab was between windows, say).
        """
        page = self._own_tab_page()
        if page is None:
            return False
        try:
            if state == "idle":
                page.set_loading(False)
                if getattr(page, self._TAB_FACE_ATTR, False):
                    self._restore_tab_indicator(page)
                return True
            if state == "failed":
                from sshpilot import icon_utils

                icon = icon_utils.new_gicon_from_icon_name("dialog-warning-symbolic")
                tooltip = _("Transfer Failed")
            elif fraction is None:
                icon = getattr(page, "_sshpilot_group_indicator_icon", None)
            else:
                from .file_manager.transfer_indicator import progress_ring_icon

                icon = progress_ring_icon(
                    fraction, self._tab_text_colour(page), self._tab_scale(page)
                )
            setattr(page, self._TAB_FACE_ATTR, True)
            page.set_loading(state == "running" and fraction is None)
            page.set_indicator_icon(icon)
            page.set_indicator_tooltip(tooltip or "")
            return True
        except Exception:
            logger.debug("Updating the tab's transfer indicator failed", exc_info=True)
            return False

    @staticmethod
    def _restore_tab_indicator(page) -> None:
        """Give the tab back what it shows now without transfers: its group
        colour as it is today (it may have changed while they ran)."""
        icon = getattr(page, "_sshpilot_group_indicator_icon", None)
        page.set_indicator_icon(icon)
        page.set_indicator_tooltip(_("Group color") if icon is not None else "")
        setattr(page, FileManagerWindow._TAB_FACE_ATTR, False)

    def _tab_text_colour(self, page):
        """The colour the tab's label is drawn in: the tab bar's, which can
        differ from the content area below it."""
        widget = None
        try:
            root = page.get_child().get_root()
            widget = getattr(root, "tab_bar", None)
            if widget is None:
                widget = page.get_child().get_ancestor(Adw.TabView)
            return widget.get_color()
        except Exception:
            return self._toolbar_view.get_color()

    @staticmethod
    def _tab_scale(page) -> int:
        try:
            return page.get_child().get_scale_factor()
        except Exception:
            return 1

    def _on_transfer_finished(self, dialog) -> None:
        """A transfer long enough to show in the indicator finished (Nautilus
        shows a toast too); a download offers to show where it landed."""
        snap = dialog.snapshot()
        toast = Adw.Toast.new(snap.get("title") or _("Transfer Complete"))
        if snap.get("can_locate"):
            toast.set_button_label(_("Show in Files"))
            toast.connect("button-clicked", lambda *_a: dialog.open_location())
        try:
            self._toast_overlay.add_toast(toast)
        except (AttributeError, RuntimeError, GLib.Error):
            pass

    def _on_transfer_failed(self, dialog) -> None:
        """A background transfer failed: say so, with a way to the details."""
        snap = dialog.snapshot()
        toast = Adw.Toast.new(snap.get("title") or _("Transfer Failed"))
        toast.set_priority(Adw.ToastPriority.HIGH)
        toast.set_timeout(8)
        toast.set_button_label(_("Details"))
        toast.connect("button-clicked", lambda *_a: self._show_transfer_details(dialog))
        try:
            self._toast_overlay.add_toast(toast)
        except (AttributeError, RuntimeError, GLib.Error):
            pass

    def _transfer_retry(self, operation_type, items, remote_pane, **batch_kwargs):
        """The transfers panel's Retry for a failed batch: the same items to
        the same place, through the same path. A retried move copies only;
        its originals stay where they were.

        The pane may show another server by the time Retry is clicked; the
        retry is only for the server the transfer went to, never the one
        the pane shows now."""
        try:
            origin_key, origin_name = self.pane_location(remote_pane)
        except Exception:
            origin_key, origin_name = None, ""

        def _toast(text: str) -> None:
            toast_pane = remote_pane or getattr(self, "_right_pane", None)
            if toast_pane is not None:
                toast_pane.show_toast(text)

        def _retry() -> None:
            try:
                current_key = self.pane_location(remote_pane)[0]
            except Exception:
                current_key = None
            if origin_key is None or current_key != origin_key:
                _toast(
                    _("Could not retry: the pane no longer shows {host}").format(host=origin_name)
                    if origin_name else
                    _("Could not retry: the pane shows another server now")
                )
                raise RuntimeError("retry target changed")
            try:
                self._start_transfer_batch(
                    operation_type, items, remote_pane=remote_pane, **batch_kwargs
                )
            except OSError as exc:
                _toast(_("Could not retry: {error}").format(error=safe_display_text(str(exc))))
                raise

        return _retry

    def _start_transfer_batch(
        self,
        operation_type: str,
        items: List[Tuple[str, str, bool]],
        *,
        refresh_remote: Optional[FilePane] = None,
        refresh_local_path: Optional[str] = None,
        highlight_name: Optional[str] = None,
        remote_pane: Optional[FilePane] = None,
    ) -> Future:
        """Upload or download ``(local, remote, recursive)`` items as one daemon transfer.

        *remote_pane* is the pane whose server the transfer talks to; it
        defaults to *refresh_remote*, then the right pane.

        The dialog follows that one transfer: bar and speed from its byte
        counts, the file counter from finished items, completion when the
        transfer ends. The returned future resolves with a
        ``TransferBatchResult`` (see ``_schedule_*_move_cleanup``).
        """
        upload = operation_type == "upload"
        direction = TransferDirection.UPLOAD if upload else TransferDirection.DOWNLOAD
        logger.info("Starting %s of %d item(s) as one transfer", operation_type, len(items))
        if remote_pane is None:
            remote_pane = (
                refresh_remote if refresh_remote is not None
                else getattr(self, "_right_pane", None)
            )
        manager = self._manager_for(remote_pane)
        if manager is None:
            raise OSError(_("Remote connection unavailable"))
        future = manager.transfer_batch(direction, items)

        def _names(index: int) -> Tuple[str, str, str]:
            local, remote, _recursive = items[index]
            source, destination = (local, remote) if upload else (remote, local)
            name = os.path.basename(source.rstrip("/")) or source
            return name, source, destination

        # A running dialog belongs to its own transfer; leave it up and stack
        # this one. Finished or dismissed batch dialogs are replaced.
        transfer_dialogs = self._open_transfer_dialogs()
        for previous in list(transfer_dialogs):
            if previous.is_reusable():
                continue
            try:
                previous.close()
            except (AttributeError, RuntimeError):
                pass
            if previous in transfer_dialogs:
                transfer_dialogs.remove(previous)
        name, source, destination = _names(0)
        dialog = self._present_progress_dialog(
            operation_type, total_files=len(items), filename=name,
            **({"source_pane": remote_pane} if remote_pane is not self.__dict__.get("_right_pane") else {}),
        )
        transfer_dialogs.append(dialog)
        self._progress_dialog = dialog
        dialog.set_paths(source, destination)
        dialog.set_future(future)
        self._note_transfer_backends(dialog, manager)

        dialog.retry_transfer = self._transfer_retry(
            operation_type, items, remote_pane,
            refresh_remote=refresh_remote,
            refresh_local_path=refresh_local_path,
            highlight_name=highlight_name,
        )

        key = progress_key_for_future(future)
        state = {"focused": 0}

        def _on_bytes(_manager, done, total, progress_key="") -> None:
            if progress_key != key or dialog.is_cancelled:
                return
            done_n, total_n = int(done or 0), int(total or 0)
            dialog.on_bytes(done_n, total_n)
            if total_n > 0:
                message = _("Transferred {done} of {total}").format(
                    done=self._format_transfer_size(done_n),
                    total=self._format_transfer_size(total_n),
                )
                dialog.update_progress(min(1.0, done_n / total_n), message)
            else:
                message = _("Transferred {size}").format(
                    size=self._format_transfer_size(done_n),
                )
                dialog.update_progress(0.0, message)

        def _on_items(_manager, done, total, progress_key="") -> None:
            if progress_key != key or dialog.is_cancelled:
                return
            done_n = int(done or 0)
            dialog.set_files_completed(done_n)
            if done_n < len(items) and done_n != state["focused"]:
                state["focused"] = done_n
                name, source, destination = _names(done_n)
                dialog.set_operation_details(total_files=len(items), filename=name)
                dialog.set_paths(source, destination)

        handler_ids = [
            manager.connect("progress-bytes", _on_bytes),
            manager.connect("progress-items", _on_items),
        ]

        def _finish(completed: Future) -> bool:
            for handler_id in handler_ids:
                try:
                    manager.disconnect(handler_id)
                except (TypeError, RuntimeError, AttributeError):
                    pass
            if dialog.is_cancelled:
                return False
            try:
                result = completed.result()
            except (TransferCancelledException, CancelledError):
                dialog.mark_cancelled()
                return False
            except Exception as exc:
                dialog.show_completion(success=False, error_message=format_transfer_start_error(exc))
                return False
            if result.cancelled:
                dialog.mark_cancelled()
                return False
            dialog.set_files_completed(result.items_done)
            failures = result.failures
            if result.error is not None:
                dialog.show_completion(success=False, error_message=result.error)
            elif not failures:
                dialog.show_completion(success=True)
            elif len(items) == 1:
                dialog.show_completion(success=False, error_message=failures[0])
            else:
                dialog.show_completion(
                    success=False,
                    # The noun counts the whole selection ("1 of 25 files").
                    error_message=ngettext(
                        "{count} of {total} file could not be transferred",
                        "{count} of {total} files could not be transferred",
                        len(items),
                    ).format(count=len(failures), total=len(items)),
                )
            return False

        future.add_done_callback(lambda completed: GLib.idle_add(_finish, completed))
        self._attach_refresh(
            future,
            refresh_remote=refresh_remote,
            refresh_local_path=refresh_local_path,
            highlight_name=highlight_name,
        )
        return future

    def _show_progress_dialog(
        self,
        operation_type: str,
        filename: str,
        future: Future,
        total_files: int = 1,
        source_path: Optional[str] = None,
        destination_path: Optional[str] = None,
        expected_bytes: Optional[int] = None,
        manager: Any = None,
        source_pane=None,
        destination_pane=None,
    ) -> None:
        """Show and manage the progress dialog for a file operation.

        *manager* is the backend whose progress signals drive the dialog
        (default: the right pane's); *source_pane* / *destination_pane* name
        the servers in its text. Futures of one kind on one backend join the
        running run (its dialog); anything else starts a new run, and the
        older one carries on in the background with its own state.
        """
        if manager is None:
            manager = self._manager
        run = self.__dict__.get("_progress_run")
        try:
            logger.debug("_show_progress_dialog called for %s %s", operation_type, filename)
            reuse = (
                run is not None
                and run.dialog is not None
                and run.dialog is getattr(self, "_aggregate_dialog", None)
                and run.dialog.is_reusable()
                and run.dialog.operation_type == operation_type
                # Its progress listeners are on one backend.
                and run.manager is manager
            )
            if not reuse:
                previous = getattr(self, "_aggregate_dialog", None)
                if previous is not None:
                    try:
                        # Only hides it: a running transfer goes on.
                        previous.close()
                    except (AttributeError, RuntimeError):
                        pass
                dialog = self._present_progress_dialog(
                    operation_type, total_files=total_files, filename=filename,
                    **(
                        {"source_pane": source_pane, "destination_pane": destination_pane}
                        if source_pane is not None or destination_pane is not None else {}
                    ),
                )
                run = _ProgressRun(dialog, manager)
                self._connect_run(run)
                self._progress_run = run
                self._aggregate_dialog = dialog
                # The window's batch fields follow the current run (helpers
                # called without a run read them).
                self._batch_expected = run.batch_expected
                self._batch_active_bytes = run.batch_active_bytes
                self._batch_settled_bytes = run.batch_settled_bytes
                self._batch_file_meta = run.batch_file_meta
                self._batch_focused_key = None
                self._active_futures = run.futures
                self._future_to_filename = run.future_to_filename

            # Keep the file counter in sync. Name / From / To are owned by
            # ``_focus_batch_transfer`` so a multi-file start loop does not
            # leave the dialog stuck on the last registered path.
            run.dialog.set_operation_details(total_files=total_files)
            run.dialog.set_future(future)
            self._note_transfer_backends(run.dialog, manager)
        except Exception as exc:
            logger.error("Error in _show_progress_dialog: %s", exc, exc_info=True)
            return

        if future not in run.futures:
            run.futures.append(future)
        run.future_to_filename[future] = filename
        key = progress_key_for_future(future)
        exp = int(expected_bytes) if expected_bytes is not None and expected_bytes > 0 else None
        first_in_batch = key not in run.batch_expected and not run.batch_expected
        run.batch_expected[key] = exp
        run.batch_file_meta[key] = (filename, source_path, destination_path)
        # Show the first file immediately; later files update the labels when
        # their progress-bytes arrive (or when a prior file settles).
        if first_in_batch or total_files <= 1:
            self._focus_batch_transfer(key, force=True, run=run)
        if exp is not None and total_files > 1:
            self._publish_batch_transfer_progress(run=run)

        # Also update current_future for backward compatibility
        self._current_future = future

        def _on_complete(future_result, run=run) -> None:
            def _settle() -> bool:
                try:
                    self._settle_run_future(run, future_result)
                except (AttributeError, RuntimeError, GLib.Error):
                    logger.debug("Settling a transfer failed", exc_info=True)
                if not any(r.running() for r in self._live_runs()):
                    self._current_future = None
                return False

            GLib.idle_add(_settle)

        future.add_done_callback(_on_complete)

    def _live_runs(self) -> list:
        runs = self.__dict__.get("_progress_runs")
        if runs is None:
            runs = self._progress_runs = []
        runs[:] = [r for r in runs if r.running() or r is self.__dict__.get("_progress_run")]
        return runs

    def _connect_run(self, run: "_ProgressRun") -> None:
        """Listen to *run*'s backend for *run* alone, until it ends."""
        self._live_runs().append(run)

        def _on_progress(_manager, progress: float, message: str) -> None:
            dialog = run.dialog
            if dialog is None or dialog.is_cancelled or not run.running():
                return
            try:
                # Mass/recursive delete emits an overall 0..1 fraction on a
                # single future — do not re-apply multi-file math.
                if dialog.operation_type == "delete":
                    dialog.update_progress(progress, message)
                elif dialog.total_files > 1:
                    # Concurrent transfers each emit their own fraction and
                    # "Transferred X of Y" for that file alone. Ignore those
                    # for the bar/status — batch aggregation owns them. Keep
                    # only pre-byte starting messages so the dialog isn't
                    # blank before the first chunk arrives.
                    if run.batch_active_bytes or run.batch_settled_bytes:
                        return
                    dialog.update_progress(0.0, message)
                else:
                    dialog.update_progress(progress, message)
            except (AttributeError, RuntimeError, GLib.Error):
                pass

        def _on_progress_bytes(_manager, transferred, total, progress_key="") -> None:
            dialog = run.dialog
            if dialog is None or dialog.is_cancelled:
                return
            key = str(progress_key or "")
            if not key or key not in run.batch_expected:
                # Progress of a transfer outside this run.
                return
            try:
                run.batch_active_bytes[key] = (int(transferred or 0), int(total or 0))
            except (TypeError, ValueError):
                return
            try:
                GLib.idle_add(lambda: (self._focus_batch_transfer(key, run=run), False)[1])
                GLib.idle_add(lambda: (self._publish_batch_transfer_progress(run=run), False)[1])
            except (AttributeError, RuntimeError, GLib.Error):
                pass

        run.handler_ids = [
            run.manager.connect("progress", _on_progress),
            run.manager.connect("progress-bytes", _on_progress_bytes),
        ]

    @staticmethod
    def _normalize_local_path(path: Optional[str]) -> str:
        expanded = os.path.expanduser(path or "/")
        return os.path.abspath(expanded)

    def _local_pane_directory(self, pane) -> str:
        """The folder the local pane is showing, as a path the app can write to.

        The path bar shows a display path: under Flatpak a document-portal
        folder reads as its real host path (``/home/u/Downloads``), which
        inside the sandbox is an empty, throwaway directory. Writing there
        "succeeds" and the result never reaches the host (#1376), so prefer
        the pane's own current path and only fall back to the bar's text.
        """
        current = getattr(pane, "_current_path", None)
        if current:
            return current
        return self._normalize_local_path(pane.toolbar.path_entry.get_text())

    @staticmethod
    def _pane_directory_text(pane) -> str:
        """The folder a pane is showing, for building paths from it.

        The path bar holds display text, not a path: on Windows GLib renders
        the remote ``/home/u`` as ``\\home\\u``, which the server cannot find.
        Prefer the pane's own current path; the bar's text is only a
        fallback before the first listing arrives.
        """
        current = getattr(pane, "_current_path", None)
        if current:
            return current
        return pane.toolbar.path_entry.get_text()


def launch_file_manager_window(
    *,
    host: str,
    username: str,
    port: int = 22,
    path: str = "~",
    parent: Optional[Gtk.Window] = None,
    transient_for_parent: bool = True,
    nickname: Optional[str] = None,
    connection: Any = None,
    connection_manager: Any = None,
    ssh_config: Optional[Dict[str, Any]] = None,
) -> FileManagerWindow:
    """Create and present the :class:`FileManagerWindow`.

    The function obtains the default application instance (``Gtk.Application``)
    if available; otherwise the caller must ensure the returned window remains
    referenced for the duration of its lifetime.

    Parameters
    ----------
    host, username, port, path
        Connection details used by :class:`FileManagerWindow`.
    parent
        Optional window that should act as the logical parent for stacking
        purposes.  When provided the new window may be set as transient for
        this parent depending on ``transient_for_parent``.
    transient_for_parent
        Set to ``False`` to avoid establishing a transient relationship with
        ``parent``.  This allows callers to request a free-floating window even
        when a parent reference is supplied.
    nickname, connection, connection_manager, ssh_config
        Optional presentation context propagated to
        :class:`FileManagerWindow`; authoritative SSH state is daemon-owned.
    """

    app = Gtk.Application.get_default()
    if app is None:
        raise RuntimeError("An application instance is required to show the window")

    daemon_client = getattr(parent, "client", None) if parent is not None else None
    bridge = getattr(parent, "client_bridge", None) if parent is not None else None
    parent_config = getattr(parent, "config", None) if parent is not None else None
    connection_id = None
    if connection is not None:
        try:
            connection_id = file_manager_connection_id(connection)
        except Exception:
            connection_id = None

    window = FileManagerWindow(
        application=app,
        host=host,
        username=username,
        port=port,
        initial_path=path,
        nickname=nickname,
        connection=connection,
        connection_manager=connection_manager,
        ssh_config=ssh_config,
        daemon_client=daemon_client,
        bridge=bridge,
        connection_id=connection_id,
        config=parent_config,
    )
    if parent is not None and transient_for_parent:
        window.set_transient_for(parent)
    window.present()
    return window


__all__ = [
    "FileEntry",
    "FileManagerWindow",
    "SFTPProgressDialog",
    "launch_file_manager_window",
]
