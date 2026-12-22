"""Single file-manager pane (local or remote SFTP).

Houses ``FilePane`` — the main browser widget shown in the left/right side of
``FileManagerWindow``. Talks to the OpenSSH SFTP backend for remote operations and
exposes signals back to the window for cross-pane orchestration.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import pathlib
import posixpath
import re
import time
import weakref
from datetime import datetime
from gettext import gettext as _, ngettext
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional, Set, Tuple, Union

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from ..platform.fs import is_safe_local_name
from ..platform_utils import is_flatpak, is_macos
from ..text_editor import RemoteFileEditorWindow
from .pane_controls import PaneToolbar
from .portal_docs import (
    _grant_persistent_access,
    _load_first_doc_path,
    _portal_grant_root,
    _portal_path_to_host,
    _pretty_path_for_display,
    _save_doc,
    open_with_default_app,
)
from .properties_dialog import PropertiesDialog
from .common import FileEntry, opens_as_folder
from .format_utils import (
    _human_time,
    _item_count_text,
    safe_display_text,
    unsavable_names_text,
)


logger = logging.getLogger(__name__)

_TOAST_TEXT_LIMIT = 60
# Recent folders are written this long after the last visit.
_RECENT_FLUSH_SECONDS = 2


def toast_overflows(text: str) -> bool:
    """True when *text* is too long or multi-line to read in a toast."""
    text = text or ""
    return len(text) > _TOAST_TEXT_LIMIT or "\n" in text


def present_error_alert(anchor: Gtk.Widget, text: str) -> None:
    """Show *text* in an alert dialog on *anchor*'s root window."""
    # Error text often embeds a path, which may not be valid UTF-8.
    text = safe_display_text(text)
    try:
        if hasattr(Adw, "AlertDialog"):
            dialog = Adw.AlertDialog(heading=_("Error"), body=text)
            dialog.add_response("ok", _("OK"))
            dialog.set_default_response("ok")
            dialog.set_close_response("ok")
            dialog.present(anchor)
        else:
            dialog = Adw.MessageDialog(
                transient_for=anchor.get_root(), modal=True,
                heading=_("Error"), body=text,
            )
            dialog.add_response("ok", _("OK"))
            dialog.set_default_response("ok")
            dialog.set_close_response("ok")
            dialog.present()
    except Exception:
        logger.error("Failed to present error alert: %s", text)


if TYPE_CHECKING:
    from ..file_manager_window import FileManagerWindow


from .icon_levels import (
    _DEFAULT_ICON_LEVELS,
    _GRID_ICON_SIZES,
    _LIST_ICON_SIZES,
    _MAX_ICON_LEVELS,
    clamp_icon_level,
)


def _paths_for(is_remote: bool):
    """``posixpath`` for a remote pane, ``os.path`` for a local one.

    Remote paths are POSIX on every client; ``os.path`` on Windows would join
    them with a backslash (``/home/u\\docs``) that the server does not know.
    """
    return posixpath if is_remote else os.path


def _file_manager_window_cls():
    """Lazy access to ``FileManagerWindow`` to break the import cycle."""
    from ..file_manager_window import FileManagerWindow
    return FileManagerWindow


# Installed once per process; scoped to .fm-browser-card so it only affects
# the file-manager browser cards. The Adwaita `card` class supplies the
# rounded corners/background; this just keeps the list/grid views from
# painting their own view background over the card (visible in dark mode).
_browser_card_css_installed = False
_COLUMN_VIEW_MIN_GTK = (4, 12)


def _column_view_supported(gtk_module: Any = None) -> bool:
    """True when ``Gtk.ColumnViewCell`` can be used (GTK 4.12+).

    Older GTK 4 still has ``Gtk.ColumnView``, but its column factories pass
    ``Gtk.ListItem`` rather than ``Gtk.ColumnViewCell``. We keep the previous
    ``Gtk.ListView`` implementation on those versions.
    """
    gtk = Gtk if gtk_module is None else gtk_module
    try:
        version = (int(gtk.MAJOR_VERSION), int(gtk.MINOR_VERSION))
    except (TypeError, ValueError, AttributeError):
        return False
    if version < _COLUMN_VIEW_MIN_GTK:
        return False
    return (
        getattr(gtk, "ColumnView", None) is not None
        and getattr(gtk, "ColumnViewCell", None) is not None
    )


# CSS variables need GTK 4.16; older GTK would warn about every line.
_NEUTRAL_ACCENT_CSS = b"""
columnview.fm-list-view > listview,
listview.fm-list-view,
gridview.fm-grid-view {
    --accent-bg-color: #959595;
    --accent-color: oklab(from var(--accent-bg-color) var(--standalone-color-oklab));
}
"""


def _ensure_browser_card_css() -> None:
    global _browser_card_css_installed
    if _browser_card_css_installed:
        return
    try:
        provider = Gtk.CssProvider()
        provider.load_from_data(b"""
.fm-browser-card listview,
.fm-browser-card columnview,
.fm-browser-card gridview {
    background: transparent;
}
/* Nautilus's list and grid spacing (nautilus src/resources/style.css).
   Horizontal list padding sits on the columnview so column widths account
   for it; the listview's negative margins let rubberbanding reach into it. */
columnview.fm-list-view {
    padding-left: 24px;
    padding-right: 24px;
}
columnview.fm-list-view > listview {
    padding-top: 16px;
    padding-bottom: 24px;
    border-spacing: 8px;
    margin-left: -24px;
    margin-right: -24px;
}
columnview.fm-list-view > listview > row {
    margin-left: 24px;
    margin-right: 24px;
    border-radius: 9px;
}
columnview.fm-list-view > listview > row > cell {
    padding: 0px;
}
listview.fm-list-view {
    padding: 16px 24px 24px 24px;
    border-spacing: 8px;
}
listview.fm-list-view > row {
    border-radius: 9px;
}
.fm-list-view .fm-view-cell {
    padding: 6px;
}
columnview.fm-list-view.compact > listview,
listview.fm-list-view.compact {
    border-spacing: 4px;
}
.fm-list-view.compact .fm-view-cell {
    padding-top: 3px;
    padding-bottom: 3px;
}
gridview.fm-grid-view {
    padding: 18px;
    border-spacing: 6px;
}
gridview.fm-grid-view > child {
    padding: 0px;
    border-radius: 12px;
}
/* Grid cells are flat buttons; the child row draws hover and selection. */
gridview.fm-grid-view button.fm-view-cell,
gridview.fm-grid-view button.fm-view-cell:hover,
gridview.fm-grid-view button.fm-view-cell:active {
    padding: 6px;
    border-radius: 12px;
    min-height: 0px;
    min-width: 0px;
    background: none;
    box-shadow: none;
}
.fm-browser-card image.fm-view-icon {
    filter: drop-shadow(0px 1px 1px rgba(0,0,0,0.3));
}
.fm-browser-card .fm-hidden-file {
    opacity: 0.55;
}
.fm-browser-card rubberband {
    border-radius: 6px;
}
/* Nautilus highlights selection in neutral grey rather than the accent
   colour. Spelled out with libadwaita 1.5's alphas; GTK 4.16+ also gets
   Nautilus's own variable override below. */
columnview.fm-list-view > listview > row:selected,
listview.fm-list-view > row:selected,
gridview.fm-grid-view > child:selected {
    background-color: alpha(#959595, 0.25);
}
columnview.fm-list-view > listview > row.activatable:selected:hover,
listview.fm-list-view > row.activatable:selected:hover {
    background-color: alpha(#959595, 0.32);
}
columnview.fm-list-view > listview > row.activatable:selected:active,
listview.fm-list-view > row.activatable:selected:active {
    background-color: alpha(#959595, 0.39);
}
gridview.fm-grid-view > child:focus:focus-visible {
    outline-color: alpha(#959595, 0.5);
}
/* The bottom bar sits inside the pane's card, under a hairline like the
   toolbar's. ActionBar paints its own background and top border on an inner
   box; let the card show through instead. */
actionbar.fm-bottom-bar > revealer > box {
    background: transparent;
    border-top: none;
    /* libadwaita draws the actionbar's top hairline as an inset box-shadow */
    box-shadow: none;
}
/* Path bar: one rounded field holding the folder buttons (or the text
   field while typing) and the favorite star. */
.fm-pathbar {
    background-color: alpha(currentColor, 0.07);
    border-radius: 8px;
    min-height: 32px;
    padding: 0 2px 0 4px;
}
.fm-pathbar button.fm-pathbar-crumb {
    min-height: 26px;
    min-width: 0px;
    padding: 2px 6px;
    font-weight: normal;
}
.fm-pathbar button.fm-pathbar-crumb.fm-pathbar-current {
    font-weight: bold;
}
.fm-pathbar .fm-pathbar-sep {
    margin: 0 1px;
}
.fm-pathbar button.fm-pathbar-hit,
.fm-pathbar button.fm-pathbar-hit:hover,
.fm-pathbar button.fm-pathbar-hit:active {
    min-width: 12px;
    min-height: 26px;
    padding: 0;
    background: none;
    box-shadow: none;
    cursor: text;
}
.fm-pathbar entry.fm-pathbar-entry {
    background: none;
    box-shadow: none;
    min-height: 30px;
    font-family: monospace;
}
.fm-pathbar button.fm-pathbar-star {
    min-height: 26px;
    min-width: 26px;
    padding: 0;
}
.fm-starred {
    color: @accent_color;
}
.fm-connected-dot {
    min-width: 8px;
    min-height: 8px;
    border-radius: 4px;
    background-color: @success_color;
}
.fm-pathbar-list {
    background: none;
}
.fm-pathbar-list row {
    border-radius: 6px;
    min-height: 30px;
}
.fm-access-cell {
    font-size: 0.9em;
}
/* The framed cards already separate the panes; hide the paned hairline.
   Only the paint is removed - the separator keeps its size and hit area,
   so drag-resizing still works. */
paned.fm-panes > separator {
    background: none;
    /* the theme draws the paned hairline as an inset box-shadow */
    box-shadow: none;
}
""" + (_NEUTRAL_ACCENT_CSS if (Gtk.get_major_version(), Gtk.get_minor_version()) >= (4, 16) else b""))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )
        _browser_card_css_installed = True
    except Exception:  # pragma: no cover - headless/test doubles
        logger.debug("Browser card CSS install failed", exc_info=True)


def _normalize_dir(path: Optional[str]) -> str:
    if not path:
        return ""
    stripped = path.rstrip("/")
    return stripped or "/"


def _same_path(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a) and _normalize_dir(a) == _normalize_dir(b)


def _child_toward(ancestor: Optional[str], descendant: Optional[str]) -> Optional[str]:
    """Name of ``ancestor``'s child on the way down to ``descendant``.

    ``_child_toward("/a", "/a/b/c")`` is ``"b"``; ``None`` when ``ancestor`` is
    not a strict ancestor of ``descendant``.
    """
    parent = _normalize_dir(ancestor)
    child = _normalize_dir(descendant)
    if not parent or not child or parent == child:
        return None
    prefix = parent if parent.endswith("/") else parent + "/"
    if not child.startswith(prefix):
        return None
    name = child[len(prefix):].split("/", 1)[0]
    return name or None


def _set_hidden_file_style(widget: Gtk.Widget, name: str) -> None:
    """Dim dotfiles, as Nautilus does when hidden files are shown."""
    if name.startswith("."):
        widget.add_css_class("fm-hidden-file")
    else:
        widget.remove_css_class("fm-hidden-file")


# Past this many separate changes one bulk update is cheaper than many.
_MAX_CHANGED_RANGES = 100


def _changed_ranges(old: List[Any], new: List[Any]) -> List[Tuple[int, int, int, int]]:
    """``(old_start, old_end, new_start, new_end)`` ranges that turn *old* into
    *new*, comparing objects by identity. Linear, unlike difflib, which takes
    most of a minute when half of a 20,000-file folder changes.
    """
    old_ids = {id(item) for item in old}
    new_ids = {id(item) for item in new}
    ranges: List[Tuple[int, int, int, int]] = []
    i = j = 0
    while i < len(old) or j < len(new):
        start_i, start_j = i, j
        while i < len(old) and id(old[i]) not in new_ids:
            i += 1
        while j < len(new) and id(new[j]) not in old_ids:
            j += 1
        if (i, j) != (start_i, start_j):
            ranges.append((start_i, i, start_j, j))
        if i < len(old) and j < len(new):
            if old[i] is not new[j]:
                break  # reordered
            i += 1
            j += 1
    else:
        if len(ranges) <= _MAX_CHANGED_RANGES:
            return ranges
    # Everything between the unchanged start and end, as one range.
    head = 0
    while head < min(len(old), len(new)) and old[head] is new[head]:
        head += 1
    tail = 0
    while (
        tail < min(len(old), len(new)) - head
        and old[len(old) - 1 - tail] is new[len(new) - 1 - tail]
    ):
        tail += 1
    return [(head, len(old) - tail, head, len(new) - tail)]


# Room beside a grid icon for its 16 px badge.
_GRID_BADGE_MARGIN = 18


def _new_link_badge() -> Gtk.Image:
    """The dim emblem that marks a symbolic link, hidden until a row needs it."""
    from ..icon_utils import new_image_from_icon_name
    badge = new_image_from_icon_name("emblem-symbolic-link-symbolic", size=16)
    badge.add_css_class("dim-label")
    badge.set_valign(Gtk.Align.CENTER)
    badge.set_visible(False)
    return badge


_DIGIT_RUNS = re.compile(r"(\d+)")


def _natural_name_key(name: str) -> Tuple:
    """Sort key that orders names like Nautilus: "file2" before "file10".

    Digit runs compare by value and everything else case-insensitively,
    the way g_utf8_collate_key_for_filename() orders Nautilus's names.
    """
    parts = _DIGIT_RUNS.split(name.casefold())
    chunks = tuple(
        (0, int(part), "") if index % 2 else (1, 0, part)
        for index, part in enumerate(parts)
    )
    # Names equal by value ("a01" / "a1") still need a stable order.
    return chunks, name


_TEXT_MIMETYPES = {
    "application/json",
    "application/javascript",
    "application/xml",
    "application/x-sh",
    "application/x-python",
    "application/x-perl",
    "application/sql",
    "application/toml",
    "application/yaml",
    "application/x-yaml",
    "application/x-httpd-php",
    "application/x-tex",
    "application/x-latex",
}

_TEXT_EXTENSIONS = {
    ".txt", ".md", ".rst", ".log", ".csv", ".tsv",
    ".py", ".pyw", ".pyx", ".pyi",
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".html", ".htm", ".xhtml", ".xml", ".svg", ".css", ".scss", ".sass",
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".sh", ".bash", ".zsh", ".fish", ".ps1",
    ".c", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".hxx",
    ".java", ".kt", ".scala", ".go", ".rs", ".rb", ".pl", ".pm",
    ".php", ".php3", ".php4", ".php5", ".phtml",
    ".sql", ".lua", ".vim", ".vimrc",
    ".dockerfile", ".makefile", ".cmake",
    ".properties", ".env", ".gitignore", ".gitattributes",
    ".pem", ".crt", ".csr", ".key", ".pub",
    ".service", ".desktop", ".patch", ".diff", ".tf", ".hcl",
}

_TEXT_NAME_PATTERNS = ("readme", "license", "changelog", "authors", "contributors", "makefile")


def _is_editable_as_text(name: str) -> bool:
    """Whether the text editor should be offered for a file called *name*.

    Known text and config files qualify, and so does any file whose type
    cannot be told from its name; files of a known non-text type (images,
    media, archives, documents, binaries) do not.
    """
    lowered = name.lower()
    _stem, ext = os.path.splitext(lowered)
    if ext in _TEXT_EXTENSIONS or any(p in lowered for p in _TEXT_NAME_PATTERNS):
        return True
    mimetype, _encoding = mimetypes.guess_type(name)
    if mimetype is None:
        return True
    return (
        mimetype.startswith("text/")
        or mimetype in _TEXT_MIMETYPES
        or mimetype.endswith(("+xml", "+json"))
    )


def _type_sort_key(name: str) -> str:
    """The file type Nautilus sorts by: its content type's description."""
    try:
        content_type, _uncertain = Gio.content_type_guess(name, None)
        description = Gio.content_type_get_description(content_type)
        if description:
            return description.casefold()
    except Exception:
        pass
    _stem, ext = os.path.splitext(name)
    return ext.casefold()


def _pattern_matcher(pattern: str) -> Callable[[str], bool]:
    """Match names as g_pattern_spec does in Nautilus's Select Pattern:
    ``*`` and ``?`` are wildcards, everything else is literal and
    case-sensitive."""
    regex = re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".")
    compiled = re.compile(regex, re.DOTALL)
    return lambda name: compiled.fullmatch(name) is not None


def selection_summary(entries: List[FileEntry]) -> str:
    """The selection bar's text: "3 selected · 48.2 MB + 1 folder"."""
    count = len(entries)
    text = ngettext("{count} selected", "{count} selected", count).format(count=count)
    folders = sum(1 for entry in entries if opens_as_folder(entry))
    size = sum(int(getattr(entry, "size", 0) or 0) for entry in entries if not opens_as_folder(entry))
    if size and count > folders:
        text += " · " + _format_bytes(size)
        if folders:
            text += " + " + ngettext("{n} folder", "{n} folders", folders).format(n=folders)
    return text


def _format_bytes(size_bytes: int) -> str:
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def access_text(mode: Optional[int], *, is_dir: bool = False, is_link: bool = False) -> str:
    """``drwxr-xr-x`` for an entry's mode, or an empty string when unknown.

    A server may send only the permission bits; the type letter then comes
    from what the entry is, instead of ``?``."""
    if mode is None:
        return ""
    import stat as _stat
    try:
        mode = int(mode)
        if not _stat.S_IFMT(mode):
            mode |= _stat.S_IFLNK if is_link else _stat.S_IFDIR if is_dir else _stat.S_IFREG
        return _stat.filemode(mode)
    except (TypeError, ValueError):
        return ""


def file_pane_for_focus(widget: Optional[Gtk.Widget]) -> Optional["FilePane"]:
    """Return the FilePane whose file list or grid contains *widget*."""
    node = widget
    while node is not None:
        if isinstance(node, FilePane):
            views = (getattr(node, "_list_view", None), getattr(node, "_grid_view", None))
            for view in views:
                if view is not None and (widget is view or widget.is_ancestor(view)):
                    return node
            return None
        node = node.get_parent()
    return None


class FilePane(Gtk.Box):
    # The pane an in-app drag started in, while it runs. A drop target only
    # learns the source from the payload at the drop; the pointer must show
    # move or copy before that.
    _active_drag_source: Optional["weakref.ReferenceType[FilePane]"] = None
    """Represents a single pane in the manager."""

    _TYPEAHEAD_TIMEOUT = 1.0

    __gsignals__ = {
        "path-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # A different folder finished loading (not a reload of this one).
        "directory-shown": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "request-operation": (
            GObject.SignalFlags.RUN_FIRST,
            None,
            (str, object),
        ),
    }

    def __init__(self, label: str) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.toolbar = PaneToolbar()
        self.toolbar._pane_label.set_text(
            _("Remote") if label.lower() == "remote" else
            _("Local") if label.lower() == "local" else label
        )
        # The toolbar joins the file list in one card, built below.

        self._is_remote = label.lower() == "remote"
        self._window: Optional["FileManagerWindow"] = None
        # Icon zoom level (index into _LIST_ICON_SIZES / _GRID_ICON_SIZES).
        # Set silently here so __init__ paths that build factory widgets get a
        # sane initial size; the parent FileManagerWindow may overwrite this
        # with the user's persisted value before the first directory load.
        self._icon_levels: Dict[str, int] = dict(_DEFAULT_ICON_LEVELS)
        # Track currently bound icon widgets so zoom updates them in place
        # (O(visible)) instead of forcing a full list-store rebuild. Use plain
        # sets (not WeakSet): PyGObject can drop the Python wrapper for a live
        # GTK widget between bind/unbind cycles, which would make WeakSet
        # entries vanish unpredictably. The factory's bind/unbind pair makes
        # explicit add/discard reliable.
        self._bound_list_icons: set = set()
        # Currently-bound Size-column labels (ColumnView) and legacy list-row
        # boxes (ListView fallback), so deferred folder item-counts can be
        # written into visible rows in place (no list-store rebuild).
        self._bound_size_labels: set = set()
        self._bound_list_boxes: set = set()
        self._bound_grid_images: set = set()

        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_hexpand(True)
        self._stack.set_vexpand(True)

        self._list_store = Gio.ListStore(item_type=Gtk.StringObject)
        self._selection_model = Gtk.MultiSelection.new(self._list_store)
        self._selection_anchor: Optional[int] = None

        self._suppress_next_context_menu: bool = False
        self._syncing_column_sort: bool = False
        self._use_column_view: bool = False
        self._list_columns: Dict[str, Any] = {}
        self._entries: List[FileEntry] = []

        list_view = self._create_list_widget()
        self._list_view = list_view
        self._update_list_density()
        list_view.connect("activate", self._on_list_activate)

        # Wrap list view in a scrolled window for proper scrolling
        list_scrolled = Gtk.ScrolledWindow()
        list_scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        list_scrolled.set_child(list_view)

        grid_factory = Gtk.SignalListItemFactory()
        grid_factory.connect("setup", self._on_grid_setup)
        grid_factory.connect("bind", self._on_grid_bind)
        grid_factory.connect("unbind", self._on_grid_unbind)
        grid_view = Gtk.GridView(
            model=self._selection_model,
            factory=grid_factory,
            max_columns=20,
        )
        grid_view.add_css_class("fm-grid-view")
        grid_view.set_enable_rubberband(True)
        grid_view.set_can_focus(True)  # Enable keyboard focus for typeahead
        self._grid_view = grid_view
        # Navigate on grid item activation (double click / Enter)
        grid_view.connect("activate", self._on_grid_activate)

        # Wrap grid view in a scrolled window for proper scrolling
        grid_scrolled = Gtk.ScrolledWindow()
        grid_scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        grid_scrolled.set_child(grid_view)

        # Ctrl/Cmd + wheel = zoom icons. Attach to each scrolled view so the
        # modifier+scroll combination is captured before the regular scroll
        # reaches the ScrolledWindow.
        for scrolled in (list_scrolled, grid_scrolled):
            scroll_ctrl = Gtk.EventControllerScroll.new(
                Gtk.EventControllerScrollFlags.VERTICAL
            )
            scroll_ctrl.connect("scroll", self._on_pane_scroll)
            scrolled.add_controller(scroll_ctrl)

        self._stack.add_named(list_scrolled, "list")
        self._stack.add_named(grid_scrolled, "grid")
        # A view keeps building and binding cells for every listing even on a
        # hidden stack page, so only the active one holds the model.
        self._active_view_name = "list"
        self._grid_view.set_model(None)
        self._stack.connect("notify::visible-child-name", self._on_stack_page_changed)

        # Error state shown when a directory fails to load, so it can't be
        # mistaken for an empty directory.
        error_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        error_box.set_halign(Gtk.Align.CENTER)
        error_box.set_valign(Gtk.Align.CENTER)
        from sshpilot import icon_utils
        error_icon = icon_utils.new_image_from_icon_name("warning-outline-symbolic")
        error_icon.set_pixel_size(48)
        error_icon.add_css_class("error")
        error_box.append(error_icon)
        self._load_error_label = Gtk.Label()
        self._load_error_label.add_css_class("error")
        self._load_error_label.set_wrap(True)
        self._load_error_label.set_max_width_chars(48)
        self._load_error_label.set_justify(Gtk.Justification.CENTER)
        error_box.append(self._load_error_label)
        retry_btn = Gtk.Button(label=_("Retry"))
        retry_btn.add_css_class("pill")
        retry_btn.set_halign(Gtk.Align.CENTER)
        retry_btn.connect("clicked", self._on_retry_load_clicked)
        error_box.append(retry_btn)
        self._stack.add_named(error_box, "load-error")
        self._load_error_path: Optional[str] = None
        self._pre_error_view: Optional[str] = None

        # Connecting state: spinner + live status while the SFTP backend
        # establishes the connection (mirrors the Docker Console placeholder).
        conn_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        conn_box.set_halign(Gtk.Align.CENTER)
        conn_box.set_valign(Gtk.Align.CENTER)
        self._connecting_spinner = Gtk.Spinner()
        self._connecting_spinner.set_size_request(32, 32)
        self._connecting_spinner.set_halign(Gtk.Align.CENTER)
        self._connecting_spinner.connect(
            "map", lambda sp: sp.start()
        )
        conn_box.append(self._connecting_spinner)
        self._connecting_label = Gtk.Label()
        self._connecting_label.add_css_class("dim-label")
        self._connecting_label.set_wrap(True)
        self._connecting_label.set_justify(Gtk.Justification.CENTER)
        conn_box.append(self._connecting_label)
        self._stack.add_named(conn_box, "connecting")


        overlay = Adw.ToastOverlay()
        self._overlay = overlay
        self._current_toast = None  # Keep reference to current toast for dismissal

        content_overlay = Gtk.Overlay()
        content_overlay.set_child(self._stack)

        content_overlay.set_vexpand(True)
        overlay.set_child(content_overlay)
        overlay.set_vexpand(True)

        # One rounded card per pane: the toolbar on top, a hairline, the file
        # list, a hairline, then the bottom bar (added below). `card` supplies the radius/shadow, `view` the content-
        # surface colors (its rule follows .card in the Adwaita stylesheet,
        # so the view background wins), `frame` a 1px border following the
        # corners; overflow=HIDDEN clips the scrolled content to them.
        _ensure_browser_card_css()
        pane_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        pane_card.add_css_class("card")
        pane_card.add_css_class("view")
        pane_card.add_css_class("frame")
        pane_card.add_css_class("fm-browser-card")
        pane_card.set_overflow(Gtk.Overflow.HIDDEN)
        pane_card.set_vexpand(True)
        pane_card.set_margin_top(8)
        pane_card.set_margin_bottom(8)
        pane_card.set_margin_start(8)
        pane_card.set_margin_end(8)
        pane_card.append(self.toolbar)
        pane_card.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        pane_card.append(overlay)
        self._pane_card = pane_card
        self.append(pane_card)

        # Add drop target for file operations - use string type for better compatibility
        drop_target = Gtk.DropTarget.new(type=GObject.TYPE_STRING, actions=Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        drop_target.connect("drop", self._on_drop_string)
        drop_target.connect("enter", self._on_drop_enter)
        drop_target.connect("motion", self._on_drop_motion)
        drop_target.connect("leave", self._on_drop_leave)
        self.add_controller(drop_target)
        
        logger.debug(f"Added drop target to pane: {self._is_remote}")

        self._partner_pane: Optional["FilePane"] = None

        self._action_buttons: Dict[str, Gtk.Button] = {}
        action_bar = Gtk.ActionBar()
        action_bar.add_css_class("inline-toolbar")
        # Part of the pane's card, as the toolbar on top is.
        action_bar.add_css_class("fm-bottom-bar")

        def _create_action_button(
            name: str,
            icon_name: str,
            label: str,
            callback: Callable[[Gtk.Button], None],
        ) -> Gtk.Button:
            from sshpilot import icon_utils
            button = Gtk.Button()
            
            # Paste gets a text label.
            if name == "paste":
                # ButtonContent only supports set_icon_name, but we want bundled icons
                # So we'll use an Image widget with a label
                image = icon_utils.new_image_from_icon_name(icon_name)
                # Create a box to hold both icon and label
                box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                box.append(image)
                label_widget = Gtk.Label(label=label)
                box.append(label_widget)
                button.set_child(box)
                button._fm_label = label_widget
            else:
                # Icon-only buttons for other actions - use Image widget as child
                image = icon_utils.new_image_from_icon_name(icon_name)
                button.set_child(image)
                button.set_tooltip_text(label)
            
            # Improve button alignment and styling
            button.set_valign(Gtk.Align.CENTER)
            button.set_has_frame(False)
            button.add_css_class("flat")
            
            button.connect("clicked", callback)
            self._action_buttons[name] = button
            return button

        # Sending the selection to the other pane is not on this bar: the
        # arrows between the panes and the context menu do it (transfer_action).
        copy_button = _create_action_button(
            "copy",
            "edit-copy-symbolic",
            _("Copy"),
            lambda _button: self._emit_entry_operation("copy"),
        )
        cut_button = _create_action_button(
            "cut",
            "edit-cut-symbolic",
            _("Cut"),
            lambda _button: self._emit_entry_operation("cut"),
        )
        paste_button = _create_action_button(
            "paste",
            "edit-paste-symbolic",
            _("Paste"),
            lambda _button: self._emit_paste_operation(),
        )
        edit_button = _create_action_button(
            "edit",
            "text-editor-symbolic",
            _("Edit"),
            lambda _button: self._on_menu_edit(),
        )
        rename_button = _create_action_button(
            "rename",
            "document-edit-symbolic",
            _("Rename"),
            lambda _button: self._emit_entry_operation("rename"),
        )
        delete_button = _create_action_button(
            "delete",
            "user-trash-symbolic",
            _("Delete"),
            lambda _button: self._emit_entry_operation("delete"),
        )
        edit_button.set_visible(False)  # Initially hidden, shown when text file is selected

        # Add Request Access button for local pane in Flatpak (always show when in Flatpak)
        request_access_button = None
        if not self._is_remote and is_flatpak():
            request_access_button = _create_action_button(
                "request_access",
                "folder-open-symbolic",
                _("Request Access"),
                lambda _button: self._on_request_access_clicked(),
            )
            # Use ButtonContent for this special button to make it more prominent
            content = Adw.ButtonContent()
            content.set_icon_name("folder-open-symbolic")
            content.set_label(_("Request Access"))
            request_access_button.set_child(content)
            # Ensure the button uses the suggested-action styling with visible background
            request_access_button.set_has_frame(True)
            request_access_button.remove_css_class("flat")
            request_access_button.add_css_class("suggested-action")
            # Store reference to the button so we can hide it later
            self._request_access_button = request_access_button
        else:
            self._request_access_button = None

        # Left: with nothing selected, what the folder holds; with a
        # selection, how much is selected. The buttons on the right follow.
        self._status_label = Gtk.Label(xalign=0)
        self._status_label.add_css_class("dim-label")
        self._status_label.add_css_class("fm-bar-status")
        self._status_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._status_label.set_margin_start(6)
        self._selection_label = Gtk.Label(xalign=0)
        self._selection_label.add_css_class("heading")
        self._selection_label.add_css_class("fm-bar-selection")
        self._selection_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._selection_label.set_margin_start(6)
        self._selection_label.set_visible(False)
        action_bar.pack_start(self._status_label)
        action_bar.pack_start(self._selection_label)
        if request_access_button:
            action_bar.pack_start(request_access_button)

        clear_button = _create_action_button(
            "clear_selection",
            "sshpilot-close-symbolic",
            _("Clear Selection"),
            lambda _button: self._clear_selection(),
        )
        clear_button.set_visible(False)
        new_folder_button = self.toolbar.controls.new_folder_button
        new_folder_button.set_valign(Gtk.Align.CENTER)
        self._action_buttons["new_folder"] = new_folder_button
        # Shows or hides the terminal below this pane; hidden until the file
        # manager is embedded in a tab that can host terminal panes.
        terminal_button = Gtk.ToggleButton()
        terminal_button.set_child(icon_utils.new_image_from_icon_name("utilities-terminal-symbolic"))
        terminal_button.set_tooltip_text(_("Show Terminal"))
        terminal_button.set_valign(Gtk.Align.CENTER)
        terminal_button.add_css_class("flat")
        terminal_button.set_visible(False)
        self._terminal_toggle_handler = terminal_button.connect(
            "toggled", self._on_terminal_toggled
        )
        self._terminal_button = terminal_button

        # Right to left. The terminal stays at the end in both states; the
        # rest swap with the selection (_update_menu_state).
        action_bar.pack_end(terminal_button)
        action_bar.pack_end(clear_button)
        action_bar.pack_end(delete_button)
        action_bar.pack_end(rename_button)
        action_bar.pack_end(edit_button)
        action_bar.pack_end(cut_button)
        action_bar.pack_end(copy_button)
        action_bar.pack_end(new_folder_button)
        action_bar.pack_end(paste_button)

        self._action_bar = action_bar
        pane_card.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        pane_card.append(action_bar)

        self._can_paste: bool = False

        # Connect to view-changed signal from toolbar
        self.toolbar.connect("view-changed", self._on_view_toggle)
        self.toolbar.connect("zoom-changed", self._on_toolbar_zoom_changed)
        self.toolbar.path_entry.connect("activate", self._on_path_entry)
        # Wire navigation buttons
        self.toolbar.controls.up_button.connect("clicked", self._on_up_clicked)
        self.toolbar.controls.back_button.connect("clicked", self._on_back_clicked)
        self.toolbar.controls.forward_button.connect("clicked", self._on_forward_clicked)
        self.toolbar.controls.refresh_button.connect("clicked", self._on_refresh_clicked)
        self.toolbar.controls.new_folder_button.connect(
            "clicked", lambda *_: self.emit("request-operation", "mkdir", None)
        )
        # A narrow pane's compact toolbar hides the Access column too.
        try:
            self.toolbar.connect("compact-changed", lambda *_a: self._sync_access_column())
        except TypeError:
            pass
        path_bar = getattr(self.toolbar, "path_bar", None)
        if path_bar is not None:
            path_bar.connect(
                "location-chosen", lambda _bar, path: self.emit("path-changed", path)
            )
            path_bar.connect("favorite-toggled", lambda *_a: self._on_favorite_toggled())
            path_bar.connect(
                "favorite-removed", lambda _bar, path: self._set_favorite(path, False)
            )
            path_bar.set_suggestion_provider(self._location_suggestions)
        # Visits still in memory are written when the pane goes away.
        self.connect("unrealize", self._flush_recent)
        # Search in Folder: the listing keeps the names that contain the text.
        self._name_filter = ""
        search_entry = getattr(self.toolbar, "search_entry", None)
        if search_entry is not None:
            search_entry.connect("search-changed", self._on_search_changed)
            search_entry.connect("stop-search", lambda *_a: self._end_search())
            search_entry.connect("activate", lambda *_a: self._focus_first_match())
        # Upload/download functionality is now available through action bar and context menu only

        self._history: List[str] = []
        # Locations left with Back, most recent last.
        self._forward_history: List[str] = []
        self._current_path = "/"
        self._entries: List[FileEntry] = []
        self._cached_entries: List[FileEntry] = []
        # Names hidden per directory while a delete of them is in flight.
        self._held_removals: Dict[str, Set[str]] = {}
        self._raw_entries: List[FileEntry] = []
        self._show_hidden = False
        self._sort_key = "name"  # Default sort by name
        self._sort_descending = False  # Default ascending order

        self._suppress_history_push: bool = False
        self._update_history_buttons()
        self._selection_model.connect("selection-changed", self._on_selection_changed)

        self._menu_actions: Dict[str, Gio.SimpleAction] = {}
        self._menu_action_group = Gio.SimpleActionGroup()
        self.insert_action_group("pane", self._menu_action_group)
        self._create_menu_actions()
        # The open context menu, rebuilt on every right-click.
        self._menu_popover: Optional[Gtk.PopoverMenu] = None
        # True while the context menu was opened on the view background: like
        # Nautilus, it then offers folder actions but leaves the selection alone.
        self._menu_for_background: bool = False
        self._add_context_controller(list_view)
        self._add_context_controller(grid_view)

        # A plain click on an already-selected grid item among several narrows
        # the selection to it on release (so a press can still drag the group).
        self._pending_grid_collapse: Optional[int] = None
        # Keyboard navigation moves GTK's own anchor, not ``_selection_anchor``;
        # when set, the grid's next Shift+click extends from the focused item.
        self._anchor_follows_focus: bool = False
        nav_controller = Gtk.EventControllerKey.new()
        nav_controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        nav_controller.connect("key-pressed", self._on_grid_nav_key_pressed)
        grid_view.add_controller(nav_controller)

        for view in (list_view, grid_view):
            controller = Gtk.EventControllerKey.new()
            controller.connect("key-pressed", self._on_typeahead_key_pressed)
            view.add_controller(controller)
            self._attach_shortcuts(view)


        self._update_menu_state()
        # Set up sorting actions for the split button
        self._setup_sorting_actions()
        
        # Initialize view button icon and direction states
        self._update_view_button_icon()
        self._update_sort_direction_states()
        self._sync_column_sort_indicator()

        self._typeahead_buffer: str = ""
        self._typeahead_last_time: float = 0.0

    # -- drop zone & drag support -------------------------------------

    def set_partner_pane(self, partner: Optional["FilePane"]) -> None:
        self._partner_pane = partner






    # -- callbacks ------------------------------------------------------

    def _attach_shortcuts(self, view: Gtk.Widget) -> None:
        controller = Gtk.ShortcutController()
        controller.set_scope(Gtk.ShortcutScope.LOCAL)

        def add_shortcut(trigger: Gtk.ShortcutTrigger, handler: Callable[[], bool]) -> None:
            if trigger is None:
                return
            action = Gtk.CallbackAction.new(lambda _widget, _args: handler())
            controller.add_shortcut(Gtk.Shortcut.new(trigger, action))

        def add_trigger_string(trigger_str: str, handler: Callable[[], bool]) -> None:
            if not trigger_str:
                return
            trigger = Gtk.ShortcutTrigger.parse_string(trigger_str)
            add_shortcut(trigger, handler)

        add_trigger_string("<primary>l", self._shortcut_focus_path_entry)
        add_trigger_string("<primary>f", self._shortcut_search)
        add_trigger_string("<primary>r", self._shortcut_refresh)
        add_shortcut(Gtk.KeyvalTrigger.new(Gdk.KEY_F5, Gdk.ModifierType(0)), self._shortcut_refresh)
        add_trigger_string("<primary>c", lambda: self._shortcut_operation("copy"))
        add_trigger_string("<primary>x", lambda: self._shortcut_operation("cut"))
        add_trigger_string("<primary>v", lambda: self._shortcut_operation("paste"))
        add_trigger_string(
            "<shift><primary>v",
            lambda: self._shortcut_operation("paste", force_move=True),
        )

        delete_triggers = [
            Gtk.KeyvalTrigger.new(Gdk.KEY_Delete, Gdk.ModifierType(0)),
            Gtk.KeyvalTrigger.new(Gdk.KEY_KP_Delete, Gdk.ModifierType(0)),
            Gtk.KeyvalTrigger.new(Gdk.KEY_Delete, Gdk.ModifierType.SHIFT_MASK),
            Gtk.KeyvalTrigger.new(Gdk.KEY_KP_Delete, Gdk.ModifierType.SHIFT_MASK),
        ]
        for trigger in delete_triggers:
            add_shortcut(trigger, self._shortcut_delete)

        # Ctrl+A / Ctrl+Shift+A come from GtkListBase; Nautilus adds invert.
        add_trigger_string("<shift><primary>i", self._shortcut_invert_selection)

        # Nautilus's view keys (nautilus-files-view.c, nautilus-window-slot.c).
        # <primary> is Command on macOS, where the keys that clash with
        # system shortcuts (Cmd+H hides the app) use Finder's instead.
        add_shortcut(
            Gtk.KeyvalTrigger.new(Gdk.KEY_F2, Gdk.ModifierType(0)),
            lambda: self._shortcut_operation("rename"),
        )
        add_trigger_string("Menu|<shift>F10", self._shortcut_popup_menu)
        add_trigger_string("<primary>i|<alt>Return", self._shortcut_properties)
        add_trigger_string("<shift><primary>n", self._shortcut_new_folder)
        add_trigger_string("<primary>s", self._shortcut_select_pattern)
        add_trigger_string(
            "<primary>equal|<primary>plus|<primary>KP_Add|ZoomIn",
            lambda: self._shortcut_zoom(1),
        )
        add_trigger_string(
            "<primary>minus|<primary>KP_Subtract|ZoomOut",
            lambda: self._shortcut_zoom(-1),
        )
        add_trigger_string("<primary>0|<primary>KP_0", lambda: self._shortcut_zoom(0))

        if is_macos():
            hidden = "<shift><primary>period|<shift><primary>greater"
            back, forward = "<primary>bracketleft|Back", "<primary>bracketright|Forward"
            up, down = "<primary>Up", "<primary>Down"
            # Mac keyboards label Backspace "delete"; Finder deletes with Cmd+it.
            add_trigger_string("<primary>BackSpace", self._shortcut_delete)
        else:
            hidden = "<primary>h"
            back, forward = "<alt>Left|Back", "<alt>Right|Forward"
            if Gtk.Widget.get_default_direction() == Gtk.TextDirection.RTL:
                back, forward = "<alt>Right|Back", "<alt>Left|Forward"
            up, down = "<alt>Up", "<alt>Down"
        add_trigger_string(hidden, self._shortcut_toggle_hidden)
        add_trigger_string(back, lambda: self._shortcut_navigate("back"))
        add_trigger_string(forward, lambda: self._shortcut_navigate("forward"))
        add_trigger_string(up, lambda: self._shortcut_navigate("up"))
        add_trigger_string(down, lambda: self._shortcut_navigate("down"))

        view.add_controller(controller)

    def _shortcut_search(self) -> bool:
        setter = getattr(self.toolbar, "set_searching", None)
        if not callable(setter):
            return False
        setter(True)
        return True

    # -- search in folder ------------------------------------------------

    def _on_search_changed(self, entry) -> None:
        text = (entry.get_text() or "").strip().casefold()
        if text == getattr(self, "_name_filter", ""):
            return
        self._name_filter = text
        self._apply_entry_filter(preserve_selection=True)
        self._update_status_text()

    def _end_search(self) -> None:
        setter = getattr(self.toolbar, "set_searching", None)
        if callable(setter):
            setter(False)
        widget = self._visible_view()
        if isinstance(widget, Gtk.Widget):
            widget.grab_focus()

    def _focus_first_match(self) -> None:
        """Enter in the search field: go to the first match."""
        if not getattr(self, "_entries", None):
            return
        try:
            self._selection_model.select_item(0, True)
            self._scroll_to_position(0)
        except Exception:
            logger.debug("Could not select the first match", exc_info=True)
        widget = self._visible_view()
        if isinstance(widget, Gtk.Widget):
            widget.grab_focus()

    def _shortcut_focus_path_entry(self) -> bool:
        bar = getattr(self.toolbar, "path_bar", None)
        if bar is not None and hasattr(bar, "begin_edit"):
            try:
                bar.begin_edit()
                return True
            except Exception:
                pass
        entry = getattr(self.toolbar, "path_entry", None)
        if isinstance(entry, Gtk.Entry):
            try:
                entry.grab_focus()
                entry.select_region(0, -1)
            except Exception:
                pass
        return True

    def _shortcut_refresh(self) -> bool:
        self._on_refresh_clicked(None)
        return True

    def _shortcut_delete(self) -> bool:
        self._emit_entry_operation("delete")
        return True

    def _shortcut_invert_selection(self) -> bool:
        selected = set(self._get_selected_indices())
        for index in range(len(self._entries)):
            if index in selected:
                self._selection_model.unselect_item(index)
            else:
                self._selection_model.select_item(index, False)
        self._selection_anchor = None
        return True

    def _shortcut_properties(self) -> bool:
        self._menu_for_background = False
        self._on_menu_properties()
        return True

    def _shortcut_new_folder(self) -> bool:
        self.emit("request-operation", "mkdir", None)
        return True

    def _shortcut_toggle_hidden(self) -> bool:
        self.set_show_hidden(not self._show_hidden)
        return True

    def _shortcut_zoom(self, direction: int) -> bool:
        """Zoom in (+1), out (-1), or back to the default size (0)."""
        if direction == 0:
            view = self._zoom_view()
            self.set_icon_level(view, _DEFAULT_ICON_LEVELS[view])
        else:
            self._request_zoom(direction)
        return True

    def _shortcut_navigate(self, where: str) -> bool:
        if where == "back":
            self._on_back_clicked(None)
        elif where == "forward":
            self._on_forward_clicked(None)
        elif where == "up":
            self._on_up_clicked(None)
        elif where == "down":
            # Nautilus's Alt+Down opens the selected folder.
            selected = self._get_selected_indices()
            if len(selected) == 1 and opens_as_folder(self._entries[selected[0]]):
                self._navigate_to_entry(selected[0])
        return True

    def select_pattern(self, pattern: str) -> int:
        """Select the items matching *pattern*; return how many matched."""
        matches = _pattern_matcher(pattern)
        self._selection_model.unselect_all()
        self._selection_anchor = None
        count = 0
        for index, entry in enumerate(self._entries):
            if matches(entry.name):
                self._selection_model.select_item(index, False)
                if count == 0:
                    self._scroll_to_position(index)
                self._selection_anchor = index
                count += 1
        return count

    def _shortcut_select_pattern(self) -> bool:
        dialog = Adw.AlertDialog.new(_("Select Items Matching"), None)
        pattern_entry = Gtk.Entry()
        pattern_entry.set_placeholder_text(_("Pattern, e.g. *.txt"))
        pattern_entry.set_activates_default(True)
        dialog.set_extra_child(pattern_entry)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("select", _("Select"))
        dialog.set_response_appearance("select", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("select")
        dialog.set_close_response("cancel")

        def _on_response(_dialog, response: str) -> None:
            pattern = pattern_entry.get_text()
            if response == "select" and pattern:
                if not self.select_pattern(pattern):
                    self.show_toast(_("No items match"))

        dialog.connect("response", _on_response)
        dialog.present(self)

        def _focus_entry() -> bool:
            pattern_entry.grab_focus()
            return False

        GLib.idle_add(_focus_entry)
        return True

    def _visible_view(self) -> Optional[Gtk.Widget]:
        visible = self._stack.get_visible_child_name()
        if visible == "list":
            return self._list_view
        if visible == "grid":
            return self._grid_view
        return None

    def _shortcut_popup_menu(self) -> bool:
        """Open the context menu from the keyboard (Menu / Shift+F10).

        Like Nautilus it offers the selection menu when something is
        selected and the folder menu otherwise, pointing at the focused item
        when there is one.
        """
        view = self._visible_view()
        if view is None:
            return False
        x, y = view.get_width() / 2, view.get_height() / 2
        root = view.get_root()
        focus = root.get_focus() if root is not None else None
        if focus is not None and focus is not view and focus.is_ancestor(view):
            ok, bounds = focus.compute_bounds(view)
            if ok:
                x = bounds.get_x() + bounds.get_width() / 2
                y = bounds.get_y() + bounds.get_height()
        background = not self._get_selected_indices()
        self._show_context_menu(view, x, y, background=background)
        return True

    def _on_stack_page_changed(self, stack: Gtk.Stack, _pspec) -> None:
        # The error and connecting pages leave the last file view attached,
        # so returning from them does not rebuild its rows.
        name = stack.get_visible_child_name()
        if name not in ("list", "grid") or name == self._active_view_name:
            return
        self._active_view_name = name
        if name == "grid":
            self._list_view.set_model(None)
            self._grid_view.set_model(self._selection_model)
        else:
            self._grid_view.set_model(None)
            self._list_view.set_model(self._selection_model)

    def _on_view_toggle(self, toolbar, view_name: str) -> None:
        self._stack.set_visible_child_name(view_name)
        # Update the split button icon to reflect current view
        self._update_view_button_icon()
        # Each view has its own zoom; show this one's on the slider.
        self._sync_zoom_slider()

    def _on_toolbar_zoom_changed(self, _toolbar, level: int) -> None:
        self.set_icon_level(self._zoom_view(), level)

    def _on_path_entry(self, entry: Gtk.Entry) -> None:
        self.emit("path-changed", entry.get_text() or "/")

    def _create_list_widget(self) -> Gtk.Widget:
        """List mode: ColumnView on GTK 4.12+, legacy ListView otherwise."""
        if _column_view_supported():
            try:
                view = self._create_column_view()
                self._use_column_view = True
                return view
            except Exception:
                logger.debug(
                    "Gtk.ColumnView unavailable, falling back to Gtk.ListView",
                    exc_info=True,
                )
        self._use_column_view = False
        self._list_columns = {}
        return self._create_legacy_list_view()

    def _create_legacy_list_view(self) -> Gtk.ListView:
        """Pre-4.12 list: icon + name + size/count in a single ``Gtk.ListView``."""
        list_factory = Gtk.SignalListItemFactory()
        list_factory.connect("setup", self._on_list_setup)
        list_factory.connect("bind", self._on_list_bind)
        list_factory.connect("unbind", self._on_list_unbind)
        list_view = Gtk.ListView(model=self._selection_model, factory=list_factory)
        list_view.add_css_class("fm-list-view")
        list_view.set_can_focus(True)
        if hasattr(list_view, "set_enable_rubberband"):
            list_view.set_enable_rubberband(True)
        return list_view

    def _create_column_view(self) -> Gtk.ColumnView:
        """Build the Nautilus-style details list (Name / Size / Modified).

        Factories receive ``Gtk.ColumnViewCell`` (GTK 4.12+). Header clicks are
        wired through per-column ``Gtk.CustomSorter`` objects; the actual order
        still comes from ``_sort_entries`` so directories stay grouped first.
        """
        column_view = Gtk.ColumnView(model=self._selection_model)
        column_view.add_css_class("fm-list-view")
        column_view.set_can_focus(True)
        column_view.set_hexpand(True)
        if hasattr(column_view, "set_single_click_activate"):
            column_view.set_single_click_activate(False)
        if hasattr(column_view, "set_enable_rubberband"):
            column_view.set_enable_rubberband(True)

        name_factory = Gtk.SignalListItemFactory()
        name_factory.connect("setup", self._on_name_setup)
        name_factory.connect("bind", self._on_name_bind)
        name_factory.connect("unbind", self._on_name_unbind)

        size_factory = Gtk.SignalListItemFactory()
        size_factory.connect("setup", self._on_size_setup)
        size_factory.connect("bind", self._on_size_bind)
        size_factory.connect("unbind", self._on_size_unbind)

        modified_factory = Gtk.SignalListItemFactory()
        modified_factory.connect("setup", self._on_modified_setup)
        modified_factory.connect("bind", self._on_modified_bind)

        name_column = self._make_list_column("name", _("Name"), name_factory, expand=True)
        size_column = self._make_list_column(
            "size", _("Size"), size_factory, fixed_width=96
        )
        modified_column = self._make_list_column(
            "modified", _("Modified"), modified_factory, fixed_width=148
        )
        access_factory = Gtk.SignalListItemFactory()
        access_factory.connect("setup", self._on_access_setup)
        access_factory.connect("bind", self._on_access_bind)
        access_column = self._make_list_column(
            "access", _("Access"), access_factory, fixed_width=112
        )
        # Not sortable: the header would sort by nothing.
        access_column.set_sorter(None)
        # Permissions matter on a server; this computer's pane leaves them out.
        access_column.set_visible(self._access_column_wanted())
        column_view.append_column(name_column)
        column_view.append_column(size_column)
        column_view.append_column(modified_column)
        column_view.append_column(access_column)
        self._list_columns = {
            "name": name_column,
            "size": size_column,
            "modified": modified_column,
            "access": access_column,
        }

        sorter = column_view.get_sorter()
        if sorter is not None:
            sorter.connect("changed", self._on_column_sorter_changed)
        return column_view

    def _make_list_column(
        self,
        column_id: str,
        title: str,
        factory: Gtk.SignalListItemFactory,
        *,
        expand: bool = False,
        fixed_width: Optional[int] = None,
    ) -> Gtk.ColumnViewColumn:
        column = Gtk.ColumnViewColumn(title=title, factory=factory)
        column.set_expand(expand)
        if hasattr(column, "set_id"):
            column.set_id(column_id)
        if hasattr(column, "set_resizable"):
            column.set_resizable(True)
        if fixed_width is not None and hasattr(column, "set_fixed_width"):
            column.set_fixed_width(fixed_width)
        # A sorter is required for the header to be clickable; comparison is a
        # no-op because ``_sort_entries`` owns the real order.
        column.set_sorter(Gtk.CustomSorter.new(None))
        return column

    def _set_view_rubberband_enabled(self, view, enabled: bool) -> None:
        """Toggle rubberband on a list/grid view.

        GTK #5670: with rubberband left on, a press-drag on an item often
        starts a selection rectangle instead of DnD. Nautilus disables
        rubberband for the duration of an item press (see
        ``rubberband_set_state`` in nautilus-list-base.c).
        """
        if view is not None and hasattr(view, "set_enable_rubberband"):
            view.set_enable_rubberband(enabled)

    def _set_list_rubberband_enabled(self, enabled: bool) -> None:
        self._set_view_rubberband_enabled(getattr(self, "_list_view", None), enabled)

    def _set_grid_rubberband_enabled(self, enabled: bool) -> None:
        self._set_view_rubberband_enabled(getattr(self, "_grid_view", None), enabled)

    def _on_list_item_pressed(
        self, _gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float
    ) -> None:
        self._set_list_rubberband_enabled(False)

    def _on_list_item_released(
        self, _gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float
    ) -> None:
        self._set_list_rubberband_enabled(True)

    def _on_list_item_stopped(self, _gesture: Gtk.GestureClick) -> None:
        self._set_list_rubberband_enabled(True)

    @staticmethod
    def _on_cell_position_changed(cell, _pspec, widget: Gtk.Widget) -> None:
        """Rows inserted or removed above move a cell without binding it again."""
        position = cell.get_position()
        if position != Gtk.INVALID_LIST_POSITION:
            widget.drag_position = position

    def _attach_list_cell_controllers(self, widget: Gtk.Widget, cell) -> None:
        # Fill the column cell so blank row space (e.g. left of a right-aligned
        # Size/Modified label) still hits this drag source, matching Nautilus
        # view cells that use BinLayout.
        if hasattr(widget, "set_hexpand"):
            widget.set_hexpand(True)
        if hasattr(widget, "set_halign"):
            widget.set_halign(Gtk.Align.FILL)
        if hasattr(widget, "set_valign"):
            widget.set_valign(Gtk.Align.FILL)
        cell.connect("notify::position", self._on_cell_position_changed, widget)

        # Disable rubberband on press so DnD can win (GTK #5670 / Nautilus).
        # Do not claim the sequence — GTK's default list selection stays intact.
        item_click = Gtk.GestureClick()
        item_click.set_button(Gdk.BUTTON_PRIMARY)
        item_click.connect("pressed", self._on_list_item_pressed)
        item_click.connect("released", self._on_list_item_released)
        item_click.connect("stopped", self._on_list_item_stopped)
        widget.add_controller(item_click)

        drag_source = Gtk.DragSource()
        drag_source.set_actions(Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        propagation = getattr(Gtk, "PropagationPhase", None)
        if propagation is not None and hasattr(drag_source, "set_propagation_phase"):
            drag_source.set_propagation_phase(propagation.CAPTURE)
        drag_source.connect("prepare", self._on_drag_prepare)
        drag_source.connect("drag-begin", self._on_drag_begin)
        drag_source.connect("drag-end", self._on_drag_end)
        widget.add_controller(drag_source)

        right_click_gesture = Gtk.GestureClick()
        right_click_gesture.set_button(Gdk.BUTTON_SECONDARY)
        right_click_gesture.connect("pressed", self._on_list_item_right_click, cell)
        widget.add_controller(right_click_gesture)

    def _entry_from_cell(self, cell) -> Tuple[Optional[int], Optional[FileEntry]]:
        position = cell.get_position()
        entry = None
        if position is not None and 0 <= position < len(self._entries):
            entry = self._entries[position]
        return position, entry

    @staticmethod
    def _size_column_text(entry: FileEntry) -> str:
        if entry.is_dir:
            if entry.item_count is not None:
                return _item_count_text(entry.item_count)
            return "—"
        if opens_as_folder(entry):
            return "—"  # the size of the link itself says nothing
        return FilePane._format_size(entry.size)

    @staticmethod
    def _modified_column_text(entry: FileEntry) -> str:
        if not entry.modified:
            return "—"
        return _human_time(entry.modified)

    def _on_name_setup(self, factory: Gtk.SignalListItemFactory, cell) -> None:
        from ..icon_utils import new_image_from_icon_name
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.add_css_class("fm-view-cell")
        icon = new_image_from_icon_name("folder-symbolic", size=self._list_icon_px())
        icon.add_css_class("fm-view-icon")
        icon.set_valign(Gtk.Align.CENTER)
        name_label = Gtk.Label(xalign=0)
        name_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        link_badge = _new_link_badge()
        box.append(icon)
        box.append(name_label)
        box.append(link_badge)
        box.set_hexpand(True)
        box.icon = icon
        box.name_label = name_label
        box.link_badge = link_badge
        self._attach_list_cell_controllers(box, cell)
        cell.set_child(box)

    def _on_name_bind(self, factory: Gtk.SignalListItemFactory, cell) -> None:
        box = cell.get_child()
        icon: Gtk.Image = box.icon
        name_label: Gtk.Label = box.name_label

        # Cells are pooled; reset pixel size every bind so zoom applies
        # without rebuilding the store.
        icon.set_pixel_size(self._list_icon_px())
        self._bound_list_icons.add(icon)

        position, entry = self._entry_from_cell(cell)
        box.drag_position = position
        box.link_badge.set_visible(entry is not None and entry.is_link)

        if entry is None:
            value = cell.get_item().get_string()
            name_label.set_text(value)
            name_label.set_tooltip_text(value)
            from ..icon_utils import set_icon_from_name
            is_dir = value.endswith('/')
            raw_name = value[:-1] if is_dir else value
            set_icon_from_name(icon, self._resolve_entry_icon(raw_name, is_dir))
            return

        display_name = safe_display_text(entry.name)
        name_label.set_text(display_name)
        name_label.set_tooltip_text(display_name)
        from ..icon_utils import set_icon_from_name
        set_icon_from_name(icon, self._resolve_entry_icon(entry.name, opens_as_folder(entry)))
        _set_hidden_file_style(box, entry.name)
        box._pane_entry = entry

    def _on_name_unbind(self, factory: Gtk.SignalListItemFactory, cell) -> None:
        box = cell.get_child()
        if box is None:
            return
        icon = getattr(box, "icon", None)
        if icon is not None:
            self._bound_list_icons.discard(icon)

    def _on_size_setup(self, factory: Gtk.SignalListItemFactory, cell) -> None:
        # FILL + xalign=1: label covers the whole cell (for DnD hit testing)
        # while the text stays right-aligned.
        label = Gtk.Label(xalign=1)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.add_css_class("dim-label")
        label.add_css_class("fm-view-cell")
        self._attach_list_cell_controllers(label, cell)
        cell.set_child(label)

    def _on_size_bind(self, factory: Gtk.SignalListItemFactory, cell) -> None:
        label = cell.get_child()
        position, entry = self._entry_from_cell(cell)
        label.drag_position = position
        if entry is None:
            label.set_text("—")
            label.set_tooltip_text(None)
            return
        text = self._size_column_text(entry)
        label.set_text(text)
        label.set_tooltip_text(text)
        label._pane_entry = entry
        self._bound_size_labels.add(label)

    def _on_size_unbind(self, factory: Gtk.SignalListItemFactory, cell) -> None:
        label = cell.get_child()
        if label is not None:
            self._bound_size_labels.discard(label)

    def _on_modified_setup(self, factory: Gtk.SignalListItemFactory, cell) -> None:
        # FILL + xalign=1: same full-cell hit target as the Size column.
        label = Gtk.Label(xalign=1)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.add_css_class("dim-label")
        label.add_css_class("fm-view-cell")
        self._attach_list_cell_controllers(label, cell)
        cell.set_child(label)

    def _on_modified_bind(self, factory: Gtk.SignalListItemFactory, cell) -> None:
        label = cell.get_child()
        position, entry = self._entry_from_cell(cell)
        label.drag_position = position
        if entry is None:
            label.set_text("—")
            label.set_tooltip_text(None)
            return
        text = self._modified_column_text(entry)
        label.set_text(text)
        label.set_tooltip_text(text)
        label._pane_entry = entry

    def _on_access_setup(self, factory: Gtk.SignalListItemFactory, cell) -> None:
        label = Gtk.Label(xalign=1)
        label.add_css_class("dim-label")
        label.add_css_class("monospace")
        label.add_css_class("fm-view-cell")
        label.add_css_class("fm-access-cell")
        self._attach_list_cell_controllers(label, cell)
        cell.set_child(label)

    def _on_access_bind(self, factory: Gtk.SignalListItemFactory, cell) -> None:
        label = cell.get_child()
        position, entry = self._entry_from_cell(cell)
        label.drag_position = position
        text = access_text(
            getattr(entry, "mode", None),
            is_dir=bool(getattr(entry, "is_dir", False)),
            is_link=bool(getattr(entry, "is_link", False)),
        ) if entry is not None else ""
        label.set_text(text)
        label._pane_entry = entry

    def _sync_access_column(self) -> None:
        column = (getattr(self, "_list_columns", None) or {}).get("access")
        if column is not None:
            column.set_visible(self._access_column_wanted())

    def _access_column_wanted(self) -> bool:
        """Permissions matter on a server; a narrow pane (compact toolbar)
        gives their width to the names instead."""
        is_compact = getattr(getattr(self, "toolbar", None), "is_compact", None)
        compact = bool(is_compact()) if callable(is_compact) else False
        return bool(self._is_remote) and not compact

    def _on_list_setup(self, factory: Gtk.SignalListItemFactory, item) -> None:
        """Legacy ListView row used when ColumnViewCell is unavailable."""
        from ..icon_utils import new_image_from_icon_name
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.add_css_class("fm-view-cell")
        icon = new_image_from_icon_name("folder-symbolic", size=self._list_icon_px())
        icon.add_css_class("fm-view-icon")
        icon.set_valign(Gtk.Align.CENTER)
        name_label = Gtk.Label(xalign=0)
        name_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        name_label.set_max_width_chars(40)
        name_label.set_hexpand(True)
        metadata_label = Gtk.Label(xalign=1)
        metadata_label.set_halign(Gtk.Align.END)
        metadata_label.set_ellipsize(Pango.EllipsizeMode.END)
        metadata_label.add_css_class("dim-label")
        link_badge = _new_link_badge()
        box.append(icon)
        box.append(name_label)
        box.append(link_badge)
        box.append(metadata_label)
        box.set_hexpand(True)
        box.icon = icon
        box.name_label = name_label
        box.link_badge = link_badge
        box.metadata_label = metadata_label
        self._attach_list_cell_controllers(box, item)
        item.set_child(box)

    def _on_list_bind(self, factory: Gtk.SignalListItemFactory, item) -> None:
        box = item.get_child()
        icon: Gtk.Image = box.icon
        name_label: Gtk.Label = box.name_label
        metadata_label: Gtk.Label = box.metadata_label

        icon.set_pixel_size(self._list_icon_px())
        self._bound_list_icons.add(icon)

        position, entry = self._entry_from_cell(item)
        box.drag_position = position
        box.link_badge.set_visible(entry is not None and entry.is_link)

        if entry is None:
            value = item.get_item().get_string()
            name_label.set_text(value)
            name_label.set_tooltip_text(value)
            metadata_label.set_text("—")
            metadata_label.set_tooltip_text(None)
            from ..icon_utils import set_icon_from_name
            is_dir = value.endswith('/')
            raw_name = value[:-1] if is_dir else value
            set_icon_from_name(icon, self._resolve_entry_icon(raw_name, is_dir))
            return

        display_name = safe_display_text(entry.name)
        name_label.set_text(display_name)
        name_label.set_tooltip_text(display_name)
        _set_hidden_file_style(box, entry.name)
        text = self._size_column_text(entry)
        metadata_label.set_text(text)
        metadata_label.set_tooltip_text(None if text == "—" else text)
        from ..icon_utils import set_icon_from_name
        set_icon_from_name(icon, self._resolve_entry_icon(entry.name, opens_as_folder(entry)))
        box._pane_entry = entry
        self._bound_list_boxes.add(box)

    def _on_list_unbind(self, factory: Gtk.SignalListItemFactory, item) -> None:
        box = item.get_child()
        if box is None:
            return
        icon = getattr(box, "icon", None)
        if icon is not None:
            self._bound_list_icons.discard(icon)
        self._bound_list_boxes.discard(box)

    def update_item_counts(self, path: str, counts) -> None:
        """Apply background-computed folder item-counts to the current listing.

        Mutates the shared ``FileEntry`` objects (so rows bound later read the
        count) and refreshes currently visible Size cells (ColumnView) or the
        legacy metadata label (ListView) in place — no list-store rebuild, so
        scroll position and selection are preserved. Ignored if the user has
        navigated away.
        """
        if not counts or path != self._current_path:
            return
        for entry in self._cached_entries:
            if entry.is_dir and entry.name in counts:
                entry.item_count = counts[entry.name]
        for label in list(self._bound_size_labels):
            entry = getattr(label, "_pane_entry", None)
            if entry is None or not entry.is_dir or entry.name not in counts:
                continue
            count_text = _item_count_text(entry.item_count)
            label.set_text(count_text)
            label.set_tooltip_text(count_text)
        for box in list(self._bound_list_boxes):
            entry = getattr(box, "_pane_entry", None)
            if entry is None or not entry.is_dir or entry.name not in counts:
                continue
            label = getattr(box, "metadata_label", None)
            if label is not None:
                count_text = _item_count_text(entry.item_count)
                label.set_text(count_text)
                label.set_tooltip_text(count_text)

    def _resolve_entry_icon(self, name: str, is_dir: bool) -> str:
        """Return the Adwaita mimetype icon name to use for a directory entry."""
        from ..file_type_icons import get_icon_for_name
        return get_icon_for_name(name, is_dir)

    def _list_icon_px(self) -> int:
        return _LIST_ICON_SIZES[self._icon_levels["list"]]

    def _grid_icon_px(self) -> int:
        return _GRID_ICON_SIZES[self._icon_levels["grid"]]

    def _zoom_view(self) -> str:
        """The view zoom acts on: the one on screen, as in Nautilus."""
        stack = getattr(self, "_stack", None)
        visible = stack.get_visible_child_name() if stack is not None else None
        if visible in ("list", "grid"):
            return visible
        return getattr(getattr(self, "toolbar", None), "_current_view", "list")

    def set_icon_levels(self, list_level: int, grid_level: int) -> None:
        """Seed both views' zoom (e.g. from settings) without persisting."""
        self._icon_levels = {
            "list": clamp_icon_level("list", list_level),
            "grid": clamp_icon_level("grid", grid_level),
        }
        self._update_list_density()
        self._sync_zoom_slider()

    def set_icon_level(self, view: str, level: int) -> None:
        """Set one view's icon zoom level and resize its visible items.

        List and grid zoom separately, like Nautilus.
        """
        clamped = clamp_icon_level(view, level)
        if clamped == self._icon_levels[view]:
            return
        self._icon_levels[view] = clamped
        # Resize the currently bound icon widgets in place. This is O(visible)
        # — far cheaper than rebuilding the list store, which produces a
        # noticeable freeze on large remote directories. New rows that get
        # bound while scrolling will pick up the size from the bind callback
        # (which reads self._icon_levels directly). queue_resize() forces
        # GtkGridView to re-measure cell sizes; set_pixel_size alone updates
        # the image's request but the grid caches its cell extents.
        if view == "list":
            self._update_list_density()
            images, px = self._bound_list_icons, self._list_icon_px()
            widget = getattr(self, "_list_view", None)
        else:
            images, px = self._bound_grid_images, self._grid_icon_px()
            widget = getattr(self, "_grid_view", None)
        for image in list(images):
            try:
                image.set_pixel_size(px)
                image.queue_resize()
            except Exception:
                pass
        # Nudge the view itself so cached layouts (especially GridView's
        # column-width calc) get refreshed.
        if widget is not None:
            try:
                widget.queue_resize()
            except Exception:
                pass
        # Keep the toolbar's slider in sync — e.g. when the level was changed
        # via Ctrl+wheel rather than by the user dragging the slider itself.
        self._sync_zoom_slider()
        # Persist whichever pane was zoomed last as the new default for any
        # newly opened file manager windows.
        self._persist_icon_level(view)

    def _sync_zoom_slider(self) -> None:
        toolbar = getattr(self, "toolbar", None)
        if toolbar is None or not hasattr(toolbar, "set_zoom_level"):
            return
        view = self._zoom_view()
        try:
            toolbar.set_zoom_level(self._icon_levels[view], _MAX_ICON_LEVELS[view])
        except Exception as exc:
            logger.debug("Failed to sync toolbar slider: %s", exc)

    def _update_list_density(self) -> None:
        """Tighter rows at the smallest list size, like Nautilus's compact."""
        view = getattr(self, "_list_view", None)
        if view is None:
            return
        if self._list_icon_px() <= 16:
            view.add_css_class("compact")
        else:
            view.remove_css_class("compact")

    def _request_zoom(self, direction: int) -> None:
        """Zoom the visible view by *direction* (+1 / -1)."""
        view = self._zoom_view()
        self.set_icon_level(view, self._icon_levels[view] + direction)

    @staticmethod
    def _load_saved_icon_levels() -> Tuple[int, int]:
        """Return the persisted (list, grid) zoom levels for new panes."""
        try:
            from ..config import Config
            fm = Config().get_file_manager_config() or {}
            return (
                clamp_icon_level("list", fm.get('list_icon_level', _DEFAULT_ICON_LEVELS["list"])),
                clamp_icon_level("grid", fm.get('grid_icon_level', _DEFAULT_ICON_LEVELS["grid"])),
            )
        except Exception as exc:
            logger.debug("Could not read file manager icon levels: %s", exc)
            return _DEFAULT_ICON_LEVELS["list"], _DEFAULT_ICON_LEVELS["grid"]

    def _persist_icon_level(self, view: str) -> None:
        """Save this view's level as the default for new windows."""
        key = f'file_manager.{view}_icon_level'
        try:
            from ..config import Config
            Config().set_setting(key, self._icon_levels[view])
        except Exception as exc:
            logger.debug("Failed to persist %s: %s", key, exc)

    def _on_pane_scroll(self, controller: Gtk.EventControllerScroll, dx: float, dy: float) -> bool:
        """Intercept Ctrl/Cmd + wheel to zoom icons; otherwise let it scroll."""
        try:
            event = controller.get_current_event()
            state = event.get_modifier_state() if event is not None else Gdk.ModifierType(0)
        except Exception:
            state = Gdk.ModifierType(0)

        if is_macos():
            primary = bool(state & Gdk.ModifierType.META_MASK)
        else:
            primary = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if not primary:
            return False  # propagate; ScrolledWindow handles normal scrolling

        if dy > 0:
            direction = -1
        elif dy < 0:
            direction = +1
        else:
            return False

        self._request_zoom(direction)
        return True  # consume; don't also scroll the view

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        if size_bytes < 1024:
            return f"{size_bytes} B"
        units = ["KB", "MB", "GB", "TB", "PB"]
        value = float(size_bytes)
        for unit in units:
            value /= 1024.0
            if value < 1024.0:
                return f"{value:.1f} {unit}"
        return f"{value:.1f} EB"

    def _on_grid_setup(self, factory: Gtk.SignalListItemFactory, item):
        button = Gtk.Button()
        button.set_has_frame(False)
        button.add_css_class("fm-view-cell")
        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
        )
        content.set_halign(Gtk.Align.CENTER)
        content.set_valign(Gtk.Align.CENTER)

        from ..icon_utils import new_image_from_icon_name
        image = new_image_from_icon_name("folder-symbolic", size=self._grid_icon_px())
        image.add_css_class("fm-view-icon")
        image.set_halign(Gtk.Align.CENTER)
        # As in Nautilus, the link badge sits in a margin beside the icon; the
        # same margin on both sides keeps the icon centred over the name.
        image.set_margin_start(_GRID_BADGE_MARGIN)
        image.set_margin_end(_GRID_BADGE_MARGIN)
        icon_overlay = Gtk.Overlay()
        icon_overlay.set_halign(Gtk.Align.CENTER)
        icon_overlay.set_child(image)
        link_badge = _new_link_badge()
        link_badge.set_halign(Gtk.Align.END)
        link_badge.set_valign(Gtk.Align.START)
        icon_overlay.add_overlay(link_badge)
        content.append(icon_overlay)
        button.icon = image
        button.link_badge = link_badge

        # Nautilus grid names: up to three wrapped lines, cut in the middle.
        label = Gtk.Label()
        label.set_halign(Gtk.Align.CENTER)
        label.set_justify(Gtk.Justification.CENTER)
        label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        label.set_wrap(True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_lines(3)
        # Force normal weight: Gtk.Button styling makes its label bold by
        # default, which looks wrong for filenames in a grid cell.
        normal_weight_attrs = Pango.AttrList()
        normal_weight_attrs.insert(Pango.attr_weight_new(Pango.Weight.NORMAL))
        label.set_attributes(normal_weight_attrs)
        content.append(label)

        button.set_child(content)

        # GestureClick allows inspecting modifier state and click counts before
        # the button consumes the event. Use this to keep selection behaviour in
        # sync with Gtk.GridView expectations.
        click_gesture = Gtk.GestureClick()
        click_gesture.set_button(Gdk.BUTTON_PRIMARY)
        if hasattr(click_gesture, "set_exclusive"):
            try:
                click_gesture.set_exclusive(True)
            except Exception:
                pass
        propagation_phase = getattr(Gtk, "PropagationPhase", None)
        if propagation_phase is not None and hasattr(click_gesture, "set_propagation_phase"):
            try:
                click_gesture.set_propagation_phase(propagation_phase.CAPTURE)
            except Exception:
                pass
        click_gesture.connect("pressed", self._on_grid_cell_pressed, button)
        click_gesture.connect("released", self._on_grid_cell_released, button)
        click_gesture.connect("stopped", self._on_grid_cell_stopped)
        button.add_controller(click_gesture)
        
        # Add right-click gesture to select item and show context menu
        right_click_gesture = Gtk.GestureClick()
        right_click_gesture.set_button(Gdk.BUTTON_SECONDARY)
        right_click_gesture.connect("pressed", self._on_grid_item_right_click, item)
        button.add_controller(right_click_gesture)
        
        # Add drag source for file operations
        drag_source = Gtk.DragSource()
        drag_source.set_actions(Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        if propagation_phase is not None and hasattr(drag_source, "set_propagation_phase"):
            drag_source.set_propagation_phase(propagation_phase.CAPTURE)
        drag_source.connect("prepare", self._on_drag_prepare)
        drag_source.connect("drag-begin", self._on_drag_begin)
        drag_source.connect("drag-end", self._on_drag_end)
        button.add_controller(drag_source)

        item.connect("notify::position", self._on_cell_position_changed, button)
        item.set_child(button)

    def _on_grid_bind(self, factory: Gtk.SignalListItemFactory, item):
        # Grid view uses the same icon for now but honours the entry name as
        # tooltip so users can differentiate.
        button = item.get_child()
        content = button.get_child()
        image = button.icon
        label = content.get_last_child()

        # Grid cells are pooled by GtkGridView; reset pixel size every bind so
        # the current zoom level wins after re-binding.
        image.set_pixel_size(self._grid_icon_px())
        # Track this image so a zoom event can update it in place.
        self._bound_grid_images.add(image)

        value = item.get_item().get_string()
        display_text = value[:-1] if value.endswith('/') else value

        label.set_text(display_text)
        label.set_tooltip_text(display_text)
        button.set_tooltip_text(display_text)

        entry: Optional[FileEntry] = None
        position = item.get_position()
        if position is not None and 0 <= position < len(self._entries):
            entry = self._entries[position]
        button.link_badge.set_visible(entry is not None and entry.is_link)

        # Update the image icon based on type (using the resolved FileEntry when
        # available so the icon reflects the real filename rather than the
        # display string with its trailing '/').
        from ..icon_utils import set_icon_from_name
        if entry is not None:
            set_icon_from_name(image, self._resolve_entry_icon(entry.name, opens_as_folder(entry)))
            _set_hidden_file_style(button, entry.name)
        else:
            is_dir = value.endswith('/')
            raw_name = value[:-1] if is_dir else value
            set_icon_from_name(image, self._resolve_entry_icon(raw_name, is_dir))
            
        # Store position in the button for drag operations
        button.drag_position = position


    def _on_grid_unbind(self, factory: Gtk.SignalListItemFactory, item):
        button = item.get_child()
        if button is None:
            return
        image = getattr(button, "icon", None)
        if image is not None:
            self._bound_grid_images.discard(image)

    def _on_grid_cell_pressed(
        self,
        gesture: Gtk.GestureClick,
        n_press: int,
        _x: float,
        _y: float,
        button: Gtk.Button,
    ) -> None:
        # Same GTK #5670 workaround as list mode / Nautilus: rubberband must
        # be off while the item gesture is active so DnD can claim the drag.
        self._set_grid_rubberband_enabled(False)
        position = getattr(button, "drag_position", None)
        if position is None or not (0 <= position < len(self._entries)):
            return

        if n_press == 1:
            self._update_grid_selection_for_press(position, gesture)
            return

        self._pending_grid_collapse = None
        if n_press >= 2:
            try:
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            except Exception:
                pass
            self._suppress_next_context_menu = True
            self._navigate_to_entry(position)

    def _update_grid_selection_for_press(
        self, position: int, gesture: Gtk.GestureClick
    ) -> None:
        state = gesture.get_current_event_state()
        if state is None:
            state = Gdk.ModifierType(0)

        primary_mask = getattr(Gdk.ModifierType, "CONTROL_MASK", 0)
        if is_macos():
            primary_mask |= (
                getattr(Gdk.ModifierType, "META_MASK", 0)
                | getattr(Gdk.ModifierType, "SUPER_MASK", 0)
            )

        has_primary = bool(state & primary_mask)
        has_shift = bool(state & getattr(Gdk.ModifierType, "SHIFT_MASK", 0))
        self._pending_grid_collapse = None

        if has_shift and self._anchor_follows_focus:
            focused = self._grid_focus_position()
            if focused is not None:
                self._selection_anchor = focused
        self._anchor_follows_focus = False

        if has_shift and self._selection_anchor is not None:
            start = min(self._selection_anchor, position)
            end = max(self._selection_anchor, position)
            self._selection_model.unselect_all()
            for index in range(start, end + 1):
                self._selection_model.select_item(index, False)
            self._selection_anchor = position
        elif has_shift:
            self._selection_model.select_item(position, True)
            self._selection_anchor = position
        elif has_primary:
            is_selected = False
            if hasattr(self._selection_model, "is_selected"):
                try:
                    is_selected = self._selection_model.is_selected(position)
                except Exception:
                    is_selected = False
            if is_selected:
                self._selection_model.unselect_item(position)
            else:
                self._selection_model.select_item(position, False)
            self._selection_anchor = position
        else:
            is_selected = False
            if hasattr(self._selection_model, "is_selected"):
                try:
                    is_selected = self._selection_model.is_selected(position)
                except Exception:
                    is_selected = False
            if not is_selected or self._selection_model is None:
                try:
                    self._selection_model.unselect_all()
                except Exception:
                    pass
                self._selection_model.select_item(position, False)
            else:
                # Keep the group for a possible drag; narrow on release.
                self._pending_grid_collapse = position
            self._selection_anchor = position

    def _on_grid_cell_released(
        self,
        _gesture: Gtk.GestureClick,
        n_press: int,
        _x: float,
        _y: float,
        button: Gtk.Button,
    ) -> None:
        self._set_grid_rubberband_enabled(True)
        pending = self._pending_grid_collapse
        self._pending_grid_collapse = None
        position = getattr(button, "drag_position", None)
        if n_press != 1 or pending is None or pending != position:
            return
        if not (0 <= position < len(self._entries)):
            return
        # Matches GtkListBase: a plain click (no drag) selects only that item.
        self._selection_model.select_item(position, True)
        self._selection_anchor = position

    def _on_grid_cell_stopped(self, _gesture: Gtk.GestureClick) -> None:
        # The press turned into a drag or was cancelled: keep the group.
        self._set_grid_rubberband_enabled(True)
        self._pending_grid_collapse = None

    def _grid_focus_position(self) -> Optional[int]:
        child = self._grid_view.get_focus_child()
        while child is not None:
            position = getattr(child, "drag_position", None)
            if position is not None:
                return position if 0 <= position < len(self._entries) else None
            child = child.get_first_child()
        return None

    _GRID_NAV_KEYS = frozenset(
        getattr(Gdk, name, None)
        for name in (
            "KEY_Left", "KEY_Right", "KEY_Up", "KEY_Down",
            "KEY_Home", "KEY_End", "KEY_Page_Up", "KEY_Page_Down",
            "KEY_KP_Left", "KEY_KP_Right", "KEY_KP_Up", "KEY_KP_Down",
            "KEY_KP_Home", "KEY_KP_End", "KEY_KP_Page_Up", "KEY_KP_Page_Down",
        )
    ) - {None}

    def _on_grid_nav_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        """Track GTK's keyboard anchor for the grid's custom Shift+click.

        Runs in the capture phase, before GridView moves focus. A plain arrow
        selects the item it lands on, which becomes the anchor; a Shift+arrow
        after that extends from where focus was before the move.
        """
        if keyval not in self._GRID_NAV_KEYS:
            return False
        if state & Gdk.ModifierType.CONTROL_MASK:
            return False
        if state & Gdk.ModifierType.SHIFT_MASK:
            if self._anchor_follows_focus:
                focused = self._grid_focus_position()
                if focused is not None:
                    self._selection_anchor = focused
                self._anchor_follows_focus = False
        else:
            self._anchor_follows_focus = True
        return False

    def _on_selection_changed(self, model, position, n_items):
        self._update_menu_state()

    def _setup_sorting_actions(self) -> None:
        """Set up sorting actions for the split button menu."""
        # Create actions for sorting
        self._menu_actions["sort-by-name"] = Gio.SimpleAction.new("sort-by-name", None)
        self._menu_actions["sort-by-size"] = Gio.SimpleAction.new("sort-by-size", None)
        self._menu_actions["sort-by-modified"] = Gio.SimpleAction.new("sort-by-modified", None)
        self._menu_actions["sort-by-type"] = Gio.SimpleAction.new("sort-by-type", None)
        
        # Create stateful actions for sort direction (radio buttons)
        self._menu_actions["sort-direction-asc"] = Gio.SimpleAction.new_stateful(
            "sort-direction-asc", None, GLib.Variant.new_boolean(not self._sort_descending)
        )
        self._menu_actions["sort-direction-desc"] = Gio.SimpleAction.new_stateful(
            "sort-direction-desc", None, GLib.Variant.new_boolean(self._sort_descending)
        )
        
        # Connect action handlers
        self._menu_actions["sort-by-name"].connect("activate", lambda *_: self._on_sort_by("name"))
        self._menu_actions["sort-by-size"].connect("activate", lambda *_: self._on_sort_by("size"))
        self._menu_actions["sort-by-modified"].connect("activate", lambda *_: self._on_sort_by("modified"))
        self._menu_actions["sort-by-type"].connect("activate", lambda *_: self._on_sort_by("type"))
        self._menu_actions["sort-direction-asc"].connect("activate", lambda *_: self._on_sort_direction(False))
        self._menu_actions["sort-direction-desc"].connect("activate", lambda *_: self._on_sort_direction(True))
        
        # View menu: Show Hidden Files, a check item (Ctrl+H toggles it too).
        show_hidden = Gio.SimpleAction.new_stateful(
            "show-hidden", None, GLib.Variant.new_boolean(bool(self._show_hidden))
        )
        show_hidden.connect(
            "change-state",
            lambda _action, value: self.set_show_hidden(bool(value.get_boolean())),
        )
        self._menu_actions["show-hidden"] = show_hidden

        # Search in Folder and Reload: on the toolbar too, until it is compact.
        search_action = Gio.SimpleAction.new("search", None)
        search_action.connect("activate", lambda *_a: self._shortcut_search())
        self._menu_actions["search"] = search_action
        reload_action = Gio.SimpleAction.new("reload", None)
        reload_action.connect("activate", lambda *_a: self._on_refresh_clicked(None))
        self._menu_actions["reload"] = reload_action

        two_panes = Gio.SimpleAction.new_stateful(
            "two-panes", None, GLib.Variant.new_boolean(True)
        )
        two_panes.connect("change-state", self._on_two_panes_changed)
        self._menu_actions["two-panes"] = two_panes

        # Add actions to action group
        for action in self._menu_actions.values():
            self._menu_action_group.add_action(action)

    def _on_sort_by(self, sort_key: str) -> None:
        """Handle sort by selection from menu."""
        if self._sort_key != sort_key:
            self._sort_key = sort_key
            self._refresh_sorted_entries(preserve_selection=True)
            self._sync_column_sort_indicator()

    def _on_sort_direction(self, descending: bool) -> None:
        """Handle sort direction selection from menu."""
        if self._sort_descending != descending:
            self._sort_descending = descending
            self._refresh_sorted_entries(preserve_selection=True)
            self._update_sort_direction_states()
            self._sync_column_sort_indicator()

    def _on_column_sorter_changed(self, sorter, *_args) -> None:
        """Keep Python sort in sync when the user clicks a column header."""
        if self._syncing_column_sort or not getattr(self, "_use_column_view", False):
            return
        get_column = getattr(sorter, "get_primary_sort_column", None)
        get_order = getattr(sorter, "get_primary_sort_order", None)
        if not callable(get_column) or not callable(get_order):
            return
        column = get_column()
        if column is None:
            return
        key = column.get_id() if hasattr(column, "get_id") else None
        if key not in ("name", "size", "modified"):
            return
        descending = get_order() == Gtk.SortType.DESCENDING
        if key == self._sort_key and descending == self._sort_descending:
            return
        self._sort_key = key
        self._sort_descending = descending
        self._refresh_sorted_entries(preserve_selection=True)
        self._update_sort_direction_states()

    def _sync_column_sort_indicator(self) -> None:
        """Mirror the current sort key/direction onto the ColumnView headers."""
        if not getattr(self, "_use_column_view", False):
            return
        view = getattr(self, "_list_view", None)
        columns = getattr(self, "_list_columns", None)
        if view is None or not columns or not hasattr(view, "sort_by_column"):
            return
        # Type has no column; its sort then shows no header arrow.
        column = columns.get(self._sort_key)
        direction = (
            Gtk.SortType.DESCENDING if self._sort_descending else Gtk.SortType.ASCENDING
        )
        self._syncing_column_sort = True
        try:
            # Clear first to avoid a double triangle
            # (https://gitlab.gnome.org/GNOME/gtk/-/issues/4696).
            view.sort_by_column(None, Gtk.SortType.ASCENDING)
            if column is not None:
                view.sort_by_column(column, direction)
        except Exception:
            logger.debug("Failed to sync column sort indicator", exc_info=True)
        finally:
            self._syncing_column_sort = False

    def _update_view_button_icon(self) -> None:
        """Show the destination layout on the view toggle (Nautilus-style)."""
        sync = getattr(self.toolbar, "_sync_view_toggle_appearance", None)
        if sync is not None:
            sync()

    def _update_sort_direction_states(self) -> None:
        """Update the radio button states for sort direction."""
        asc_action = self._menu_actions["sort-direction-asc"]
        desc_action = self._menu_actions["sort-direction-desc"]
        
        asc_action.set_state(GLib.Variant.new_boolean(not self._sort_descending))
        desc_action.set_state(GLib.Variant.new_boolean(self._sort_descending))

    def _create_menu_actions(self) -> None:
        def _add_action(name: str, callback: Callable[[], None]) -> None:
            if name not in self._menu_actions:
                action = Gio.SimpleAction.new(name, None)

                def _on_activate(_action: Gio.SimpleAction, _param: Optional[GLib.Variant]) -> None:
                    try:
                        logger.debug(f"_add_action: _on_activate called for action '{name}'")
                        callback()
                        logger.debug(f"_add_action: callback for '{name}' completed successfully")
                    except Exception as e:
                        logger.error(f"_add_action: Error in callback for '{name}': {e}", exc_info=True)

                action.connect("activate", _on_activate)
                self._menu_action_group.add_action(action)
                self._menu_actions[name] = action

        _add_action("open", self._on_menu_open)
        _add_action("copy_location", self._on_menu_copy_location)
        _add_action("select_all", self._on_menu_select_all)
        _add_action("download", self._on_menu_download)
        _add_action("upload", self._on_menu_upload)
        _add_action("copy_to_other", self._on_copy_to_other_clicked)
        _add_action("download_to_computer", self._on_menu_download_to_computer)
        _add_action("edit", self._on_menu_edit)
        _add_action("copy", lambda: self._emit_entry_operation("copy"))
        _add_action("cut", lambda: self._emit_entry_operation("cut"))
        _add_action("paste", self._emit_paste_operation)
        _add_action("rename", lambda: self._emit_entry_operation("rename"))
        _add_action("delete", lambda: self._emit_entry_operation("delete"))
        _add_action("new_folder", lambda: self.emit("request-operation", "mkdir", None))
        _add_action("new_file", lambda: self.emit("request-operation", "newfile", None))
        _add_action("properties", self._on_menu_properties)
        _add_action("open_terminal", self._on_menu_open_terminal)


    def _on_list_item_right_click(self, gesture: Gtk.GestureClick, n_press: int, x: float, y: float, cell) -> None:
        """Handle right-click on a list item: select it and show context menu."""
        position = cell.get_position()
        if position is not None and 0 <= position < len(self._entries):
            # Check if the clicked item is already selected
            is_selected = False
            if hasattr(self._selection_model, "is_selected"):
                try:
                    is_selected = self._selection_model.is_selected(position)
                except Exception:
                    is_selected = False
            
            # If the clicked item is not already selected, clear selection and select only this item
            # If it is already selected, preserve the current selection
            if not is_selected:
                self._selection_model.unselect_all()
                self._selection_model.select_item(position, False)
            else:
                # Ensure the clicked item is selected (should already be, but be safe)
                self._selection_model.select_item(position, False)
            self._selection_anchor = position
        
        # Show context menu at click position
        box = cell.get_child()
        if box:
            # Convert coordinates to the view widget's coordinate space
            view_widget = self._list_view
            widget_x, widget_y = box.translate_coordinates(view_widget, x, y)
            if widget_x is not None and widget_y is not None:
                self._show_context_menu(view_widget, widget_x, widget_y)
            else:
                # Fallback: use the box coordinates
                self._show_context_menu(box, x, y)

    def _on_grid_item_right_click(self, gesture: Gtk.GestureClick, n_press: int, x: float, y: float, list_item: Gtk.ListItem) -> None:
        """Handle right-click on a grid item: select it and show context menu."""
        position = list_item.get_position()
        if position is not None and 0 <= position < len(self._entries):
            # Check if the clicked item is already selected
            is_selected = False
            if hasattr(self._selection_model, "is_selected"):
                try:
                    is_selected = self._selection_model.is_selected(position)
                except Exception:
                    is_selected = False
            
            # If the clicked item is not already selected, clear selection and select only this item
            # If it is already selected, preserve the current selection
            if not is_selected:
                self._selection_model.unselect_all()
                self._selection_model.select_item(position, False)
            else:
                # Ensure the clicked item is selected (should already be, but be safe)
                self._selection_model.select_item(position, False)
            self._selection_anchor = position
        
        # Show context menu at click position
        button = list_item.get_child()
        if button:
            # Convert coordinates to the view widget's coordinate space
            view_widget = self._grid_view
            widget_x, widget_y = button.translate_coordinates(view_widget, x, y)
            if widget_x is not None and widget_y is not None:
                self._show_context_menu(view_widget, widget_x, widget_y)
            else:
                # Fallback: use the button coordinates
                self._show_context_menu(button, x, y)

    def _add_context_controller(self, widget: Gtk.Widget) -> None:
        gesture = Gtk.GestureClick()
        gesture.set_button(Gdk.BUTTON_SECONDARY)

        def _on_pressed(_gesture: Gtk.GestureClick, n_press: int, x: float, y: float) -> None:
            # On empty space, keep the selection (as Nautilus does) and show
            # the folder menu instead of the selection menu.
            background = self._is_click_on_empty_space(widget, x, y)
            self._show_context_menu(widget, x, y, background=background)

        gesture.connect("pressed", _on_pressed)
        widget.add_controller(gesture)

        long_press = Gtk.GestureLongPress()

        def _on_long_press(_gesture: Gtk.GestureLongPress, x: float, y: float) -> None:
            background = self._is_click_on_empty_space(widget, x, y)
            self._show_context_menu(widget, x, y, background=background)

        long_press.connect("pressed", _on_long_press)
        widget.add_controller(long_press)

        # GTK does not clear the selection on a background click; Nautilus
        # does for any button but the secondary one, unless Ctrl/Shift is held.
        background_click = Gtk.GestureClick()
        background_click.set_button(0)
        background_click.connect("pressed", self._on_view_background_pressed, widget)
        widget.add_controller(background_click)

    def _on_view_background_pressed(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
        widget: Gtk.Widget,
    ) -> None:
        if gesture.get_current_button() == Gdk.BUTTON_SECONDARY:
            return
        state = gesture.get_current_event_state()
        selection_mask = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        if is_macos():
            selection_mask |= getattr(Gdk.ModifierType, "META_MASK", 0)
        if state is not None and state & selection_mask:
            return
        if not self._is_click_on_empty_space(widget, x, y):
            return
        try:
            widget.grab_focus()
        except Exception:
            pass
        self._selection_model.unselect_all()
        self._selection_anchor = None
        self._pending_grid_collapse = None




    def _build_context_menu(self, selected_entries: List[FileEntry]) -> Gio.Menu:
        """The context menu model, laid out like Nautilus's.

        Labels only, grouped into sections; items activate the "pane."
        actions, and the accel attribute only displays the pane's own
        shortcut next to the item.
        """
        menu = Gio.Menu()

        def _section(*items: Optional[Gio.MenuItem]) -> None:
            section = Gio.Menu()
            for item in items:
                if item is not None:
                    section.append_item(item)
            if section.get_n_items():
                menu.append_section(None, section)

        def _item(label: str, action_name: str, accel: Optional[str] = None) -> Gio.MenuItem:
            item = Gio.MenuItem.new(label, f"pane.{action_name}")
            if accel:
                item.set_attribute_value("accel", GLib.Variant.new_string(accel))
            return item

        single = selected_entries[0] if len(selected_entries) == 1 else None
        paste = (
            _item(_("Paste"), "paste", "<Primary>v")
            if getattr(self, "_can_paste", False) else None
        )

        if not selected_entries:
            _section(
                _item(_("New Folder"), "new_folder", "<Shift><Primary>n"),
                _item(_("New File"), "new_file"),
            )
            _section(
                _item(_("Open in Terminal"), "open_terminal")
                if self._can_open_terminal() else None,
            )
            _section(
                paste,
                _item(_("Select All"), "select_all", "<Primary>a")
                if getattr(self, "_entries", None) else None,
            )
        else:
            # Open leads the menu for a single folder, as in Nautilus, and
            # for a single local file, which opens in the default application.
            _section(
                _item(_("Open"), "open")
                if single is not None and (opens_as_folder(single) or not self._is_remote) else None,
                _item(_("Edit"), "edit")
                if single is not None and not opens_as_folder(single)
                and _is_editable_as_text(single.name) else None,
                # Where the selection goes, as the arrow between the panes
                # says: "Upload to bastion", "Copy to /var/www".
                _item(self._transfer_text("download"), "download") if self._download_available()
                else _item(self._transfer_text("upload"), "upload") if self._upload_available()
                else _item(self._transfer_text("copy_to_other"), "copy_to_other")
                if self._copy_to_other_available() else None,
                _item(_("Save To…"), "download_to_computer")
                if self._download_to_computer_available() else None,
            )
            _section(
                _item(_("Cut"), "cut", "<Primary>x"),
                _item(_("Copy"), "copy", "<Primary>c"),
                paste,
            )
            # Rename is single-item only (no batch rename yet); Nautilus
            # hides it when the rename action is disabled for the selection.
            _section(
                _item(_("Rename…"), "rename", "F2") if single is not None else None,
                _item(_("Delete"), "delete", "<Primary>BackSpace" if is_macos() else "Delete"),
            )

        _section(_item(_("Copy Location"), "copy_location"))
        _section(_item(_("Properties…"), "properties", "<Primary>i"))
        return menu

    def _show_context_menu(
        self, widget: Gtk.Widget, x: float, y: float, *, background: bool = False
    ) -> None:
        if getattr(self, '_suppress_next_context_menu', False):
            self._suppress_next_context_menu = False
            return
        # Close the previous menu first, so this one owns the menu state.
        if self._menu_popover is not None:
            self._menu_popover.popdown()
        # Item gestures select the clicked item first; a background menu acts
        # on the current folder and leaves the selection untouched.
        self._menu_for_background = background
        self._update_menu_state()
        try:
            widget.grab_focus()
        except Exception:
            pass
        
        # Check if items are selected
        try:
            if background or not hasattr(self, '_entries') or not self._entries:
                selected_entries: List[FileEntry] = []
            else:
                selected_entries = self.get_selected_entries()
        except AttributeError:
            selected_entries = []
        # As Nautilus does, a fresh popover per menu avoids showing the old
        # model while the new one loads; it opens to the right of the
        # pointer, without an arrow, and autohides on a click elsewhere.
        popover = Gtk.PopoverMenu.new_from_model(
            self._build_context_menu(selected_entries)
        )
        popover.set_has_arrow(False)
        popover.set_halign(Gtk.Align.START)
        popover.connect("closed", self._on_menu_popover_closed)
        # Parent to the pane, not the list or grid, as Nautilus parents its
        # menu to the files view: inside the view's scrolled window GTK
        # caps the menu's height and the last items scroll out of sight.
        popover.set_parent(self)
        translated = widget.translate_coordinates(self, x, y)
        if translated is not None and translated[0] is not None:
            x, y = translated
        # One pixel past the pointer: rounded down, the menu could open under
        # it, with the first item already hovered, and on X11 it then closed
        # on the next click without running the item.
        rect = Gdk.Rectangle()
        rect.x = int(x) + 1
        rect.y = int(y) + 1
        rect.width = 1
        rect.height = 1
        popover.set_pointing_to(rect)
        self._menu_popover = popover
        popover.popup()

    def _on_menu_popover_closed(self, popover: Gtk.PopoverMenu) -> None:
        # "closed" fires before the clicked item's action runs, so the
        # cleanup waits until idle: the action still needs the background
        # flag, and an unparented popover no longer finds the "pane." actions.
        if self._menu_popover is popover:
            self._menu_popover = None
            # Nautilus hands focus back to the view when its menu closes.
            view = self._visible_view()
            if view is not None:
                view.grab_focus()

        def _cleanup() -> bool:
            # A newer menu may have opened meanwhile; it owns the flag.
            if self._menu_popover is None:
                self._menu_for_background = False
            if popover.get_parent() is not None:
                popover.unparent()
            return False

        GLib.idle_add(_cleanup)

    # CSS node names of the widgets GtkListView/GtkColumnView/GtkGridView wrap
    # each item (or header) in; anything else inside the view is background.
    _ITEM_CSS_NAMES = frozenset({"row", "cell", "child", "header"})

    def _is_click_on_empty_space(self, widget: Gtk.Widget, x: float, y: float) -> bool:
        """Check if the click is on empty space (not on an item)."""
        visible_child = self._stack.get_visible_child()
        if visible_child is None:
            return True

        view_widget = None
        if isinstance(visible_child, Gtk.ScrolledWindow):
            view_widget = visible_child.get_child()
        else:
            view_widget = visible_child

        if view_widget is None:
            return True

        try:
            widget_x, widget_y = widget.translate_coordinates(view_widget, x, y)
            if widget_x is None or widget_y is None:
                return True

            picked = view_widget.pick(widget_x, widget_y, Gtk.PickFlags.DEFAULT)
            if picked is None:
                return True

            if view_widget not in (self._list_view, self._grid_view):
                return True

            current = picked
            while current is not None and current != view_widget:
                if hasattr(current, "drag_position") or hasattr(current, "_pane_entry"):
                    return False
                if current.get_css_name() in self._ITEM_CSS_NAMES:
                    return False
                current = current.get_parent()
            return True
        except Exception as e:
            # Unknown target: treat it as an item so a click never wipes the
            # selection by accident.
            logger.debug(f"Error checking if click is on empty space: {e}")
            return False

    def _get_selected_indices(self) -> List[int]:
        indices: List[int] = []
        total = len(self._entries)
        if hasattr(self._selection_model, "is_selected"):
            for index in range(total):
                try:
                    if self._selection_model.is_selected(index):
                        indices.append(index)
                except AttributeError:
                    break
        else:
            getter = getattr(self._selection_model, "get_selected", None)
            if callable(getter):
                try:
                    selected_index = getter()
                except Exception:
                    selected_index = None
                if isinstance(selected_index, int) and 0 <= selected_index < total:
                    indices.append(selected_index)
        return indices

    def _get_primary_selection_index(self) -> Optional[int]:
        indices = self._get_selected_indices()
        return indices[0] if indices else None

    def get_selected_entries(self) -> List[FileEntry]:
        return [self._entries[index] for index in self._get_selected_indices()]

    def get_selected_count(self) -> int:
        """How many entries are selected, without walking the whole listing."""

        return int(self._selection_model.get_selection().get_size())


    def _update_menu_state(self) -> None:
        selected_entries = self.get_selected_entries()
        selection_count = len(selected_entries)
        has_selection = selection_count > 0
        single_selection = selection_count == 1

        def _set_enabled(name: str, enabled: bool) -> None:
            action = self._menu_actions.get(name)
            if action is not None:
                action.set_enabled(enabled)

        def _set_button(name: str, enabled: bool) -> None:
            button = self._action_buttons.get(name)
            if button is not None:
                button.set_sensitive(enabled)


        # For context menu, actions are always enabled since menu items are shown/hidden dynamically
        can_paste = bool(getattr(self, "_can_paste", False))

        can_download = self._download_available()
        _set_enabled("download", can_download and has_selection)
        can_copy_to_other = self._copy_to_other_available()
        _set_enabled("copy_to_other", can_copy_to_other and has_selection)
        _set_enabled(
            "download_to_computer",
            self._download_to_computer_available() and has_selection,
        )
        _set_enabled("upload", (not self._is_remote) and has_selection)
        _set_enabled("copy", has_selection)
        _set_enabled("cut", has_selection)
        _set_enabled("paste", can_paste)
        # Edit is enabled for a single text or unknown-type file
        can_edit = (
            single_selection
            and not opens_as_folder(selected_entries[0])
            and _is_editable_as_text(selected_entries[0].name)
        )
        
        _set_enabled("edit", can_edit)
        _set_enabled("rename", single_selection)
        _set_enabled("delete", has_selection)
        # Properties works for the current folder, a single item, or a multi
        # selection (Nautilus-style aggregated dialog).
        _set_enabled("properties", True)
        # new_folder is available in context menu only now

        # The bottom bar has two faces. Nothing selected: what the folder
        # holds, Paste (when the clipboard has files) and New Folder. A
        # selection: how much is selected, where it can go, and what can be
        # done to it. The terminal button stays in both.
        _set_button("copy", has_selection)
        _set_button("cut", has_selection)
        _set_button("paste", can_paste)
        _set_button("rename", single_selection)
        _set_button("edit", can_edit)
        _set_button("delete", has_selection)

        def _show(name: str, visible: bool) -> None:
            button = self._action_buttons.get(name)
            if button is not None:
                button.set_visible(bool(visible))

        _show("copy", has_selection)
        _show("cut", has_selection)
        _show("rename", single_selection)
        _show("edit", can_edit)
        _show("delete", has_selection)
        _show("clear_selection", has_selection)
        _show("paste", (not has_selection) and can_paste)
        _show("new_folder", not has_selection)

        status = getattr(self, "_status_label", None)
        selection = getattr(self, "_selection_label", None)
        if status is not None and selection is not None:
            status.set_visible(not has_selection)
            selection.set_visible(has_selection)
            if has_selection:
                selection.set_text(selection_summary(selected_entries))
        self._sync_transfer_arrows()

    def _emit_entry_operation(self, action: str) -> None:
        entries = self.get_selected_entries()
        if not entries:
            self.show_toast(_("Select at least one item first"))
            return
        if action == "rename" and len(entries) != 1:
            self.show_toast(_("Select a single item to rename"))
            return
        payload = {"entries": entries, "directory": self._current_path}
        self.emit("request-operation", action, payload)

    def _emit_paste_operation(self, *, force_move: bool = False) -> None:
        payload = {"directory": self._current_path}
        if force_move:
            payload["force_move"] = True
        self.emit("request-operation", "paste", payload)

    def _shortcut_operation(self, action: str, *, force_move: bool = False) -> bool:
        if action in {"copy", "cut", "rename", "delete"}:
            self._emit_entry_operation(action)
            return True
        if action == "paste":
            self._emit_paste_operation(force_move=force_move)
            return True
        return False

    def set_can_paste(self, can_paste: bool) -> None:
        current = bool(getattr(self, "_can_paste", False))
        if current == can_paste:
            return
        self._can_paste = can_paste
        self._update_menu_state()

    def set_show_hidden(self, show_hidden: bool, *, preserve_selection: bool = True) -> None:
        """Update the hidden file visibility state and refresh entries."""

        self._sync_show_hidden_action(show_hidden)
        if self._show_hidden == show_hidden:
            return

        self._show_hidden = show_hidden
        self._apply_entry_filter(preserve_selection=preserve_selection)

    def _sync_show_hidden_action(self, show_hidden: bool) -> None:
        """Keep the view menu's Show Hidden Files check in step."""
        action = getattr(self, "_menu_actions", {}).get("show-hidden")
        if action is None:
            return
        state = action.get_state()
        if state is None or state.get_boolean() != bool(show_hidden):
            action.set_state(GLib.Variant.new_boolean(bool(show_hidden)))

    def _on_menu_open(self) -> None:
        selected = self._get_selected_indices()
        if len(selected) == 1:
            self._navigate_to_entry(selected[0])

    def _selection_locations(self) -> List[str]:
        """Full paths of the selected items, or of the folder if none."""
        base = self._current_path or "/"
        join = posixpath.join if self._is_remote else os.path.join
        if getattr(self, "_menu_for_background", False):
            entries: List[FileEntry] = []
        else:
            entries = self.get_selected_entries()
        if not entries:
            return [base]
        return [join(base, entry.name) for entry in entries]

    def _on_menu_copy_location(self) -> None:
        text = "\n".join(safe_display_text(path) for path in self._selection_locations())
        try:
            self.get_clipboard().set(text)
        except Exception as exc:
            logger.debug("Failed to copy location: %s", exc)
            return
        self.show_toast(_("Location copied"))

    def set_terminal_toggle_visible(self, visible: bool) -> None:
        button = getattr(self, "_terminal_button", None)
        if button is not None:
            button.set_visible(visible)

    def set_terminal_toggle_active(self, active: bool) -> None:
        """Reflect whether this pane's terminal is open, without toggling it."""
        button = getattr(self, "_terminal_button", None)
        if button is None:
            return
        button.set_tooltip_text(_("Hide Terminal") if active else _("Show Terminal"))
        if button.get_active() == active:
            return
        button.handler_block(self._terminal_toggle_handler)
        try:
            button.set_active(active)
        finally:
            button.handler_unblock(self._terminal_toggle_handler)

    def _on_terminal_toggled(self, button: Gtk.ToggleButton) -> None:
        self.emit(
            "request-operation", "toggle-terminal",
            {"active": button.get_active(), "path": self._current_path or "/"},
        )

    def _can_open_terminal(self) -> bool:
        window = self._get_file_manager_window()
        can_open = getattr(window, "can_open_terminal", None)
        return bool(callable(can_open) and can_open())

    def _on_menu_open_terminal(self) -> None:
        self.emit(
            "request-operation", "open-terminal",
            {"path": self._current_path or "/"},
        )

    def _on_menu_select_all(self) -> None:
        self._selection_model.select_all()

    def _download_available(self) -> bool:
        """Download needs this computer in the other pane."""
        if not self._is_remote:
            return False
        try:
            window = self._get_file_manager_window()
        except Exception:
            window = None
        local_pane = getattr(window, "_local_pane", None)
        if callable(local_pane):
            return local_pane() is not None
        return True

    def _download_to_computer_available(self) -> bool:
        """Save To… asks for a folder on this computer, so every server
        pane offers it, whatever the other pane shows (#1431)."""
        return bool(self._is_remote)

    def _copy_to_other_available(self) -> bool:
        """Copy to Other Pane: this pane and the other both show a server."""
        if not self._is_remote:
            return False
        try:
            window = self._get_file_manager_window()
        except Exception:
            window = None
        local_pane = getattr(window, "_local_pane", None)
        if not callable(local_pane) or local_pane() is not None:
            return False
        partner = getattr(self, "_partner_pane", None)
        return partner is not None and bool(getattr(partner, "_is_remote", False))

    def _on_copy_to_other_clicked(self) -> None:
        """Copy the selection into the folder the other pane shows, from one
        server to the other (or within one, when both panes show it)."""
        entries = self.get_selected_entries()
        if not entries:
            self.show_toast(_("Select items to copy first"))
            return
        if not self._copy_to_other_available():
            return
        window = self._get_file_manager_window()
        partner = self._partner_pane
        destination = getattr(partner, "_current_path", "") or "/"
        window._perform_pane_to_pane_remote_operation(
            entries,
            self._current_path or "/",
            destination,
            False,
            source_pane=self,
            destination_pane=partner,
        )

    def set_remote(self, is_remote: bool) -> None:
        """Switch what this pane browses: a server, or this computer.

        The file manager does this when the left pane's location changes; the
        listing itself follows from the next load.
        """
        is_remote = bool(is_remote)
        if is_remote == self._is_remote:
            return
        self._is_remote = is_remote
        access = getattr(self, "_request_access_button", None)
        if access is not None:
            if is_remote:
                self._request_access_was_visible = access.get_visible()
                access.set_visible(False)
            else:
                access.set_visible(getattr(self, "_request_access_was_visible", True))
        self._entries = []
        self._current_path = "/"
        self._sync_access_column()
        self.refresh_transfer_actions()

    def refresh_transfer_actions(self) -> None:
        """Offer the transfers the two panes allow: Upload from this
        computer, Download to it, or a copy between servers. Which one shows
        (and only with a selection) is settled in _update_menu_state."""
        update = getattr(self, "_update_menu_state", None)
        if callable(update):
            try:
                update()
            except Exception:
                logger.debug("Could not refresh pane actions", exc_info=True)

    def _upload_available(self) -> bool:
        """Upload needs this computer here and a server in the other pane."""
        if self._is_remote:
            return False
        partner = getattr(self, "_partner_pane", None)
        if partner is None:
            return True
        return bool(getattr(partner, "_is_remote", True))

    def _partner_location_name(self) -> str:
        partner = getattr(self, "_partner_pane", None)
        try:
            window = self._get_file_manager_window()
        except Exception:
            window = None
        describe = getattr(window, "pane_location", None)
        if partner is None or not callable(describe):
            return ""
        try:
            return describe(partner)[1] or ""
        except Exception:
            return ""

    def _partner_shares_host(self) -> bool:
        partner = getattr(self, "_partner_pane", None)
        try:
            window = self._get_file_manager_window()
            key_of = getattr(window, "pane_location_key", None)
            return bool(callable(key_of) and partner is not None and key_of(self) == key_of(partner))
        except Exception:
            return False

    def _transfer_text(self, kind: str) -> str:
        """Where the selection goes: "Upload to bastion", "Download to This
        Computer", "Copy to web-01", or the other pane's folder in full
        ("Copy to /var/www") when both panes show one server."""
        target = self._partner_location_name()
        partner = getattr(self, "_partner_pane", None)
        if kind == "upload":
            return _("Upload to {target}").format(target=target) if target else _("Upload")
        if kind == "download":
            return _("Download to {target}").format(target=target) if target else _("Download")
        if self._partner_shares_host() and partner is not None:
            folder = getattr(partner, "_current_path", "") or "/"
            return _("Copy to {target}").format(target=folder)
        return _("Copy to {target}").format(target=target) if target else _("Copy to Other Pane")

    def transfer_action(self) -> Optional[Tuple[str, Callable[[], None]]]:
        """``(description, start)`` for sending the selection to the other
        pane, or None when there is nothing to send or nowhere to send it.
        The arrow between the panes uses it; the description is its tooltip."""
        if not self.get_selected_entries():
            return None
        if self._upload_available():
            return self._transfer_text("upload"), lambda: self._on_upload_clicked(None)
        if self._download_available():
            return self._transfer_text("download"), lambda: self._on_download_clicked(None)
        if self._copy_to_other_available():
            partner = getattr(self, "_partner_pane", None)
            if self._partner_shares_host() and _same_path(
                getattr(partner, "_current_path", None), self._current_path
            ):
                return None  # both panes show this folder: nowhere to send it
            return self._transfer_text("copy_to_other"), self._on_copy_to_other_clicked
        return None

    def _sync_transfer_arrows(self) -> None:
        try:
            window = self._get_file_manager_window()
        except Exception:
            window = None
        sync = getattr(window, "sync_transfer_arrows", None)
        if callable(sync):
            try:
                sync()
            except Exception:
                logger.debug("Transfer arrows sync failed", exc_info=True)

    def _clear_selection(self) -> None:
        try:
            self._selection_model.unselect_all()
        except Exception:
            logger.debug("Could not clear the selection", exc_info=True)

    def _update_status_text(self) -> None:
        """The idle bar's text: how many items, and free space on this
        computer or who is connected on a server."""
        label = getattr(self, "_status_label", None)
        if label is None:
            return
        count = len(getattr(self, "_entries", []) or [])
        text = ngettext("{count} item", "{count} items", count).format(count=count)
        if self._is_remote:
            identity = None
            try:
                window = self._get_file_manager_window()
                identity_of = getattr(window, "pane_connection_identity", None)
                identity = identity_of(self) if callable(identity_of) else None
            except Exception:
                identity = None
            if identity and "@" in identity:
                text += " · " + _("connected as {identity}").format(identity=identity)
            elif identity:
                text += " · " + _("connected to {host}").format(host=identity)
        elif self._current_path:
            try:
                import shutil
                free = shutil.disk_usage(self._current_path).free
                text += " · " + _("{size} free").format(size=self._format_size(free))
            except Exception:
                pass
        label.set_text(text)

    # -- favorites and recent folders --------------------------------------

    def location_key(self) -> Optional[str]:
        """The key this pane's favorites are kept under, or None while the
        pane is not in a file manager."""
        try:
            window = self._get_file_manager_window()
        except Exception:
            return None
        key_of = getattr(window, "pane_location_key", None)
        if not callable(key_of):
            return None
        try:
            return key_of(self)
        except Exception:
            return None

    def _location_book(self):
        book = self.__dict__.get("_locations")
        if book is None:
            from .locations import LocationBook
            window = None
            try:
                window = self._get_file_manager_window()
            except Exception:
                pass
            book = LocationBook(getattr(window, "config", None))
            self._locations = book
        return book

    def _shown_local_path(self, path: str) -> str:
        """The folder as the person knows it: under Flatpak a granted
        folder's real path instead of its ``/run/user/<uid>/doc/<id>`` mount.

        The path bar, its star and its favorite and recent folders all use
        this form; opening one maps it back to the grant (#1376).
        """
        if self._is_remote or not path or not _portal_grant_root(path):
            return path
        cache = self.__dict__.setdefault("_shown_path_cache", {})
        if path not in cache:
            try:
                cache[path] = _portal_path_to_host(path) or path
            except Exception:
                logger.debug("Could not resolve a portal path", exc_info=True)
                cache[path] = path
        return cache[path]

    def _location_suggestions(self, typed: str):
        key = self.location_key()
        if not key:
            return []
        from .locations import FAVORITE
        current = self._shown_local_path(self._current_path)
        out = []
        seen = set()
        for kind, path in self._location_book().suggestions(
            key,
            typed,
            current=current,
            home=None if self._is_remote else os.path.expanduser("~"),
        ):
            # Older entries were saved as portal mounts: show their real path,
            # once, and not as recent when it is a favorite or the folder shown.
            shown = self._shown_local_path(path)
            if shown in seen or (kind != FAVORITE and shown == current):
                continue
            seen.add(shown)
            out.append((kind, shown, kind == FAVORITE))
        return out

    def _sync_favorite_star(self) -> None:
        bar = getattr(self.toolbar, "path_bar", None)
        if bar is None:
            return
        key = self.location_key()
        if not key:
            bar.set_favorite(False, available=False)
            return
        current = self._current_path or "/"
        book = self._location_book()
        bar.set_favorite(
            book.is_favorite(key, self._shown_local_path(current))
            or book.is_favorite(key, current)
        )

    def _on_favorite_toggled(self) -> None:
        key = self.location_key()
        if not key:
            return
        current = self._current_path or "/"
        shown = self._shown_local_path(current)
        book = self._location_book()
        if shown != current and book.is_favorite(key, current):
            # Starred in 6.6.4 under its portal mount: unstar that entry.
            book.set_favorite(key, current, False)
        else:
            book.toggle_favorite(key, shown)
        self._sync_favorite_star()

    def _set_favorite(self, path: str, favorite: bool) -> None:
        key = self.location_key()
        if not key:
            return
        book = self._location_book()
        book.set_favorite(key, path, favorite)
        if not favorite:
            # The list shows portal-mount favorites by their real path.
            for stored in book.favorites(key):
                if stored != path and self._shown_local_path(stored) == path:
                    book.set_favorite(key, stored, False)
        self._sync_favorite_star()

    def _remember_recent(self, path: str) -> None:
        """Note a visit. It is written a moment later, with any visits made
        meanwhile, so walking through folders does not write the settings
        file at each step."""
        key = self.location_key()
        if not (key and path):
            return
        try:
            book = self._location_book()
            book.add_recent(key, self._shown_local_path(path), defer=True)
        except Exception:
            logger.debug("Could not remember a recent folder", exc_info=True)
            return
        if book.has_pending() and not self.__dict__.get("_recent_flush_id"):
            self._recent_flush_id = GLib.timeout_add_seconds(
                _RECENT_FLUSH_SECONDS, self._flush_recent_timeout
            )

    def _flush_recent_timeout(self) -> bool:
        self._recent_flush_id = 0
        self._flush_recent()
        return False

    def _flush_recent(self, *_args) -> None:
        source = self.__dict__.get("_recent_flush_id")
        if source:
            GLib.source_remove(source)
            self._recent_flush_id = 0
        book = self.__dict__.get("_locations")
        if book is None:
            return
        try:
            book.flush()
        except Exception:
            logger.debug("Could not save recent folders", exc_info=True)

    # -- one or two panes --------------------------------------------------

    def _on_two_panes_changed(self, action, value) -> None:
        two = bool(value.get_boolean())
        action.set_state(value)
        try:
            window = self._get_file_manager_window()
        except Exception:
            window = None
        setter = getattr(window, "set_single_pane", None)
        if callable(setter):
            setter(not two)

    def sync_two_panes(self, two: bool) -> None:
        action = getattr(self, "_menu_actions", {}).get("two-panes")
        if action is not None:
            action.set_state(GLib.Variant.new_boolean(bool(two)))

    def _on_menu_download(self) -> None:
        if not self._download_available():
            return
        entries = self.get_selected_entries()
        if not entries:
            self.show_toast(_("Select items to download first"))
            return
        self._on_download_clicked(None)

    def _on_menu_download_to_computer(self) -> None:
        """Ask for a folder on this computer and download the selection there."""
        if not self._download_to_computer_available():
            return
        entries = self.get_selected_entries()
        if not entries:
            self.show_toast(_("Select items to download first"))
            return
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Save To"))
        downloads = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
        if downloads and os.path.isdir(downloads):
            dialog.set_initial_folder(Gio.File.new_for_path(downloads))

        def _picked(dlg, result) -> None:
            try:
                folder = dlg.select_folder_finish(result)
            except GLib.Error:
                return  # cancelled
            path = folder.get_path() if folder is not None else None
            if not path or not os.path.isdir(path):
                self.show_toast(_("Local destination is not accessible"))
                return
            self._emit_download(entries, path)

        root = self.get_root()
        dialog.select_folder(root if isinstance(root, Gtk.Window) else None, None, _picked)

    def _on_menu_upload(self) -> None:
        if self._is_remote:
            return
        entries = self.get_selected_entries()
        if not entries:
            self.show_toast(_("Select items to upload first"))
            return
        self._on_upload_clicked(None)


    def get_selected_entry(self) -> Optional[FileEntry]:
        selected_entries = self.get_selected_entries()
        if not selected_entries:
            return None
        return selected_entries[0]

    def set_file_manager_window(self, window: "FileManagerWindow") -> None:
        """Associate this pane with its owning file manager window."""

        self._window = window

    def _get_file_manager_window(self) -> Optional["FileManagerWindow"]:
        """Return the controlling FileManagerWindow if available."""

        window = getattr(self, "_window", None)
        if window is not None:
            return window

        root = self.get_root()
        if isinstance(root, _file_manager_window_cls()):
            self._window = root
            return root

        # When embedded as a tab, traverse up the widget tree to find FileManagerWindow
        parent = self.get_parent()
        while parent is not None:
            if isinstance(parent, _file_manager_window_cls()):
                self._window = parent
                return parent
            parent = parent.get_parent()

        return None

    def _on_upload_clicked(self, _button: Gtk.Button) -> None:
        window = self._get_file_manager_window()
        if not isinstance(window, _file_manager_window_cls()):
            self.show_toast(_("File manager is not available"))
            return

        local_pane = window._local_pane()
        if not isinstance(local_pane, FilePane):
            self.show_toast(_("Local pane is unavailable"))
            return

        destination_pane: Optional[FilePane]
        if self._is_remote:
            destination_pane = self
        else:
            destination_pane = getattr(window, "_right_pane", None)
            if not isinstance(destination_pane, FilePane) or not destination_pane._is_remote:
                destination_pane = None

        if destination_pane is None:
            self.show_toast(_("Remote pane is unavailable"))
            return

        entries = local_pane.get_selected_entries()
        if not entries:
            self.show_toast(_("Select items in the local pane to upload"))
            return

        # Use the actual current path instead of the display path from path entry
        # This handles Flatpak portal paths correctly
        base_dir = getattr(local_pane, '_current_path', None)
        if not base_dir:
            # Fallback to normalized path entry text for non-portal paths
            base_dir = window._normalize_local_path(local_pane.toolbar.path_entry.get_text())
        source_paths = [pathlib.Path(os.path.join(base_dir, entry.name)) for entry in entries]

        destination = window._pane_directory_text(destination_pane) or "/"
        payload = {"paths": source_paths, "destination": destination}
        self.emit("request-operation", "upload", payload)
        if len(entries) == 1:
            self.show_toast(_("Uploading {name}…").format(name=entries[0].name), informational=True)
        else:
            self.show_toast(ngettext(
                "Uploading {count} item…", "Uploading {count} items…", len(entries)
            ).format(count=len(entries)))


    def _on_download_clicked(self, _button: Gtk.Button) -> None:
        entries = self.get_selected_entries()
        if not entries:
            self.show_toast(_("Select items to download"))
            return

        window = self._get_file_manager_window()
        if not isinstance(window, _file_manager_window_cls()):
            self.show_toast(_("File manager is not available"))
            return

        local_pane = window._local_pane()
        if local_pane is None:
            self.show_toast(_("Local pane is unavailable"))
            return

        # Use the actual current path instead of the display path from path entry
        # This handles Flatpak portal paths correctly
        destination_root = getattr(local_pane, '_current_path', None)
        if not destination_root:
            # Fallback to normalized path entry text for non-portal paths
            destination_root = window._normalize_local_path(local_pane.toolbar.path_entry.get_text())
        
        if not os.path.isdir(destination_root):
            self.show_toast(_("Local destination is not accessible"))
            return
        self._emit_download(entries, destination_root)

    def _emit_download(self, entries: List[FileEntry], destination_root: str) -> None:
        """Download *entries* from this pane's folder into *destination_root*."""
        payload = {
            "entries": entries,
            "directory": self._current_path,
            "destination": pathlib.Path(destination_root),
        }
        self.emit("request-operation", "download", payload)
        if len(entries) == 1:
            self.show_toast(_("Downloading {name}…").format(name=entries[0].name), informational=True)
        else:
            self.show_toast(ngettext(
                "Downloading {count} item…", "Downloading {count} items…", len(entries)
            ).format(count=len(entries)))

    def _on_request_access_clicked(self) -> None:
        """Handle Request Access button click in Flatpak environment."""
        # Create a confirmation dialog
        window = self.get_root()
        dialog = Adw.MessageDialog.new(
            window,
            _("Request Folder Access"),
            _("You are using the app in a sandbox. Please grant access to your home folder to use the File Manager.")
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("ok", _("OK"))
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("ok")
        dialog.set_close_response("cancel")
        
        def on_response(dialog, response):
            if response == "ok":
                self._show_folder_picker()
        
        dialog.connect("response", on_response)
        dialog.present()

    def _hide_request_access_button(self) -> None:
        """Hide the Request Access button after access has been granted.
        In Flatpak, always keep the button visible as requested."""
        if hasattr(self, '_request_access_button') and self._request_access_button:
            # Don't hide the button in Flatpak - always keep it visible
            if not is_flatpak():
                self._request_access_button.set_visible(False)
                logger.debug("Hid Request Access button after granting access")
            else:
                logger.debug("Keeping Request Access button visible in Flatpak")

    def _show_folder_picker(self) -> None:
        """Show a portal-aware folder picker for Flatpak with persistent access."""
        dlg = Gtk.FileChooserNative(
            title=_("Select Folder to Grant Access"),
            action=Gtk.FileChooserAction.SELECT_FOLDER,
            transient_for=self.get_root(),
            modal=True,
        )
        
        def _resp(_dlg, resp):
            if resp == Gtk.ResponseType.ACCEPT:
                gfile = dlg.get_file()
                if gfile:
                    try:
                        path = gfile.get_path()
                        logger.debug(f"FileChooserNative returned path: {path}")
                        
                        # Grant persistent access via Document portal
                        doc_id = _grant_persistent_access(gfile)
                        if doc_id:
                            _save_doc(path, doc_id)
                            logger.info(f"Persisted access to {path} (ID={doc_id})")
                        else:
                            logger.warning(f"Could not grant persistent access to: {path}")
                        
                        # Switch to it immediately
                        self.toolbar.path_entry.set_text(path)
                        self.toolbar.path_entry.emit("activate")
                        self.show_toast(_("Access granted to: {path}").format(path=_pretty_path_for_display(path)), informational=True)
                        
                        # Hide the Request Access button since access is now granted
                        self._hide_request_access_button()
                    except Exception as e:
                        logger.warning(f"Failed to persist folder access: {e}")
                        # Still navigate to folder even if persistence fails
                        path = gfile.get_path()
                        if path:
                            self.toolbar.path_entry.set_text(path)
                            self.toolbar.path_entry.emit("activate")
                            self.show_toast(_("Access granted to: {path}").format(path=_pretty_path_for_display(path)), informational=True)
                            # Hide the Request Access button since access is now granted
                            self._hide_request_access_button()
            dlg.destroy()
        
        dlg.connect("response", _resp)
        dlg.show()

    def restore_persisted_folder(self) -> None:
        """Restore access to a previously granted folder on app launch (Flatpak only)."""
        if not is_flatpak():
            return
            
        logger.debug("Attempting to restore persisted folder...")
        portal_result = _load_first_doc_path()
        if portal_result:
            portal_path, doc_id, entry = portal_result
            logger.debug(f"Found persisted path: {portal_path} (doc_id={doc_id})")
            try:
                # Directly trigger the path change instead of relying on path entry activation
                self.emit("path-changed", portal_path)
                logger.info(f"Restored access to folder: {portal_path}")
            except Exception as e:
                logger.warning(f"Failed to restore folder access: {e}")
        else:
            logger.debug("No persisted path found")

    def _set_current_pathbar_text(self, path: str) -> None:
        """Set the path bar text with human-friendly display formatting."""
        # Remote paths are the server's POSIX paths: GLib's local display form
        # would turn /home/u into \home\u on Windows.
        shown = path if self._is_remote else _pretty_path_for_display(path)
        display_path = safe_display_text(shown)
        self.toolbar.path_entry.set_text(display_path)
        bar = getattr(self.toolbar, "path_bar", None)
        if bar is not None and hasattr(bar, "set_path"):
            try:
                local_windows = (not self._is_remote) and os.name == "nt"
                bar.set_path(
                    safe_display_text(self._shown_local_path(path)),
                    separator="\\" if local_windows else "/",
                    home=None if self._is_remote else os.path.expanduser("~"),
                )
                self._sync_favorite_star()
            except Exception:
                logger.debug("Could not update the path bar", exc_info=True)

    @staticmethod
    def _dialog_dismissed(error: GLib.Error) -> bool:
        dialog_error = getattr(Gtk, "DialogError", None)
        if dialog_error is not None and error.matches(dialog_error, dialog_error.DISMISSED):
            return True
        return error.matches(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED)

    def _build_properties_details(self, entry: FileEntry, is_current_directory: bool = False) -> Dict[str, str]:
        base_path = self._current_path or "/"
        if is_current_directory:
            # For current directory, use the base path as location
            location = base_path
        else:
            location = _paths_for(self._is_remote).join(base_path, entry.name)

        entry_type = _("Folder") if opens_as_folder(entry) else _("File")
        if opens_as_folder(entry):
            size_text = "—"
        else:
            size_text = self._format_size(entry.size)

        try:
            modified_dt = datetime.fromtimestamp(entry.modified)
            modified_text = modified_dt.strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError, TypeError):
            modified_text = _("Unknown")

        return {
            "name": safe_display_text(entry.name),
            "type": entry_type,
            "size": size_text,
            "modified": modified_text,
            "location": safe_display_text(location),
        }

    def _on_menu_edit(self) -> None:
        """Handle Edit menu action - open file in editor."""
        entry = self.get_selected_entry()
        if entry is None:
            self.show_toast(_("No file selected"))
            return
        
        if opens_as_folder(entry):
            self.show_toast(_("Cannot edit directories"))
            return
        
        # Get file manager window
        window = self._get_file_manager_window()
        if window is None or not isinstance(window, _file_manager_window_cls()):
            self.show_toast(_("Cannot edit file - window not available"))
            return
        
        if self._is_remote:
            # Remote file editing
            manager_for = getattr(window, "_manager_for", None)
            sftp_manager = (
                manager_for(self) if callable(manager_for)
                else getattr(window, '_manager', None)
            )
            if sftp_manager is None:
                self.show_toast(_("Cannot edit file - connection not available"))
                return
            
            # Build remote path
            file_path = posixpath.join(self._current_path or "/", entry.name)
            
            # Prefer the typed daemon read/replace provider (revision-safe) when
            # the daemon SFTP service is ready; otherwise the editor's existing
            # download/upload path keeps its current behavior.
            daemon_file_service = None
            make_service = getattr(sftp_manager, "make_file_editor_service", None)
            if make_service is not None:
                try:
                    daemon_file_service = make_service(file_path)
                except Exception:
                    logger.debug("Could not build daemon file editor service", exc_info=True)
            
            # Create editor window for remote file
            try:
                editor = RemoteFileEditorWindow(
                    parent=window,
                    file_path=file_path,
                    file_name=entry.name,
                    is_local=False,
                    sftp_manager=sftp_manager,
                    daemon_file_service=daemon_file_service,
                    file_manager_window=window,
                    on_saved=lambda: window._force_refresh_pane(self),
                )
                editor.present()
            except Exception as e:
                logger.error(f"Failed to open editor: {e}", exc_info=True)
                self.show_toast(_("Failed to open editor: {error}").format(error=e))
        else:
            # Local file editing
            file_path = os.path.join(self._current_path or os.path.expanduser("~"), entry.name)
            file_path = os.path.abspath(os.path.expanduser(file_path))
            
            # Create editor window for local file
            try:
                editor = RemoteFileEditorWindow(
                    parent=window,
                    file_path=file_path,
                    file_name=entry.name,
                    is_local=True,
                    sftp_manager=None,
                    file_manager_window=window,
                )
                editor.present()
            except Exception as e:
                logger.error(f"Failed to open editor: {e}", exc_info=True)
                self.show_toast(_("Failed to open editor: {error}").format(error=e))

    def _on_menu_properties(self) -> None:
        if getattr(self, "_menu_for_background", False):
            entries: List[FileEntry] = []
        else:
            entries = self.get_selected_entries()
        if not entries:
            # No item selected - show properties for current directory
            current_path = self._current_path or "/"
            logger.debug(f"_on_menu_properties: No selection, showing properties for current directory: {current_path}")
            
            # Get directory name and parent path
            # PropertiesDialog expects entry.name and current_path where entry is located
            if current_path == "/":
                # Special case for root directory
                dir_name = "/"
                parent_path = "/"
            else:
                # Normalize path (remove trailing slash)
                normalized_path = current_path.rstrip("/")
                dir_name = _paths_for(self._is_remote).basename(normalized_path) or normalized_path
                parent_path = _paths_for(self._is_remote).dirname(normalized_path) or "/"
                # If parent_path is empty after dirname, use "/"
                if not parent_path:
                    parent_path = "/"
            
            logger.debug(f"_on_menu_properties: dir_name={dir_name}, parent_path={parent_path}, is_remote={self._is_remote}")
            
            # Create a FileEntry for the current directory
            try:
                if self._is_remote:
                    # For remote, create a basic entry with item count
                    if hasattr(self, '_entries') and self._entries is not None:
                        item_count = len(self._entries)
                    else:
                        item_count = None
                    logger.debug(f"_on_menu_properties: Creating remote directory entry with item_count={item_count}")
                    entry = FileEntry(
                        name=dir_name,
                        is_dir=True,
                        size=0,
                        modified=0.0,
                        item_count=item_count
                    )
                else:
                    # For local, get actual directory stats
                    if os.path.isdir(current_path):
                        stat_info = os.stat(current_path)
                        # Count items in directory
                        try:
                            item_count = len(list(os.scandir(current_path)))
                        except Exception:
                            item_count = None
                        
                        entry = FileEntry(
                            name=dir_name,
                            is_dir=True,
                            size=0,  # Directories don't have a meaningful size
                            modified=stat_info.st_mtime,
                            item_count=item_count
                        )
                        logger.debug(f"_on_menu_properties: Created local directory entry with modified={stat_info.st_mtime}, item_count={item_count}")
                    else:
                        logger.warning(f"_on_menu_properties: Current directory is not accessible: {current_path}")
                        self.show_toast(_("Current directory is not accessible"))
                        return
            except Exception as e:
                logger.error(f"Error creating directory entry for properties: {e}", exc_info=True)
                self.show_toast(_("Unable to get directory properties"))
                return
            
            # Mark that this is the current directory
            # Use parent path for PropertiesDialog so it can construct the full path correctly
            is_current_dir = True
            properties_path = parent_path
            entries = [entry]
            logger.debug(f"_on_menu_properties: Using properties_path={properties_path} for current directory")
        else:
            is_current_dir = False
            properties_path = None
            logger.debug(
                "_on_menu_properties: Showing properties for %d selected entr%s",
                len(entries),
                "y" if len(entries) == 1 else "ies",
            )
        
        try:
            details = self._build_properties_details(
                entries[0], is_current_directory=is_current_dir
            )
            if len(entries) > 1:
                from .properties_dialog import _selection_title

                details["name"] = _selection_title(entries)
                details["type"] = ngettext(
                    "{count} item",
                    "{count} items",
                    len(entries),
                ).format(count=len(entries))
                details["size"] = self._format_size(
                    sum(entry.size for entry in entries if not entry.is_dir)
                )
            logger.debug(f"_on_menu_properties: Built properties details: {details}")
            self._show_properties_dialog(entries, details, properties_path=properties_path)
        except Exception as e:
            logger.error(f"Error showing properties dialog: {e}", exc_info=True)
            self.show_toast(_("Failed to show properties: {error}").format(error=e))

    def _show_properties_dialog(
        self,
        entries: Union[FileEntry, List[FileEntry]],
        details: Dict[str, str],
        properties_path: Optional[str] = None,
    ) -> None:
        """Show modern properties dialog.
        
        Args:
            entries: One or more file entries to show properties for
            details: Properties details dictionary
            properties_path: Optional path to use instead of self._current_path (for current directory)
        """
        if isinstance(entries, FileEntry):
            entry_list = [entries]
        else:
            entry_list = list(entries)
        if not entry_list:
            self.show_toast(_("Nothing selected"))
            return

        window = self.get_root()
        if window is None:
            logger.error("FilePane: Cannot show properties dialog - window is None")
            self.show_toast(_("Cannot show properties - window not available"))
            return
        
        try:
            # Get SFTP manager if this is a remote pane
            # Use _get_file_manager_window() to find the FileManagerWindow even when embedded as a tab
            sftp_manager = None
            if self._is_remote:
                file_manager_window = self._get_file_manager_window()
                if file_manager_window is not None:
                    manager_for = getattr(file_manager_window, "_manager_for", None)
                    sftp_manager = (
                        manager_for(self) if callable(manager_for)
                        else getattr(file_manager_window, '_manager', None)
                    )
                    logger.debug(f"FilePane: Getting SFTP manager for properties dialog: is_remote={self._is_remote}, file_manager_window={file_manager_window}, manager={sftp_manager}")
                else:
                    logger.debug(f"FilePane: Could not find FileManagerWindow for remote pane")
            else:
                logger.debug(f"FilePane: Not getting SFTP manager: is_remote={self._is_remote}")
            
            # Use provided path or fall back to current path
            path_for_dialog = properties_path if properties_path is not None else self._current_path
            
            logger.debug(
                "FilePane: Creating PropertiesDialog with %d entr%s, path=%s, is_remote=%s",
                len(entry_list),
                "y" if len(entry_list) == 1 else "ies",
                path_for_dialog,
                self._is_remote,
            )
            
            # Create and show the modern properties dialog
            dialog = PropertiesDialog(entry_list, path_for_dialog, window, sftp_manager)
            logger.debug(f"FilePane: Created PropertiesDialog with sftp_manager={sftp_manager}, path={path_for_dialog}")
            dialog.present()
            logger.debug(f"FilePane: PropertiesDialog presented successfully")
        except Exception as e:
            logger.error(f"FilePane: Failed to show properties dialog: {e}", exc_info=True)
            # Fallback to simple message dialog if modern dialog fails
            try:
                self._show_fallback_properties_dialog(entry_list, details, window)
            except Exception as fallback_error:
                logger.error(f"FilePane: Fallback properties dialog also failed: {fallback_error}", exc_info=True)
                self.show_toast(_("Failed to show properties: {error}").format(error=e))

    def _show_fallback_properties_dialog(
        self,
        entries: Union[FileEntry, List[FileEntry]],
        details: Dict[str, str],
        window: Gtk.Window,
    ) -> None:
        """Fallback to simple properties dialog if modern dialog fails."""
        if isinstance(entries, FileEntry):
            entry_list = [entries]
        else:
            entry_list = list(entries)
        if len(entry_list) > 1:
            from .properties_dialog import _selection_title

            display_name = _selection_title(entry_list)
        else:
            display_name = safe_display_text(entry_list[0].name) if entry_list else ""
        heading = _("{name} Properties").format(name=display_name) if display_name else _("Properties")
        body_lines = [
            _("Name: {value}").format(value=details['name']),
            _("Type: {value}").format(value=details['type']),
            _("Size: {value}").format(value=details['size']),
            _("Modified: {value}").format(value=details['modified']),
            _("Location: {value}").format(value=details['location']),
        ]
        body_text = "\n".join(body_lines)

        try:
            dialog = Adw.MessageDialog(
                transient_for=window,
                modal=True,
                heading=heading,
                body=body_text
            )
            dialog.add_response("ok", _("OK"))
            dialog.set_default_response("ok")
            dialog.connect("response", lambda d, *_: d.destroy())
            dialog.present()
        except Exception:
            # Final fallback to basic Gtk dialog
            dialog = Gtk.MessageDialog(
                transient_for=window,
                modal=True,
                message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.OK,
                text=heading,
                secondary_text=body_text
            )
            dialog.connect("response", lambda d, *_: d.destroy())
            dialog.present()

    # -- public API -----------------------------------------------------

    def show_load_error(self, path: str, message: str) -> None:
        """Swap the file view for an error message + Retry pill after a
        failed directory load."""
        self._load_error_path = path
        self._load_error_label.set_text(
            safe_display_text(message) or _("Failed to load directory")
        )
        current = self._stack.get_visible_child_name()
        if current not in ("load-error", "connecting"):
            self._pre_error_view = current
        self._connecting_spinner.stop()
        self._stack.set_visible_child_name("load-error")

    def show_connecting(self, message: str) -> None:
        """Show a spinner + status message while connecting."""
        self._connecting_label.set_text(
            safe_display_text(message) or _("Connecting…")
        )
        current = self._stack.get_visible_child_name()
        if current not in ("load-error", "connecting"):
            self._pre_error_view = current
        self._connecting_spinner.start()
        self._stack.set_visible_child_name("connecting")

    def set_connecting_status(self, message: str) -> None:
        """Update the status line of the connecting view (if showing)."""
        if self._stack.get_visible_child_name() == "connecting":
            self._connecting_label.set_text(safe_display_text(message))

    def _clear_load_error(self) -> None:
        if self._stack.get_visible_child_name() in ("load-error", "connecting"):
            self._connecting_spinner.stop()
            self._stack.set_visible_child_name(self._pre_error_view or "list")
        self._load_error_path = None

    def _on_retry_load_clicked(self, _btn) -> None:
        path = self._load_error_path or self._current_path
        if not path and self._is_remote:
            path = "~"
        if path:
            self.emit("path-changed", path)

    def show_entries(self, path: str, entries: Iterable[FileEntry]) -> None:
        self._clear_load_error()
        entries_list = list(entries)
        held = getattr(self, "_held_removals", {}).get(path)
        if held:
            # A listing requested before a delete finished still names the
            # entries being deleted; keep them hidden until it completes.
            entries_list = [entry for entry in entries_list if entry.name not in held]
        pane_type = "remote" if self._is_remote else "local"
        logger.debug(f"FilePane.show_entries: {pane_type} pane updating with {len(entries_list)} entries for path {path}")
        
        previous_path = self._current_path
        self._current_path = path
        self._set_current_pathbar_text(path)
        self._cached_entries = entries_list
        # A search is for one folder; another folder starts unfiltered.
        if not _same_path(previous_path, path) and getattr(self, "_name_filter", ""):
            self._name_filter = ""
            setter = getattr(self.toolbar, "set_searching", None)
            if callable(setter):
                setter(False)
        # Like Nautilus: a reload keeps the selection, and moving up to an
        # ancestor selects the folder the user just came out of.
        reloading = _same_path(previous_path, path)
        self._apply_entry_filter(preserve_selection=reloading)
        if not reloading:
            child = _child_toward(path, previous_path)
            if child:
                self.highlight_entry(child)
            self._remember_recent(path)
            self.emit("directory-shown", path)

        logger.debug(f"FilePane.show_entries: {pane_type} pane update completed")

    def remove_cached_entries(self, names: Iterable[str], *, hold: bool = False) -> int:
        """Drop entries from the visible listing without a remote/local reload.

        Used for optimistic delete (FileZilla-style): items disappear as soon as
        the user confirms, while the backend delete runs. Returns how many
        cached entries were removed. Callers should refresh on cancel/failure
        so surviving items come back.

        With ``hold``, listings of this directory keep hiding the names until
        :meth:`release_removed_entries`, so an asynchronous listing requested
        before the delete cannot bring the rows back while it runs.
        """
        name_set = {name for name in names if name}
        if hold and name_set and self._current_path:
            held = self.__dict__.setdefault("_held_removals", {})
            held.setdefault(self._current_path, set()).update(name_set)
        if not name_set or not self._cached_entries:
            return 0
        before = len(self._cached_entries)
        self._cached_entries = [
            entry for entry in self._cached_entries if entry.name not in name_set
        ]
        removed = before - len(self._cached_entries)
        if removed:
            self._apply_entry_filter(preserve_selection=True)
        return removed

    def release_removed_entries(self, names: Iterable[str], path: Optional[str]) -> None:
        """Stop hiding *names* that :meth:`remove_cached_entries` held while
        *path* was the current directory. Other directories keep their holds,
        even for the same names (``README.md`` in two folders)."""
        held = getattr(self, "_held_removals", {})
        if path not in held:
            return
        remaining = held[path] - set(names)
        if remaining:
            held[path] = remaining
        else:
            del held[path]

    def highlight_entry(self, name: str) -> None:
        if not name:
            return
        match: Optional[int] = None
        for index, entry in enumerate(self._entries):
            if entry.name == name:
                match = index
                break
        if match is None:
            return
        self._selection_model.unselect_all()
        self._selection_anchor = None
        self._selection_model.select_item(match, False)
        self._selection_anchor = match
        self._scroll_to_position(match)

    def _visible_cached_entries(self) -> List[FileEntry]:
        """The listing minus hidden files (unless shown) and, while
        searching, minus names without the search text."""
        name_filter = getattr(self, "_name_filter", "")
        return [
            entry
            for entry in self._cached_entries
            if (self._show_hidden or not entry.name.startswith("."))
            and (not name_filter or name_filter in entry.name.casefold())
        ]

    def _apply_entry_filter(self, *, preserve_selection: bool) -> None:
        selected_names: set[str] = set()
        if preserve_selection:
            for entry in self.get_selected_entries():
                selected_names.add(entry.name)

        # Filter for hidden files and store as raw entries
        self._raw_entries = self._visible_cached_entries()

        # Apply sorting to get final entries
        sorted_entries = self._sort_entries(self._raw_entries)

        # Build the row objects first. Names are sanitised on the way in
        # because GTK cannot encode the lone surrogates os.scandir() hands back
        # for local files whose bytes are not valid UTF-8. A row GTK still
        # refuses is dropped from both the store and ``self._entries`` so the
        # two stay index-aligned -- one bad entry must never blank the whole
        # pane.
        row_objects: List[Gtk.StringObject] = []
        shown_entries: List[FileEntry] = []
        restored_selection: List[int] = []
        for entry in sorted_entries:
            row = self._row_object(entry)
            if row is None:
                continue
            row_objects.append(row)
            if preserve_selection and entry.name in selected_names:
                restored_selection.append(len(shown_entries))
            shown_entries.append(entry)

        # ``self._entries`` must be current *before* the store changes: GTK
        # binds the new rows synchronously from inside the store mutation and
        # the cell factories resolve each row's metadata through
        # ``self._entries[position]``. Publishing the store first would bind the
        # new listing against the previous directory's entries, painting rows
        # that name files which are not there (they only correct themselves on
        # the next rebuild, i.e. after a manual reload).
        self._entries = shown_entries
        # One splice instead of remove_all() + N appends, so the view sees a
        # single items-changed for the whole listing.
        self._list_store.splice(0, self._list_store.get_n_items(), row_objects)

        self._selection_model.unselect_all()
        self._selection_anchor = None
        for index in restored_selection:
            self._selection_model.select_item(index, False)
        if restored_selection:
            self._selection_anchor = restored_selection[-1]

        self._update_menu_state()
        self._update_status_text()

    @staticmethod
    def _row_object(entry: FileEntry) -> Optional[Gtk.StringObject]:
        suffix = "/" if opens_as_folder(entry) else ""
        try:
            return Gtk.StringObject.new(safe_display_text(entry.name) + suffix)
        except Exception as exc:
            logger.debug("Skipping undisplayable entry %r: %s", entry.name, exc)
            return None

    def can_update_entries(self) -> bool:
        """False while a drag or an open menu depends on the current rows."""
        return FilePane._active_drag_source is None and self._menu_popover is None

    def update_entries(self, entries: Iterable[FileEntry]) -> None:
        """Show a new listing of the current folder by touching only the rows
        that changed, so scrolling, selection and focus stay where they are.

        Unlike :meth:`show_entries` this happens unasked, while the user may be
        in the middle of something. Entries that did not change must be the
        *same objects* as in the current listing.
        """
        self._cached_entries = list(entries)
        self._raw_entries = self._visible_cached_entries()
        old = self._entries
        kept = {id(entry) for entry in old}
        rows: Dict[int, Gtk.StringObject] = {}
        new: List[FileEntry] = []
        for entry in self._sort_entries(self._raw_entries):
            if id(entry) not in kept:
                row = self._row_object(entry)
                if row is None:
                    continue
                rows[id(entry)] = row
            new.append(entry)

        selected = {entry.name for entry in self.get_selected_entries()}
        anchor = self._selection_anchor
        anchor_name = (
            old[anchor].name if anchor is not None and 0 <= anchor < len(old) else None
        )
        # Front to back, so every row is bound at its final position. The
        # entries change before the store, as in _apply_entry_filter.
        for old_start, old_end, start, end in _changed_ranges(old, new):
            added = new[start:end]
            self._entries = new[:end] + old[old_end:]
            row_objects = []
            for entry in added:
                # An unchanged entry that moved needs a row again.
                row = rows.get(id(entry)) or self._row_object(entry)
                row_objects.append(row)
            self._list_store.splice(start, old_end - old_start, row_objects)
            # A changed file keeps its selection although its row is new.
            for position, entry in enumerate(added, start):
                if entry.name in selected:
                    self._selection_model.select_item(position, False)

        self._selection_anchor = next(
            (i for i, entry in enumerate(new) if entry.name == anchor_name), None
        ) if anchor_name is not None else None
        self._update_menu_state()

    # -- navigation helpers --------------------------------------------

    def _navigate_to_entry(self, position: Optional[int]) -> None:
        if position is None or not (0 <= position < len(self._entries)):
            return

        try:
            entry = self._entries[position]
        except IndexError:
            return

        base_path = self._current_path or ""
        target_path = _paths_for(self._is_remote).join(base_path, entry.name)
        if opens_as_folder(entry):
            self.emit("path-changed", target_path)
        elif self._is_remote:
            self._offer_remote_file_actions(position, entry)
        else:
            name = safe_display_text(entry.name)
            open_with_default_app(
                target_path,
                parent=self.get_root(),
                on_error=lambda _exc: self.show_toast(
                    _("Could not open {name}").format(name=name)
                ),
            )

    def _offer_remote_file_actions(self, position: int, entry: FileEntry) -> None:
        """Ask what to do with a remote file that was activated: download it
        to this computer, or with a server in the other pane too, copy it
        there (#1431); text files can also be edited."""
        editable = _is_editable_as_text(entry.name)
        if self._download_available():
            transfer = "download"
            transfer_label = _("Download")
            if editable:
                body = _("Download the file to this computer or open it in the editor?")
            else:
                body = _("Download the file to this computer?")
        elif self._copy_to_other_available():
            transfer = "copy_to_other"
            transfer_label = _("Copy to Other Pane")
            if editable:
                body = _("Copy the file to the other pane or open it in the editor?")
            else:
                body = _("Copy the file to the other pane?")
        elif editable:
            transfer = None
            transfer_label = None
            body = _("Open the file in the editor?")
        else:
            return
        dialog = Adw.AlertDialog.new(safe_display_text(entry.name), body)
        dialog.add_response("cancel", _("Cancel"))
        if editable:
            dialog.add_response("edit", _("Edit as Text"))
        # Beside this computer's pane, Download already lands on this
        # computer; asking for a folder too would offer the same thing twice.
        if transfer != "download" and self._download_to_computer_available():
            dialog.add_response("download_to_computer", _("Save To…"))
        default = transfer or "edit"
        if transfer is not None:
            dialog.add_response(transfer, transfer_label)
        dialog.set_response_appearance(default, Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response(default)
        dialog.set_close_response("cancel")

        opened_in = self._current_path

        def _on_response(_dialog, response: str) -> None:
            if response not in ("download", "copy_to_other", "download_to_computer", "edit"):
                return
            if self._current_path != opened_in:
                return
            # Every action works on the selection; make it the activated file.
            # Find its row again: a transfer finishing while the dialog was
            # open reloads the listing, and the old row may hold another file.
            row = self._row_of_entry_named(entry.name, position)
            if row is None:
                self.show_toast(
                    _("{name} no longer exists").format(name=safe_display_text(entry.name))
                )
                return
            self._selection_model.select_item(row, True)
            if response == "download":
                self._on_menu_download()
            elif response == "copy_to_other":
                self._on_copy_to_other_clicked()
            elif response == "download_to_computer":
                self._on_menu_download_to_computer()
            else:
                self._on_menu_edit()

        dialog.connect("response", _on_response)
        dialog.present(self)

    def _row_of_entry_named(self, name: str, hint: int) -> Optional[int]:
        """The row that now shows the file *name*, trying *hint* first.

        Only a file in the folder the dialog was opened for: the server
        controls the next listing, and a folder (of executables, say) now
        bearing the confirmed name must not be what gets downloaded.
        """
        entries = self._entries
        def _same(candidate) -> bool:
            return candidate.name == name and not opens_as_folder(candidate)

        if 0 <= hint < len(entries) and _same(entries[hint]):
            return hint
        for row, candidate in enumerate(entries):
            if _same(candidate):
                return row
        return None

    def _on_list_activate(self, _list_view, position: int) -> None:
        self._navigate_to_entry(position)

    def _sort_entries(self, entries: Iterable[FileEntry]) -> List[FileEntry]:
        # Ties on size, date or type fall back to the name, as in Nautilus.
        def key_func(item: FileEntry):
            name_key = _natural_name_key(item.name)
            if self._sort_key == "size":
                return item.size, name_key
            if self._sort_key == "modified":
                return item.modified, name_key
            if self._sort_key == "type":
                return _type_sort_key(item.name), name_key
            return name_key

        dirs = [entry for entry in entries if opens_as_folder(entry)]
        files = [entry for entry in entries if not opens_as_folder(entry)]

        dirs_sorted = sorted(dirs, key=key_func, reverse=self._sort_descending)
        files_sorted = sorted(files, key=key_func, reverse=self._sort_descending)
        return dirs_sorted + files_sorted

    def _refresh_sorted_entries(self, *, preserve_selection: bool) -> None:
        # Simply re-apply the filter which now includes sorting
        self._apply_entry_filter(preserve_selection=preserve_selection)

    def _on_grid_activate(self, _grid_view: Gtk.GridView, position: int) -> None:
        self._navigate_to_entry(position)

    def _entries_for_drag_at_position(self, position: int) -> List[FileEntry]:
        """Return entries included in a drag starting at *position*."""
        if not (0 <= position < len(self._entries)):
            return []
        entry = self._entries[position]
        selected_indices = self._get_selected_indices()
        if position in selected_indices and len(selected_indices) > 1:
            return [self._entries[index] for index in selected_indices]
        return [entry]

    def _on_drag_prepare(self, drag_source: Gtk.DragSource, x: float, y: float) -> Gdk.ContentProvider:
        """Prepare drag data when drag operation starts."""
        # Get the widget that initiated the drag
        widget = drag_source.get_widget()
        
        # Get the position that was stored during binding
        position = getattr(widget, 'drag_position', None)
        
        logger.debug(f"Drag prepare: position={position}, entries_count={len(self._entries)}")
        
        # Create a JSON representation of the drag data so arbitrary characters
        # in paths or filenames are preserved without relying on delimiter
        # parsing.  Consumers expect the payload under the "payload" key.
        payload_dict: Optional[Dict[str, Any]] = None
        if position is not None and 0 <= position < len(self._entries):
            drag_entries = self._entries_for_drag_at_position(position)
            entry = self._entries[position]
            join = _paths_for(self._is_remote).join
            entry_path = join(self._current_path or "", entry.name)
            payload_dict = {
                "pane_id": id(self),
                "path": self._current_path,
                "position": position,
                "entry_name": entry.name,
                "entry_path": entry_path,
                "entries": [
                    {
                        "entry_name": drag_entry.name,
                        "entry_path": join(self._current_path or "", drag_entry.name),
                    }
                    for drag_entry in drag_entries
                ],
            }

        drag_data = {
            "format": "sshpilot_drag",
            "payload": payload_dict,
        }
        drag_data_string = json.dumps(drag_data, separators=(",", ":"), sort_keys=True)

        return Gdk.ContentProvider.new_for_value(drag_data_string)

    def _on_drag_begin(self, drag_source: Gtk.DragSource, drag: Gdk.Drag) -> None:
        """Called when drag operation begins - set drag icon."""
        logger.debug(f"Drag begin: pane={self._is_remote}")
        # Always set a custom icon. On macOS, string ContentProviders are
        # otherwise previewed as the JSON payload text beside the cursor.
        FilePane._active_drag_source = weakref.ref(self)
        widget = drag_source.get_widget()
        if widget:
            paintable = Gtk.WidgetPaintable.new(widget)
            drag_source.set_icon(paintable, 0, 0)

    def _on_drag_end(self, drag_source: Gtk.DragSource, drag: Gdk.Drag, delete_data: bool) -> None:
        """Called when drag operation ends."""
        active = FilePane._active_drag_source
        if active is not None and active() is self:
            FilePane._active_drag_source = None

    def _drop_moves(self, source_pane: "FilePane", drop_target: Optional[Gtk.DropTarget]) -> bool:
        """Whether a drop from *source_pane* here moves (True) or copies.

        The drop and the pointer both ask this, so the pointer never shows
        copy for a move (#1356). Within a pane, or between two panes on one
        server (one file system), a drag moves and Ctrl copies. Between two
        servers it copies and Shift moves: a plain drag must not delete the
        originals on another machine. Nautilus does the same. Upload and
        download always copy.
        """
        if source_pane is self:
            return not self._drag_copy_modifier_pressed(drop_target)
        if not (self._is_remote and source_pane._is_remote):
            return False
        window = self._get_file_manager_window()
        if not isinstance(window, _file_manager_window_cls()):
            return False
        if window._same_server(source_pane, self):
            return not self._drag_copy_modifier_pressed(drop_target)
        return self._drag_move_modifier_pressed(drop_target)

    def _drop_action(self, drop_target: Optional[Gtk.DropTarget]) -> Gdk.DragAction:
        """The action the pointer shows while a drag is over this pane."""
        active = FilePane._active_drag_source
        source_pane = active() if active is not None else None
        if source_pane is None:
            return Gdk.DragAction.COPY
        try:
            moves = self._drop_moves(source_pane, drop_target)
        except Exception:
            logger.debug("Could not tell move from copy for a drag", exc_info=True)
            return Gdk.DragAction.COPY
        return Gdk.DragAction.MOVE if moves else Gdk.DragAction.COPY

    @staticmethod
    def _drag_copy_modifier_pressed(drop_target: Optional[Gtk.DropTarget]) -> bool:
        """True when the user held the copy modifier (Ctrl/Cmd) during a drop.

        The drag source advertises both COPY and MOVE; a drop within a single
        pane defaults to a move, and holding the primary modifier copies.
        """
        state = FilePane._drop_modifier_state(drop_target)
        if state is None:
            return False
        primary_mask = getattr(Gdk.ModifierType, "CONTROL_MASK", 0)
        if is_macos():
            primary_mask |= (
                getattr(Gdk.ModifierType, "META_MASK", 0)
                | getattr(Gdk.ModifierType, "SUPER_MASK", 0)
            )
        return bool(state & primary_mask)

    @staticmethod
    def _drop_modifier_state(drop_target: Optional[Gtk.DropTarget]):
        """The modifier state of the drop event, or None when unknown."""
        if drop_target is None:
            return None
        try:
            event = drop_target.get_current_event()
            return (
                event.get_modifier_state()
                if event is not None
                else Gdk.ModifierType(0)
            )
        except Exception:
            return None

    @staticmethod
    def _drag_move_modifier_pressed(drop_target: Optional[Gtk.DropTarget]) -> bool:
        """True when the user held Shift during a drop: move where the
        default is to copy (between two servers), as in Nautilus."""
        state = FilePane._drop_modifier_state(drop_target)
        if state is None:
            return False
        return bool(state & getattr(Gdk.ModifierType, "SHIFT_MASK", 0))

    def _on_drop_string(self, drop_target: Gtk.DropTarget, value: str, x: float, y: float) -> bool:
        """Handle dropped files from string data."""
        logger.debug(f"Drop received: value={value}")

        if not isinstance(value, str):
            logger.debug("Drop rejected: non-string drag data")
            return False

        try:
            container = json.loads(value)
        except json.JSONDecodeError as exc:
            logger.debug("Drop rejected: invalid JSON drag data (%s)", exc)
            return False

        if not isinstance(container, dict):
            logger.debug("Drop rejected: drag container is not a mapping")
            return False

        if container.get("format") != "sshpilot_drag":
            logger.debug("Drop rejected: unexpected drag format")
            return False

        payload = container.get("payload")
        if not isinstance(payload, dict):
            logger.debug("Drop rejected: payload missing or invalid")
            return False

        missing_keys = [key for key in ("pane_id", "entry_name") if key not in payload]
        if missing_keys:
            logger.debug("Drop rejected: payload missing keys %s", missing_keys)
            return False

        try:
            source_pane_id = int(payload.get("pane_id"))
        except (TypeError, ValueError):
            logger.debug("Drop rejected: missing source pane id")
            return False

        position_raw = payload.get("position")
        try:
            position = int(position_raw)
        except (TypeError, ValueError):
            position = -1

        entry_name = payload.get("entry_name")
        if not isinstance(entry_name, str):
            logger.debug("Drop rejected: invalid entry name in payload")
            return False

        source_path = payload.get("path")
        if source_path is not None and not isinstance(source_path, str):
            logger.debug("Drop rejected: invalid source path in payload")
            return False

        stored_entry_path = payload.get("entry_path")
        if stored_entry_path is not None and not isinstance(stored_entry_path, str):
            stored_entry_path = None

        # Find the source pane by ID
        source_pane = None
        window = self._get_file_manager_window()
        if isinstance(window, _file_manager_window_cls()):
            if id(window._left_pane) == source_pane_id:
                source_pane = window._left_pane
            elif id(window._right_pane) == source_pane_id:
                source_pane = window._right_pane
        
        if source_pane is None:
            logger.debug("Drop rejected: source pane not found")
            return False
            
        logger.debug(
            "Drop data: source_pane=%s, target_pane=%s, position=%s",
            source_pane._is_remote,
            self._is_remote,
            position,
        )

        source_paths = _paths_for(source_pane._is_remote)

        def _normalise_path(path: Optional[str]) -> Optional[str]:
            if not isinstance(path, str):
                return None
            if path == "":
                return ""
            return source_paths.normpath(path)

        expected_source_path = source_path
        if expected_source_path is None and stored_entry_path:
            expected_source_path = source_paths.dirname(stored_entry_path)

        current_source_path = getattr(source_pane, "_current_path", None)
        expected_source_path_norm = _normalise_path(expected_source_path)
        current_source_path_norm = _normalise_path(current_source_path)

        if (
            expected_source_path_norm is not None
            and current_source_path_norm is not None
            and expected_source_path_norm != current_source_path_norm
        ):
            logger.debug(
                "Drop rejected: source path changed (expected=%s, current=%s)",
                expected_source_path_norm,
                current_source_path_norm,
            )
            self.show_toast(_("Dragged item is no longer available"))
            return False

        raw_entries = payload.get("entries")
        if not isinstance(raw_entries, list) or not raw_entries:
            raw_entries = [
                {
                    "entry_name": entry_name,
                    "entry_path": stored_entry_path,
                }
            ]

        resolved_items: List[Tuple[str, FileEntry]] = []
        source_entries = getattr(source_pane, "_entries", [])
        for item in raw_entries:
            if not isinstance(item, dict):
                logger.debug("Drop rejected: invalid entry in payload")
                self.show_toast(_("Dragged item is no longer available"))
                return False

            item_name = item.get("entry_name")
            if not isinstance(item_name, str):
                logger.debug("Drop rejected: invalid entry name in payload")
                self.show_toast(_("Dragged item is no longer available"))
                return False

            entry = next(
                (candidate for candidate in source_entries if candidate.name == item_name),
                None,
            )
            if entry is None:
                logger.debug("Drop rejected: entry %s not found in source pane", item_name)
                self.show_toast(_("Dragged item is no longer available"))
                return False

            item_entry_path = item.get("entry_path")
            if item_entry_path is not None and not isinstance(item_entry_path, str):
                item_entry_path = None

            current_entry_path = source_paths.join(current_source_path or "", entry.name)
            item_entry_path_norm = _normalise_path(item_entry_path)
            current_entry_path_norm = _normalise_path(current_entry_path)
            if (
                item_entry_path_norm is not None
                and current_entry_path_norm is not None
                and item_entry_path_norm != current_entry_path_norm
            ):
                logger.debug(
                    "Drop rejected: entry path changed (expected=%s, current=%s)",
                    item_entry_path_norm,
                    current_entry_path_norm,
                )
                self.show_toast(_("Dragged item is no longer available"))
                return False

            if item_entry_path is not None:
                source_file_path = item_entry_path
            elif expected_source_path is not None:
                source_file_path = source_paths.join(expected_source_path, entry.name)
            else:
                source_file_path = current_entry_path

            resolved_items.append((source_file_path, entry))

        if not resolved_items:
            logger.debug("Drop rejected: no entries resolved from payload")
            return False

        logger.debug(
            "Drop operation: %d item(s) starting with %s",
            len(resolved_items),
            resolved_items[0][1].name,
        )

        # If the user dropped onto a folder in this pane, route the file INTO
        # that folder rather than into the pane's current directory.
        target_folder = self._resolve_drop_target_folder(x, y)
        if target_folder is not None:
            logger.debug(
                "Drop targeted folder: %s (within %s)",
                target_folder.name, self._current_path,
            )

        # Determine operation type based on source and target panes.
        # A drop within the same pane only makes sense onto a folder inside
        # that pane (dropping into the pane's own directory is a no-op).
        # Holding the primary modifier (Ctrl/Cmd) copies instead of moving.
        if self._is_remote and not source_pane._is_remote:
            # Local to remote - upload
            logger.debug("Starting upload operation")
            self._handle_upload_from_drag(resolved_items, target_folder)
        elif not self._is_remote and source_pane._is_remote:
            # Remote to local - download
            logger.debug("Starting download operation")
            self._handle_download_from_drag(resolved_items, target_folder, source_pane)
        elif self._is_remote and source_pane._is_remote and source_pane is not self:
            # Server to server (#1356): each pane browses a server of its own,
            # or the same one in two places.
            window = self._get_file_manager_window()
            if not isinstance(window, _file_manager_window_cls()):
                logger.debug("Drop rejected: file manager window unavailable")
                return False
            entries = [entry for _source_file_path, entry in resolved_items]
            destination = self._current_path
            if target_folder is not None:
                destination = posixpath.join(self._current_path, target_folder.name)
            move = self._drop_moves(source_pane, drop_target)
            window._perform_pane_to_pane_remote_operation(
                entries,
                getattr(source_pane, "_current_path", "") or "/",
                destination,
                move,
                source_pane=source_pane,
                destination_pane=self,
            )
        elif source_pane == self:
            if target_folder is None:
                logger.debug("Drop rejected: no target folder within the same pane")
                return False
            window = self._get_file_manager_window()
            if not isinstance(window, _file_manager_window_cls()):
                logger.debug("Drop rejected: file manager window unavailable")
                return False
            entries = [entry for _source_file_path, entry in resolved_items]
            move = self._drop_moves(source_pane, drop_target)
            if self._is_remote:
                # Remote to remote (same pane) - reuse the established remote
                # copy/move path so progress, refresh and daemon validation
                # behave exactly like cut/paste within the remote pane.
                destination = posixpath.join(self._current_path, target_folder.name)
                window._perform_remote_clipboard_operation(
                    entries, self._current_path, destination, move,
                    **({"pane": self} if self is getattr(window, "_left_pane", None) else {}),
                )
            else:
                # Local to local (same pane)
                destination = os.path.join(self._current_path, target_folder.name)
                window._perform_local_clipboard_operation(
                    entries, self._current_path, destination, move
                )
        else:
            logger.debug("Drop rejected: same pane type")
            return False

        return True

    def _handle_upload_from_drag(
        self,
        items: List[Tuple[str, FileEntry]],
        target_folder: Optional[FileEntry] = None,
    ) -> None:
        """Handle upload operation from drag and drop.

        When *target_folder* is supplied, the files are uploaded INTO that
        folder rather than into the pane's current directory.
        """
        try:
            import pathlib

            # Get the file manager window to access the SFTP manager
            window = self._get_file_manager_window()
            if not isinstance(window, _file_manager_window_cls()):
                self.show_toast(_("Upload failed: Invalid window context"))
                return


            dest_parent = self._current_path
            if target_folder is not None:
                dest_parent = posixpath.join(self._current_path, target_folder.name)

            files_to_transfer: List[Tuple[str, str]] = []
            for source_path, entry in items:
                destination_path = posixpath.join(dest_parent, entry.name)
                files_to_transfer.append((source_path, destination_path))


            def _proceed_with_upload(resolved_files: List[Tuple[str, str]]) -> None:
                if not resolved_files:
                    return
                items = [
                    (local_path_str, dest_path, pathlib.Path(local_path_str).is_dir())
                    for local_path_str, dest_path in resolved_files
                ]
                try:
                    window._start_transfer_batch(
                        "upload",
                        items,
                        remote_pane=self,
                        refresh_remote=self,
                        highlight_name=(
                            None if target_folder is not None
                            else pathlib.Path(items[-1][0]).name
                        ),
                    )
                except Exception as e:
                    self.show_toast(_("Upload failed: {error}").format(error=e))

            window._check_file_conflicts(
                files_to_transfer, "upload", _proceed_with_upload, remote_pane=self
            )

        except Exception as e:
            self.show_toast(_("Upload failed: {error}").format(error=e))

    def _handle_download_from_drag(
        self,
        items: List[Tuple[str, FileEntry]],
        target_folder: Optional[FileEntry] = None,
        source_pane: Optional["FilePane"] = None,
    ) -> None:
        """Handle download operation from drag and drop.

        When *target_folder* is supplied, the files are downloaded INTO that
        folder rather than into the pane's current directory.
        """
        try:
            import pathlib

            dest_parent = pathlib.Path(self._current_path)
            if target_folder is not None:
                dest_parent = dest_parent / target_folder.name

            # Get the file manager window to access the SFTP manager
            window = self._get_file_manager_window()
            if not isinstance(window, _file_manager_window_cls()):
                self.show_toast(_("Download failed: Invalid window context"))
                return


            savable = [item for item in items if is_safe_local_name(item[1].name)]
            if len(savable) < len(items):
                self.show_toast(unsavable_names_text(len(items) - len(savable)))
                items = savable
                if not items:
                    return

            files_to_transfer: List[Tuple[str, str]] = []
            entry_by_name: Dict[str, FileEntry] = {}
            for source_path, entry in items:
                destination_path = dest_parent / entry.name
                files_to_transfer.append((source_path, str(destination_path)))
                entry_by_name[entry.name] = entry


            def _proceed_with_download(resolved_files: List[Tuple[str, str]]) -> None:
                if not resolved_files:
                    return
                items = []
                for source, target_path_str in resolved_files:
                    entry = entry_by_name.get(posixpath.basename(source.rstrip("/")))
                    items.append((target_path_str, source, bool(entry is not None and entry.is_dir)))
                try:
                    window._start_transfer_batch(
                        "download",
                        items,
                        remote_pane=source_pane,
                        refresh_local_path=str(self._current_path),
                        highlight_name=(
                            None if target_folder is not None
                            else pathlib.Path(items[-1][0]).name
                        ),
                    )
                except Exception as e:
                    self.show_toast(_("Download failed: {error}").format(error=e))

            window._check_file_conflicts(
                files_to_transfer, "download", _proceed_with_download,
                remote_pane=source_pane,
            )

        except Exception as e:
            self.show_toast(_("Download failed: {error}").format(error=e))

    def _on_drop_enter(self, drop_target: Gtk.DropTarget, x: float, y: float) -> Gdk.DragAction:
        """Called when drag enters drop target."""
        logger.debug(f"Drop enter: pane={self._is_remote}")
        # Add visual feedback - could highlight the drop area
        self.add_css_class("drop-target-active")
        return self._drop_action(drop_target)

    def _on_drop_motion(self, drop_target: Gtk.DropTarget, x: float, y: float) -> Gdk.DragAction:
        """Keep the pointer's move/copy current as Ctrl or Shift change."""
        return self._drop_action(drop_target)

    def _on_drop_leave(self, drop_target: Gtk.DropTarget) -> None:
        """Called when drag leaves drop target."""
        logger.debug(f"Drop leave: pane={self._is_remote}")
        # Remove visual feedback
        self.remove_css_class("drop-target-active")

    def _resolve_drop_target_folder(self, x: float, y: float) -> Optional[FileEntry]:
        """Hit-test (x, y) and return the folder entry under the cursor, if any.

        Returns ``None`` when the cursor isn't over a directory row — callers
        then drop into the pane's current path. Walks up from the picked
        leaf widget looking for the per-row ``drag_position`` attribute set
        by ``_on_name_bind`` / ``_on_size_bind`` / ``_on_grid_bind``; that
        gives us an index into
        ``self._entries`` so we can check ``is_dir``.
        """
        try:
            picked = self.pick(x, y, Gtk.PickFlags.DEFAULT)
        except Exception:
            return None
        widget = picked
        entries = getattr(self, "_entries", None) or []
        while widget is not None and widget is not self:
            position = getattr(widget, "drag_position", None)
            if isinstance(position, int) and 0 <= position < len(entries):
                entry = entries[position]
                # If they dropped on a file (not a folder), explicitly return
                # None — the caller falls back to the current path rather
                # than producing a nonsensical "copy into a file" attempt.
                return entry if opens_as_folder(entry) else None
            widget = widget.get_parent()
        return None

    def _on_up_clicked(self, _button) -> None:
        parent = _paths_for(self._is_remote).dirname(self._current_path.rstrip('/')) or '/'
        # Don't navigate above a portal grant's accessible root
        # (/run/user/<uid>/doc/<id>): it is unreadable in the sandbox and would
        # display as the bare doc id.
        grant_root = _portal_grant_root(self._current_path)
        if grant_root and len(parent) < len(grant_root):
            return
        # Avoid navigating past root repeatedly
        if parent != self._current_path:
            self.emit("path-changed", parent)

    def _on_back_clicked(self, _button) -> None:
        prev = self.pop_history()
        if prev:
            # Suppress history push for back navigation
            self._suppress_history_push = True
            self.emit("path-changed", prev)

    def _on_forward_clicked(self, _button) -> None:
        if not self._forward_history:
            return
        target = self._forward_history.pop()
        # Re-enter the target into the back history here rather than on
        # arrival, where a push would clear the rest of the forward stack.
        self._history.append(target)
        self._suppress_history_push = True
        self._update_history_buttons()
        self.emit("path-changed", target)

    def _on_refresh_clicked(self, _button) -> None:
        # Refresh the current directory
        current_path = self._current_path or "/"
        self.emit("path-changed", current_path)

    def push_history(self, path: str) -> None:
        if self._history and self._history[-1] == path:
            return
        self._history.append(path)
        # A new location ends the forward trail, as in a browser or Nautilus.
        self._forward_history.clear()
        self._update_history_buttons()

    def pop_history(self) -> Optional[str]:
        if len(self._history) > 1:
            self._forward_history.append(self._history.pop())
            self._update_history_buttons()
            return self._history[-1]
        return None

    def clear_history(self) -> None:
        self._history.clear()
        self._forward_history.clear()
        self._update_history_buttons()

    def _update_history_buttons(self) -> None:
        controls = getattr(getattr(self, "toolbar", None), "controls", None)
        if controls is None:
            return
        for button, enabled in (
            (getattr(controls, "back_button", None), len(self._history) > 1),
            (getattr(controls, "forward_button", None), bool(self._forward_history)),
        ):
            if button is not None:
                button.set_sensitive(enabled)

    def show_no_access_toast(self) -> None:
        """Flatpak: the typed folder is outside every grant. Say so and offer
        the Request Access flow from the toast itself."""
        try:
            if self._current_toast:
                self._current_toast.dismiss()
            toast = Adw.Toast.new(
                _("No access to this folder. Use Request Access to open it.")
            )
            toast.set_button_label(_("Request Access"))
            toast.connect("button-clicked", lambda *_: self._on_request_access_clicked())
            self._overlay.add_toast(toast)
            self._current_toast = toast
        except (AttributeError, RuntimeError, GLib.Error):
            pass
        # Put the bar back on the folder still shown.
        if self._current_path:
            self._set_current_pathbar_text(self._current_path)

    def show_toast(
        self, text: str, timeout: int = -1, *, informational: bool = False
    ) -> None:
        """Show a toast; error messages too long for a toast escalate to an alert.

        Pass ``informational=True`` for status messages ("Downloading x…"):
        they embed a filename of any length and must never turn into an
        "Error" dialog (#1438); a long one is simply shown as a toast.
        """
        # Messages routinely embed a filename or path, which on the local side
        # may not be valid UTF-8; GTK refuses to encode those.
        text = safe_display_text(text)
        if not informational and toast_overflows(text):
            present_error_alert(self, text)
            return
        try:
            # Dismiss any existing toast first
            if self._current_toast:
                self._current_toast.dismiss()
                self._current_toast = None
            
            toast = Adw.Toast.new(text)
            # The text can carry a server's error message or a file name.
            if hasattr(toast, "set_use_markup"):
                toast.set_use_markup(False)
            if timeout >= 0:
                toast.set_timeout(timeout)
            self._overlay.add_toast(toast)
            self._current_toast = toast  # Keep reference for dismissal
        except (AttributeError, RuntimeError, GLib.Error):
            # Overlay might be destroyed or invalid, ignore
            pass

    def dismiss_toasts(self) -> None:
        """Dismiss all toasts from the overlay."""
        try:
            # Dismiss the current toast if it exists
            if self._current_toast:
                self._current_toast.dismiss()
                self._current_toast = None
        except (AttributeError, RuntimeError, GLib.Error):
            # Overlay might be destroyed or invalid, ignore
            pass

    # -- type-ahead search ----------------------------------------------

    def _current_time(self) -> float:
        getter = getattr(GLib, "get_monotonic_time", None)
        if callable(getter):
            try:
                return getter() / 1_000_000
            except Exception:
                pass
        return time.monotonic()

    def _find_prefix_match(self, prefix: str, start_index: int) -> Optional[int]:
        if not prefix or not self._entries:
            return None

        total = len(self._entries)
        if total <= 0:
            return None

        start = 0 if start_index is None else start_index
        if start < 0:
            start = 0

        prefix_casefold = prefix.casefold()
        for offset in range(total):
            index = (start + offset) % total
            if self._entries[index].name.casefold().startswith(prefix_casefold):
                return index
        return None

    def _scroll_to_position(self, position: int) -> None:
        visible = self._stack.get_visible_child_name()
        view: Optional[Gtk.Widget] = None
        if visible == "list":
            view = self._list_view
        elif visible == "grid":
            view = self._grid_view

        if view is None:
            return

        scroll_to = getattr(view, "scroll_to", None)
        if callable(scroll_to):
            flags = getattr(Gtk, "ListScrollFlags", None)
            focus_flag = getattr(flags, "FOCUS", 1) if flags is not None else 1
            try:
                # Gtk.ListView / Gtk.GridView: scroll_to(pos, flags)
                scroll_to(position, focus_flag)
            except TypeError:
                try:
                    # Gtk.ColumnView (4.12+): scroll_to(pos, column, flags, scroll)
                    scroll_to(position, None, focus_flag, None)
                except Exception:
                    pass
            except Exception:
                pass

    def _on_typeahead_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if not self._entries:
            return False

        if state & (
            Gdk.ModifierType.CONTROL_MASK
            | Gdk.ModifierType.ALT_MASK
            | getattr(Gdk.ModifierType, "ALT_MASK", 0)
            | getattr(Gdk.ModifierType, "SUPER_MASK", 0)
        ):
            return False

        char_code = Gdk.keyval_to_unicode(keyval)
        if not char_code:
            return False

        char = chr(char_code)
        if not char or not char.isprintable():
            return False

        now = self._current_time()
        if now - self._typeahead_last_time > self._TYPEAHEAD_TIMEOUT:
            self._typeahead_buffer = ""

        self._typeahead_last_time = now

        repeat_cycle = (
            bool(self._typeahead_buffer)
            and len(self._typeahead_buffer) == 1
            and char.casefold() == self._typeahead_buffer.casefold()
        )

        selected = self._get_primary_selection_index()
        if selected is None or selected < 0:
            selected_index = 0
        else:
            selected_index = selected

        start_index = selected_index
        match: Optional[int] = None
        prefix: Optional[str] = None

        if repeat_cycle:
            candidate = self._typeahead_buffer + char
            match = self._find_prefix_match(candidate, start_index)
            if match is not None:
                self._typeahead_buffer = candidate
            else:
                start_index += 1
                prefix = self._typeahead_buffer
        else:
            self._typeahead_buffer += char
            prefix = self._typeahead_buffer

        if match is None and prefix is not None:
            match = self._find_prefix_match(prefix, start_index)

        if match is None and not repeat_cycle:
            self._typeahead_buffer = char
            match = self._find_prefix_match(self._typeahead_buffer, selected_index)

        if match is None:
            return False

        setter = getattr(self._selection_model, "select_item", None)
        if callable(setter):
            setter(match, True)
        else:
            fallback = getattr(self._selection_model, "set_selected", None)
            if callable(fallback):
                fallback(match)
        self._selection_anchor = match
        self._anchor_follows_focus = False

        self._scroll_to_position(match)
        return True
