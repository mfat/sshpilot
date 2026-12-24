"""
Icon utility functions for loading bundled icons with fallback to system icons.

Bundled icons are loaded directly via Gio.FileIcon pointing at our gresource
path, not resolved by name through Gtk.IconTheme.  GTK's icon-theme name
lookup always checks the system's configured icon theme (and its parents)
before any app-added resource/search path, no matter the order those paths
were registered in -- so on a system with a non-Adwaita theme installed
(Breeze, Yaru, elementary, ...) that happens to ship an icon with the same
name (e.g. "list-add-symbolic", "go-home-symbolic"), Gio.ThemedIcon would
silently resolve to the *system* icon instead of our bundled one.  Loading
by resource file directly sidesteps that name collision entirely. GTK still
recolors these correctly as symbolic icons (via CSS/currentColor and the
.success/.warning/.error classes) as long as the filename ends in
"-symbolic.svg", regardless of whether the GIcon is a ThemedIcon or a
FileIcon. Names with no bundled resource fall back to Gio.ThemedIcon so
real system icons (e.g. MIME types for arbitrary files) still resolve.
Resolved Gio.Icon instances are cached per icon name for the process lifetime.

A bundled icon theme (Settings > Appearance > Icon Theme) replaces all of
that for the names it draws: see apply_icon_theme().
"""

import hashlib
import logging
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Dict, FrozenSet, Optional

from gi.repository import Gdk, GLib, Gtk, Gio

logger = logging.getLogger(__name__)

# Process-wide cache: icon name -> Gio.Icon (ThemedIcon or FileIcon).
_gicon_cache: Dict[str, Gio.Icon] = {}

# Track if we've patched Gtk.Image
_patched = False

# Map of icon names to bundled resource paths.  Direct name/file matches are
# resolved via Gtk.IconTheme; alias entries fall back to Gio.FileIcon.
_ICON_RESOURCE_MAP = {
    'folder-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/folder-symbolic.svg',
    'file-cabinet-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/file-cabinet-symbolic.svg',
    'processor-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/processor-symbolic.svg',
    'memory-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/memory-symbolic.svg',
    'drive-harddisk-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/drive-harddisk-symbolic.svg',
    'speedometer-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/speedometer-symbolic.svg',
    'clock-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/clock-symbolic.svg',
    'network-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/network-symbolic.svg',
    'text-x-generic-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/text-x-generic-symbolic.svg',
    'folder-open-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/folder-open-symbolic.svg',
    'folder-new-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/folder-new-symbolic.svg',
    'folder-remote-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/folder-remote-symbolic.svg',
    'go-previous-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/go-previous-symbolic.svg',
    'go-next-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/go-next-symbolic.svg',
    'box-left-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/box-left-symbolic.svg',
    'box-right-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/box-right-symbolic.svg',
    'go-up-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/go-up-symbolic.svg',
    'go-down-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/go-down-symbolic.svg',
    'arrow1-up-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/arrow1-up-symbolic.svg',
    'arrow1-down-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/arrow1-down-symbolic.svg',
    'top-large-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/top-large-symbolic.svg',
    'bottom-large-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/bottom-large-symbolic.svg',
    'go-home-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/go-home-symbolic.svg',
    'view-refresh-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-refresh-symbolic.svg',
    'view-list-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-list-symbolic.svg',
    'view-grid-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-grid-symbolic.svg',
    'view-conceal-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-conceal-symbolic.svg',
    'view-reveal-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-reveal-symbolic.svg',
    'view-dual-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-dual-symbolic.svg',
    'view-single-pane-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-single-pane-symbolic.svg',
    'split-pane-close-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/split-pane-close-symbolic.svg',
    'split-pane-unsplit-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/split-pane-unsplit-symbolic.svg',
    'view-fullscreen-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-fullscreen-symbolic.svg',
    'view-restore-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-restore-symbolic.svg',
    'view-pin-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-pin-symbolic.svg',
    'double-ended-arrows-horizontal-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/double-ended-arrows-horizontal-symbolic.svg',
    'double-ended-arrows-vertical-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/double-ended-arrows-vertical-symbolic.svg',
    'terminal-split-horizontal-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/terminal-split-horizontal-symbolic.svg',
    'terminal-split-vertical-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/terminal-split-vertical-symbolic.svg',
    'format-justify-fill-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/format-justify-fill-symbolic.svg',
    'list-add-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/list-add-symbolic.svg',
    'user-trash-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/user-trash-symbolic.svg',
    'document-edit-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/document-edit-symbolic.svg',
    'dot-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/dot-symbolic.svg',
    'ear-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/ear-symbolic.svg',
    'target-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/target-symbolic.svg',
    'big-dot-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/big-dot-symbolic.svg',
    'edit-copy-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/edit-copy-symbolic.svg',
    'edit-undo-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/edit-undo-symbolic.svg',
    'edit-redo-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/edit-redo-symbolic.svg',
    'system-search-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/system-search-symbolic.svg',
    'system-run-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/system-run-symbolic.svg',
    'system-users-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/system-users-symbolic.svg',
    'sidebar-show-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/sidebar-show-symbolic.svg',
    'sidebar-expand-left-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/sidebar-expand-left-symbolic.svg',
    'open-menu-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/open-menu-symbolic.svg',
    'org.gnome.Settings-system-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/org.gnome.Settings-system-symbolic.svg',
    'window-close-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/window-close-symbolic.svg',
    # The app's own close buttons. GTK's window controls ask for the
    # window-* names, which the bundled icon themes leave alone; this name
    # is the one the themes draw for the app's buttons.
    'sshpilot-close-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/sshpilot-close-symbolic.svg',
    # A saved connection (host rows, their tabs and pickers); this computer
    # stays computer-symbolic. The same picture with the default icons.
    'sshpilot-connection-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/sshpilot-connection-symbolic.svg',
    'utilities-terminal-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/utilities-terminal-symbolic.svg',
    'dialog-password-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/dialog-password-symbolic.svg',
    'password-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/password-symbolic.svg',
    'document-send-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/document-send-symbolic.svg',
    # Broadcast Command (GNOME Icon Library's radio waves).
    'radio-wave-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/radio-wave-symbolic.svg',
    'vertical-arrows-long-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/vertical-arrows-long-symbolic.svg',
    'view-sort-ascending-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-sort-ascending-symbolic.svg',
    'preferences-system-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/preferences-system-symbolic.svg',
    'settings-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/settings-symbolic.svg',
    'tab-new-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/tab-new-symbolic.svg',
    'dialog-warning-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/dialog-warning-symbolic.svg',
    'dialog-error-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/dialog-error-symbolic.svg',
    'error-outline-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/error-outline-symbolic.svg',
    'info-outline-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/info-outline-symbolic.svg',
    'warning-outline-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/warning-outline-symbolic.svg',
    'color-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/color-symbolic.svg',
    'brush-monitor-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/brush-monitor-symbolic.svg',
    'brand-docker-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/brand-docker-symbolic.svg',
    # Command Snippets (GNOME Icon Library's command key).
    'modifier-key-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/modifier-key-symbolic.svg',
    'success-small-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/success-small-symbolic.svg',
    'network-server-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/network-server-symbolic.svg',
    'preferences-desktop-keyboard-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/preferences-desktop-keyboard-symbolic.svg',
    'help-browser-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/help-browser-symbolic.svg',
    'help-about-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/help-about-symbolic.svg',
    'web-browser-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/web-browser-symbolic.svg',
    'pan-end-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/pan-end-symbolic.svg',
    'pan-down-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/pan-down-symbolic.svg',
    'computer-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/computer-symbolic.svg',
    'dark-mode-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/dark-mode-symbolic.svg',
    'network-offline-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/network-offline-symbolic.svg',
    'network-idle-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/network-idle-symbolic.svg',
    'input-keyboard-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/input-keyboard-symbolic.svg',
    'zoom-out-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/zoom-out-symbolic.svg',
    'zoom-fit-best-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/zoom-fit-best-symbolic.svg',
    'zoom-in-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/zoom-in-symbolic.svg',
    'network-transmit-receive-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/network-transmit-receive-symbolic.svg',
    'network-shield-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/network-shield-symbolic.svg',
    # Connection-status indicators (recolored by .success / .warning / .error).
    'wired-lock-closed-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/wired-lock-closed-symbolic.svg',
    'wired-lock-dots-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/wired-lock-dots-symbolic.svg',
    'wired-lock-none-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/wired-lock-none-symbolic.svg',
    # Port forwarding: the indicator on sidebar connection rows and the
    # connection editor's Port Forwarding page.
    'mail-forward-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/mail-forward-symbolic.svg',
    # Connection editor: the Routing page.
    'connector-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/connector-symbolic.svg',
    # Settings: the SSH Options page (GNOME Icon Library's sliders).
    'sliders-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/sliders-symbolic.svg',
    'connections-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/connections-symbolic.svg',
    'connections-rail-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/connections-rail-symbolic.svg',
    'easyenv-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/easyenv-symbolic.svg',
    'document-config-rail-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/document-config-rail-symbolic.svg',
    'settings-rail-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/settings-rail-symbolic.svg',
    'network-shield-dots-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/network-shield-dots-symbolic.svg',
    'network-shield-crossed-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/network-shield-crossed-symbolic.svg',
    'text-editor-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/text-editor-symbolic.svg',
    'edit-cut-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/edit-cut-symbolic.svg',
    'edit-paste-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/edit-paste-symbolic.svg',
    'document-save-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/document-save-symbolic.svg',
    # Export Backup dialog: destination cards, the pick marker and the result sheet.
    'archive-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/archive-symbolic.svg',
    'object-select-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/object-select-symbolic.svg',
    'channel-secure-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/channel-secure-symbolic.svg',
    'check-round-outline2-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/check-round-outline2-symbolic.svg',
    'bitwarden': '/io/github/mfat/sshpilot/icons/scalable/actions/bitwarden.svg',
    'document-properties-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/document-properties-symbolic.svg',
    # Aliases for icons that don't exist but are requested
    'preferences-desktop-keyboard-shortcuts-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/preferences-desktop-keyboard-symbolic.svg',
    'software-update-available-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-refresh-symbolic.svg',
    'applications-graphics-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/preferences-system-symbolic.svg',
    'network-workgroup-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/network-server-symbolic.svg',
    'applications-system-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/preferences-system-symbolic.svg',
    'tag-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/tag-symbolic.svg',
    # Additional missing icons - map to closest available
    'network-receive-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/network-transmit-receive-symbolic.svg',
    'security-high-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/dialog-warning-symbolic.svg',
    'process-working-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/view-refresh-symbolic.svg',
    'media-record-symbolic': '/io/github/mfat/sshpilot/icons/scalable/actions/network-idle-symbolic.svg',
    'io.github.mfat.sshpilot': '/io/github/mfat/sshpilot/sshpilot.svg',  # App icon
    # Adwaita non-symbolic mimetype icons (vendored under resources/icons/scalable/mimetypes)
    'application-certificate': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/application-certificate.svg',
    'application-x-addon': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/application-x-addon.svg',
    'application-x-executable': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/application-x-executable.svg',
    'application-x-firmware': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/application-x-firmware.svg',
    'application-x-generic': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/application-x-generic.svg',
    'application-x-sharedlib': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/application-x-sharedlib.svg',
    'audio-x-generic': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/audio-x-generic.svg',
    'font-x-generic': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/font-x-generic.svg',
    'image-x-generic': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/image-x-generic.svg',
    'inode-directory': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/inode-directory.svg',
    'inode-symlink': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/inode-symlink.svg',
    'model': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/model.svg',
    'package-x-generic': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/package-x-generic.svg',
    'text-html': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/text-html.svg',
    'text-x-generic': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/text-x-generic.svg',
    'text-x-preview': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/text-x-preview.svg',
    'text-x-script': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/text-x-script.svg',
    'video-x-generic': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/video-x-generic.svg',
    'x-office-addressbook': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/x-office-addressbook.svg',
    'x-office-document': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/x-office-document.svg',
    'x-office-document-template': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/x-office-document-template.svg',
    'x-office-drawing': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/x-office-drawing.svg',
    'x-office-presentation': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/x-office-presentation.svg',
    'x-office-presentation-template': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/x-office-presentation-template.svg',
    'x-office-spreadsheet': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/x-office-spreadsheet.svg',
    'x-office-spreadsheet-template': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/x-office-spreadsheet-template.svg',
    'x-package-repository': '/io/github/mfat/sshpilot/icons/scalable/mimetypes/x-package-repository.svg',
}


_ACTIONS_RESOURCE_DIR = '/io/github/mfat/sshpilot/icons/scalable/actions/'


def _bundled_action_path(icon_name: str) -> Optional[str]:
    """The resource path of a bundled ``actions/<name>.svg``, or None.

    Every SVG we ship is bundled for a reason; one missing from
    ``_ICON_RESOURCE_MAP`` would otherwise resolve by name and pick up the
    system theme's icon (Yaru's round process-stop on the transfer list).
    """
    path = f'{_ACTIONS_RESOURCE_DIR}{icon_name}.svg'
    try:
        Gio.resources_get_info(path, Gio.ResourceLookupFlags.NONE)
    except Exception:
        return None
    return path


# --- Bundled icon themes -------------------------------------------------
#
# A bundled theme is a real GTK icon theme shipped as files under
# resources/icon-themes/ (GTK reads named themes only from disk, never from a
# GResource). Choosing one makes it the app's GTK icon theme, so every icon
# named anywhere -- our resolver, set_icon_name, .ui files, libadwaita's own --
# comes from it first; what it does not draw falls back to the default icons,
# then to the desktop's theme.
#
# The default icons are a theme too: sshpilot-default, written to the cache
# from the GResource at start (GTK reads named themes only from disk). With
# every bundled icon resolved by name, switching theme -- default, Lucide,
# Material, any width or option -- redraws every icon on screen at once.
# Themes inherit only hicolor: GTK searches a theme's own parents before the
# next theme in the wrapper's list, so an Adwaita parent would beat the
# default icons.

#: The ``icon-theme`` setting's values.
ICON_THEMES = ("default", "lucide", "material")

#: Lucide line widths on its 24 grid, one bundled theme each (as lucide.dev
#: offers them); the ``icon-theme-stroke`` setting picks one. Keep in step
#: with STROKES in scripts/build-lucide-icon-theme.py.
LUCIDE_STROKES = (0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.25, 2.5, 2.75, 3.0)
DEFAULT_LUCIDE_STROKE = 1.5  # sshPilot's (Lucide's own is 2)

# The generated theme that puts the bundled one in front of the desktop's.
_DESKTOP_WRAPPER = "{theme}-on-desktop"

# The default icons as a GTK icon theme (written to the cache at start).
DEFAULT_THEME = "sshpilot-default"

# Never in the default theme: GTK's own window controls ask for these, and
# they must keep the desktop's look (the themes leave them alone too); the
# app icon is the desktop's business.
_NOT_IN_DEFAULT_THEME = frozenset({
    "window-close-symbolic", "window-minimize-symbolic",
    "window-maximize-symbolic", "window-restore-symbolic",
    "io.github.mfat.sshpilot",
})

# Icon names sshpilot-default draws; empty until it is written (the resolver
# then hands out the bundled files, as before).
_default_theme_names: FrozenSet[str] = frozenset()

# Icon names the active bundled theme draws; empty with the default icons.
_theme_icon_names: FrozenSet[str] = frozenset()

# The desktop's icon theme, read before the app replaced it with its own.
_desktop_icon_theme: Optional[str] = None

# The bundled theme family in use ("lucide", "material"), None for the default.
_active_family: Optional[str] = None

# Material themes are drawn on a worker thread; only the latest request is
# applied. Guarded by _material_lock.
_material_lock = threading.Lock()
_material_wanted = None
_material_worker_busy = False


def lucide_theme_name(stroke: float) -> str:
    """The bundled Lucide theme nearest to line width *stroke*."""
    try:
        wanted = float(stroke)
    except (TypeError, ValueError):
        wanted = DEFAULT_LUCIDE_STROKE
    nearest = min(LUCIDE_STROKES, key=lambda width: abs(width - wanted))
    return f"sshpilot-lucide-{round(nearest * 100):03d}"


def icon_themes_dir() -> Path:
    """Where the bundled icon themes are installed (inside the package)."""
    return Path(__file__).resolve().parent / "resources" / "icon-themes"


def active_theme_icon_names() -> FrozenSet[str]:
    """The icon names the active bundled theme draws (empty: default icons)."""
    return _theme_icon_names


def _write_desktop_wrapper(theme: str, desktop: str) -> Optional[Path]:
    """A theme that inherits *theme*, then the desktop's: its parent directory.

    A bundled theme cannot name the desktop's theme in its own index.theme --
    that differs per machine -- so this one is written to the cache at start.
    ``None`` when it cannot be written; the bundled theme then falls back to
    Adwaita for the icons it does not draw.
    """
    base = _cache_themes_dir()
    target = base / _DESKTOP_WRAPPER.format(theme=theme)
    inherits = [theme]
    default = DEFAULT_THEME if _default_theme_names else None
    for name in (default, desktop, "Adwaita", "hicolor"):
        if name and name not in inherits:
            inherits.append(name)
    text = (
        "# Written by sshPilot at startup; safe to delete.\n"
        "[Icon Theme]\n"
        f"Name={theme} on {desktop or 'Adwaita'}\n"
        f"Inherits={','.join(inherits)}\n"
        "Directories=\n"
    )
    index = target / "index.theme"
    try:
        if not index.is_file() or index.read_text(encoding="utf-8") != text:
            target.mkdir(parents=True, exist_ok=True)
            tmp = index.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, index)
    except OSError as exc:
        logger.warning("Could not write the icon theme %s: %s", index, exc)
        return None
    return base


def _cache_themes_dir() -> Path:
    """Where the generated themes go: the wrappers and sshpilot-default."""
    return Path(GLib.get_user_cache_dir()) / "sshpilot" / "icon-themes"


def _default_theme_files() -> Dict[str, bytes]:
    """Every bundled icon by the name it is asked for: the map, aliases
    included, then every shipped action SVG."""
    paths = {name: path for name, path in _ICON_RESOURCE_MAP.items()}
    try:
        for child in Gio.resources_enumerate_children(
                _ACTIONS_RESOURCE_DIR, Gio.ResourceLookupFlags.NONE):
            if child.endswith(".svg"):
                paths.setdefault(child[:-4], _ACTIONS_RESOURCE_DIR + child)
    except Exception:
        pass
    files = {}
    for name, path in paths.items():
        if name in _NOT_IN_DEFAULT_THEME:
            continue
        try:
            data = Gio.resources_lookup_data(path, Gio.ResourceLookupFlags.NONE)
        except Exception:
            continue
        files[name] = bytes(data.get_data())
    return files


_DEFAULT_INDEX = (
    "# Written by sshPilot from its bundled icons; safe to delete.\n"
    "[Icon Theme]\n"
    "Name=sshPilot default icons\n"
    "Inherits=hicolor\n"
    "Directories=scalable/actions\n"
    "\n[scalable/actions]\nSize=16\nMinSize=1\nMaxSize=512\nType=Scalable\n"
    "Context=Actions\n"
)


def ensure_default_theme() -> FrozenSet[str]:
    """Write sshpilot-default to the cache unless it is current; the names it draws.

    Empty when it cannot be written: the resolver then keeps handing out the
    bundled files, and a theme change needs a restart.
    """
    global _default_theme_names
    if _default_theme_names:
        return _default_theme_names
    files = _default_theme_files()
    if not files:
        return frozenset()
    digest = hashlib.sha256(_DEFAULT_INDEX.encode())
    for name in sorted(files):
        digest.update(name.encode() + b"\0" + files[name] + b"\0")
    stamp = digest.hexdigest()
    base = _cache_themes_dir()
    final = base / DEFAULT_THEME
    stamp_file = final / ".stamp"
    try:
        current = stamp_file.read_text(encoding="utf-8") == stamp
    except OSError:
        current = False
    if not current:
        try:
            base.mkdir(parents=True, exist_ok=True)
            work = Path(tempfile.mkdtemp(prefix=".default-", dir=base))
            try:
                actions = work / "scalable" / "actions"
                actions.mkdir(parents=True)
                for name, data in files.items():
                    (actions / f"{name}.svg").write_bytes(data)
                (work / "index.theme").write_text(_DEFAULT_INDEX, encoding="utf-8")
                (work / ".stamp").write_text(stamp, encoding="utf-8")
                if final.exists():
                    old = Path(tempfile.mkdtemp(prefix=".old-", dir=base))
                    os.replace(final, old / DEFAULT_THEME)
                    shutil.rmtree(old, ignore_errors=True)
                os.replace(work, final)
            except BaseException:
                shutil.rmtree(work, ignore_errors=True)
                raise
        except OSError as exc:
            try:  # another instance wrote it first
                current = stamp_file.read_text(encoding="utf-8") == stamp
            except OSError:
                current = False
            if not current:
                logger.warning("Could not write the default icon theme %s: %s", final, exc)
                return frozenset()
    _default_theme_names = frozenset(files)
    return _default_theme_names


def _use_theme(display, theme: str, theme_dir: Optional[Path] = None) -> None:
    """Make *theme* (found in *theme_dir*), then the desktop's, the app's GTK icon theme.

    Every icon resolved by name redraws from it at once; the wrapper's name
    differs per theme, so GTK always reloads.
    """
    global _desktop_icon_theme
    settings = Gtk.Settings.get_for_display(display)
    if _desktop_icon_theme is None:
        _desktop_icon_theme = settings.get_property("gtk-icon-theme-name") or ""
    icon_theme = Gtk.IconTheme.get_for_display(display)
    search = list(icon_theme.get_search_path() or [])
    wrapper_dir = _write_desktop_wrapper(theme, _desktop_icon_theme)
    for directory in (theme_dir or icon_themes_dir(), wrapper_dir,
                      _cache_themes_dir() if _default_theme_names else None):
        if directory is not None and str(directory) not in search:
            icon_theme.add_search_path(str(directory))
    name = _DESKTOP_WRAPPER.format(theme=theme) if wrapper_dir is not None else theme
    settings.set_property("gtk-icon-theme-name", name)
    logger.info("Icon theme: %s (then %s)", theme, _desktop_icon_theme or "Adwaita")


def apply_icon_theme(choice: str, stroke: float = DEFAULT_LUCIDE_STROKE,
                     material=None) -> bool:
    """Make the icon theme *choice* (an ``icon-theme`` value) the app's.

    *stroke* picks Lucide's line width, *material* the Material Symbols
    options (a ``MaterialOptions``; the defaults when None). Called at
    startup before any widget is built, and again from Settings: once the
    default icons are a theme (see ensure_default_theme), every icon on
    screen redraws in the new one. ``"default"`` (or anything unknown) uses
    the default icons. Returns whether a bundled theme other than the
    default is active.
    """
    global _theme_icon_names, _active_family
    display = Gdk.Display.get_default() if choice in ICON_THEMES else None

    if choice == "material":
        from . import material_icon_theme as material_theme

        if display is None:
            return False
        if not material_theme.available():
            logger.warning("The Material icon theme needs fontTools and its bundled "
                           "fonts; using the default icons")
        else:
            ensure_default_theme()
            _theme_icon_names = material_theme.icon_names()
            _active_family = "material"
            _gicon_cache.clear()
            # Drawn already (the usual case), it applies at once; otherwise
            # the worker draws it and it applies live when done.
            set_material_options(material or material_theme.MaterialOptions())
            return True
    elif choice == "lucide" and display is not None:
        theme = lucide_theme_name(stroke)
        actions = icon_themes_dir() / theme / "scalable" / "actions"
        names = (frozenset(p.stem for p in actions.glob("*.svg"))
                 if actions.is_dir() else frozenset())
        if names:
            ensure_default_theme()
            _use_theme(display, theme)
            _theme_icon_names = names
            _active_family = "lucide"
            _gicon_cache.clear()
            return True
        logger.warning("Icon theme %s is not installed at %s; using the default icons",
                       theme, actions.parent.parent)

    # The default icons.
    was_themed = _active_family is not None
    _theme_icon_names = frozenset()
    _active_family = None
    _gicon_cache.clear()
    if display is None and choice in ICON_THEMES:
        display = Gdk.Display.get_default()
    if display is not None and (ensure_default_theme() or was_themed):
        if _default_theme_names:
            _use_theme(display, DEFAULT_THEME, _cache_themes_dir())
        elif _desktop_icon_theme is not None:
            # No default theme to switch to: back to the desktop's own.
            Gtk.Settings.get_for_display(display).set_property(
                "gtk-icon-theme-name", _desktop_icon_theme)
    return False


def icon_theme_changes_live() -> bool:
    """Whether a theme change redraws the icons on screen (else: restart)."""
    return bool(_default_theme_names)


def set_lucide_stroke(stroke: float) -> bool:
    """Redraw the active Lucide icons with line width *stroke*, live.

    Lucide's icons are resolved by name, so switching between its themes
    (one per width, the same icon names) redraws every one of them. Does
    nothing, returning False, while Lucide is not the active theme.
    """
    if _active_family != "lucide":
        return False
    display = Gdk.Display.get_default()
    theme = lucide_theme_name(stroke)
    if display is None or not (icon_themes_dir() / theme / "index.theme").is_file():
        return False
    _use_theme(display, theme)
    return True


def set_material_options(options) -> bool:
    """Redraw the active Material icons with *options* (a ``MaterialOptions``), live.

    A theme already drawn applies at once; a new one is drawn on a worker
    thread and applies when done. Requests made while one is drawing replace
    each other: only the latest is drawn next. Does nothing, returning False,
    while Material is not the active theme.
    """
    global _material_wanted, _material_worker_busy
    if _active_family != "material":
        return False
    from . import material_icon_theme as material_theme

    name = material_theme.theme_name(options)
    with _material_lock:
        _material_wanted = options
        drawn = (material_theme.themes_dir() / name / "index.theme").is_file()
        if drawn or _material_worker_busy:
            start_worker = False
        else:
            _material_worker_busy = start_worker = True
    if drawn:
        _apply_material(options, name)
    elif start_worker:
        threading.Thread(target=_material_worker, name="material-icon-theme",
                         daemon=True).start()
    return True


def _material_worker() -> None:
    """Draw the wanted Material theme, again while the wish keeps changing."""
    global _material_worker_busy
    from . import material_icon_theme as material_theme

    while True:
        with _material_lock:
            options = _material_wanted
        name = material_theme.ensure_theme(options)
        GLib.idle_add(_apply_material, options, name)
        with _material_lock:
            if _material_wanted == options:
                _material_worker_busy = False
                return


def _apply_material(options, name: Optional[str]) -> bool:
    """On the main thread: use the drawn theme, unless a newer wish replaced it."""
    from . import material_icon_theme as material_theme

    display = Gdk.Display.get_default()
    with _material_lock:
        current = options == _material_wanted
    if name and current and display is not None and _active_family == "material":
        _use_theme(display, name, material_theme.themes_dir())
        _prune_wrappers(material_theme.themes_dir())
    return False  # one-shot idle callback


def _prune_wrappers(themes: Path) -> None:
    """Drop the wrappers of Material themes the cache no longer holds."""
    base = Path(GLib.get_user_cache_dir()) / "sshpilot" / "icon-themes"
    suffix = _DESKTOP_WRAPPER.format(theme="")
    for wrapper in base.glob(f"sshpilot-material-*{suffix}"):
        if not (themes / wrapper.name[:-len(suffix)]).is_dir():
            shutil.rmtree(wrapper, ignore_errors=True)


def get_gicon_for_icon_name(icon_name: str) -> Gio.Icon:
    """Return a cached Gio.Icon for icon_name.

    The active bundled theme's icon by name when it draws one, else the
    bundled default icon (a FileIcon), else the name for the system theme.
    """
    cached = _gicon_cache.get(icon_name)
    if cached is not None:
        return cached

    if icon_name in _theme_icon_names or icon_name in _default_theme_names:
        # The app's GTK icon theme is the bundled one (or sshpilot-default
        # under it), so the name resolves to its drawing ahead of any other
        # theme, and redraws when the theme changes.
        icon: Gio.Icon = Gio.ThemedIcon.new(icon_name)
        _gicon_cache[icon_name] = icon
        return icon

    resource_path = _ICON_RESOURCE_MAP.get(icon_name) or _bundled_action_path(icon_name)
    if resource_path:
        file_obj = Gio.File.new_for_uri(f'resource://{resource_path}')
        icon = Gio.FileIcon.new(file_obj)
    else:
        icon = Gio.ThemedIcon.new(icon_name)

    _gicon_cache[icon_name] = icon
    return icon


def new_image_from_icon_name(icon_name: str, size: Optional[int] = None) -> Gtk.Image:
    """
    Create a Gtk.Image from an icon name, preferring bundled icons over system icons.

    Args:
        icon_name: The name of the icon (e.g., 'folder-symbolic')
        size: Optional pixel size for the icon

    Returns:
        A Gtk.Image widget with the icon loaded
    """
    image = Gtk.Image.new_from_gicon(get_gicon_for_icon_name(icon_name))
    if size:
        image.set_pixel_size(size)
    return image


def set_icon_from_name(image: Gtk.Image, icon_name: str) -> None:
    """Set an icon on a Gtk.Image widget, preferring bundled icons over system icons."""
    image.set_from_gicon(get_gicon_for_icon_name(icon_name))

def patch_gtk_image():
    """Patch Gtk.Image methods to use the cached icon resolver."""
    global _patched
    if _patched:
        return

    @classmethod
    def new_from_icon_name_patched(cls, icon_name: str):
        return new_image_from_icon_name(icon_name)

    def set_from_icon_name_patched(self, icon_name: str):
        set_icon_from_name(self, icon_name)

    Gtk.Image.new_from_icon_name = new_from_icon_name_patched
    Gtk.Image.set_from_icon_name = set_from_icon_name_patched

    _patched = True
    logger.debug("Patched Gtk.Image methods to use cached icon resolver")

def new_gicon_from_icon_name(icon_name: str) -> Gio.Icon:
    """Create a Gio.Icon from an icon name (cached; same resolver as Gtk.Image helpers)."""
    return get_gicon_for_icon_name(icon_name)

def new_paintable_from_icon_name(icon_name: str, size: int) -> Optional[Gdk.Paintable]:
    """A paintable for *icon_name* (bundled first), for widgets such as
    Adw.StatusPage that take a paintable but resolve ``icon_name`` only
    through the system theme. ``None`` without a display.
    """
    display = Gdk.Display.get_default()
    if display is None:
        return None
    theme = Gtk.IconTheme.get_for_display(display)
    return theme.lookup_by_gicon(
        get_gicon_for_icon_name(icon_name), size, 1, Gtk.TextDirection.NONE, 0
    )


def set_status_page_icon(page, icon_name: str, size: int = 128) -> None:
    """Show the bundled *icon_name* on an Adw.StatusPage.

    By name when the app's icon theme draws it, so it redraws on a theme
    change; else a paintable of the bundled file (a StatusPage resolves a
    name only through the GTK icon theme).
    """
    if icon_name in _theme_icon_names or icon_name in _default_theme_names:
        page.set_icon_name(icon_name)
        return
    paintable = new_paintable_from_icon_name(icon_name, size)
    if paintable is not None:
        page.set_paintable(paintable)
    else:
        page.set_icon_name(icon_name)


def new_button_from_icon_name(icon_name: str) -> Gtk.Button:
    """
    Create a Gtk.Button with an icon, preferring bundled icons over system icons.
    
    Args:
        icon_name: The name of the icon (e.g., 'folder-symbolic')
        
    Returns:
        A Gtk.Button with the icon set
    """
    button = Gtk.Button()
    # Use Image widget as child (works in all GTK4 versions)
    image = new_image_from_icon_name(icon_name)
    button.set_child(image)
    return button

def set_button_icon(button: Gtk.Widget, icon_name: str) -> None:
    """
    Set an icon on a button widget (Button, ToggleButton, etc.), preferring bundled icons.
    
    Creates an Image widget using bundled icons and sets it as the child of the button.
    This works for both Button and ToggleButton in GTK4.
    
    Args:
        button: The button widget (Gtk.Button, Gtk.ToggleButton, etc.)
        icon_name: The name of the icon (e.g., 'folder-symbolic')
    """
    # Create an Image widget with bundled icon and set it as the child
    # This works for both Button and ToggleButton in GTK4
    image = new_image_from_icon_name(icon_name)
    button.set_child(image)
