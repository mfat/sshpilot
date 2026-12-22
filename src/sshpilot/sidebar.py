"""Sidebar components and drag-and-drop helpers for sshPilot."""

from __future__ import annotations

import logging
import re
from typing import Dict, List, Optional

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Gdk, Gio, GObject, GLib, Graphene, Gsk, Pango, Adw

from .i18n import gettext as _, ngettext

from .dnd_payload import (
    accept_only_in_app_drops,
    content_provider_for_payload,
    decode_dnd_payload,
    new_internal_drop_target,
    set_internal_drag_icon,
)
from .platform_utils import is_macos
from .accessibility import (
    label_icon_button,
    set_accessible_description,
    set_accessible_expanded,
    set_accessible_name,
)
from .connection_model import Connection
from .connection_display import (
    HIDDEN_HOST_PLACEHOLDER,
    get_connection_alias as _get_connection_alias,
    get_connection_host as _get_connection_host,
    format_connection_host_display as _format_connection_host_display,
    format_connection_row_tooltip_markup as _format_connection_row_tooltip_markup,
    hosts_hidden as _hosts_hidden,
)
from .context_menu import IconContextMenu
from .file_manager_integration import should_hide_external_terminal_options
from .groups import GroupManager
from .plugins.api import Capability
from .plugins.registry import capabilities_for
from .accent_override_css import NAVIGATION_SIDEBAR_SELECTION_CSS
from .shortcut_utils import get_primary_modifier_label
from .connection_sort import CONNECTION_SORT_MENU, CONNECTION_SORT_PRESETS
from .tag_groups import compute_tag_groups, effective_tags
from .core.settings.defaults import GROUP_COLOR_DISPLAY_MODES

# Feature detection for libadwaita versions across distros
HAS_NAV_SPLIT = hasattr(Adw, 'NavigationSplitView')
HAS_OVERLAY_SPLIT = hasattr(Adw, 'OverlaySplitView')

# oklab(from ... var(--standalone-color-oklab)) needs GTK >= 4.16 relative-colour
# syntax and libadwaita >= 1.6 (which defines the variable). On older stacks the
# rule would be dropped, so fall back to the plain group colour there.
try:
    _SUPPORTS_STANDALONE_OKLAB = (
        (Gtk.get_major_version(), Gtk.get_minor_version()) >= (4, 16)
        and (Adw.MAJOR_VERSION, Adw.MINOR_VERSION) >= (1, 6)
    )
except Exception:
    _SUPPORTS_STANDALONE_OKLAB = False


def _standalone_glyph_color(color: str) -> str:
    """A group colour adjusted for legible foreground contrast, using Adwaita's
    theme-aware standalone-color derivation where the stack supports it (see
    ``_SUPPORTS_STANDALONE_OKLAB``); otherwise the plain colour. ``color`` is any
    CSS colour string (hex, rgb(), ...)."""
    if _SUPPORTS_STANDALONE_OKLAB:
        return f"oklab(from {color} var(--standalone-color-oklab))"
    return color

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Styling helpers
# ---------------------------------------------------------------------------


_COLOR_CSS_INSTALLED = False
_DEFAULT_ROW_MARGIN_START = 0
_DEFAULT_ROW_WIDGET_MARGIN_START = -1
_GROUP_ROW_INDENT_WIDTH = 20
_MIN_VALID_MARGIN = 0

# Drop indicator (between-rows reorder bar) drawing parameters.
_DROP_BAR_HEIGHT = 10        # widget height reserved when shown
_DROP_BAR_THICKNESS = 2      # thickness of the pill bar
_DROP_BAR_INSET_LEFT = 6     # left inset (kept small so the bar spans nearly full width)
_DROP_BAR_INSET_RIGHT = 8    # right inset
_DROP_BAR_CAP_RADIUS = 4     # radius of the leading round cap (caret node)
_DROP_BAR_FALLBACK_ACCENT = "#3584e4"  # Adwaita blue when no theme accent
# Generous hit band for seams between sibling group subtrees (reorder targets).
_GROUP_SEAM_HIT_PX = 16

def _install_sidebar_color_css():
    global _COLOR_CSS_INSTALLED
    if _COLOR_CSS_INSTALLED:
        return

    try:
        display = Gdk.Display.get_default()
        if not display:
            return

        provider = Gtk.CssProvider()
        css = """
        .accent-red { background-color: #ff5c57; }
        .accent-blue { background-color: #51a1ff; }
        .accent-green { background-color: #5fff8d; }
        .accent-orange { background-color: #ffb347; }
        .accent-purple { background-color: #d6a2ff; }
        .accent-cyan { background-color: #5be7ff; }
        .accent-gray { background-color: #d3d7db; }

        /* Accent-bar group colour: a straight vertical bar on the leading edge.
           The transparent border is reserved on every bar-mode row so coloured
           and uncoloured rows stay aligned. The bar itself is painted by the
           per-row provider as a full-height background-image strip; bar mode
           squares the rows (sidebar-square-rows), so it meets a straight
           edge rather than a corner curve. */
        .color-bar {
          border-left: 3px solid transparent;
          /* Paint the row (and the bar strip) from its outer edge: by
             default both start inside the border, which left 3px of
             sidebar showing before the bar. */
          background-origin: border-box;
          background-clip: border-box;
        }

        /* Virtual tag group rows use the osd style; the default row hover
           replaces the background with a near-transparent overlay, leaving
           osd's white text unreadable in light mode. Keep it dark. */
        row.osd:hover:not(:selected) { background-color: rgba(0, 0, 0, 0.8); }
        row.osd:active:not(:selected) { background-color: rgba(0, 0, 0, 0.85); }
        """
        provider.load_from_data(css.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        _COLOR_CSS_INSTALLED = True
    except Exception:
        logger.debug("Failed to install sidebar color CSS", exc_info=True)


def _css_escape_font_family(family: str) -> str:
    """Escape a font family name for use inside a CSS double-quoted string.

    A raw line break also ends a CSS string, and the name can come from an
    imported backup, so control characters become CSS hex escapes.
    """
    out = []
    for ch in str(family or ""):
        if ch in ('"', "\\"):
            out.append("\\" + ch)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\{ord(ch):x} ")
        else:
            out.append(ch)
    return "".join(out)


# Pango style/variant tokens that may trail a family name in a font string.
_PANGO_STYLE_TOKENS = frozenset({
    "italic", "oblique", "normal", "roman",
    "bold", "ultrabold", "heavy", "ultraheavy", "light", "ultralight",
    "book", "medium", "semibold", "demibold",
    "thin", "regular",
    "condensed", "semicondensed", "extracondensed", "ultracondensed",
    "expanded", "semiexpanded", "extraexpanded", "ultraexpanded",
})


def _font_family_from_string(font_string: str) -> str:
    """Extract the family from a Pango-style font description string.

    Prefers real ``Pango.FontDescription`` when available; falls back to a
    lightweight parse so unit tests under the stubbed GI still resolve
    custom terminal fonts (e.g. ``JetBrains Mono 13`` → ``JetBrains Mono``).
    """
    text = str(font_string or "").strip()
    if not text:
        return "Monospace"
    try:
        family = Pango.FontDescription.from_string(text).get_family()
        if isinstance(family, str) and family.strip():
            return family.strip()
    except Exception:
        pass

    parts = text.split()
    while parts:
        last = parts[-1]
        if re.fullmatch(r"\d+(\.\d+)?", last):
            parts.pop()
            continue
        if last.lower() in _PANGO_STYLE_TOKENS:
            parts.pop()
            continue
        break
    return " ".join(parts) if parts else "Monospace"


def _interface_monospace_family(config) -> str:
    """Family for interface monospace mode: terminal.font when set, else Monospace."""
    font_string = "Monospace 12"
    if config is not None:
        try:
            font_string = config.get_setting("terminal.font", "Monospace 12") or "Monospace 12"
        except Exception:
            font_string = "Monospace 12"
    return _font_family_from_string(str(font_string))


def apply_interface_monospace_font(config=None) -> None:
    """Install or remove the interface-wide monospace-font CSS provider.

    When ``ui.monospace_font`` is enabled, the whole UI uses a monospace
    face. Prefer the family from ``terminal.font`` (the user's custom
    terminal font when they have chosen one); otherwise ``Monospace``.
    Safe to call repeatedly — replaces any prior provider on the display.
    """
    display = Gdk.Display.get_default()
    if not display:
        return

    existing = getattr(display, "_interface_monospace_css_provider", None)
    if existing is not None:
        try:
            Gtk.StyleContext.remove_provider_for_display(display, existing)
        except Exception:
            logger.debug("Failed to remove interface monospace CSS", exc_info=True)
        try:
            delattr(display, "_interface_monospace_css_provider")
        except Exception:
            pass
    # Drop the short-lived sidebar-only provider name if a prior build left it.
    legacy = getattr(display, "_sidebar_monospace_css_provider", None)
    if legacy is not None:
        try:
            Gtk.StyleContext.remove_provider_for_display(display, legacy)
        except Exception:
            logger.debug("Failed to remove legacy sidebar monospace CSS", exc_info=True)
        try:
            delattr(display, "_sidebar_monospace_css_provider")
        except Exception:
            pass

    enabled = False
    if config is not None:
        try:
            enabled = bool(config.get_setting("ui.monospace_font", False))
        except Exception:
            enabled = False
    if not enabled:
        return

    family = _css_escape_font_family(_interface_monospace_family(config))
    # Override the UI typeface everywhere. Terminals still use VTE/backend
    # fonts from terminal.font; CSS does not restyle those.
    css = f"""
    * {{
      font-family: "{family}", monospace;
    }}
    """
    try:
        provider = Gtk.CssProvider()
        provider.load_from_data(css.encode("utf-8"))
        # USER beats theme/application providers so Adwaita cannot keep the
        # system UI font on individual widgets.
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
        )
        display._interface_monospace_css_provider = provider
    except Exception:
        logger.debug("Failed to install interface monospace CSS", exc_info=True)


# Backward-compatible alias used by early call sites / tests mid-rename.
apply_sidebar_monospace_font = apply_interface_monospace_font


def install_sidebar_css():
    """Install sidebar focus CSS"""
    try:
        # Install CSS for sidebar focus highlighting once per display
        display = Gdk.Display.get_default()
        if not display:
            logger.warning("No display available for CSS installation")
            return
        # Use an attribute on the display to avoid re-adding provider
        if getattr(display, '_sidebar_css_installed', False):
            return
        provider = Gtk.CssProvider()
        css = """

        /* optional: a subtle focus ring while the list is focused */
        row:selected:focus-within {
          /* box-shadow: 0 0 8px 2px @accent_bg_color inset; */
          /* border: 2px solid @accent_bg_color;  Adds a solid border of 2px thickness */
          border-radius: 8px;
        }
        
        /* Group styling */
        .group-expand-button {
          min-width: 16px;
          min-height: 16px;
          padding: 2px;
          border-radius: 4px;
        }
        
        .group-expand-button:hover {
          background: alpha(@accent_bg_color, 0.1);
        }

        /* Dimmed section headers (Groups / Ungrouped) sit above folder and
           root connection rows. Flat, non-card, smaller than GroupRow so they
           read as list chrome rather than another folder. */
        .navigation-sidebar row.sidebar-section-header {
          margin: 6px 6px 0 6px;
          background: transparent;
          box-shadow: none;
        }
        .navigation-sidebar.sidebar-compact row.sidebar-section-header {
          margin: 4px 6px 0 6px;
        }
        .navigation-sidebar row.sidebar-section-header:hover,
        .navigation-sidebar row.sidebar-section-header:selected,
        .navigation-sidebar row.sidebar-section-header:selected:hover {
          background: transparent;
          box-shadow: none;
          color: inherit;
        }
        .sidebar-section-header .sidebar-section-label {
          letter-spacing: 0.04em;
        }

        
        /* Smooth drag indicator transitions */
        .drag-indicator {
          opacity: 0;
          transition: opacity 0.15s ease-in-out;
        }
        
        .drag-indicator.visible {
          opacity: 1;
        }
        
        /* Smooth transitions for connection rows during drag */
        .navigation-sidebar {
          transition: transform 0.1s ease-out, opacity 0.1s ease-out;
        }
        
        .navigation-sidebar.dragging {
          opacity: 0.7;
          transform: scale(0.98);
        }

        /* Full mode keeps libadwaita's 6px horizontal row inset but restores
           the roomier 8px gap between rows (libadwaita's own is 2px). */
        .navigation-sidebar:not(.sidebar-compact) > row:not(.sidebar-section-header) {
          margin-top: 4px;
          margin-bottom: 4px;
        }

        /* Compact mode: denser IDE-style gaps (Cursor/VS Code); horizontal
           inset still leaves room for the selection pill. */
        .navigation-sidebar.sidebar-compact row {
          margin: 1px 4px;
        }
        .navigation-sidebar.sidebar-compact row.tinted {
          margin: 1px 4px;
        }

        /* .sidebar-pane draws its trailing border on its own last pixel, so
           1px of the right margin went under it and the right gap read 1px
           tighter than the left. Give that pixel back. */
        .sidebar-pane .navigation-sidebar > row {
          margin-right: 7px;
        }
        .sidebar-pane .navigation-sidebar.sidebar-compact > row {
          margin-right: 5px;
        }
        .sidebar-pane .navigation-sidebar > row.sidebar-section-header {
          margin-right: 7px;
        }

        /* Selected sidebar row: shared with accent_override_css so hover/press
           survive equal-priority provider reordering after accent changes. */
""" + NAVIGATION_SIDEBAR_SELECTION_CSS + """

        .navigation-sidebar row.tinted {
          border-radius: 10px;
          transition: background-color 0s ease;
        }

        .navigation-sidebar row.tinted:not(:selected) {
          background-color: alpha(@accent_bg_color, 0.18);
        }

        .navigation-sidebar row.tinted:hover:not(:selected) {
          background-color: alpha(@accent_bg_color, 0.24);
        }

        .navigation-sidebar row.tinted:active:not(:selected) {
          background-color: alpha(@accent_bg_color, 0.30);
        }

        /* Selected tinted rows share the neutral selection above; drop any
           accent inset so standalone status colours stay readable. */
        .navigation-sidebar row.tinted:selected {
          box-shadow: none;
        }

        /* Rounded Corners off: square every row, overriding libadwaita's
           .navigation-sidebar > row radius, .card, tinted rows and the
           selected-row radius above. */
        .navigation-sidebar.sidebar-square-rows > row,
        .navigation-sidebar.sidebar-square-rows > row.tinted,
        .navigation-sidebar.sidebar-square-rows > row:selected,
        .navigation-sidebar.sidebar-square-rows > row:selected:focus-within {
          border-radius: 0;
        }




        /* Reorder placeholder: a slim transparent gap row whose child
           DragIndicator draws the accent bar; the list parts around it. */
        .drop-placeholder-row {
          background: transparent;
          min-height: 0;
          padding: 0;
        }

        /* Group drop target highlight */
        .drop-target-group {
          background: alpha(@accent_bg_color, 0.25);
          border-radius: 8px;
          box-shadow: 0 0 0 2px @accent_bg_color inset,
                      0 2px 8px alpha(@accent_bg_color, 0.4);
          transition: background-color 0.15s ease-in-out,
                      box-shadow 0.15s ease-in-out;
        }
        
        /* Drop target indicator styling */
        .drop-target-indicator {
          background: alpha(@accent_bg_color, 0.9);
          color: white;
          border-radius: 12px;
          padding: 4px 12px;
          margin: 4px 8px;
          font-weight: bold;
          font-size: 0.9em;
          animation: drop-indicator-bounce 0.6s ease-in-out;
        }

        @keyframes drop-indicator-bounce {
          0% {
            transform: translateY(-10px) scale(0.8);
            opacity: 0;
          }
          60% {
            transform: translateY(2px) scale(1.05);
            opacity: 1;
          }
          100% {
            transform: translateY(0) scale(1);
            opacity: 1;
          }
        }



        /* Match AdwOverlaySplitView's pane hairline: .sidebar-pane already
           draws the trailing inset border, so suppress the paned separator's
           own stroke to avoid a double line. GTK keeps a wider input area
           than it paints, so the divider stays grabbable. */
        /* The drag grip, a row's first item (_set_child_with_grip): faint,
           brighter on the hovered row, exactly as in Advanced
           Configuration's list of blocks (.advcfg-drag-handle). */
        .navigation-sidebar row .sidebar-drag-grip { opacity: 0.45; }
        .navigation-sidebar row:hover .sidebar-drag-grip { opacity: 0.9; }
        /* 'Colored Grips' group colours: full strength, hover or not. */
        .navigation-sidebar row .sidebar-drag-grip.sidebar-drag-grip-colored { opacity: 1; }

        paned.sidebar-paned > separator {
          box-shadow: none;
          background: none;
        }

        /* The list beside the view rail is the middle pane of three (rail,
           list, content): libadwaita's secondary-sidebar colours, which it
           gives the middle pane of nested split views, while the rail keeps
           the sidebar colours. Named colours, so libadwaita before CSS
           variables has them too. */
        .sidebar-pane.secondary-pane {
          background-color: @secondary_sidebar_bg_color;
          color: @secondary_sidebar_fg_color;
        }
        .sidebar-pane.secondary-pane:backdrop {
          background-color: @secondary_sidebar_backdrop_color;
        }

        /* Detachable sidebar popup: an opaque panel floating over the work area
           (see search_popup.SearchPopup). Use the same sidebar tone as the
           docked .sidebar-pane shell; the shadow lifts it off the content;
           the scrim is transparent and only captures click-outside. */
        .sidebar-popup {
          background-color: @secondary_sidebar_bg_color;
          color: @secondary_sidebar_fg_color;
          box-shadow: 2px 0 12px rgba(0, 0, 0, 0.35);
        }

        /* Command palette base shadow; the centered presentation below
           replaces it with an even shadow on every side. */
        .sidebar-popup.command-popup {
          box-shadow: -4px 0 8px -4px rgba(0, 0, 0, 0.35);
        }

        .sidebar-popup.command-popup-centered {
          border-radius: 12px;
          box-shadow: 0 4px 18px rgba(0, 0, 0, 0.32);
        }

        .command-snippets-header {
          min-height: 48px;
        }

        /* Programmatic-only subtle transparency (see
           SearchPopup.set_transparent) — the terminal shows faintly
           through the panel while the rows stay readable. */
        .sidebar-popup.sidebar-popup-transparent {
          background-color: alpha(@secondary_sidebar_bg_color, 0.94);
        }

        /* Chrome-free panel for modes whose content draws its own frame
           (the omni-search box). */
        .sidebar-popup.sidebar-popup-plain {
          background-color: transparent;
          box-shadow: none;
        }

        .sidebar-popup-scrim {
          background-color: transparent;
        }

        /* Dim backdrop for the centered/spotlight popup modes (see
           SearchPopup.set_backdrop) — pushes the work area back. */
        .sidebar-popup-scrim.sidebar-popup-scrim-dim {
          background-color: rgba(0, 0, 0, 0.75);
        }

        """
        provider.load_from_data(css.encode('utf-8'))
        Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        setattr(display, '_sidebar_css_installed', True)
        logger.debug("Sidebar CSS installed successfully")
    except Exception as e:
        logger.error(f"Failed to install sidebar CSS: {e}")
        import traceback
        logger.debug(f"CSS installation traceback: {traceback.format_exc()}")


#: Row content margins/spacing for full vs compact sidebar modes.
# (margin_start, margin_end, margin_top, margin_bottom, spacing)
# Full keeps a smaller start inset so root rows do not read as already nested
# (real nesting still adds _GROUP_ROW_INDENT_WIDTH per level on top of this).
_SIDEBAR_ROW_DENSITY_FULL = (0, 0, 6, 6, 12)
# Cursor-like compact: minimal vertical padding, tight horizontal inset.
_SIDEBAR_ROW_DENSITY_COMPACT = (4, 4, 0, 0, 4)


def _sidebar_is_compact(config) -> bool:
    """Whether Preferences ▸ Sidebar is set to compact (title-only) mode."""
    if config is None:
        return False
    try:
        return str(config.get_setting('ui.sidebar_mode', 'full')).lower() == 'compact'
    except Exception:
        return False


def _sidebar_row_density(config) -> tuple[int, int, int, int, int]:
    """Return (margin_start, margin_end, margin_top, margin_bottom, spacing)."""
    if _sidebar_is_compact(config):
        return _SIDEBAR_ROW_DENSITY_COMPACT
    return _SIDEBAR_ROW_DENSITY_FULL


def _apply_sidebar_list_compact_class(connection_list, config) -> None:
    """Toggle ``sidebar-compact`` on the connection ListBox for denser row gaps."""
    if connection_list is None:
        return
    compact = _sidebar_is_compact(config)
    if compact:
        if not connection_list.has_css_class('sidebar-compact'):
            connection_list.add_css_class('sidebar-compact')
    else:
        if connection_list.has_css_class('sidebar-compact'):
            connection_list.remove_css_class('sidebar-compact')


def _use_square_sidebar_rows(config) -> bool:
    # Accent Bars always square the rows: a straight bar only meets a
    # straight edge, so the Rounded Corners switch does not apply there.
    if config is None:
        return False
    try:
        if _get_color_display_mode(config) == 'bar':
            return True
        return bool(config.get_setting('ui.sidebar_square_rows', False))
    except Exception:
        return False


def _apply_sidebar_list_corner_class(connection_list, config) -> None:
    """Toggle ``sidebar-square-rows`` on the connection ListBox (Rounded
    Corners off, or Accent Bars)."""
    if connection_list is None:
        return
    if _use_square_sidebar_rows(config):
        if not connection_list.has_css_class('sidebar-square-rows'):
            connection_list.add_css_class('sidebar-square-rows')
    else:
        if connection_list.has_css_class('sidebar-square-rows'):
            connection_list.remove_css_class('sidebar-square-rows')


def _apply_sidebar_row_density(content: Gtk.Box, config) -> None:
    """Apply mode-dependent margins and spacing to a row content box."""
    start, end, top, bottom, spacing = _sidebar_row_density(config)
    content.set_margin_start(start)
    content.set_margin_end(end)
    content.set_margin_top(top)
    content.set_margin_bottom(bottom)
    content.set_spacing(spacing)


def _apply_sidebar_title_centering(
    info_box: Gtk.Box,
    title_label: Gtk.Label,
    *,
    single_line: bool,
) -> None:
    """Keep the row title vertically centered when only one text line shows.

    The title lives in a vertical ``info_box``. Taller siblings (hover-action
    slots, expand chevron, icons) stretch a FILL ``info_box``; without
    expanding the title, GTK packs it at the top of that space and the label
    looks top-aligned inside the row.
    """
    if single_line:
        info_box.set_valign(Gtk.Align.FILL)
        title_label.set_vexpand(True)
        title_label.set_valign(Gtk.Align.CENTER)
    else:
        info_box.set_valign(Gtk.Align.CENTER)
        title_label.set_vexpand(False)
        # First line of a two-line stack sits at the top of the info box.
        title_label.set_valign(Gtk.Align.START)


def _use_flat_sidebar_rows(config) -> bool:
    # Compact is always a flat list; card chrome is never used there.
    if _sidebar_is_compact(config):
        return True
    if config is None:
        return False
    try:
        return bool(config.get_setting('ui.sidebar_flat_rows', False))
    except Exception:
        return False


def _apply_sidebar_row_style(
    row: Gtk.ListBoxRow,
    config,
    *,
    in_tag_section: bool = False,
    flat: bool | None = None,
) -> None:
    """Apply card or flat navigation-sidebar styling to a sidebar row."""
    if in_tag_section:
        row.remove_css_class('card')
        row.remove_css_class('navigation-sidebar')
        if not row.has_css_class('osd'):
            row.add_css_class('osd')
        return

    use_flat = flat if flat is not None else _use_flat_sidebar_rows(config)
    row.remove_css_class('osd')
    if use_flat:
        row.remove_css_class('card')
        if not row.has_css_class('navigation-sidebar'):
            row.add_css_class('navigation-sidebar')
    else:
        row.remove_css_class('navigation-sidebar')
        if not row.has_css_class('card'):
            row.add_css_class('card')


def _parse_color(value: Optional[str]) -> Optional[Gdk.RGBA]:
    if not value:
        return None

    rgba = Gdk.RGBA()
    try:
        if rgba.parse(str(value)):
            return rgba
    except Exception:
        logger.debug("Failed to parse color value '%s'", value, exc_info=True)
    return None


def _resolve_group_color_by_id(manager, group_id, topmost=False) -> Optional[Gdk.RGBA]:
    """Walk the group's parent chain and return the colour it displays.

    By default a group keeps its own colour when set; otherwise it inherits
    the nearest coloured ancestor's colour. With ``topmost`` (the "Use Group
    Color for Child Rows" setting) the outermost coloured ancestor wins, so a
    whole subtree reads as its top-level group. Nothing is stored: moving a
    group out restores its own colour. Returns ``None`` when no group in the
    chain has a colour.
    """
    if not manager:
        return None

    found = None
    visited = set()
    while group_id:
        if group_id in visited:
            break
        visited.add(group_id)

        try:
            group_info = manager.groups.get(group_id)
        except Exception:
            group_info = None

        if not group_info:
            break

        color = _parse_color(group_info.get('color'))
        if color:
            if not topmost:
                return color
            found = color

        group_id = group_info.get('parent_id')

    return found


def _child_rows_use_group_color(config) -> bool:
    try:
        return bool(config.get_setting('ui.group_color_child_rows', True)) if config else False
    except Exception:
        return False


def _get_color_display_mode(config) -> str:
    try:
        mode = str(config.get_setting('ui.group_color_display', 'dot')).lower()
    except Exception:
        return 'fill'

    if mode not in GROUP_COLOR_DISPLAY_MODES:
        return 'fill'
    return mode


def _fill_rgba(rgba: Optional[Gdk.RGBA]) -> Optional[Gdk.RGBA]:
    if rgba is None:
        return None

    fill = Gdk.RGBA()
    fill.red = rgba.red
    fill.green = rgba.green
    fill.blue = rgba.blue
    fill.alpha = 0.6 if rgba.alpha >= 1.0 else max(0.5, min(rgba.alpha, 0.7))
    return fill


def _get_color_class(rgba: Optional[Gdk.RGBA]) -> Optional[str]:
    if not rgba:
        return None

    import colorsys

    h, s, _v = colorsys.rgb_to_hsv(rgba.red, rgba.green, rgba.blue)

    if s < 0.3:
        return "accent-gray"
    if h < 0.1 or h > 0.9:
        return "accent-red"
    if h < 0.2:
        return "accent-orange"
    if h < 0.4:
        return "accent-green"
    if h < 0.6:
        return "accent-cyan"
    if h < 0.8:
        return "accent-blue"
    return "accent-purple"


def _set_tint_card_color(row: Gtk.Widget, rgba: Gdk.RGBA):
    try:
        base_color = rgba.to_string()

        hover_rgba = Gdk.RGBA()
        hover_rgba.red = rgba.red
        hover_rgba.green = rgba.green
        hover_rgba.blue = rgba.blue
        hover_rgba.alpha = min(1.0, rgba.alpha + 0.12)
        hover_color = hover_rgba.to_string()

        active_rgba = Gdk.RGBA()
        active_rgba.red = rgba.red
        active_rgba.green = rgba.green
        active_rgba.blue = rgba.blue
        active_rgba.alpha = min(1.0, rgba.alpha + 0.18)
        active_color = active_rgba.to_string()
    except Exception:
        logger.debug("Failed to convert RGBA to string", exc_info=True)
        return

    try:
        provider = Gtk.CssProvider()
        css_data = f"""
        .tinted {{
            transition: background-color 0s ease;
        }}

        .tinted:not(:selected) {{
            background-color: {base_color};
        }}

        .tinted:hover:not(:selected) {{
            background-color: {hover_color};
        }}

        .tinted:active:not(:selected) {{
            background-color: {active_color};
        }}

        /* Selected state intentionally omitted: selection uses the uniform
           neutral overlay from the sidebar CSS (see
           accent_override_css.NAVIGATION_SIDEBAR_SELECTION_CSS) so every
           selected row looks the same regardless of its own colour. */
        """
        provider.load_from_data(css_data.encode('utf-8'))

        if hasattr(row, '_tint_provider') and getattr(row, '_tint_provider'):
            try:
                row.get_style_context().remove_provider(row._tint_provider)
            except Exception:
                pass

        row._tint_provider = provider  # type: ignore[attr-defined]
        row.get_style_context().add_provider(
            provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
        )
    except Exception:
        logger.debug("Failed to apply tinted color", exc_info=True)


def _clear_tint(row: Gtk.Widget):
    row.remove_css_class("tinted")
    provider = getattr(row, '_tint_provider', None)
    if provider:
        try:
            row.get_style_context().remove_provider(provider)
        except Exception:
            pass
        row._tint_provider = None  # type: ignore[attr-defined]


def _set_bar_card_color(row: Gtk.Widget, rgba: Gdk.RGBA):
    """Colour the row's leading accent bar.

    Painted as a full-height, no-repeat background strip along the row's
    leading edge; bar mode squares the rows (see
    :func:`_use_square_sidebar_rows`), so the bar runs corner to corner.
    The provider is scoped to this widget's style context, same as
    ``.tinted``.
    """
    try:
        color = rgba.to_string()
    except Exception:
        return
    try:
        provider = Gtk.CssProvider()
        css_data = f"""
        .color-bar-colored {{
            background-image: linear-gradient({color}, {color});
            background-size: 3px 100%;
            background-position: left center;
            background-repeat: no-repeat;
        }}
        """
        provider.load_from_data(css_data.encode('utf-8'))

        old = getattr(row, '_bar_provider', None)
        if old:
            try:
                row.get_style_context().remove_provider(old)
            except Exception:
                pass

        row._bar_provider = provider  # type: ignore[attr-defined]
        row.get_style_context().add_provider(
            provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
        )
    except Exception:
        logger.debug("Failed to apply accent bar color", exc_info=True)


def _clear_bar(row: Gtk.Widget):
    row.remove_css_class("color-bar")
    row.remove_css_class("color-bar-colored")
    provider = getattr(row, '_bar_provider', None)
    if provider:
        try:
            row.get_style_context().remove_provider(provider)
        except Exception:
            pass
        row._bar_provider = None  # type: ignore[attr-defined]


def _create_color_dot(icon_name: str = "dot-symbolic") -> Gtk.Image:
    """Colour dot shown before the row icon ('dot' mode)."""
    from sshpilot import icon_utils
    dot = icon_utils.new_image_from_icon_name(icon_name)
    dot.add_css_class("sidebar-color-dot")
    dot.set_pixel_size(16)
    dot.set_valign(Gtk.Align.CENTER)
    dot.set_visible(False)
    return dot


def _update_color_dot(row: Gtk.Widget, rgba: Optional[Gdk.RGBA]):
    """Colour and show the row's ``color_dot``, or hide it when no colour."""
    if not rgba:
        row.color_dot.set_visible(False)
        return
    css_data = f"""
    image.sidebar-color-dot {{
      color: {rgba.to_string()};
    }}
    """
    old = getattr(row, '_color_dot_provider', None)
    if old:
        try:
            row.color_dot.get_style_context().remove_provider(old)
        except Exception:
            pass
    row._color_dot_provider = Gtk.CssProvider()
    row._color_dot_provider.load_from_data(css_data.encode('utf-8'))
    row.color_dot.get_style_context().add_provider(
        row._color_dot_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
    )
    row.color_dot.set_visible(True)


def _color_text_widgets(row: Gtk.Widget) -> List[Gtk.Widget]:
    """The row icon and title that 'text' mode colours."""
    widgets = []
    for attr in ('icon', 'connection_icon', 'name_label', 'nickname_label'):
        widget = getattr(row, attr, None)
        if isinstance(widget, Gtk.Widget):
            widgets.append(widget)
    return widgets


def _clear_color_text(row: Gtk.Widget):
    providers = getattr(row, '_color_text_providers', None)
    if not providers:
        return
    for widget, provider in providers:
        try:
            widget.remove_css_class("sidebar-color-text")
            widget.get_style_context().remove_provider(provider)
        except Exception:
            pass
    row._color_text_providers = None  # type: ignore[attr-defined]


def _set_color_text(row: Gtk.Widget, rgba: Gdk.RGBA):
    """Colour the row's icon and title ('text' mode).

    Same contrast-adjusted colour as the badge glyph, so light or dark group
    colours stay legible on the sidebar. Like the dot and badge, the colour
    stays on when the row is selected (selection is a neutral overlay).
    """
    r = int(rgba.red * 255)
    g = int(rgba.green * 255)
    b = int(rgba.blue * 255)
    css_data = (
        ".sidebar-color-text { color: %s; }"
        % _standalone_glyph_color(f"#{r:02x}{g:02x}{b:02x}")
    ).encode('utf-8')
    providers = []
    for widget in _color_text_widgets(row):
        try:
            provider = Gtk.CssProvider()
            provider.load_from_data(css_data)
            widget.add_css_class("sidebar-color-text")
            widget.get_style_context().add_provider(
                provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
            )
            providers.append((widget, provider))
        except Exception:
            logger.debug("Failed to apply text color", exc_info=True)
    row._color_text_providers = providers  # type: ignore[attr-defined]



#: Character bounds for row labels in the **full** sidebar. ``width-chars`` is a
#: floor GTK never lays the label out below (~80px at 10 characters); natural
#: width is capped by ``max-width-chars``. These labels still ellipsize.
FULL_LABEL_MIN_CHARS = 8
FULL_LABEL_MAX_CHARS = 25

#: Page names of a row hover-action slot (group split-view / connection
#: Manage Files): the button itself, and an empty page that holds the button's
#: height with no width. Hiding the button outright frees its ~34px of width
#: but also shortens the row (the button is taller than the labels beside it);
#: the empty page keeps height.
ROW_ACTION_SLOT_BUTTON = 'button'
ROW_ACTION_SLOT_EMPTY = 'none'

#: Spacing between a connection row's hover-action buttons. Flat buttons pad
#: their 16px icon by ~9px a side, so 3px puts the icons 21px apart — the same
#: as the last button's icon to the status lock across the row's 12px spacing.
_ROW_ACTIONS_SPACING = 3


def _make_row_action_slot(button: Gtk.Widget) -> Gtk.Stack:
    """Park a hover-action button so it can cost height without taking width.

    ``vhomogeneous`` sizes both pages to the button's height; ``hhomogeneous``
    off lets the empty page measure zero width. Callers put the button page up
    when the action is reserved (opacity still drives hover) and the empty
    page up when the action is shed — so turning the preference off never
    collapses the row.
    """
    slot = Gtk.Stack()
    slot.set_hhomogeneous(False)
    slot.set_vhomogeneous(True)
    slot.set_transition_type(Gtk.StackTransitionType.NONE)
    slot.set_valign(Gtk.Align.CENTER)
    slot.add_named(Gtk.Box(), ROW_ACTION_SLOT_EMPTY)
    slot.add_named(button, ROW_ACTION_SLOT_BUTTON)
    slot.set_visible_child_name(ROW_ACTION_SLOT_EMPTY)
    return slot


def _clear_grip_color(row: Gtk.Widget) -> None:
    grip = getattr(row, 'drag_grip', None)
    provider = getattr(row, '_grip_color_provider', None)
    if grip is not None and provider is not None:
        try:
            grip.remove_css_class("sidebar-drag-grip-colored")
            grip.get_style_context().remove_provider(provider)
        except Exception:
            pass
    row._grip_color_provider = None  # type: ignore[attr-defined]


def sync_grip_color(row: Gtk.Widget) -> None:
    """Paint a 'grip'-mode row: the drag grip in the group colour (full
    strength, so the colour reads), or, while the grips are hidden (narrow
    sidebar, compact layout), the colour dot in its place, so the colour is
    never lost. Rows in other modes are left alone."""
    if not getattr(row, '_grip_mode', False):
        return
    rgba = getattr(row, '_grip_rgba', None)
    grip = getattr(row, 'drag_grip', None)
    _clear_grip_color(row)
    if rgba is None:
        row.color_dot.set_visible(False)
        return
    if grip is None or not grip.get_visible():
        _update_color_dot(row, rgba)
        return
    row.color_dot.set_visible(False)
    r, g, b = (int(c * 255) for c in (rgba.red, rgba.green, rgba.blue))
    provider = Gtk.CssProvider()
    provider.load_from_data(
        (".sidebar-drag-grip-colored { color: %s; }"
         % _standalone_glyph_color(f"#{r:02x}{g:02x}{b:02x}")).encode('utf-8')
    )
    grip.add_css_class("sidebar-drag-grip-colored")
    grip.get_style_context().add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_USER)
    row._grip_color_provider = provider  # type: ignore[attr-defined]


def _apply_row_color(row: Gtk.Widget, mode: str, rgba: Optional[Gdk.RGBA]):
    """Apply the selected group-color treatment to a sidebar row.

    Modes: ``fill`` (tinted card), ``badge`` (tag icon before the row icon),
    ``bar`` (leading accent bar), ``dot`` (dot before the row icon), ``text``
    (coloured icon and title), ``grip`` (coloured drag grip, see
    :func:`sync_grip_color`). Mutually exclusive, so we always clear the
    others first. ``row`` must expose ``color_badge``, ``_update_color_badge``
    and ``color_dot``.
    """
    _clear_tint(row)
    _clear_bar(row)
    _clear_color_text(row)
    _clear_grip_color(row)
    row._grip_mode = False  # type: ignore[attr-defined]
    row._grip_rgba = None  # type: ignore[attr-defined]
    # The colour shown, whatever the mode (sidebar_grip_hint.py looks for it).
    row.group_rgba = rgba  # type: ignore[attr-defined]
    row.color_badge.set_visible(False)
    row.color_dot.set_visible(False)

    if mode == 'grip':
        row._grip_mode = True  # type: ignore[attr-defined]
        row._grip_rgba = rgba  # type: ignore[attr-defined]
        sync_grip_color(row)
        return

    if mode == 'dot':
        _update_color_dot(row, rgba)
        return

    if mode == 'text':
        if rgba:
            _set_color_text(row, rgba)
        return

    if mode == 'bar':
        # Reserve the (transparent) bar on every row so coloured and uncoloured
        # rows keep the same content offset; colour it only when set. The
        # ``color-bar-colored`` marker (only on rows with an actual colour) is
        # what pins the sharp leading edge — uncoloured rows round both sides.
        row.add_css_class("color-bar")
        if rgba:
            row.add_css_class("color-bar-colored")
            _set_bar_card_color(row, rgba)
        return

    if not rgba:
        return

    if mode == 'badge':
        row._update_color_badge(rgba)
        row.color_badge.set_visible(True)
    else:  # fill
        row.add_css_class("tinted")
        _set_tint_card_color(row, _fill_rgba(rgba) or rgba)

# ---------------------------------------------------------------------------
# Row widgets
# ---------------------------------------------------------------------------


def _drag_bar_geometry(width, height):
    """Geometry for the drop bar + leading cap, given the widget size.

    Returns ``(bar_x, bar_y, bar_w, bar_h, cap_cx, cap_cy, cap_r)``. The bar is a
    horizontal pill inset from both edges; the cap is a filled node at its
    leading (left) end. Degenerate widths clamp to a non-negative bar.
    """
    bar_h = min(_DROP_BAR_THICKNESS, height)
    bar_y = max(0, (height - bar_h) / 2)
    bar_x = _DROP_BAR_INSET_LEFT
    bar_w = max(0, width - _DROP_BAR_INSET_LEFT - _DROP_BAR_INSET_RIGHT)
    cap_r = min(_DROP_BAR_CAP_RADIUS, height / 2)
    cap_cx = bar_x
    cap_cy = height / 2
    return (bar_x, bar_y, bar_w, bar_h, cap_cx, cap_cy, cap_r)


def _show_row_drop_indicator(row: Gtk.ListBoxRow, top: bool) -> None:
    """Show the row's top or bottom :class:`DragIndicator`, creating it first.

    Rows are built in bulk and only a handful are ever dropped on, so each
    indicator is added to the row's vertical box the first time it is needed:
    the top one before every other child, the bottom one after them.
    """
    attr = "drop_indicator_top" if top else "drop_indicator_bottom"
    indicator = getattr(row, attr)
    if indicator is None:
        box = getattr(row, "_main_box", None) or row.get_child()
        if box is None:
            return
        indicator = DragIndicator()
        if top:
            box.prepend(indicator)
        else:
            box.append(indicator)
        setattr(row, attr, indicator)
    indicator.set_visible(True)


def _hide_row_drop_indicators(row: Gtk.ListBoxRow) -> None:
    for indicator in (row.drop_indicator_top, row.drop_indicator_bottom):
        if indicator is not None:
            indicator.set_visible(False)


class DragIndicator(Gtk.Widget):
    """Custom widget showing the between-rows drop position.

    Draws a thick rounded accent bar with a soft glow and a round leading cap
    (the insertion caret), rather than a faint hairline. Shared by GroupRow and
    ConnectionRow; it only renders space when made visible during a drag.
    """

    def __init__(self):
        super().__init__()
        self.set_size_request(-1, _DROP_BAR_HEIGHT)
        self.set_visible(False)

    def _accent_color(self):
        """Theme accent (accent_bg_color), falling back to Adwaita blue."""
        rgba = None
        try:
            found, looked = self.get_style_context().lookup_color("accent_bg_color")
            if found:
                rgba = looked
        except Exception:
            rgba = None
        if rgba is None:
            rgba = Gdk.RGBA()
            rgba.parse(_DROP_BAR_FALLBACK_ACCENT)
        return rgba

    def do_snapshot(self, snapshot):
        width = self.get_width()
        height = self.get_height()
        if width <= 0 or height <= 0:
            return

        (bar_x, bar_y, bar_w, bar_h,
         cap_cx, cap_cy, cap_r) = _drag_bar_geometry(width, height)
        if bar_w <= 0:
            return

        accent = self._accent_color()

        bar_rect = Graphene.Rect()
        bar_rect.init(bar_x, bar_y, bar_w, bar_h)
        bar_rounded = Gsk.RoundedRect()
        bar_rounded.init_from_rect(bar_rect, bar_h / 2)

        # Pill-shaped accent bar.
        snapshot.push_rounded_clip(bar_rounded)
        snapshot.append_color(accent, bar_rect)
        snapshot.pop()

        # Round leading cap (the insertion caret node).
        if cap_r > 0:
            cap_rect = Graphene.Rect()
            cap_rect.init(cap_cx - cap_r, cap_cy - cap_r, cap_r * 2, cap_r * 2)
            cap_rounded = Gsk.RoundedRect()
            cap_rounded.init_from_rect(cap_rect, cap_r)
            snapshot.push_rounded_clip(cap_rounded)
            snapshot.append_color(accent, cap_rect)
            snapshot.pop()


class SectionHeaderRow(Gtk.ListBoxRow):
    """Dimmed, collapsible list chrome for the Groups / Ungrouped sections.

    Not a real group: no drag, no context-menu actions, not selectable. Click
    (or the chevron) expands/collapses the rows registered via
    :meth:`add_child_row`. Expanded state is persisted under
    ``ui.sidebar_section_expanded``.
    """

    is_section_header = True
    EXPANDED_SETTING = "ui.sidebar_section_expanded"

    __gsignals__ = {
        "section-toggled": (GObject.SignalFlags.RUN_FIRST, None, (str, bool)),
    }

    def __init__(self, section_id: str, title: str, config=None):
        super().__init__()
        self.section_id = section_id
        self._title = title
        self.config = config
        self._child_rows: List[Gtk.ListBoxRow] = []
        self._expanded = self._load_expanded()

        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        # Match Full row start inset so section labels line up with root rows.
        content.set_margin_start(0)
        content.set_margin_end(8)
        content.set_margin_top(4)
        content.set_margin_bottom(2)
        self._content = content

        self.name_label = Gtk.Label(label=title)
        self.name_label.set_halign(Gtk.Align.START)
        self.name_label.set_hexpand(True)
        self.name_label.set_xalign(0.0)
        self.name_label.add_css_class("caption-heading")
        self.name_label.add_css_class("dim-label")
        self.name_label.add_css_class("sidebar-section-label")
        content.append(self.name_label)

        from sshpilot import icon_utils

        self.expand_button = Gtk.Button()
        icon_utils.set_button_icon(self.expand_button, "pan-end-symbolic")
        self.expand_button.add_css_class("flat")
        self.expand_button.add_css_class("group-expand-button")
        # Match the section title: chrome, not folder chrome.
        self.expand_button.add_css_class("dim-label")
        self.expand_button.set_can_focus(False)
        self.expand_button.connect("clicked", self._on_expand_clicked)
        content.append(self.expand_button)

        self.set_child(content)
        self.add_css_class("sidebar-section-header")
        # Transparent chrome: never look like a card/folder row.
        self.remove_css_class("card")
        self.set_selectable(False)
        self.set_activatable(True)
        self.set_can_focus(True)

        self._update_display()

    def _load_expanded(self) -> bool:
        config = self.config
        if config is None:
            return True
        try:
            state = config.get_setting(self.EXPANDED_SETTING, {}) or {}
            if self.section_id in state:
                return bool(state[self.section_id])
        except Exception:
            logger.debug("Failed to load section expand state", exc_info=True)
        return True

    def _persist_expanded(self) -> None:
        config = self.config
        if config is None:
            return
        try:
            state = dict(config.get_setting(self.EXPANDED_SETTING, {}) or {})
            state[self.section_id] = bool(self._expanded)
            config.set_setting(self.EXPANDED_SETTING, state)
        except Exception:
            logger.debug("Failed to persist section expand state", exc_info=True)

    def add_child_row(self, row: Gtk.ListBoxRow) -> None:
        """Track a direct child of this section for in-place expand/collapse."""
        self._child_rows.append(row)

    def apply_descendant_visibility(self) -> None:
        """Show or hide section children without rebuilding the sidebar."""
        visible = bool(self._expanded)
        for row in self._child_rows:
            row.set_visible(visible)
            if hasattr(row, "apply_descendant_visibility"):
                # Nested groups keep their own expand state under the section.
                row.apply_descendant_visibility(visible)

    def _update_display(self) -> None:
        from sshpilot import icon_utils

        if self._expanded:
            icon_utils.set_button_icon(self.expand_button, "pan-down-symbolic")
        else:
            icon_utils.set_button_icon(self.expand_button, "pan-end-symbolic")
        set_accessible_name(self, self._title)
        set_accessible_expanded(self, self._expanded)
        set_accessible_name(
            self.expand_button,
            _("Collapse section") if self._expanded else _("Expand section"),
        )

    def _on_expand_clicked(self, _button) -> None:
        self._toggle_expand()

    def _toggle_expand(self) -> None:
        self.set_expanded(not self._expanded)
        self.emit("section-toggled", self.section_id, self._expanded)

    def set_expanded(self, expanded: bool) -> None:
        if self._expanded == expanded:
            return
        self._expanded = expanded
        self._persist_expanded()
        self._update_display()
        self.apply_descendant_visibility()

def _set_child_with_grip(row: Gtk.ListBoxRow, main_box: Gtk.Box) -> None:
    """Give *row* its main box, with a drag grip as the first item of its
    content, so it gets the row's own spacing whatever follows it (a group
    dot, a connection icon) and however deep the row is indented. Faint,
    brighter on hover (CSS ``.sidebar-drag-grip``), as Advanced
    Configuration's blocks. Shown only while the sidebar is wide enough and
    not compact (``MainWindow._apply_sidebar_row_actions``), as the row
    buttons are. A hint only: the row's own whole-row drag is unchanged,
    and pressing the grip starts it as pressing the row does.
    ``row._main_box`` is the box (drop indicators and indentation)."""
    from sshpilot import icon_utils

    row._main_box = main_box
    grip = icon_utils.new_image_from_icon_name("list-drag-handle-symbolic")
    grip.add_css_class("sidebar-drag-grip")
    grip.set_valign(Gtk.Align.CENTER)
    grip.set_cursor_from_name("grab")
    grip.set_tooltip_text(_("Drag to reorder"))
    row.drag_grip = grip
    content = main_box.get_first_child()
    if content is not None:
        content.prepend(grip)
    row.set_child(main_box)


class GroupRow(Gtk.ListBoxRow):
    """Row widget for group headers."""

    __gsignals__ = {
        "group-toggled": (GObject.SignalFlags.RUN_FIRST, None, (str, bool)),
    }

    def __init__(self, group_info: Dict, group_manager: GroupManager, connections_dict: Dict | None = None):
        super().__init__()
        _install_sidebar_color_css()
        config = getattr(group_manager, 'config', None)
        _apply_sidebar_row_style(self, config)
        self.group_info = group_info
        self.group_manager = group_manager
        self.group_id = group_info["id"]
        self.connections_dict = connections_dict or {}
        self._tint_provider = None
        self._color_badge_provider = None
        self._tint_provider = None
        self._color_badge_provider = None
        self._member_rows = []
        self._child_group_rows = []

        # Main container; drop indicators are added on first use.
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.drop_indicator_top = None
        self.drop_indicator_bottom = None

        # Main content
        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        _apply_sidebar_row_density(content, config)
        # Kept so set_indentation() can offset nested group headers.
        self._content = content
        self._content_margin_base = content.get_margin_start()
        self._content_spacing_base = content.get_spacing()
        self._indent_level = 0

        from sshpilot import icon_utils
        self.color_dot = _create_color_dot("big-dot-symbolic")
        content.append(self.color_dot)

        # Same leading slot as color_dot (mutually exclusive via _apply_row_color).
        self.color_badge = icon_utils.new_image_from_icon_name("tag-symbolic")
        self.color_badge.add_css_class("sidebar-color-badge")
        self.color_badge.set_icon_size(Gtk.IconSize.NORMAL)
        self.color_badge.set_valign(Gtk.Align.CENTER)
        self.color_badge.set_visible(False)
        content.append(self.color_badge)

        icon = icon_utils.new_image_from_icon_name("folder-symbolic")
        icon.set_icon_size(Gtk.IconSize.NORMAL)
        icon.set_valign(Gtk.Align.CENTER)  # Center vertically relative to text
        config = getattr(self.group_manager, 'config', None)
        compact = _sidebar_is_compact(config)
        show_group_icon = (
            False if compact
            else (config.get_setting('ui.sidebar_show_group_icon', True) if config else True)
        )
        icon.set_visible(show_group_icon)
        content.append(icon)
        self.icon = icon

        info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        info_box.set_hexpand(True)
        info_box.set_valign(Gtk.Align.CENTER)  # Center vertically relative to icon
        self._info_box = info_box

        self.name_label = Gtk.Label()
        self.name_label.set_halign(Gtk.Align.START)
        self.name_label.set_xalign(0.0)  # Left-align text within label (default is 0.5/center)
        self.name_label.set_valign(Gtk.Align.CENTER)  # Center vertically when count label is hidden
        # Ellipsize when text exceeds available width
        # Per GTK4 docs: For ellipsizing labels, width-chars sets minimum width,
        # max-width-chars limits natural width. Both help control size allocation.
        # Labels with ellipsize need hexpand to fill available space and ellipsize properly.
        self.name_label.set_hexpand(True)
        self.name_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.name_label.set_width_chars(FULL_LABEL_MIN_CHARS)
        self.name_label.set_max_width_chars(FULL_LABEL_MAX_CHARS)
        info_box.append(self.name_label)

        self.count_label = Gtk.Label()
        self.count_label.set_halign(Gtk.Align.START)
        self.count_label.set_xalign(0.0)  # Left-align text within label (default is 0.5/center)
        self.count_label.add_css_class("dim-label")
        # Ellipsize when text exceeds available width
        # Per GTK4 docs: For ellipsizing labels, width-chars sets minimum width,
        # max-width-chars limits natural width. Both help control size allocation.
        # Labels with ellipsize need hexpand to fill available space and ellipsize properly.
        self.count_label.set_hexpand(True)
        self.count_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.count_label.set_width_chars(FULL_LABEL_MIN_CHARS)
        self.count_label.set_max_width_chars(FULL_LABEL_MAX_CHARS)
        # Set initial visibility based on preference
        config = getattr(self.group_manager, 'config', None)
        show_group_count = (
            False if compact
            else (config.get_setting('ui.sidebar_show_group_count', False) if config else False)
        )
        self.count_label.set_visible(show_group_count)
        info_box.append(self.count_label)
        _apply_sidebar_title_centering(
            info_box, self.name_label, single_line=not show_group_count
        )

        content.append(info_box)

        # Split-view button — revealed on hover with its width reserved, so
        # hovering never reflows the row. Parked in a height-only stack so
        # shedding it (preference off, or a sidebar narrower than
        # ``window._ROW_ACTIONS_MIN_WIDTH``) frees the width without collapsing
        # the row — the button is taller than the labels beside it. Editing
        # the group is a context-menu item ("Edit Group" / "Rename Tag…").
        # Compact mode drops the slot entirely so group height matches
        # connection rows (title + color only).
        self._actions_reserved = True
        self.split_view_button = icon_utils.new_button_from_icon_name("view-grid-symbolic")
        self.split_view_button.add_css_class("flat")
        label_icon_button(self.split_view_button, _("Open in Split View"))
        self.split_view_button.set_valign(Gtk.Align.CENTER)
        self.split_view_button.set_opacity(0.0)
        self.split_view_button.connect("clicked", self._on_split_view_clicked)
        self._split_view_slot = _make_row_action_slot(self.split_view_button)
        if compact:
            # Drop height reservation immediately — empty stack pages are as
            # tall as the button and would top-align the title beside them.
            self._split_view_slot.set_visible(False)
        content.append(self._split_view_slot)

        # Set up hover events to show/hide buttons
        self._setup_hover_buttons()

        self.expand_button = Gtk.Button()
        icon_utils.set_button_icon(self.expand_button, "pan-end-symbolic")
        self.expand_button.add_css_class("flat")
        self.expand_button.add_css_class("group-expand-button")
        self.expand_button.set_can_focus(False)
        self.expand_button.connect("clicked", self._on_expand_clicked)
        content.append(self.expand_button)

        # Add drop target indicator (initially hidden)
        self.drop_target_indicator = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.drop_target_indicator.set_halign(Gtk.Align.CENTER)
        self.drop_target_indicator.set_margin_top(4)
        self.drop_target_indicator.set_margin_bottom(4)
        self.drop_target_indicator.add_css_class("drop-target-indicator")
        
        drop_icon = icon_utils.new_image_from_icon_name("list-add-symbolic")
        drop_icon.set_icon_size(Gtk.IconSize.NORMAL)
        self.drop_target_indicator.append(drop_icon)
        
        drop_label = Gtk.Label()
        drop_label.set_markup(_("<b>Add to Group</b>"))
        self.drop_target_indicator.append(drop_label)
        
        self.drop_target_indicator.set_visible(False)
        self.drop_target_indicator.set_can_target(False)

        main_box.append(content)
        main_box.append(self.drop_target_indicator)

        _set_child_with_grip(self, main_box)
        self.set_selectable(True)
        self.set_can_focus(True)

        self._update_display()
        self._setup_drag_source()
        self._setup_double_click_gesture()

    # -- internal helpers -------------------------------------------------

    def _update_display(self):
        from sshpilot import icon_utils
        expanded = bool(self.group_info.get("expanded", True))
        if expanded:
            icon_utils.set_button_icon(self.expand_button, "pan-down-symbolic")
        else:
            icon_utils.set_button_icon(self.expand_button, "pan-end-symbolic")

        actual_connections = [
            c
            for c in self.group_info.get("connections", [])
            if c in self.connections_dict
        ]
        count = len(actual_connections)
        raw_name = str(self.group_info['name'])
        group_name = GLib.markup_escape_text(raw_name)
        self.name_label.set_markup(f"<b>{group_name}</b>")
        connection_count = ngettext(
            "{count} connection", "{count} connections", count
        ).format(count=count)
        self.count_label.set_text(connection_count)
        # The header's text lives in child labels, so GTK leaves the list item
        # itself unnamed; say what the row is as well as which group it is.
        set_accessible_name(self, self._accessible_row_name(raw_name))
        set_accessible_description(
            self, connection_count
        )
        set_accessible_expanded(self, expanded)
        # The chevron is icon-only; name it after what activating it does, so
        # it reads correctly and matches the row's expanded state. Name only —
        # it has never carried a tooltip, and this is not the place to add one.
        set_accessible_name(
            self.expand_button,
            _("Collapse group") if expanded else _("Expand group"),
        )
        self._apply_group_color_style()


    def _accessible_row_name(self, group_name: str) -> str:
        """What this row is, for AT-SPI. Overridden by tag sections."""
        return _("Connection group: {name}").format(name=group_name)

    def _on_expand_clicked(self, button):
        self._toggle_expand()

    def _setup_drag_source(self):
        drag_source = Gtk.DragSource()
        drag_source.set_actions(Gdk.DragAction.MOVE)
        drag_source.connect("prepare", self._on_drag_prepare)
        drag_source.connect("drag-begin", self._on_drag_begin)
        drag_source.connect("drag-end", self._on_drag_end)
        self.add_controller(drag_source)
        # Store reference for cleanup
        self._drag_source = drag_source

    def _on_drag_prepare(self, source, x, y):
        # JSON string — TYPE_PYOBJECT crashes macOS pasteboard (issues #704/#876).
        return content_provider_for_payload(
            {"type": "group", "group_id": self.group_id}
        )

    def _on_drag_begin(self, source, drag):
        # macOS string payloads render as drag text unless we set an icon.
        set_internal_drag_icon(
            source,
            self,
            drag=drag,
            icon_name="folder-symbolic",
            label=str(self.group_info.get("name") or ""),
        )
        try:
            window = self.get_root()
            if window:
                if hasattr(window, "_dragged_connections"):
                    delattr(window, "_dragged_connections")
                # Track which group is being dragged
                window._dragged_group_id = self.group_id
        except Exception as e:
            logger.error(f"Error in group drag begin: {e}")

    def _on_drag_end(self, source, drag, delete_data):
        try:
            window = self.get_root()
            if window:
                # Clear the dragged group tracking
                if hasattr(window, "_dragged_group_id"):
                    delattr(window, "_dragged_group_id")
                _hide_ungrouped_area(window)
                # Drop/leave normally clean these; cover cancel-without-leave.
                if getattr(window, "_drag_in_progress", False):
                    _clear_drop_indicator(window)
                    window._drag_in_progress = False
                    if hasattr(window, "connection_list"):
                        window.connection_list.set_selection_mode(
                            Gtk.SelectionMode.MULTIPLE
                        )
        except Exception as e:
            logger.error(f"Error in group drag end: {e}")

    def _setup_double_click_gesture(self):
        # Double-click is handled centrally by the ListBox row-activated path
        # (see MainWindow.on_connection_activated). Keeping a second row-local
        # gesture here causes duplicate toggle paths.
        pass

    def _toggle_expand(self):
        expanded = not self.group_info.get("expanded", True)
        self._update_expansion(expanded)
        # The user toggle handler completes pending rows before applying visibility.
        self.emit("group-toggled", self.group_id, expanded)

    def set_expanded(self, expanded: bool) -> None:
        if self.group_info.get("expanded", True) != expanded:
            self._update_expansion(expanded)
            self.apply_descendant_visibility(self.get_visible())

    def _update_expansion(self, expanded: bool) -> None:
        self.group_info["expanded"] = expanded
        self._persist_expanded(expanded)
        self._update_display()

    def _persist_expanded(self, expanded: bool) -> None:
        self.group_manager.set_group_expanded(self.group_id, expanded)

    def set_indentation(self, level: int) -> None:
        """Indent a nested group header to match its depth in the tree."""
        try:
            self._indent_level = max(0, int(level or 0))
        except (TypeError, ValueError):
            self._indent_level = 0
        self._apply_indentation()

    def _apply_indentation(self) -> None:
        """Shift the whole header card right by its depth in the tree."""
        content = getattr(self, '_content', None)
        if content is None:
            return

        indent_px = max(0, getattr(self, '_indent_level', 0)) * _GROUP_ROW_INDENT_WIDTH
        self.set_margin_start(indent_px)
        content.set_margin_start(getattr(self, '_content_margin_base', 0))

    def add_member_row(self, row: Gtk.ListBoxRow) -> None:
        """Track a direct member row for in-place expand/collapse."""
        self._member_rows.append(row)

    def add_child_group_row(self, row: "GroupRow") -> None:
        """Track a direct child group row for in-place expand/collapse."""
        self._child_group_rows.append(row)

    def apply_descendant_visibility(self, parent_visible: bool = True) -> None:
        """Show or hide child rows without rebuilding the whole sidebar."""
        expanded = bool(self.group_info.get("expanded", True))
        descendants_visible = parent_visible and expanded

        for row in getattr(self, "_member_rows", None) or []:
            row.set_visible(descendants_visible)

        for row in getattr(self, "_child_group_rows", None) or []:
            row.set_visible(descendants_visible)
            if hasattr(row, "apply_descendant_visibility"):
                row.apply_descendant_visibility(descendants_visible)

    def _on_split_view_clicked(self, button):
        """Open all connections in this group as a split-view tab."""
        try:
            window = self.get_root()
            if window and hasattr(window, 'on_open_group_in_split_view_action'):
                window._context_menu_group_row = self
                window.on_open_group_in_split_view_action(None, None)
        except Exception as e:
            logger.error(f"Error opening group in split view {self.group_id}: {e}")

    def _setup_hover_buttons(self):
        """Set up hover events to show/hide the split-view button."""
        self._is_hovering_row = False

        motion_controller = Gtk.EventControllerMotion()
        motion_controller.connect("enter", self._on_row_enter_actions)
        motion_controller.connect("leave", self._on_row_leave_actions)
        self.add_controller(motion_controller)

        btn = self.split_view_button
        if btn:
            mc = Gtk.EventControllerMotion()
            mc.connect("enter", self._on_button_enter_action)
            mc.connect("leave", self._on_button_leave_action)
            btn.add_controller(mc)

        self._reveal_row_actions(False)

    def _on_row_enter_actions(self, controller, x, y):
        self._is_hovering_row = True
        self._reveal_row_actions(True)

    def _on_row_leave_actions(self, controller):
        self._is_hovering_row = False
        GLib.timeout_add(100, self._maybe_hide_row_actions)

    def _on_button_enter_action(self, controller, x, y):
        self._is_hovering_row = True
        self._reveal_row_actions(True)

    def _on_button_leave_action(self, controller):
        self._is_hovering_row = False
        GLib.timeout_add(100, self._maybe_hide_row_actions)

    def _split_view_button_enabled(self) -> bool:
        """Whether Preferences allows the group-row split-view hover button."""
        config = getattr(self.group_manager, 'config', None)
        if config is None or _sidebar_is_compact(config):
            return False
        try:
            return bool(config.get_setting('ui.sidebar_show_split_view_button', False))
        except Exception:
            return False

    def _pointer_is_on_row(self) -> bool:
        """Whether the row's hover latch currently says the pointer is here."""
        return bool(getattr(self, '_is_hovering_row', False))

    def _reveal_row_actions(self, revealed: bool) -> None:
        """Fade the split-view action in or out of its reserved space.

        The slot's button page is up only while the action is reserved
        (:meth:`set_actions_reserved`, Sidebar preference on); opacity then
        tracks the pointer so hovering never reflows the row. Otherwise the
        empty page stays up — zero width, but the same height as the button,
        so shedding the action never collapses the row.

        Compact mode hides the slot entirely so group rows stay title-height.
        """
        slot = getattr(self, '_split_view_slot', None)
        btn = getattr(self, 'split_view_button', None)
        if slot is None or btn is None:
            return
        reserved = (getattr(self, '_actions_reserved', True)
                    and self._split_view_button_enabled())
        if not reserved and _sidebar_is_compact(
            getattr(self.group_manager, 'config', None)
        ):
            slot.set_visible(False)
            btn.set_opacity(0.0)
            return
        slot.set_visible(True)
        slot.set_visible_child_name(
            ROW_ACTION_SLOT_BUTTON if reserved else ROW_ACTION_SLOT_EMPTY)
        btn.set_opacity(1.0 if (reserved and revealed) else 0.0)

    def apply_sidebar_mode(self) -> None:
        """Re-apply compact/full chrome after Preferences ▸ Sidebar Mode changes."""
        config = getattr(self.group_manager, 'config', None)
        compact = _sidebar_is_compact(config)
        content = getattr(self, '_content', None)
        if content is not None:
            _apply_sidebar_row_density(content, config)
            self._content_margin_base = content.get_margin_start()
            self._content_spacing_base = content.get_spacing()
            self._apply_indentation()
        if hasattr(self, 'expand_button') and self.expand_button is not None:
            # Keep the expand chevron in both Full and Compact modes.
            self.expand_button.set_visible(True)
        show_count = False
        if not compact and config is not None:
            try:
                show_count = bool(config.get_setting('ui.sidebar_show_group_count', False))
            except Exception:
                show_count = False
        if hasattr(self, '_info_box') and hasattr(self, 'name_label'):
            _apply_sidebar_title_centering(
                self._info_box,
                self.name_label,
                single_line=not show_count,
            )
        self._reveal_row_actions(self._pointer_is_on_row())

    def set_actions_reserved(self, reserved: bool) -> None:
        """Keep the split-view action's reserved width, or shed it.

        Reserved is the resting state. A sidebar too narrow to afford the 34px
        drops the button's width instead of squeezing the group name to an
        ellipsis — the group row is what sets the sidebar's minimum width, so
        this is also what lets the divider go on past it. Height stays either
        way via the empty slot page.
        """
        reserved = bool(reserved)
        if reserved == getattr(self, '_actions_reserved', True):
            return
        self._actions_reserved = reserved
        self._reveal_row_actions(getattr(self, '_is_hovering_row', False))

    def _maybe_hide_row_actions(self):
        if not self._is_hovering_row:
            self._reveal_row_actions(False)
        return False

    def _apply_group_color_style(self):
        # Keep our own colour when set; otherwise inherit the nearest coloured
        # ancestor so nested groups read as part of their parent. When "Use
        # Group Color for Child Rows" is on, the top-level coloured ancestor
        # overrides every colour below it, matching the connection rows.
        config = getattr(self.group_manager, 'config', None)
        rgba = _resolve_group_color_by_id(
            self.group_manager, self.group_id,
            _child_rows_use_group_color(config),
        )
        config = getattr(self.group_manager, 'config', None)
        mode = _get_color_display_mode(config) if config else 'fill'
        _apply_row_color(self, mode, rgba)

    def _update_color_badge(self, rgba: Gdk.RGBA):
        r = int(rgba.red * 255)
        g = int(rgba.green * 255)
        b = int(rgba.blue * 255)
        color_hex = f"#{r:02x}{g:02x}{b:02x}"

        css_data = f"""
        image.sidebar-color-badge {{
          color: {_standalone_glyph_color(color_hex)};
        }}
        """

        if self._color_badge_provider:
            try:
                self.color_badge.get_style_context().remove_provider(self._color_badge_provider)
            except Exception:
                pass

        self._color_badge_provider = Gtk.CssProvider()
        self._color_badge_provider.load_from_data(css_data.encode('utf-8'))
        self.color_badge.get_style_context().add_provider(
            self._color_badge_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
        )

        # Remove any accent classes that might add background color
        for cls in ("accent-red", "accent-blue", "accent-green", "accent-orange", "accent-purple", "accent-cyan", "accent-gray"):
            self.color_badge.remove_css_class(cls)

    def show_drop_indicator(self, top: bool):
        """Show drop indicator line"""
        self.hide_drop_indicators()
        _show_row_drop_indicator(self, top)

    def hide_drop_indicators(self):
        """Hide all drop indicator lines"""
        _hide_row_drop_indicators(self)
        self.show_group_highlight(False)

    def show_group_highlight(self, show: bool):
        """Show/hide group highlight for 'add to group' drop indication."""
        if show:
            self.add_css_class("drop-target-group")
            self.drop_target_indicator.set_visible(True)
        else:
            self.remove_css_class("drop-target-group")
            self.drop_target_indicator.set_visible(False)

    def apply_row_style(self, flat: bool | None = None) -> None:
        config = getattr(self.group_manager, 'config', None)
        _apply_sidebar_row_style(self, config, flat=flat)

class TagGroupRow(GroupRow):
    """Virtual, read-only group row derived from connection tags.

    Synthesized from a ``make_tag_group_info`` dict at sidebar rebuild time;
    supports expand/collapse only and never mutates GroupManager.
    """

    EXPANDED_SETTING = "ui.tag_groups_expanded"

    def __init__(self, group_info: Dict, group_manager: GroupManager, connections_dict=None):
        super().__init__(group_info, group_manager, connections_dict)
        self.is_tag_group = True
        # Tag group headers always use osd style (never card/flat).
        self.remove_css_class("card")
        self.remove_css_class("navigation-sidebar")
        self.add_css_class("osd")
        self.icon.set_from_icon_name("tag-symbolic")
        # Renaming a tag is a context-menu item ("Rename Tag…", and absent on
        # the synthetic Untagged section); the inherited split-view button
        # works as-is — the action only reads group_info['connections'] /
        # ['name'], so a synthetic group is fine.

    def _accessible_row_name(self, group_name: str) -> str:
        # A tag section is not a user-created group; don't call it one.
        return _("Tag: {name}").format(name=group_name)

    def apply_row_style(self, flat: bool | None = None) -> None:
        # Tag group headers always use osd styling.
        return

    def _setup_drag_source(self):
        # Tag groups cannot be dragged or reordered.
        self._drag_source = None

    def _setup_double_click_gesture(self):
        # Double-click already toggles via the ListBox row-activated path
        # (on_connection_activated -> _toggle_expand). The base class's own
        # click gesture would make it toggle twice — for real groups that
        # second toggle is masked by the full rebuild destroying the row, but
        # tag rows survive their in-place toggle, so the gesture must go.
        pass

    def _update_display(self):
        super()._update_display()
        raw_name = str(self.group_info.get("name", ""))
        raw_prefix = str(self.group_info.get("prefix", "#"))
        name = GLib.markup_escape_text(raw_name)
        prefix = GLib.markup_escape_text(raw_prefix)
        self.name_label.set_markup(f"<b>{prefix}{name}</b>")

    def _toggle_expand(self):
        self.set_expanded(not self.group_info.get("expanded", True))

    def _persist_expanded(self, expanded: bool) -> None:
        # The tag group only exists in the sidebar.
        config = getattr(self.group_manager, "config", None)
        if config is not None:
            try:
                state = dict(config.get_setting(self.EXPANDED_SETTING, {}) or {})
                state[self.group_info.get("tag_key", "")] = expanded
                config.set_setting(self.EXPANDED_SETTING, state)
            except Exception:
                logger.debug("Failed to persist tag group state", exc_info=True)


class ConnectionRow(Gtk.ListBoxRow):
    """Row widget for connection list."""

    def __init__(
        self,
        connection: Connection,
        group_manager: GroupManager,
        config,
        file_manager_callback=None,
        status_resolver=None,
        display_group_id: Optional[str] = None,
        in_tag_section: bool = False,
        dashboard_callback=None,
    ):
        super().__init__()
        _install_sidebar_color_css()
        self.connection = connection
        self.group_manager = group_manager
        self.config = config
        self._group_id = display_group_id
        self._in_tag_section = in_tag_section
        _apply_sidebar_row_style(self, config, in_tag_section=in_tag_section)
        self._file_manager_callback = file_manager_callback
        self._dashboard_callback = dashboard_callback
        self._status_resolver = status_resolver
        self._tint_provider = None
        self._color_badge_provider = None
        self._color_dot_provider = None
        # Port-forwarding indicator stays until a narrow sidebar sheds it
        # (``set_indicators_reserved``) so the nickname can keep its
        # ``FULL_LABEL_MIN_CHARS`` floor.
        self._indicators_reserved = True
        self._indent_level = 0
        self._row_margin_base = None
        self._content_margin_base = None
        self._content_spacing_base = 12

        # Main container; drop indicators are added on first use.
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.drop_indicator_top = None
        self.drop_indicator_bottom = None

        # Content container
        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._content_box = content
        _apply_sidebar_row_density(content, config)
        self._content_margin_base = content.get_margin_start()
        self._content_spacing_base = content.get_spacing()

        from sshpilot import icon_utils
        self.color_dot = _create_color_dot()
        content.append(self.color_dot)

        # Same leading slot as color_dot (mutually exclusive via _apply_row_color).
        self.color_badge = icon_utils.new_image_from_icon_name("tag-symbolic")
        self.color_badge.add_css_class("sidebar-color-badge")
        self.color_badge.set_icon_size(Gtk.IconSize.NORMAL)
        self.color_badge.set_valign(Gtk.Align.CENTER)
        self.color_badge.set_visible(False)
        content.append(self.color_badge)

        self.connection_icon = icon_utils.new_image_from_icon_name("sshpilot-connection-symbolic")
        self.connection_icon.set_icon_size(Gtk.IconSize.NORMAL)
        self.connection_icon.set_valign(Gtk.Align.CENTER)  # Center vertically relative to text
        # Set initial visibility based on preference
        compact = _sidebar_is_compact(self.config)
        show_connection_icon = (
            False if compact
            else self.config.get_setting('ui.sidebar_show_connection_icon', True)
        )
        self.connection_icon.set_visible(show_connection_icon)
        content.append(self.connection_icon)

        info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        info_box.set_hexpand(True)
        info_box.set_valign(Gtk.Align.CENTER)  # Center vertically relative to icon
        self._info_box = info_box

        self.nickname_label = Gtk.Label()
        connection_name = getattr(connection, "display_name", None) or connection.nickname
        # Plain text, not bold: bold is the group headers' way of standing out
        # from the connections under them. Plain set_text() also keeps a name
        # with '<' or '&' in it out of the markup parser.
        self.nickname_label.set_text(connection_name)
        # Fill, not start: a start-aligned label stops at max-width-chars even
        # when the row has room for more of the name.
        self.nickname_label.set_halign(Gtk.Align.FILL)
        self.nickname_label.set_xalign(0.0)  # Left-align text within label (default is 0.5/center)
        self.nickname_label.set_valign(Gtk.Align.CENTER)  # Center vertically when host label is hidden
        # Ellipsize when text exceeds available width
        # Per GTK4 docs: For ellipsizing labels, width-chars sets minimum width,
        # max-width-chars limits natural width. Both help control size allocation.
        # Labels with ellipsize need hexpand to fill available space and ellipsize properly.
        self.nickname_label.set_hexpand(True)
        self.nickname_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.nickname_label.set_width_chars(FULL_LABEL_MIN_CHARS)
        self.nickname_label.set_max_width_chars(FULL_LABEL_MAX_CHARS)
        info_box.append(self.nickname_label)

        self.host_label = Gtk.Label()
        self.host_label.set_halign(Gtk.Align.START)
        self.host_label.set_xalign(0.0)  # Left-align text within label (default is 0.5/center)
        self.host_label.add_css_class("dim-label")
        # Ellipsize when text exceeds available width
        # Per GTK4 docs: For ellipsizing labels, width-chars sets minimum width,
        # max-width-chars limits natural width. Both help control size allocation.
        # Labels with ellipsize need hexpand to fill available space and ellipsize properly.
        self.host_label.set_hexpand(True)
        self.host_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.host_label.set_width_chars(FULL_LABEL_MIN_CHARS)
        self.host_label.set_max_width_chars(FULL_LABEL_MAX_CHARS)
        self._apply_host_label_text()
        # Set initial visibility based on preference
        show_user_hostname = (
            False if compact
            else self.config.get_setting('ui.sidebar_show_user_hostname', False)
        )
        self.host_label.set_visible(show_user_hostname)
        info_box.append(self.host_label)
        _apply_sidebar_title_centering(
            info_box, self.nickname_label, single_line=not show_user_hostname
        )

        # The name and the hover actions share a box without spacing, so the
        # actions cost the name nothing at all while they are hidden.
        name_area = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        name_area.append(info_box)
        content.append(name_area)

        self.indicator_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.indicator_box.set_halign(Gtk.Align.CENTER)
        self.indicator_box.set_valign(Gtk.Align.CENTER)
        content.append(self.indicator_box)

        # Hover actions (Manage Files, Dashboard) — in the layout only while
        # the pointer is on the row, so the name has the full width at rest and
        # shortens on hover if it must. Each button is parked in a height-only
        # stack; see _reveal_hover_actions for how the row keeps its height and
        # minimum width. Compact mode drops the actions (title-only rows).
        self._hover_actions_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=_ROW_ACTIONS_SPACING)
        self._hover_actions_box.set_valign(Gtk.Align.CENTER)

        self.file_manager_button = icon_utils.new_button_from_icon_name("file-cabinet-symbolic")
        self.file_manager_button.add_css_class("flat")
        self.file_manager_button.add_css_class("file-manager-button")
        label_icon_button(self.file_manager_button, _("Manage Files"))
        self.file_manager_button.set_valign(Gtk.Align.CENTER)
        self.file_manager_button.set_opacity(0.0)
        if file_manager_callback:
            self.file_manager_button.connect("clicked", self._on_file_manager_clicked)
        self._file_manager_slot = _make_row_action_slot(self.file_manager_button)
        self._hover_actions_box.append(self._file_manager_slot)

        # Dashboard button — on for new installs (see core/settings/defaults).
        self.dashboard_button = icon_utils.new_button_from_icon_name("info-outline-symbolic")
        self.dashboard_button.add_css_class("flat")
        self.dashboard_button.add_css_class("file-manager-button")
        label_icon_button(self.dashboard_button, _("Dashboard"))
        self.dashboard_button.set_valign(Gtk.Align.CENTER)
        self.dashboard_button.set_opacity(0.0)
        if dashboard_callback:
            self.dashboard_button.connect("clicked", self._on_dashboard_clicked)
        self._dashboard_slot = _make_row_action_slot(self.dashboard_button)
        self._hover_actions_box.append(self._dashboard_slot)

        if compact:
            self._hover_actions_box.set_visible(False)
        name_area.append(self._hover_actions_box)

        # GTK 4.14 does not see an icon button in these (the icon is set as a
        # child) and pads them like text, so their width changed
        # with the icon's. The class makes it the same fixed width everywhere.
        for button in (self.file_manager_button, self.dashboard_button):
            button.add_css_class("image-button")

        # Set up hover events to show/hide button
        self._setup_file_manager_button_hover()

        # Status lock last — always the trailing widget on the row, past the
        # hover action. Same packing pattern as indicator_box for the badges.
        self.status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.status_box.set_halign(Gtk.Align.CENTER)
        self.status_box.set_valign(Gtk.Align.CENTER)
        self.status_icon = icon_utils.new_image_from_icon_name("wired-lock-none-symbolic")
        self.status_icon.set_pixel_size(16)
        self.status_icon.set_halign(Gtk.Align.CENTER)
        self.status_icon.set_valign(Gtk.Align.CENTER)
        self.status_box.append(self.status_icon)
        self.status_box.set_visible(False)
        content.append(self.status_box)

        # Now add the content to main_box
        main_box.append(content)

        # The main box, with the hover grip floating at the row's start.
        _set_child_with_grip(self, main_box)

        self.set_selectable(True)

        # The row's text lives in child labels, so GTK exposes the list item
        # itself with an empty accessible name. Name it after the connection so
        # a screen reader (and AT-SPI automation) can identify the row.
        self._update_accessible_identity()
        self._refresh_row_tooltip()

        # update_status() also applies the group colour.
        self.update_status()
        self._update_forwarding_indicators(refresh_tooltip=False)
        self._setup_drag_source()

    def _update_accessible_identity(self) -> None:
        """Publish the connection's name/target as the row's a11y identity."""
        connection_name = (
            getattr(self.connection, "display_name", None)
            or getattr(self.connection, "nickname", "")
        )
        set_accessible_name(self, connection_name)
        set_accessible_description(
            self, _format_connection_host_display(self.connection) or None
        )

    def _refresh_row_tooltip(self) -> None:
        """Apply composed Pango markup as the row tooltip.

        Nickname/host labels intentionally have no tooltips so hovering the
        text area shows this richer row tooltip. Status and the forwarding
        indicator keep their own specific tooltips.
        """
        try:
            window = self.get_root()
            hide = _hosts_hidden(window) if window else False
        except Exception:
            hide = False
        markup = _format_connection_row_tooltip_markup(
            self.connection, hide_hosts=hide
        )
        if markup:
            self.set_tooltip_markup(markup)
        else:
            self.set_tooltip_text(None)

    def set_display_group_id(self, group_id: Optional[str]) -> None:
        """Set which group this row is listed under and refresh its color."""
        self._group_id = group_id
        self._apply_group_color_style()

    def _on_file_manager_clicked(self, button):
        """Handle file manager button click"""
        if self._file_manager_callback:
            try:
                self._file_manager_callback(self.connection)
            except Exception as e:
                logger.error(f"Error opening file manager for {self.connection.nickname}: {e}")

    def _on_dashboard_clicked(self, button):
        """Open the Dashboard for this row's connection."""
        if self._dashboard_callback:
            try:
                self._dashboard_callback(self.connection)
            except Exception as e:
                logger.error(f"Error opening dashboard for {self.connection.nickname}: {e}")

    def _setup_file_manager_button_hover(self):
        """Set up hover events to show/hide file manager button"""
        # Track hover state
        self._is_hovering = False

        # Motion controller for the row
        motion_controller = Gtk.EventControllerMotion()
        motion_controller.connect("enter", self._on_row_enter)
        motion_controller.connect("leave", self._on_row_leave)
        self.add_controller(motion_controller)

        self._reveal_hover_actions(False)

    def _file_manager_button_enabled(self) -> bool:
        """Whether Preferences allows the connection-row file manager button
        and the protocol can transfer files."""
        if _sidebar_is_compact(self.config):
            return False
        try:
            if not self.config.get_setting('ui.sidebar_show_file_manager_button', True):
                return False
        except Exception:
            pass
        return Capability.FILE_TRANSFER in capabilities_for(self.connection)

    def _pointer_is_on_row(self) -> bool:
        """Whether the row's hover latch currently says the pointer is here."""
        return bool(getattr(self, '_is_hovering', False))

    def _dashboard_button_enabled(self) -> bool:
        """Whether Preferences allows the Dashboard button and the protocol
        can run the remote commands the Dashboard needs."""
        if _sidebar_is_compact(self.config) or not getattr(self, '_dashboard_callback', None):
            return False
        try:
            if not self.config.get_setting('ui.sidebar_show_dashboard_button', False):
                return False
        except Exception:
            return False
        return Capability.REMOTE_COMMAND in capabilities_for(self.connection)

    def _reveal_hover_actions(self, revealed: bool) -> None:
        """Put the hover actions in the row, or take them out of it.

        A hidden action's slot is hidden too, so it costs no width and no
        spacing. With no action showing, the Manage Files slot stays up on its
        empty page: zero width, but the button's height, so the row is equally
        tall with and without the buttons.

        Compact mode hides the slots entirely so rows stay title-height.
        """
        compact = _sidebar_is_compact(self.config)
        fm_enabled = (
            self._file_manager_button_enabled()
            and bool(getattr(self, '_file_manager_callback', None))
        )
        dash_enabled = self._dashboard_button_enabled()
        box = getattr(self, '_hover_actions_box', None)
        if box is not None:
            box.set_visible(not compact)
            if revealed:
                self._info_box.set_size_request(-1, -1)
            else:
                # Measured with the buttons in place, before they go below.
                self._show_hover_actions(fm_enabled, dash_enabled, compact)
                self._hold_minimum_width()
        self._show_hover_actions(
            fm_enabled and revealed, dash_enabled and revealed, compact)

    def _hold_minimum_width(self) -> None:
        """Make the name ask for the hover actions' width while they are hidden.

        The sidebar is never narrower than its widest row's minimum
        (``SidebarPaned._floor``). If that minimum grew on hover, a narrow
        sidebar would widen every time the pointer crossed a row.
        """
        self._info_box.set_size_request(-1, -1)
        width = sum(
            widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
            for widget in (self._info_box, self._hover_actions_box)
        )
        self._info_box.set_size_request(width, -1)

    def _show_hover_actions(self, file_manager: bool, dashboard: bool, compact: bool) -> None:
        self._apply_hover_action(
            getattr(self, '_file_manager_slot', None),
            getattr(self, 'file_manager_button', None),
            shown=file_manager,
            hold_height=not compact and not dashboard,
        )
        self._apply_hover_action(
            getattr(self, '_dashboard_slot', None),
            getattr(self, 'dashboard_button', None),
            shown=dashboard,
            hold_height=False,
        )

    @staticmethod
    def _apply_hover_action(slot, btn, *, shown, hold_height) -> None:
        if slot is None or btn is None:
            return
        slot.set_visible(shown or hold_height)
        slot.set_visible_child_name(
            ROW_ACTION_SLOT_BUTTON if shown else ROW_ACTION_SLOT_EMPTY)
        btn.set_opacity(1.0 if shown else 0.0)

    def _on_row_enter(self, controller, x, y):
        """Reveal hover actions when the mouse enters the row."""
        self._is_hovering = True
        self._reveal_hover_actions(True)

    def _on_row_leave(self, controller):
        """Hide the hover actions when the mouse leaves the row (moving onto
        one of its buttons does not count as leaving)."""
        self._is_hovering = False
        GLib.timeout_add(100, self._maybe_hide_button)

    def _maybe_hide_button(self):
        """Hide row actions when the pointer is no longer hovering."""
        if not self._is_hovering:
            self._reveal_hover_actions(False)
        return False  # Don't repeat

    def show_drop_indicator(self, top: bool):
        """Show drop indicator line"""
        self.hide_drop_indicators()
        _show_row_drop_indicator(self, top)

    def hide_drop_indicators(self):
        """Hide all drop indicator lines"""
        _hide_row_drop_indicators(self)

    def set_indentation(self, level: int):
        """Set indentation level for grouped connections"""
        try:
            self._indent_level = max(0, int(level or 0))
        except Exception:
            self._indent_level = 0

        content = getattr(self, '_content_box', None)
        if not content:
            main_box = getattr(self, "_main_box", None) or self.get_child()
            if not main_box:
                return

            content = main_box.get_first_child()
            if isinstance(content, DragIndicator):
                content = content.get_next_sibling()
            if not content:
                return
            self._content_box = content

        global _DEFAULT_ROW_MARGIN_START, _DEFAULT_ROW_WIDGET_MARGIN_START

        if self._content_margin_base is None or _DEFAULT_ROW_MARGIN_START <= _MIN_VALID_MARGIN:
            _DEFAULT_ROW_MARGIN_START = content.get_margin_start()
            self._content_margin_base = _DEFAULT_ROW_MARGIN_START
        else:
            self._content_margin_base = _DEFAULT_ROW_MARGIN_START

        if self._row_margin_base is None or _DEFAULT_ROW_WIDGET_MARGIN_START <= _MIN_VALID_MARGIN:
            _DEFAULT_ROW_WIDGET_MARGIN_START = self.get_margin_start()
            if _DEFAULT_ROW_WIDGET_MARGIN_START < _MIN_VALID_MARGIN:
                _DEFAULT_ROW_WIDGET_MARGIN_START = 0
            self._row_margin_base = _DEFAULT_ROW_WIDGET_MARGIN_START
        else:
            self._row_margin_base = _DEFAULT_ROW_WIDGET_MARGIN_START

        self._apply_indentation()

    def _apply_indentation(self):
        """Shift the whole row right by its depth in the tree."""
        content = getattr(self, '_content_box', None)
        if not content:
            return

        if self._content_margin_base is None:
            self._content_margin_base = content.get_margin_start()

        if self._row_margin_base is None:
            self._row_margin_base = max(self.get_margin_start(), 0)

        indent_level = getattr(self, '_indent_level', 0)
        indent_px = max(0, indent_level) * _GROUP_ROW_INDENT_WIDTH
        self.set_margin_start(self._row_margin_base + indent_px)
        content.set_margin_start(self._content_margin_base)

    def _resolve_group_color(self) -> Optional[Gdk.RGBA]:
        # Rows listed under a virtual tag group are colorless: the color
        # belongs to the real-group context, not the tag listing.
        if getattr(self, '_in_tag_section', False):
            return None
        manager = getattr(self, 'group_manager', None)
        if not manager:
            return None

        try:
            group_id = manager.resolve_display_group_id(
                self.connection.nickname,
                getattr(self, '_group_id', None),
            )
        except Exception:
            group_id = None

        # Only consulted when "Use Group Color for Child Rows" is on, so the
        # top-level group's colour wins, as it does on the group rows.
        return _resolve_group_color_by_id(manager, group_id, True)

    def _apply_group_color_style(self):
        config = getattr(self, 'config', None)
        mode = _get_color_display_mode(config)
        try:
            color_children = bool(config.get_setting('ui.group_color_child_rows', True))
        except Exception:
            color_children = True
        rgba = self._resolve_group_color() if color_children else None
        _apply_row_color(self, mode, rgba)

    def _update_color_badge(self, rgba: Gdk.RGBA):
        r = int(rgba.red * 255)
        g = int(rgba.green * 255)
        b = int(rgba.blue * 255)
        color_hex = f"#{r:02x}{g:02x}{b:02x}"

        css_data = f"""
        image.sidebar-color-badge {{
          color: {_standalone_glyph_color(color_hex)};
        }}
        """

        if self._color_badge_provider:
            try:
                self.color_badge.get_style_context().remove_provider(self._color_badge_provider)
            except Exception:
                pass

        self._color_badge_provider = Gtk.CssProvider()
        self._color_badge_provider.load_from_data(css_data.encode('utf-8'))
        self.color_badge.get_style_context().add_provider(
            self._color_badge_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
        )

        # Remove any accent classes that might add background colors
        for cls in ("accent-red", "accent-blue", "accent-green", "accent-orange", "accent-purple", "accent-cyan", "accent-gray"):
            self.color_badge.remove_css_class(cls)

    # -- drag source ------------------------------------------------------

    def _setup_drag_source(self):
        drag_source = Gtk.DragSource()
        drag_source.set_actions(Gdk.DragAction.MOVE)
        drag_source.connect("prepare", self._on_drag_prepare)
        drag_source.connect("drag-begin", self._on_drag_begin)
        drag_source.connect("drag-end", self._on_drag_end)
        self.add_controller(drag_source)
        # Store reference for cleanup
        self._drag_source = drag_source

    def _on_drag_prepare(self, source, x, y):
        window = self.get_root()

        connections_payload: List[Dict[str, Optional[int | str]]] = []
        selection_order = 0
        source_group_ids = set()

        if window and hasattr(window, "connection_list"):
            try:
                selected_rows = list(window.connection_list.get_selected_rows())
            except Exception:
                selected_rows = []

            # Only a deliberate multi-selection that includes the dragged row
            # carries the whole set. A single/incidental selection (e.g. the
            # active connection's still-highlighted row) must not tag along — so
            # dragging one row drags exactly that row.
            if not (len(selected_rows) > 1 and self in selected_rows):
                selected_rows = [self]

            seen_nicknames = set()
            for row in selected_rows:
                connection_obj = getattr(row, "connection", None)
                nickname = getattr(connection_obj, "nickname", None)
                if not nickname or nickname in seen_nicknames:
                    continue

                seen_nicknames.add(nickname)
                display_group_id = getattr(row, "_group_id", None)
                source_group_ids.add(display_group_id)

                row_index = None
                try:
                    idx = row.get_index()
                    if isinstance(idx, int) and idx >= 0:
                        row_index = idx
                except Exception:
                    row_index = None

                connections_payload.append(
                    {
                        "nickname": nickname,
                        "display_group_id": display_group_id,
                        "index": row_index,
                        "visual_order": selection_order,
                    }
                )
                selection_order += 1

        if not connections_payload:
            row_index = None
            try:
                idx = self.get_index()
                if isinstance(idx, int) and idx >= 0:
                    row_index = idx
            except Exception:
                row_index = None

            connections_payload.append(
                {
                    "nickname": self.connection.nickname,
                    "display_group_id": getattr(self, "_group_id", None),
                    "index": row_index,
                    "visual_order": 0,
                }
            )

        connections_payload.sort(
            key=lambda item: (
                item.get("index") is None,
                item.get("index") if isinstance(item.get("index"), int) else item.get("visual_order", 0),
            )
        )

        ordered_nicknames: List[str] = []
        for item in connections_payload:
            nickname = item.get("nickname")
            if isinstance(nickname, str) and nickname not in ordered_nicknames:
                ordered_nicknames.append(nickname)

        source_group_ids = {
            item.get("display_group_id") for item in connections_payload
        }
        data = {
            "type": "connection",
            "connection_nickname": ordered_nicknames[0] if ordered_nicknames else self.connection.nickname,
            "connection_nicknames": ordered_nicknames,
            "connections": connections_payload,
            "source_group_id": (
                next(iter(source_group_ids)) if len(source_group_ids) == 1 else None
            ),
        }

        if window:
            window._dragged_connections = ordered_nicknames

        # JSON string — TYPE_PYOBJECT crashes macOS pasteboard (issues #704/#876).
        return content_provider_for_payload(data)

    def _on_drag_begin(self, source, drag):
        # macOS string payloads render as drag text unless we set an icon.
        set_internal_drag_icon(
            source,
            self,
            drag=drag,
            icon_name="sshpilot-connection-symbolic",
            label=self._drag_label(),
        )
        try:
            window = self.get_root()
            if window:
                if hasattr(window, "_dragged_group_id"):
                    delattr(window, "_dragged_group_id")
                if not hasattr(window, "_dragged_connections"):
                    window._dragged_connections = [self.connection.nickname]
                window._drag_in_progress = True
                _show_ungrouped_area(window)
        except Exception as e:
            logger.error(f"Error in drag begin: {e}")

    def _drag_label(self) -> str:
        """Name of the dragged host, or a count when a multi-selection rides along."""
        window = self.get_root()
        # "prepare" has already recorded the dragged set on the window.
        dragged = getattr(window, "_dragged_connections", None) or []
        if len(dragged) > 1:
            return ngettext(
                "{count} connection", "{count} connections", len(dragged)
            ).format(count=len(dragged))
        return (
            getattr(self.connection, "display_name", None)
            or self.connection.nickname
        )

    def _on_drag_end(self, source, drag, delete_data):
        try:
            window = self.get_root()
            if window:
                if hasattr(window, "_dragged_connections"):
                    delattr(window, "_dragged_connections")
                window._drag_in_progress = False
                _hide_ungrouped_area(window)
        except Exception as e:
            logger.error(f"Error in drag end: {e}")

    # -- display updates --------------------------------------------------

    def set_indicators_reserved(self, reserved: bool) -> None:
        """Keep the port-forwarding indicator, or shed it for a narrow sidebar.

        Once the nickname is at :data:`FULL_LABEL_MIN_CHARS`, further chrome
        only steals width the name can no longer yield. Shedding the indicator
        lets the divider keep narrowing without clipping that floor.
        """
        reserved = bool(reserved)
        if reserved == getattr(self, '_indicators_reserved', True):
            return
        self._indicators_reserved = reserved
        if reserved:
            self.indicator_box.set_visible(True)
            self._update_forwarding_indicators()
            return
        try:
            while self.indicator_box.get_first_child():
                self.indicator_box.remove(self.indicator_box.get_first_child())
        except Exception:
            pass
        self.indicator_box.set_visible(False)

    def _update_forwarding_indicators(self, refresh_tooltip: bool = True):
        try:
            try:
                while self.indicator_box.get_first_child():
                    self.indicator_box.remove(self.indicator_box.get_first_child())
            except Exception:
                return

            if not getattr(self, '_indicators_reserved', True):
                self.indicator_box.set_visible(False)
                return

            # Check preference for showing port forwarding indicators
            show_port_forwarding = self.config.get_setting('ui.sidebar_show_port_forwarding', True)
            if _sidebar_is_compact(self.config) or not show_port_forwarding:
                return

            # Forwarding indicator only makes sense for protocols that support it.
            from .plugins.api import Capability
            from .plugins.registry import capabilities_for
            if Capability.PORT_FORWARDING not in capabilities_for(self.connection):
                return

            # Rule schema and formatting helpers live in port_utils so they can
            # be reused without pulling in GTK.
            from sshpilot import port_utils
            rules = list(
                port_utils.iter_enabled_forwarding_rules(
                    getattr(self.connection, "forwarding_rules", None)
                )
            )
            if not rules:
                return

            from sshpilot import icon_utils
            img = icon_utils.new_image_from_icon_name("mail-forward-symbolic")
            img.set_pixel_size(16)
            img.set_halign(Gtk.Align.CENTER)
            img.set_valign(Gtk.Align.CENTER)
            # Tooltip lists each mapping, capped so many rules stay readable.
            tooltip = "\n".join(
                port_utils.format_forwarding_rules(rules, max_lines=8)
            )
            if tooltip:
                img.set_tooltip_text(tooltip)
            self.indicator_box.append(img)
        finally:
            # Keep the composed row tooltip in sync when rules arrive
            # asynchronously via the window's sidebar attach path.
            if refresh_tooltip:
                self._refresh_row_tooltip()

    def _apply_host_label_text(self, include_port: bool | None = None):
        try:
            window = self.get_root()
            hide = _hosts_hidden(window) if window else False
        except Exception:
            hide = False

        if hide:
            self.host_label.set_text(HIDDEN_HOST_PLACEHOLDER)
            self.host_label.set_tooltip_text('')
            return

        format_kwargs = {}
        if include_port is not None:
            format_kwargs["include_port"] = include_port

        display = _format_connection_host_display(self.connection, **format_kwargs)
        self.host_label.set_text(display or '')
        # Host details live on the row markup tooltip; keep the label clear so
        # hovering the secondary line still shows the composed row tooltip.
        self.host_label.set_tooltip_text('')

    def apply_row_style(self, flat: bool | None = None) -> None:
        _apply_sidebar_row_style(
            self, self.config, in_tag_section=self._in_tag_section, flat=flat
        )

    def apply_sidebar_mode(self) -> None:
        """Re-apply compact/full chrome after Preferences ▸ Sidebar Mode changes."""
        content = getattr(self, '_content_box', None)
        if content is not None:
            _apply_sidebar_row_density(content, self.config)
            self._content_margin_base = content.get_margin_start()
            self._content_spacing_base = content.get_spacing()
            self._apply_indentation()
        compact = _sidebar_is_compact(self.config)
        show_host = False
        if not compact and self.config is not None:
            try:
                show_host = bool(
                    self.config.get_setting('ui.sidebar_show_user_hostname', False)
                )
            except Exception:
                show_host = False
        if hasattr(self, '_info_box') and hasattr(self, 'nickname_label'):
            _apply_sidebar_title_centering(
                self._info_box,
                self.nickname_label,
                single_line=not show_host,
            )
        self._reveal_hover_actions(self._pointer_is_on_row())

    def apply_hide_hosts(self, hide: bool):
        self._apply_host_label_text()
        self._refresh_row_tooltip()

    def update_status(self):
        """Render the status icon from the connection's authoritative state.

        This is render-only: it never computes or writes back connection state.
        Daemon mode reads the session-derived runtime projection; legacy mode
        reads the mutable connection model maintained by ``ConnectionManager``.

        The lock lives in ``status_box`` (same role as ``indicator_box`` for
        the forwarding indicator): preference-off hides the box; otherwise its
        width is always reserved and an idle row leaves the icon transparent,
        so a status appearing never reflows the row.
        """
        try:
            from sshpilot import icon_utils
            from .connection_model import ConnectionState

            state, reason = self._resolve_status()

            host_value = _get_connection_host(self.connection) or _get_connection_alias(self.connection)

            # Clear previously-applied Adwaita semantic colour classes.
            # .success/.warning/.error use oklab standalone colours, which
            # need the neutral .navigation-sidebar selection above.
            for _cls in ("success", "warning", "error", "dim-label"):
                self.status_icon.remove_css_class(_cls)

            try:
                show_status = bool(self.config.get_setting('ui.sidebar_show_connection_status', True))
            except Exception:
                show_status = True
            if _sidebar_is_compact(self.config):
                show_status = False
            # The lock's width is reserved whenever status is shown at all, so
            # it appearing on connect never pushes the name or the forwarding
            # badge aside; idle rows keep the slot but draw nothing.
            self.status_box.set_visible(show_status)

            # Idle / never connected this session: an empty slot.
            if state == ConnectionState.UNKNOWN:
                self.status_icon.set_opacity(0.0)
                self.status_icon.set_tooltip_text("")
                self.status_icon.queue_draw()
                self._apply_group_color_style()
                return

            self.status_icon.set_opacity(1.0)

            if state == ConnectionState.CONNECTED:
                icon_utils.set_icon_from_name(self.status_icon, "wired-lock-closed-symbolic")
                self.status_icon.add_css_class("success")
                self.status_icon.set_tooltip_text(_("Connected to {host}").format(host=host_value))
            elif state == ConnectionState.CONNECTING:
                icon_utils.set_icon_from_name(self.status_icon, "wired-lock-dots-symbolic")
                self.status_icon.add_css_class("warning")
                self.status_icon.set_tooltip_text(_("Connecting to {host}…").format(host=host_value))
            elif state == ConnectionState.FAILED:
                icon_utils.set_icon_from_name(self.status_icon, "wired-lock-none-symbolic")
                self.status_icon.add_css_class("error")
                self.status_icon.set_tooltip_text(
                    _("Connection failed: {reason}").format(reason=reason) if reason
                    else _("Connection failed")
                )
            else:  # DISCONNECTED — a previously-live session that went down.
                icon_utils.set_icon_from_name(self.status_icon, "wired-lock-none-symbolic")
                self.status_icon.add_css_class("error")
                self.status_icon.set_tooltip_text(_("Disconnected"))

            self.status_icon.queue_draw()
        except Exception as e:
            logger.error(
                f"Error updating status for {getattr(self.connection, 'nickname', 'connection')}: {e}"
            )

        self._apply_group_color_style()

    def _is_online(self) -> bool:
        from .connection_model import ConnectionState
        state, _reason = self._resolve_status()
        return state == ConnectionState.CONNECTED

    def _resolve_status(self):
        """Resolve daemon runtime projection first, then legacy object state."""
        from .connection_model import ConnectionState

        resolver = getattr(self, '_status_resolver', None)
        if callable(resolver):
            runtime = resolver(self.connection)
            if runtime is not None and runtime.state is not ConnectionState.UNKNOWN:
                return runtime.state, runtime.reason
        try:
            state = self.connection.get_status()
            reason = self.connection.get_status_reason() or ''
            return state, reason
        except Exception:
            state = (
                ConnectionState.CONNECTED
                if getattr(self.connection, 'is_connected', False)
                else ConnectionState.UNKNOWN
            )
            return state, ''

    def update_display(self):
        if hasattr(self.connection, "nickname") and hasattr(self, "nickname_label"):
            connection_name = (
                getattr(self.connection, "display_name", None)
                or self.connection.nickname
            )
            self.nickname_label.set_text(connection_name)

        if hasattr(self.connection, "username") and hasattr(self, "host_label"):
            self._apply_host_label_text(include_port=True)
        self._update_accessible_identity()
        self._update_forwarding_indicators()
        self.update_status()
        self._refresh_row_tooltip()


def local_terminal_row_matches(query: str) -> bool:
    """Return True when the pinned local-terminal row should appear for ``query``.

    Empty query always matches (the row stays pinned at the top). Otherwise every
    whitespace-separated keyword must hit the title, subtitle, or common aliases
    (``local`` / ``terminal`` / ``shell``), matching :func:`connection_matches`.
    """
    if not query:
        return True
    keywords = query.lower().split()
    if not keywords:
        return True
    fields = [
        _("Local Terminal").lower(),
        _("Open a local shell").lower(),
        "local",
        "terminal",
        "shell",
    ]
    return all(any(keyword in field for field in fields) for keyword in keywords)


class LocalTerminalRow(Gtk.ListBoxRow):
    """Pinned connection-list row that opens a local shell.

    Not a real :class:`Connection` — activation calls
    ``terminal_manager.show_local_terminal``. Attribute names mirror
    :class:`ConnectionRow` (``connection_icon``, ``host_label``, …) so the
    sidebar preference walker and sidebar preference walker applies unchanged.
    """

    is_local_terminal_row = True

    def __init__(self, config=None):
        super().__init__()
        self.config = config
        _apply_sidebar_row_style(self, config)

        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._content_box = content
        _apply_sidebar_row_density(content, config)
        self._content_spacing_base = content.get_spacing()

        from sshpilot import icon_utils

        self.connection_icon = icon_utils.new_image_from_icon_name(
            "utilities-terminal-symbolic"
        )
        self.connection_icon.set_icon_size(Gtk.IconSize.NORMAL)
        self.connection_icon.set_valign(Gtk.Align.CENTER)
        compact = _sidebar_is_compact(config)
        show_icon = False if compact else True
        if not compact and config is not None:
            try:
                show_icon = bool(
                    config.get_setting("ui.sidebar_show_connection_icon", True)
                )
            except Exception:
                show_icon = True
        self.connection_icon.set_visible(show_icon)
        content.append(self.connection_icon)

        info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        info_box.set_hexpand(True)
        info_box.set_valign(Gtk.Align.CENTER)
        self._info_box = info_box

        self.nickname_label = Gtk.Label()
        self.nickname_label.set_text(_("Local Terminal"))
        self.nickname_label.set_halign(Gtk.Align.START)
        self.nickname_label.set_xalign(0.0)
        self.nickname_label.set_valign(Gtk.Align.CENTER)
        self.nickname_label.set_hexpand(True)
        self.nickname_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.nickname_label.set_width_chars(FULL_LABEL_MIN_CHARS)
        self.nickname_label.set_max_width_chars(FULL_LABEL_MAX_CHARS)
        info_box.append(self.nickname_label)

        # Reuses ConnectionRow's host_label slot so preference visibility updates
        # (ui.sidebar_show_user_hostname) apply without a special case.
        self.host_label = Gtk.Label()
        self.host_label.set_text(_("Open a local shell"))
        self.host_label.set_halign(Gtk.Align.START)
        self.host_label.set_xalign(0.0)
        self.host_label.add_css_class("dim-label")
        self.host_label.set_hexpand(True)
        self.host_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.host_label.set_width_chars(FULL_LABEL_MIN_CHARS)
        self.host_label.set_max_width_chars(FULL_LABEL_MAX_CHARS)
        show_subtitle = False
        if not compact and config is not None:
            try:
                show_subtitle = bool(
                    config.get_setting("ui.sidebar_show_user_hostname", False)
                )
            except Exception:
                show_subtitle = False
        self.host_label.set_visible(show_subtitle)
        info_box.append(self.host_label)
        _apply_sidebar_title_centering(
            info_box, self.nickname_label, single_line=not show_subtitle
        )

        content.append(info_box)

        # Match ConnectionRow height when icon/host prefs are off: that row's
        # Manage Files control is taller than a single label and is parked in a
        # height-only stack so shedding it never collapses the row. Mirror the
        # same metrics with a non-interactive placeholder (empty page up → zero
        # width, button height reserved). Compact drops the placeholder so this
        # row matches title-only connection rows.
        placeholder = icon_utils.new_button_from_icon_name("file-cabinet-symbolic")
        placeholder.add_css_class("flat")
        placeholder.add_css_class("file-manager-button")
        placeholder.set_valign(Gtk.Align.CENTER)
        placeholder.set_sensitive(False)
        placeholder.set_can_target(False)
        placeholder.set_focusable(False)
        placeholder.set_opacity(0.0)
        self._height_placeholder = placeholder
        self._height_slot = _make_row_action_slot(placeholder)
        self._height_slot.set_visible_child_name(ROW_ACTION_SLOT_EMPTY)
        self._height_slot.set_visible(not compact)
        content.append(self._height_slot)

        self.set_child(content)

        self.set_selectable(True)
        set_accessible_name(self, _("Local Terminal"))
        set_accessible_description(self, _("Open a local shell"))
        self.set_tooltip_text(_("Open a local shell"))
        self._setup_drag_source()
        self._apply_group_color_style()

    def apply_row_style(self, flat: bool | None = None) -> None:
        _apply_sidebar_row_style(self, self.config, flat=flat)

    def apply_sidebar_mode(self) -> None:
        """Re-apply compact/full chrome after Preferences ▸ Sidebar Mode changes."""
        content = getattr(self, '_content_box', None)
        if content is not None:
            _apply_sidebar_row_density(content, self.config)
            self._content_spacing_base = content.get_spacing()
        compact = _sidebar_is_compact(self.config)
        slot = getattr(self, '_height_slot', None)
        if slot is not None:
            slot.set_visible(not compact)
        show_subtitle = False
        if not compact and self.config is not None:
            try:
                show_subtitle = bool(
                    self.config.get_setting('ui.sidebar_show_user_hostname', False)
                )
            except Exception:
                show_subtitle = False
        if hasattr(self, '_info_box') and hasattr(self, 'nickname_label'):
            _apply_sidebar_title_centering(
                self._info_box,
                self.nickname_label,
                single_line=not show_subtitle,
            )

    def _apply_group_color_style(self) -> None:
        """Match connection-row bar chrome; this row has no group colour.

        In accent-bar mode every list row carries ``.color-bar`` so content
        stays aligned and selection uses the neutral overlay. Without it the
        pinned local-terminal row keeps the accent fill and looks selected
        differently from hosts below it.
        """
        _clear_bar(self)
        _clear_tint(self)
        mode = _get_color_display_mode(self.config) if self.config else "dot"
        if mode == "bar":
            self.add_css_class("color-bar")

    def _setup_drag_source(self) -> None:
        """Allow dragging the row onto a terminal / split pane (not for regrouping)."""
        drag_source = Gtk.DragSource()
        drag_source.set_actions(Gdk.DragAction.MOVE)
        drag_source.connect("prepare", self._on_drag_prepare)
        drag_source.connect("drag-begin", self._on_drag_begin)
        drag_source.connect("drag-end", self._on_drag_end)
        self.add_controller(drag_source)
        self._drag_source = drag_source

    def _on_drag_prepare(self, _source, _x, _y):
        # Distinct from connection payloads so the sidebar regroup drop ignores it.
        return content_provider_for_payload({"type": "local_terminal"})

    def _on_drag_begin(self, source, drag):
        set_internal_drag_icon(
            source,
            self,
            drag=drag,
            icon_name="utilities-terminal-symbolic",
            label=self.nickname_label.get_text(),
        )
        try:
            window = self.get_root()
            if window is None:
                return
            window._dragged_local_terminal = True
            if hasattr(window, "_dragged_connections"):
                delattr(window, "_dragged_connections")
            if hasattr(window, "_dragged_group_id"):
                delattr(window, "_dragged_group_id")
            window._drag_in_progress = True
        except Exception as exc:
            logger.error("Local terminal drag begin failed: %s", exc)

    def _on_drag_end(self, _source, _drag, _delete_data):
        try:
            window = self.get_root()
            if window is None:
                return
            if hasattr(window, "_dragged_local_terminal"):
                delattr(window, "_dragged_local_terminal")
            window._drag_in_progress = False
        except Exception as exc:
            logger.error("Local terminal drag end failed: %s", exc)


# ---------------------------------------------------------------------------
# Drag-and-drop helpers
# ---------------------------------------------------------------------------

def reset_connection_list_drag_session(window) -> None:
    """Clear transient sidebar drag-and-drop state on ``window``.

    ``rebuild_connection_list()`` removes row widgets that may still be active
    drag sources, so their ``drag-end`` handlers might not run.
    """
    _clear_drop_indicator(window)
    _stop_connection_autoscroll(window)

    if getattr(window, "_ungrouped_area_visible", False):
        row = getattr(window, "_ungrouped_area_row", None)
        if row is not None and row.get_parent() is not None:
            try:
                window.connection_list.remove(row)
            except Exception:
                pass
        window._ungrouped_area_visible = False

    window._ungrouped_area_row = None

    if hasattr(window, "_dragged_group_id"):
        delattr(window, "_dragged_group_id")
    if hasattr(window, "_dragged_connections"):
        delattr(window, "_dragged_connections")
    if hasattr(window, "_dragged_local_terminal"):
        delattr(window, "_dragged_local_terminal")

    window._drag_in_progress = False

    connection_list = getattr(window, "connection_list", None)
    if connection_list is not None:
        try:
            connection_list.set_selection_mode(Gtk.SelectionMode.MULTIPLE)
        except Exception:
            pass



def setup_connection_list_dnd(window):
    """Set up drag and drop for the window's connection list."""

    drop_target = new_internal_drop_target()
    # Only sidebar drags can land here; a file dragged in from another app
    # would otherwise open the reorder gap (#1334).
    accept_only_in_app_drops(drop_target)
    drop_target.connect("drop", lambda t, v, x, y: _on_connection_list_drop(window, t, v, x, y))
    drop_target.connect("motion", lambda t, x, y: _on_connection_list_motion(window, t, x, y))
    drop_target.connect("leave", lambda t: _on_connection_list_leave(window, t))
    window.connection_list.add_controller(drop_target)

    window._drop_indicator_row = None
    window._drop_indicator_position = None
    window._drop_group_parent_id = None
    window._drop_group_index = None
    window._drop_group_tree_target_set = False
    window._drop_group_generation = None
    window._drop_placeholder_row = None
    window._ungrouped_area_row = None
    window._ungrouped_area_visible = False
    window._connection_autoscroll_timeout_id = 0
    window._connection_autoscroll_velocity = 0.0
    window._connection_list_leave_idle_id = 0
    if not hasattr(window, "_connection_autoscroll_margin"):
        window._connection_autoscroll_margin = 48.0
    if not hasattr(window, "_connection_autoscroll_max_velocity"):
        window._connection_autoscroll_max_velocity = 28.0
    if not hasattr(window, "_connection_autoscroll_interval_ms"):
        window._connection_autoscroll_interval_ms = 16


def _on_connection_list_motion(window, target, x, y):
    # Back over the list before a deferred leave ran: keep the feedback.
    _cancel_connection_list_leave(window)
    try:
        # Prevent row selection during drag by temporarily disabling selection
        if not hasattr(window, '_drag_in_progress'):
            window._drag_in_progress = True
            window.connection_list.set_selection_mode(Gtk.SelectionMode.NONE)

        # Throttle motion events to improve performance
        current_time = GLib.get_monotonic_time()
        if hasattr(window, '_last_motion_time'):
            if current_time - window._last_motion_time < 16000:  # ~16ms = 60fps
                return Gdk.DragAction.MOVE
        window._last_motion_time = current_time

        if getattr(window, "_dragged_connections", None) or hasattr(window, "_dragged_group_id"):
            _show_ungrouped_area(window)
        _update_connection_autoscroll(window, y)

        row = _row_at_y_or_nearest(window, y)
        if not row:
            _clear_drop_indicator(window)
            return Gdk.DragAction.MOVE

        if getattr(row, "drop_placeholder", False):
            # Hovering the gap itself — leave it where it is (rows shift under
            # the cursor as the placeholder inserts; recomputing would thrash).
            return Gdk.DragAction.MOVE

        if getattr(row, "ungrouped_area", False):
            if hasattr(window, "_dragged_group_id"):
                _show_group_end_drop(window)
                return Gdk.DragAction.MOVE
            _clear_drop_indicator(window)
            window._drop_indicator_row = row
            window._drop_indicator_position = "ungrouped"
            return Gdk.DragAction.MOVE

        # Section chrome is not a nest target; the Ungrouped header acts like
        # the drop-to-ungroup zone, and Groups is skipped.
        if getattr(row, "is_section_header", False):
            if getattr(row, "section_id", None) == "ungrouped":
                if hasattr(window, "_dragged_group_id"):
                    _show_group_end_drop(window)
                else:
                    _clear_drop_indicator(window)
                    window._drop_indicator_row = row
                    window._drop_indicator_position = "ungrouped"
            else:
                _clear_drop_indicator(window)
            return Gdk.DragAction.MOVE

        # Show indicators for valid drop targets
        if hasattr(row, "show_drop_indicator"):
            row_y = row.get_allocation().y
            row_height = row.get_allocation().height
            relative_y = y - row_y
            position = "above" if relative_y < row_height / 2 else "below"
            
            # Handle connection rows
            if hasattr(row, "connection"):
                if hasattr(window, "_dragged_group_id"):
                    # Groups reorder relative to group rows only. Root-level
                    # connections mark the end of the group section.
                    if (getattr(row, "_group_id", None) is None
                            and not getattr(row, "_in_tag_section", False)):
                        _show_group_end_drop(window)
                    else:
                        _clear_drop_indicator(window)
                    return Gdk.DragAction.MOVE
                # Member rows under virtual tag groups are not drop targets.
                if getattr(row, "_in_tag_section", False):
                    _clear_drop_indicator(window)
                    return Gdk.DragAction.MOVE
                dragged = set(getattr(window, "_dragged_connections", []) or [])
                nickname = getattr(getattr(row, "connection", None), "nickname", None)
                if dragged and nickname in dragged:
                    _clear_drop_indicator(window)
                    return Gdk.DragAction.MOVE

                _show_drop_indicator(window, row, position)

            # Handle group rows
            elif (hasattr(row, "group_id")
                  and not getattr(row, "is_tag_group", False)
                  and hasattr(window, "_dragged_group_id")):
                if row.group_id == window._dragged_group_id:
                    _clear_drop_indicator(window)
                    return Gdk.DragAction.MOVE

                decision = _group_into_decision(
                    window.group_manager.groups,
                    window._dragged_group_id,
                    row.group_id,
                )
                if decision == "invalid":
                    _clear_drop_indicator(window)
                    return Gdk.DragAction.MOVE

                listbox = window.connection_list
                direct_row = _listbox_row_at_y(listbox, y)
                _dragged_parent = window.group_manager.groups.get(
                    window._dragged_group_id, {}
                ).get("parent_id")

                seam = _group_reorder_seam_at_y(
                    window, y, window._dragged_group_id
                )

                if seam is None and window._drop_indicator_row is row:
                    pos = window._drop_indicator_position
                    if pos == "on_group" and direct_row is row:
                        return Gdk.DragAction.MOVE
                    # Only short-circuit an "above"/"below" indicator when the
                    # pointer is in a gap (direct_row=None). When on-row, let
                    # the display logic run so the indicator can transition from
                    # seam ("above") to nest ("on_group") as pointer moves deeper.
                    if pos in ("above", "below") and direct_row is None:
                        return Gdk.DragAction.MOVE

                # Seam has priority in gaps and during unnesting; nest wins on-row.
                if seam is not None:
                    seam_row, seam_zone = seam
                    _apply_group_reorder_indicator(window, seam_row, seam_zone)
                elif direct_row is row and decision == "nest":
                    _show_drop_indicator_on_group(window, row)
                elif direct_row is None:
                    _clear_drop_indicator(window)
                elif decision == "reorder":
                    # seam is None and pointer is on the parent row but NOT
                    # near any unnesting seam → nothing sensible to show.
                    if row.group_id == _dragged_parent:
                        _clear_drop_indicator(window)
                    else:
                        zone = _group_reorder_position_from_y(row, y, listbox)
                        _apply_group_reorder_indicator(window, row, zone)
                else:
                    zone = _group_reorder_position_from_y(row, y, listbox)
                    _apply_group_reorder_indicator(window, row, zone)
            
            # Dragging a connection onto a group row adds it to that group.
            elif (hasattr(row, "group_id")
                  and getattr(window, "_dragged_connections", None)):
                if _pointer_over_group_row(row, y, window.connection_list):
                    _show_drop_indicator_on_group(window, row)
                else:
                    _clear_drop_indicator(window)
            else:
                _clear_drop_indicator(window)
        else:
            _clear_drop_indicator(window)
        return Gdk.DragAction.MOVE
    except Exception as e:
        logger.error(f"Error handling motion: {e}")
        return Gdk.DragAction.MOVE


def _on_connection_list_leave(window, target):
    # GTK emits "leave" in the middle of its drop-crossing walk, and the
    # pointer may still rest on the placeholder's bar. Unparenting that row
    # now leaves GTK walking a detached widget up to NULL and segfaulting
    # (#1334), so take the rows out once the crossing has finished.
    _stop_connection_autoscroll(window)
    if not getattr(window, "_connection_list_leave_idle_id", 0):
        window._connection_list_leave_idle_id = GLib.idle_add(
            _finish_connection_list_leave, window
        )
    return True


def _cancel_connection_list_leave(window):
    source_id = getattr(window, "_connection_list_leave_idle_id", 0)
    if source_id:
        GLib.source_remove(source_id)
        window._connection_list_leave_idle_id = 0


def _finish_connection_list_leave(window):
    window._connection_list_leave_idle_id = 0
    _clear_drop_indicator(window)
    _hide_ungrouped_area(window)

    # Restore selection mode after drag
    if hasattr(window, '_drag_in_progress'):
        window._drag_in_progress = False
        window.connection_list.set_selection_mode(Gtk.SelectionMode.MULTIPLE)
    return GLib.SOURCE_REMOVE


def _show_drop_indicator(window, row, position):
    try:
        # Between-rows reorder: open a real gap with the placeholder row (the
        # list parts around it — no overlap), instead of painting a line inside
        # the target row. Clear any lingering group 'into' highlight first.
        # Also when it IS the target row: a lingering "on_group" highlight on
        # the same row must drop before the gap appears.
        if window._drop_indicator_row and hasattr(window._drop_indicator_row, 'hide_drop_indicators'):
            window._drop_indicator_row.hide_drop_indicators()
        _position_drop_placeholder(window, row, position)
    except Exception as e:
        logger.error(f"Error showing drop indicator: {e}")


def _row_at_y_or_nearest(window, y):
    """get_row_at_y, but bridge the inter-row margin gaps that return None.

    Sidebar rows carry a small vertical margin, so a cursor landing in the gap
    between two rows yields no row. Probe a few pixels either side so targeting
    stays reliable right up to the row edges.
    """
    lb = window.connection_list
    row = lb.get_row_at_y(int(y))
    if row is not None:
        return row
    for dy in (-4, 4, -8, 8):
        row = lb.get_row_at_y(int(y) + dy)
        if row is not None:
            return row
    return None


def _group_header_bounds_in_listbox(row, listbox) -> tuple:
    """Return ``(y0, y1)`` of the folder header in ``listbox`` coordinates."""
    try:
        content = getattr(row, "_content", None)
        if content is not None and listbox is not None:
            ok, _x0, y0 = content.translate_coordinates(listbox, 0, 0)
            if ok:
                h = content.get_allocation().height
                if h > 0:
                    return float(y0), float(y0 + h)
        if content is not None:
            ok, _x0, y_off = content.translate_coordinates(row, 0, 0)
            if ok:
                h = content.get_allocation().height
                if h > 0:
                    row_y = row.get_allocation().y
                    top = row_y + y_off
                    return float(top), float(top + h)
        alloc = row.get_allocation()
        return float(alloc.y), float(alloc.y + alloc.height)
    except Exception:
        alloc = row.get_allocation()
        return float(alloc.y), float(alloc.y + alloc.height)


def _row_allocation_contains_y(row, y, listbox, margin: int = 0) -> bool:
    """True when ``y`` falls inside the row allocation (± ``margin``) in listbox coords."""
    try:
        ok, _x0, y0 = row.translate_coordinates(listbox, 0, 0)
        h = row.get_allocation().height
        if not ok or h <= 0:
            alloc = row.get_allocation()
            y0, h = alloc.y, alloc.height
        return (y0 - margin) <= y < (y0 + h + margin)
    except Exception:
        return False


def _pointer_over_group_row(row, y, listbox=None) -> bool:
    """True when the pointer is on ``row`` (Gtk hit-test or allocation slack)."""
    listbox = listbox or row.get_parent()
    if listbox is None:
        return False
    try:
        if listbox.get_row_at_y(int(y)) is row:
            return True
        # CSS row margins sit outside the allocation; allow a little slack.
        return _row_allocation_contains_y(row, y, listbox, margin=6)
    except Exception:
        return False


def _listbox_row_at_y(listbox, y):
    """Row under ``y`` without gap-bridging probes."""
    try:
        return listbox.get_row_at_y(int(y))
    except Exception:
        return None


def _pointer_over_group_header(row, y, listbox=None) -> bool:
    """True when ``y`` is over the folder header content (legacy helper)."""
    listbox = listbox or row.get_parent()
    if listbox is None:
        return False
    try:
        y0, y1 = _group_header_bounds_in_listbox(row, listbox)
        return y0 <= y < y1
    except Exception:
        return False


def _group_reorder_position_from_y(row, y, listbox=None) -> str:
    """'above' / 'below' for gap reorder from list y (uses header midpoint)."""
    listbox = listbox or row.get_parent()
    try:
        y0, y1 = _group_header_bounds_in_listbox(row, listbox)
        mid = (y0 + y1) / 2
        return "above" if y < mid else "below"
    except Exception:
        return "above"


def _sidebar_projection_generation(window) -> Optional[int]:
    """Generation of the authoritative projection backing the group sidebar."""
    connection_manager = getattr(window, "connection_manager", None)
    snapshot = getattr(connection_manager, "snapshot", lambda: None)()
    return getattr(snapshot, "generation", None)


def _set_group_tree_drop_target(window, parent_id, index: int) -> None:
    window._drop_group_parent_id = parent_id
    window._drop_group_index = index
    window._drop_group_tree_target_set = True
    window._drop_group_generation = _sidebar_projection_generation(window)


def _tree_target_insert_before(manager, group_id: str) -> tuple:
    parent_id, idx = manager.sibling_index(group_id)
    return parent_id, idx


def _tree_target_insert_after(manager, group_id: str) -> tuple:
    parent_id, idx = manager.sibling_index(group_id)
    return parent_id, idx + 1


def _tree_target_nest_into(manager, group_id: str) -> tuple:
    return group_id, len(manager.get_ordered_siblings(group_id))


def _record_group_reorder_tree_target(window, ref_group_id: str, position: str) -> None:
    """Map a visual above/below highlight to ``(parent_id, child_index)``."""
    if not hasattr(window, "_dragged_group_id"):
        return
    manager = window.group_manager
    try:
        if position == "above":
            parent_id, index = _tree_target_insert_before(manager, ref_group_id)
        else:
            parent_id, index = _tree_target_insert_after(manager, ref_group_id)
        _set_group_tree_drop_target(window, parent_id, index)
    except ValueError:
        pass


def _sibling_group_rows(window, parent_id):
    """Group header rows sharing ``parent_id``, in sidebar list order."""
    rows = []
    for row in _iter_host_group_rows(window):
        if getattr(row, "is_tag_group", False):
            continue
        group = window.group_manager.groups.get(row.group_id)
        if group and group.get("parent_id") == parent_id:
            rows.append(row)
    return rows


def _subtree_bottom_y(row) -> float:
    """Bottom edge of a group subtree in listbox coordinates."""
    rows = _collect_group_subtree_rows(row)
    last = rows[-1] if rows else row
    alloc = last.get_allocation()
    return float(alloc.y + alloc.height)


def _group_reorder_seam_at_y(window, y, dragged_group_id):
    """If ``y`` is near a sibling seam, return ``(target_row, zone)`` for reorder.

    Checks seams at the dragged group's own level first, then walks up ancestor
    levels so dragging a nested group to a gap between its ancestor's siblings
    shows the unnesting indicator with the same generous ±16 px hit area.
    """
    dragged = window.group_manager.groups.get(dragged_group_id)
    if not dragged:
        return None

    listbox = window.connection_list
    hit = _GROUP_SEAM_HIT_PX

    def _scan(parent_id):
        siblings = _sibling_group_rows(window, parent_id)
        # A single sibling still has a valid "above" seam at its top edge
        # (e.g. unnesting a subgroup above an only-child top-level group);
        # only bail when there's nothing to seam against at all.
        if not siblings:
            return None
        for i, row in enumerate(siblings):
            if row.group_id == dragged_group_id:
                continue
            y0, _y1 = _group_header_bounds_in_listbox(row, listbox)
            if i == 0:
                if abs(y - y0) <= hit:
                    return row, "above"
            else:
                prev = siblings[i - 1]
                seam = (_subtree_bottom_y(prev) + y0) / 2.0
                if abs(y - seam) <= hit:
                    return row, "above"
            if i < len(siblings) - 1:
                nxt = siblings[i + 1]
                bottom = _subtree_bottom_y(row)
                if nxt.group_id == dragged_group_id:
                    drag_row = _find_group_row_by_id(window, dragged_group_id)
                    if drag_row is not None:
                        dy0, _ = _group_header_bounds_in_listbox(drag_row, listbox)
                        seam = (bottom + dy0) / 2.0
                        if abs(y - seam) <= hit:
                            return row, "below"
                else:
                    ny0, _ = _group_header_bounds_in_listbox(nxt, listbox)
                    seam = (bottom + ny0) / 2.0
                    if abs(y - seam) <= hit:
                        return nxt, "above"
        return None

    own_parent = dragged.get("parent_id")
    result = _scan(own_parent)
    if result is not None:
        return result

    current = own_parent
    while current is not None:
        parent_group = window.group_manager.groups.get(current)
        if not parent_group:
            break
        ancestor_parent = parent_group.get("parent_id")
        result = _scan(ancestor_parent)
        if result is not None:
            return result
        current = ancestor_parent

    return None


def _group_has_visible_children(row) -> bool:
    """True if the group row is followed by a deeper (descendant) row."""
    try:
        base = getattr(row, "_indent_level", 0)
        nxt = row.get_next_sibling()
        while nxt is not None and getattr(nxt, "drop_placeholder", False):
            nxt = nxt.get_next_sibling()
        if nxt is None or getattr(nxt, "ungrouped_area", False):
            return False
        return getattr(nxt, "_indent_level", 0) > base
    except Exception:
        return False


def _next_sibling_group_row(window, row):
    """Next group row at the same indent level, skipping descendants."""
    try:
        base = getattr(row, "_indent_level", 0)
        nxt = row.get_next_sibling()
        while nxt is not None:
            if getattr(nxt, "drop_placeholder", False):
                nxt = nxt.get_next_sibling()
                continue
            if getattr(nxt, "ungrouped_area", False):
                return None
            level = getattr(nxt, "_indent_level", 0)
            if level < base:
                return None
            if (level == base
                    and hasattr(nxt, "group_id")
                    and not getattr(nxt, "is_tag_group", False)):
                return nxt
            nxt = nxt.get_next_sibling()
    except Exception:
        pass
    return None


def _last_root_group_row(window):
    """Last top-level (indent 0) group row in the list, or None."""
    last = None
    child = window.connection_list.get_first_child()
    while child is not None:
        if (hasattr(child, "group_id")
                and not getattr(child, "is_tag_group", False)
                and not getattr(child, "drop_placeholder", False)
                and getattr(child, "_indent_level", 0) == 0):
            last = child
        child = child.get_next_sibling()
    return last


def _is_last_root_group(window, row):
    """True if row is the last top-level (indent 0) group in the list."""
    return (getattr(row, "_indent_level", 0) == 0
            and _last_root_group_row(window) is row)


def _group_section_end_index(window):
    """List index where the group section ends — first root connection or ungrouped row."""
    idx = 0
    child = window.connection_list.get_first_child()
    while child is not None:
        if getattr(child, "drop_placeholder", False):
            child = child.get_next_sibling()
            continue
        if getattr(child, "ungrouped_area", False):
            return idx
        # Ungrouped section header marks the end of the Groups block.
        if (getattr(child, "is_section_header", False)
                and getattr(child, "section_id", None) == "ungrouped"):
            return idx
        if (hasattr(child, "connection")
                and getattr(child, "_group_id", None) is None
                and not getattr(child, "_in_tag_section", False)
                and not getattr(child, "is_section_header", False)):
            return idx
        idx += 1
        child = child.get_next_sibling()
    return idx


def _show_group_end_drop(window):
    """Place the gap at the end of the group section."""
    last = _last_root_group_row(window)
    if last is None or last.group_id == getattr(window, "_dragged_group_id", None):
        _clear_drop_indicator(window)
        return
    placeholder = _create_drop_placeholder(window)
    if (placeholder.get_parent() is not None
            and window._drop_indicator_row is last
            and window._drop_indicator_position == "below"):
        return
    if window._drop_indicator_row and hasattr(window._drop_indicator_row, 'hide_drop_indicators'):
        window._drop_indicator_row.hide_drop_indicators()
    if placeholder.get_parent() is not None:
        window.connection_list.remove(placeholder)
    window.connection_list.insert(placeholder, _group_section_end_index(window))
    window._drop_indicator_row = last
    window._drop_indicator_position = "below"
    if hasattr(window, "_dragged_group_id"):
        manager = window.group_manager
        parent_id, index = _tree_target_insert_after(manager, last.group_id)
        _set_group_tree_drop_target(window, parent_id, index)


def _apply_group_reorder_indicator(window, row, zone: str) -> None:
    """Show a reorder gap for ``zone`` ('above' / 'below'), mapping expanded-group seams."""
    if zone == "below" and _group_has_visible_children(row):
        if _is_last_root_group(window, row):
            _show_group_end_drop(window)
            return
        nxt = _next_sibling_group_row(window, row)
        if nxt is not None:
            _show_drop_indicator(window, nxt, "above")
        else:
            _clear_drop_indicator(window)
    else:
        _show_drop_indicator(window, row, zone)


def _group_into_decision(groups, dragged_id, target_id) -> str:
    """How to treat an 'into' hover when dragging ``dragged_id`` over ``target_id``.

    Returns ``"invalid"`` (target is the dragged group or a descendant — would
    create a cycle), ``"reorder"`` (dragged is already a direct child of target,
    so nesting is a no-op — reorder instead), or ``"nest"`` (a real nest).
    """
    if not dragged_id or not target_id or target_id == dragged_id:
        return "invalid"
    # Walk target's ancestry: if we reach the dragged group, target is a
    # descendant and nesting would loop.
    cur = target_id
    seen = set()
    while cur is not None and cur not in seen:
        if cur == dragged_id:
            return "invalid"
        seen.add(cur)
        cur = groups.get(cur, {}).get("parent_id")
    if groups.get(dragged_id, {}).get("parent_id") == target_id:
        return "reorder"
    return "nest"


def _show_drop_indicator_on_group(window, row):
    """Show a special indicator when dropping a connection onto a group (adds to group)"""
    try:
        # Only update if the indicator has changed
        if (window._drop_indicator_row != row or
            window._drop_indicator_position != "on_group"):

            # A gap and the 'Add to Group' highlight must never show together.
            _remove_drop_placeholder(window)

            # Clear any existing indicators
            if window._drop_indicator_row and hasattr(window._drop_indicator_row, 'hide_drop_indicators'):
                window._drop_indicator_row.hide_drop_indicators()

            # Show group highlight indicator instead of line indicators
            if hasattr(row, 'show_group_highlight'):
                row.show_group_highlight(True)
            elif hasattr(row, 'show_drop_indicator'):
                # Fallback: show bottom indicator if group highlight not available
                row.show_drop_indicator(False)

            window._drop_indicator_row = row
            window._drop_indicator_position = "on_group"
            if hasattr(window, "_dragged_group_id"):
                manager = window.group_manager
                parent_id, index = _tree_target_nest_into(manager, row.group_id)
                _set_group_tree_drop_target(window, parent_id, index)
    except Exception as e:
        logger.error(f"Error showing group drop indicator: {e}")


def _create_ungrouped_area(window):
    if window._ungrouped_area_row:
        return window._ungrouped_area_row

    ungrouped_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

    from sshpilot import icon_utils
    icon = icon_utils.new_image_from_icon_name("folder-open-symbolic")
    icon.set_pixel_size(24)
    icon.add_css_class("dim-label")

    label = Gtk.Label(label=_("Drop connections here to ungroup them"))
    label.add_css_class("dim-label")
    label.add_css_class("caption")

    ungrouped_area.append(icon)
    ungrouped_area.append(label)

    ungrouped_row = Gtk.ListBoxRow()
    ungrouped_row.set_child(ungrouped_area)
    ungrouped_row.set_selectable(False)
    ungrouped_row.set_activatable(False)
    ungrouped_row.ungrouped_area = True

    window._ungrouped_area_row = ungrouped_row
    window._ungrouped_area_label = label
    return ungrouped_row


def _placeholder_insert_index(target_index, position):
    """List index where the insertion placeholder goes for a given target.

    'above' lands at the target's own slot; 'below' one past it.
    """
    return target_index if position == "above" else target_index + 1


def _create_drop_placeholder(window):
    """Cached slim placeholder row that opens a gap between rows during a drag.

    Mirrors Nautilus's reorder placeholder: a real, non-interactive list row
    inserted at the drop position so the list parts around it (clean gap, no
    overlap). Its visible content is the accent-bar DragIndicator.
    """
    if getattr(window, "_drop_placeholder_row", None) is not None:
        return window._drop_placeholder_row

    bar = DragIndicator()
    bar.set_visible(True)  # only ever in the tree mid-drag

    placeholder = Gtk.ListBoxRow()
    placeholder.set_child(bar)
    placeholder.set_selectable(False)
    placeholder.set_activatable(False)
    placeholder.add_css_class("drop-placeholder-row")
    placeholder.set_size_request(-1, _DROP_BAR_HEIGHT + 2)
    placeholder.drop_placeholder = True

    window._drop_placeholder_row = placeholder
    return placeholder


def _position_drop_placeholder(window, target_row, position):
    """Insert/move the gap placeholder relative to ``target_row``.

    Records the real target row + position for the WYSIWYG drop; the placeholder
    itself is purely visual.
    """
    try:
        placeholder = _create_drop_placeholder(window)

        # Already showing the same gap → nothing to do (avoids churn/flicker).
        if (placeholder.get_parent() is not None
                and window._drop_indicator_row is target_row
                and window._drop_indicator_position == position):
            return

        # Remove first so target_row.get_index() reflects the natural layout
        # (the placeholder may currently sit above the target). Same as Nautilus.
        if placeholder.get_parent() is not None:
            window.connection_list.remove(placeholder)

        target_index = target_row.get_index()
        if target_index < 0:
            return
        insert_index = _placeholder_insert_index(target_index, position)

        window.connection_list.insert(placeholder, insert_index)
        window._drop_indicator_row = target_row
        window._drop_indicator_position = position
        if (hasattr(window, "_dragged_group_id")
                and hasattr(target_row, "group_id")
                and position in ("above", "below")):
            _record_group_reorder_tree_target(
                window, target_row.group_id, position
            )
    except Exception as e:
        logger.error(f"Error positioning drop placeholder: {e}")


def _remove_drop_placeholder(window):
    """Remove the gap placeholder from the list (keeping the cached widget)."""
    try:
        placeholder = getattr(window, "_drop_placeholder_row", None)
        if placeholder is not None and placeholder.get_parent() is not None:
            window.connection_list.remove(placeholder)
    except Exception as e:
        logger.error(f"Error removing drop placeholder: {e}")


def _show_ungrouped_area(window):
    try:
        if window._ungrouped_area_visible:
            return

        hierarchy = window.group_manager.get_group_hierarchy()
        if not hierarchy:
            return

        ungrouped_row = _create_ungrouped_area(window)
        label = getattr(window, "_ungrouped_area_label", None)
        if label is not None:
            if hasattr(window, "_dragged_group_id"):
                label.set_label(_("Drop here to move to the top level"))
            else:
                label.set_label(_("Drop connections here to ungroup them"))
        window.connection_list.append(ungrouped_row)
        window._ungrouped_area_visible = True
    except Exception as e:
        logger.error(f"Error showing ungrouped area: {e}")


def _hide_ungrouped_area(window):
    try:
        if not getattr(window, "_ungrouped_area_visible", False):
            return

        row = getattr(window, "_ungrouped_area_row", None)
        if row is not None and row.get_parent() is not None:
            window.connection_list.remove(row)
        window._ungrouped_area_visible = False
    except Exception as e:
        logger.error(f"Error hiding ungrouped area: {e}")


def _clear_drop_indicator(window):
    try:
        _remove_drop_placeholder(window)
        if window._drop_indicator_row and hasattr(window._drop_indicator_row, 'hide_drop_indicators'):
            window._drop_indicator_row.hide_drop_indicators()

        window._drop_indicator_row = None
        window._drop_indicator_position = None
        window._drop_group_parent_id = None
        window._drop_group_index = None
        window._drop_group_tree_target_set = False
        window._drop_group_generation = None
    except Exception as e:
        logger.error(f"Error clearing drop indicator: {e}")
        _remove_drop_placeholder(window)
        window._drop_indicator_row = None
        window._drop_indicator_position = None
        window._drop_group_parent_id = None
        window._drop_group_index = None
        window._drop_group_tree_target_set = False
        window._drop_group_generation = None


def _sidebar_allows_inplace_dnd(window) -> bool:
    """True when the full hierarchy is shown without an active search/tag filter."""
    if getattr(window, "_tag_filter", None):
        return False
    search_entry = getattr(window, "search_entry", None)
    if search_entry is not None:
        try:
            if search_entry.get_text().strip():
                return False
        except Exception:
            pass
    return True


def _iter_host_group_rows(window):
    """Yield real (non-tag) group rows in the connection list."""
    connection_list = getattr(window, "connection_list", None)
    if connection_list is None:
        return
    child = connection_list.get_first_child()
    while child:
        if hasattr(child, "group_id") and not getattr(child, "is_tag_group", False):
            yield child
        child = child.get_next_sibling()


def _find_group_row_by_id(window, group_id: Optional[str]):
    if not group_id:
        return None
    for row in _iter_host_group_rows(window):
        if row.group_id == group_id:
            return row
    return None


def _collect_group_subtree_rows(group_row) -> List[Gtk.ListBoxRow]:
    """Return a group header and every descendant row in list order."""
    rows: List[Gtk.ListBoxRow] = [group_row]
    for member in getattr(group_row, "_member_rows", None) or []:
        rows.append(member)
    for child in getattr(group_row, "_child_group_rows", None) or []:
        rows.extend(_collect_group_subtree_rows(child))
    return rows


def _listbox_reposition_row(listbox, row, insert_index: int) -> None:
    if row.get_parent() is not None:
        listbox.remove(row)
    listbox.insert(row, insert_index)


def _group_connection_key(window, reference):
    """Return the group-storage identity with legacy-test compatibility."""
    resolver = getattr(window.group_manager, "connection_key", None)
    if callable(resolver):
        return resolver(reference)
    return getattr(reference, "id", None) or getattr(
        reference,
        "nickname",
        reference,
    )


def _detach_connection_member_rows(window, nickname: str, *, except_group_id=None) -> None:
    """Remove ``nickname`` from every group's tracked member rows."""
    target_key = _group_connection_key(window, nickname)
    for group_row in _iter_host_group_rows(window):
        if except_group_id is not None and group_row.group_id == except_group_id:
            continue
        members = getattr(group_row, "_member_rows", None) or []
        group_row._member_rows = [
            row for row in members
            if _group_connection_key(
                window,
                getattr(row, "connection", None),
            ) != target_key
        ]


def _connection_has_single_row(window, nickname: str) -> bool:
    manager = getattr(window, "connection_manager", None)
    if manager is None or not hasattr(manager, "find_connection_by_nickname"):
        return False
    connection = manager.find_connection_by_nickname(nickname)
    if connection is None:
        return False
    rows = window._rows_for_connection(connection) if hasattr(window, "_rows_for_connection") else []
    return len(rows) == 1


def _sync_group_member_rows(window, group_id: str) -> bool:
    """Reorder / re-home member rows for one group without a full rebuild."""
    group_row = _find_group_row_by_id(window, group_id)
    if group_row is None:
        return False

    group = window.group_manager.groups.get(group_id)
    if not group:
        return False

    desired_nicks = list(group.get("connections", []))
    indent_level = getattr(group_row, "_indent_level", 0) + 1
    row_by_nick: Dict[str, Gtk.ListBoxRow] = {}

    for nick in desired_nicks:
        if not _connection_has_single_row(window, nick):
            return False
        connection = window.connection_manager.find_connection_by_nickname(nick)
        row = window._rows_for_connection(connection)[0]
        row_by_nick[nick] = row
        if hasattr(row, "set_display_group_id"):
            row.set_display_group_id(group_id)
        if hasattr(row, "set_indentation"):
            row.set_indentation(indent_level)

    for nick in desired_nicks:
        _detach_connection_member_rows(window, nick, except_group_id=group_id)

    insert_at = group_row.get_index() + 1
    ordered_rows = []
    for nick in desired_nicks:
        row = row_by_nick[nick]
        ordered_rows.append(row)
        if row.get_index() != insert_at:
            current_idx = row.get_index()
            # Removing the row shifts all subsequent indices down by 1, so
            # when the row sits before insert_at the effective target is T-1.
            effective = insert_at - 1 if current_idx < insert_at else insert_at
            _listbox_reposition_row(window.connection_list, row, effective)
            insert_at = effective + 1
        else:
            insert_at += 1

    group_row._member_rows = ordered_rows
    return True


def _root_connections_start_index(window) -> int:
    """List index where ungrouped (root) connection rows begin."""
    insert_at = 0
    root_group_ids = sorted(
        (
            gid
            for gid, group in window.group_manager.groups.items()
            if group.get("parent_id") is None
        ),
        key=lambda gid: window.group_manager.groups[gid].get("order", 0),
    )
    for gid in root_group_ids:
        group_row = _find_group_row_by_id(window, gid)
        if group_row is None:
            return -1
        for subtree_row in _collect_group_subtree_rows(group_row):
            insert_at = max(insert_at, subtree_row.get_index() + 1)

    # Skip the Ungrouped section header so reorder lands on connection rows.
    child = window.connection_list.get_row_at_index(insert_at)
    if (child is not None
            and getattr(child, "is_section_header", False)
            and getattr(child, "section_id", None) == "ungrouped"):
        insert_at += 1
    return insert_at


def _sync_root_connection_rows(window) -> bool:
    """Reorder ungrouped connection rows at the end of the hosts list."""
    nicknames = list(window.group_manager.root_connections)
    start_index = _root_connections_start_index(window)
    if start_index < 0:
        return False

    ordered_rows = []
    for nick in nicknames:
        if not _connection_has_single_row(window, nick):
            return False
        connection = window.connection_manager.find_connection_by_nickname(nick)
        row = window._rows_for_connection(connection)[0]
        _detach_connection_member_rows(window, nick)
        if hasattr(row, "set_display_group_id"):
            row.set_display_group_id(None)
        if hasattr(row, "set_indentation"):
            row.set_indentation(0)
        ordered_rows.append(row)

    insert_at = start_index
    for row in ordered_rows:
        if row.get_index() != insert_at:
            _listbox_reposition_row(window.connection_list, row, insert_at)
        insert_at += 1

    # Keep the Ungrouped section header's child list in sync so expand/collapse
    # still covers every root connection after an in-place DnD move.
    header = window.connection_list.get_row_at_index(start_index - 1)
    if (header is not None
            and getattr(header, "is_section_header", False)
            and getattr(header, "section_id", None) == "ungrouped"
            and hasattr(header, "_child_rows")):
        header._child_rows = list(ordered_rows)
        if hasattr(header, "apply_descendant_visibility"):
            header.apply_descendant_visibility()
    return True


def _apply_child_group_order(window, parent_id: str) -> bool:
    """Reorder child group subtrees under ``parent_id`` to match GroupManager."""
    parent_row = _find_group_row_by_id(window, parent_id)
    if parent_row is None:
        return False

    parent_group = window.group_manager.groups.get(parent_id)
    if not parent_group:
        return False

    child_ids = list(parent_group.get("children", []))
    insert_at = parent_row.get_index() + 1
    for member in getattr(parent_row, "_member_rows", None) or []:
        insert_at = max(insert_at, member.get_index() + 1)

    ordered_child_rows = []
    for child_id in child_ids:
        child_row = _find_group_row_by_id(window, child_id)
        if child_row is None:
            return False
        ordered_child_rows.append(child_row)
        for subtree_row in _collect_group_subtree_rows(child_row):
            if subtree_row.get_index() != insert_at:
                _listbox_reposition_row(window.connection_list, subtree_row, insert_at)
            insert_at += 1

    parent_row._child_group_rows = ordered_child_rows
    return True


def _apply_root_group_order(window) -> bool:
    """Reorder top-level group subtrees to match GroupManager."""
    root_ids = sorted(
        (
            gid
            for gid, group in window.group_manager.groups.items()
            if group.get("parent_id") is None
        ),
        key=lambda gid: window.group_manager.groups[gid].get("order", 0),
    )

    # Skip pinned chrome above the Groups block (Local Terminal, Groups header).
    insert_at = 0
    child = window.connection_list.get_first_child()
    while child is not None:
        if getattr(child, "is_local_terminal_row", False) or (
            getattr(child, "is_section_header", False)
            and getattr(child, "section_id", None) == "groups"
        ):
            insert_at = child.get_index() + 1
            child = child.get_next_sibling()
            continue
        break

    ordered_root_rows = []
    for gid in root_ids:
        group_row = _find_group_row_by_id(window, gid)
        if group_row is None:
            return False
        ordered_root_rows.append(group_row)
        for subtree_row in _collect_group_subtree_rows(group_row):
            if subtree_row.get_index() != insert_at:
                _listbox_reposition_row(window.connection_list, subtree_row, insert_at)
            insert_at += 1

    # Rebind the Groups section header so collapse still covers every root group.
    if insert_at > 0:
        probe = window.connection_list.get_row_at_index(
            ordered_root_rows[0].get_index() - 1
        ) if ordered_root_rows else None
        if (probe is not None
                and getattr(probe, "is_section_header", False)
                and getattr(probe, "section_id", None) == "groups"
                and hasattr(probe, "_child_rows")):
            probe._child_rows = list(ordered_root_rows)
    return True


def _groups_needing_member_resync(window, nicknames: List[str]) -> set:
    """Return group ids whose member rows may be stale after a connection move."""
    needed = set()
    nick_set = {
        window.group_manager.connection_key(reference)
        for reference in nicknames
    }
    for group_row in _iter_host_group_rows(window):
        group_id = group_row.group_id
        group = window.group_manager.groups.get(group_id, {})
        group_nicks = set(group.get("connections", []))
        member_nicks = {
            window.group_manager.connection_key(
                getattr(row, "connection", None)
            )
            for row in (getattr(group_row, "_member_rows", None) or [])
        }
        if group_nicks & nick_set or member_nicks & nick_set:
            needed.add(group_id)
    return needed


def _apply_connection_dnd_in_place(window, connection_nicknames: List[str]) -> bool:
    if not _sidebar_allows_inplace_dnd(window):
        return False
    if not connection_nicknames:
        return False

    for nick in connection_nicknames:
        if not _connection_has_single_row(window, nick):
            return False

    groups_to_sync = _groups_needing_member_resync(window, connection_nicknames)
    needs_root_sync = any(
        window.group_manager.get_connection_group(nick) is None
        for nick in connection_nicknames
    )

    for group_id in groups_to_sync:
        if not _sync_group_member_rows(window, group_id):
            return False
    if needs_root_sync and not _sync_root_connection_rows(window):
        return False
    return True


def _apply_group_dnd_in_place(
    window,
    source_group_id: str,
    *,
    nested: bool,
    reparented: bool,
) -> bool:
    if nested or reparented:
        return False
    if not _sidebar_allows_inplace_dnd(window):
        return False

    source = window.group_manager.groups.get(source_group_id)
    if not source:
        return False

    parent_id = source.get("parent_id")
    if parent_id:
        return _apply_child_group_order(window, parent_id)
    return _apply_root_group_order(window)


def _show_sidebar_dnd_error(window, error):
    show_error = getattr(window, "show_error", None)
    if callable(show_error):
        show_error(str(error))
    else:
        logger.error("Sidebar DnD failed: %s", error)


def _run_dnd_mutation(window, make_operation, generation, *, save_sorted_view=True):
    """Run a sidebar placement built against the projection at ``generation``.

    ``make_operation(generation)`` returns the RPC call. In a sorted view the
    user placed the item against the order on screen, not the manual order
    the daemon stores, so that order is saved as the manual order first and
    the placement runs on top of it, with an Undo offered afterwards.
    """
    on_error = lambda error: _show_sidebar_dnd_error(window, error)
    controller = getattr(window.group_manager, "controller", None)
    begin = getattr(window, "begin_saving_sorted_view", None)
    plan = None
    if save_sorted_view and controller is not None and callable(begin):
        plan = begin(expected_generation=generation)
    if plan is None:
        operation = make_operation(generation)
        if controller is not None:
            try:
                controller.run(operation, on_success=lambda _result: None, on_error=on_error)
                return True
            except Exception as error:
                on_error(error)
                return False
        try:
            operation()
            return True
        except Exception as error:
            on_error(error)
            return False

    layout, undo, sorted_preset_id = plan
    saved = []

    def _save_layout(_previous):
        new_generation = window.client.set_connection_layout(layout)
        saved.append(True)
        return new_generation

    def _failed(error):
        if saved:
            # The sorted order is the manual order now; only the placement
            # on top of it failed.
            window.offer_sorted_view_undo(undo, sorted_preset_id)
        else:
            window.sorted_view_save_failed(sorted_preset_id)
        on_error(error)

    try:
        controller.run_sequence(
            (_save_layout, lambda new_generation: make_operation(new_generation)()),
            on_success=lambda _result: window.offer_sorted_view_undo(undo, sorted_preset_id),
            on_error=_failed,
        )
        return True
    except Exception as error:
        window.sorted_view_save_failed(sorted_preset_id)
        on_error(error)
        return False


def _submit_group_dnd_place(window, group_id, parent_id, index,
                            expected_generation=None, *, save_sorted_view=True):
    from sshpilot.api.models.connection_store import GroupId, PlaceGroupRequest

    def make_operation(generation):
        request = PlaceGroupRequest(
            group_id=GroupId(group_id),
            parent_id=GroupId(parent_id) if parent_id else None,
            index=index,
            expected_generation=generation,
        )
        return lambda: window.client.place_group(request)

    return _run_dnd_mutation(
        window, make_operation, expected_generation, save_sorted_view=save_sorted_view
    )


def _submit_connection_dnd_tag(window, request):
    operation = lambda: window.client.add_tag_to_connections(request)
    controller = getattr(window.group_manager, "controller", None)
    if controller is not None:
        try:
            controller.run(
                operation,
                on_success=lambda _result: None,
                on_error=lambda error: _show_sidebar_dnd_error(window, error),
            )
            return True
        except Exception as error:
            _show_sidebar_dnd_error(window, error)
            return False
    try:
        operation()
        return True
    except Exception as error:
        _show_sidebar_dnd_error(window, error)
        return False


def _submit_connection_dnd_move(
    window,
    connection_nicknames,
    *,
    source_group_id=None,
    target_group_id=None,
    target_connection_id=None,
    position=None,
    mode="exclusive",
):
    from sshpilot.api.models.connection_store import ConnectionPlacementMode, MoveConnectionsRequest

    nicknames = list(connection_nicknames)
    if not nicknames:
        return False
    snapshot = getattr(window.connection_manager, "snapshot", lambda: None)()

    def make_operation(generation):
        request = MoveConnectionsRequest(
            connection_ids=tuple(nicknames),
            source_group_id=source_group_id,
            target_group_id=target_group_id,
            target_connection_id=target_connection_id,
            position=position,
            expected_generation=generation,
            mode=ConnectionPlacementMode(mode),
        )
        return lambda: window.client.move_connections(request)

    return _run_dnd_mutation(
        window, make_operation, getattr(snapshot, "generation", None)
    )


def _on_connection_list_drop(window, target, value, x, y):
    try:
        # Capture what motion last highlighted before clearing it, so the drop
        # performs exactly the action the user saw (WYSIWYG). Re-deriving the
        # target/zone from y here is unreliable: autoscroll and the mid-drag
        # ungrouped-area row shift allocations between the last motion and drop.
        indicator_row = getattr(window, "_drop_indicator_row", None)
        indicator_pos = getattr(window, "_drop_indicator_position", None)
        drop_parent_id = getattr(window, "_drop_group_parent_id", None)
        drop_index = getattr(window, "_drop_group_index", None)
        drop_tree_target_set = getattr(window, "_drop_group_tree_target_set", False)
        drop_generation = getattr(window, "_drop_group_generation", None)
        _clear_drop_indicator(window)
        _hide_ungrouped_area(window)
        _stop_connection_autoscroll(window)

        # Restore selection mode after drag
        if hasattr(window, '_drag_in_progress'):
            window._drag_in_progress = False
            window.connection_list.set_selection_mode(Gtk.SelectionMode.MULTIPLE)

        # Pasteboard-safe JSON string (or bare dict in tests).
        value = decode_dnd_payload(value)
        if not isinstance(value, dict):
            return False

        drop_type = value.get("type")
        changes_made = False
        group_nested = False
        group_reparented = False
        connection_nicknames_applied: List[str] = []
        tag_drop = False

        if drop_type == "connection":
            connection_nicknames: List[str] = []
            source_group_id = value.get("source_group_id")
            payload = value.get("connections")
            # A selection spanning several displayed groups reports
            # source_group_id=None, exactly like a root-level drag. Only a
            # coherent single-source drag may reorder in place ("preserve");
            # a mixed one has to leave its old groups ("exclusive"), or the
            # store rejects the move.
            source_group_coherent = not (
                isinstance(payload, list)
                and len({
                    item.get("display_group_id")
                    for item in payload
                    if isinstance(item, dict)
                }) > 1
            )
            if isinstance(payload, list):
                for item in payload:
                    if isinstance(item, dict):
                        nickname = item.get("nickname")
                        if isinstance(nickname, str) and nickname not in connection_nicknames:
                            connection_nicknames.append(nickname)

            if not connection_nicknames:
                raw_list = value.get("connection_nicknames")
                if isinstance(raw_list, list):
                    for nickname in raw_list:
                        if isinstance(nickname, str) and nickname not in connection_nicknames:
                            connection_nicknames.append(nickname)

            if not connection_nicknames:
                nickname = value.get("connection_nickname")
                if isinstance(nickname, str):
                    connection_nicknames.append(nickname)

            if connection_nicknames:
                # Act on what motion highlighted (the placeholder gap / 'Add to
                # Group' highlight), not a fresh y recompute — keeps the drop
                # consistent with what the user saw. Fall back to a hit-test only
                # when there was no prior motion.
                target_row = indicator_row
                if target_row is None or target_row.get_parent() is None:
                    target_row = window.connection_list.get_row_at_y(int(y))
                # Reorder position for connection targets; group/tag targets use
                # 'on_group' (move into / add tag), which is not above/below.
                position = indicator_pos if indicator_pos in ("above", "below") else "below"

                if not target_row:
                    _submit_connection_dnd_move(
                        window,
                        connection_nicknames,
                        source_group_id=source_group_id,
                        target_group_id=None,
                    )
                    return True
                elif (getattr(target_row, "ungrouped_area", False)
                        or indicator_pos == "ungrouped"
                        or (getattr(target_row, "is_section_header", False)
                            and getattr(target_row, "section_id", None) == "ungrouped")):
                    _submit_connection_dnd_move(
                        window,
                        connection_nicknames,
                        source_group_id=source_group_id,
                        target_group_id=None,
                    )
                    return True
                else:
                    if getattr(target_row, "is_tag_group", False):
                        # Dropping onto a tag group adds the tag to the dragged
                        # connections (copy semantics — GroupManager untouched;
                        # its synthetic id must never reach move_connection).
                        if target_row.group_info.get("untagged"):
                            # The Untagged section is not a tag to apply.
                            return False
                        tag_name = str(target_row.group_info.get("name", "")).strip()
                        if not tag_name or getattr(window, "client", None) is None:
                            return False
                        from sshpilot.api.models.connection_store import AddTagToConnectionsRequest
                        snapshot = getattr(window.connection_manager, "snapshot", lambda: None)()
                        request = AddTagToConnectionsRequest(
                            connection_ids=tuple(connection_nicknames),
                            tag=tag_name,
                            expected_generation=getattr(snapshot, "generation", None),
                        )
                        _submit_connection_dnd_tag(window, request)
                        tag_drop = True
                        return True
                    elif hasattr(target_row, "group_id"):
                        target_group_id = target_row.group_id
                        first_connection = None
                        if position == "above":
                            group_info = window.group_manager.groups.get(target_group_id, {})
                            members = list(group_info.get("connections", []))
                            if members:
                                first_connection = members[0]
                        _submit_connection_dnd_move(
                            window,
                            connection_nicknames,
                            source_group_id=source_group_id,
                            target_group_id=target_group_id,
                            target_connection_id=first_connection,
                            position="above" if first_connection else None,
                            mode=(
                                "preserve"
                                if source_group_coherent
                                and source_group_id == target_group_id
                                else "exclusive"
                            ),
                        )
                        return True
                    else:
                        # Member rows under virtual tag groups are not drop
                        # targets (a drop here would move the connection into
                        # the reference row's real group, which reads as
                        # "dropped into the tag group").
                        if getattr(target_row, "_in_tag_section", False):
                            return False
                        target_connection = getattr(target_row, "connection", None)
                        if target_connection:
                            reference_nickname = target_connection.nickname
                            target_group_id = getattr(target_row, "_group_id", None)
                            _submit_connection_dnd_move(
                                window,
                                connection_nicknames,
                                source_group_id=source_group_id,
                                target_group_id=target_group_id,
                                target_connection_id=reference_nickname,
                                position=position,
                                mode=(
                                    "preserve"
                                    if source_group_coherent
                                    and source_group_id == target_group_id
                                    else "exclusive"
                                ),
                            )
                            return True

        elif drop_type == "group":
            group_id = value.get("group_id")
            group_id_applied = None
            if group_id:
                # Prefer the row motion last highlighted; only fall back to a
                # fresh hit-test when there was no prior motion (rare).
                if (indicator_row is not None
                        and hasattr(indicator_row, "group_id")
                        and not getattr(indicator_row, "is_tag_group", False)):
                    target_row = indicator_row
                else:
                    target_row = _row_at_y_or_nearest(window, y)
                    indicator_pos = None  # stale relative to this row; recompute below

                if (target_row and hasattr(target_row, "group_id")
                        and not getattr(target_row, "is_tag_group", False)):
                    target_group_id = target_row.group_id
                    if target_group_id != group_id:
                        if target_group_id in window.group_manager.groups:
                            manager = window.group_manager
                            source_group = manager.groups.get(group_id)

                            if indicator_pos == "on_group":
                                if (source_group
                                        and source_group.get("parent_id") == target_group_id):
                                    pass
                                elif drop_tree_target_set:
                                    # The nest preview captured (parent, index,
                                    # generation) at motion time. Submit exactly
                                    # that tuple so the request describes the
                                    # projection the user saw, even if the
                                    # authoritative store advanced meanwhile.
                                    if _submit_group_dnd_place(
                                        window, group_id, drop_parent_id,
                                        drop_index,
                                        expected_generation=drop_generation,
                                    ):
                                        return True
                                else:
                                    parent_id, index = _tree_target_nest_into(
                                        manager, target_group_id
                                    )
                                    if _submit_group_dnd_place(
                                        window, group_id, parent_id, index,
                                        expected_generation=_sidebar_projection_generation(window),
                                    ):
                                        return True
                            elif drop_tree_target_set:
                                if _submit_group_dnd_place(
                                    window, group_id, drop_parent_id, drop_index,
                                    expected_generation=drop_generation,
                                ):
                                    return True
                            elif indicator_pos in ("above", "below"):
                                if indicator_pos == "above":
                                    parent_id, index = _tree_target_insert_before(
                                        manager, target_group_id
                                    )
                                else:
                                    parent_id, index = _tree_target_insert_after(
                                        manager, target_group_id
                                    )
                                if _submit_group_dnd_place(
                                    window, group_id, parent_id, index,
                                    expected_generation=_sidebar_projection_generation(window),
                                ):
                                    return True
                        else:
                            logger.warning(f"Target group '{target_group_id}' does not exist")

        # Reflect model changes in the list without a full rebuild when possible.
        if changes_made:
            applied = False
            try:
                if drop_type == "connection" and connection_nicknames_applied and not tag_drop:
                    applied = _apply_connection_dnd_in_place(
                        window, connection_nicknames_applied
                    )
                elif drop_type == "group" and group_id_applied:
                    applied = _apply_group_dnd_in_place(
                        window,
                        group_id_applied,
                        nested=group_nested,
                        reparented=group_reparented,
                    )
            except Exception:
                logger.debug("In-place DnD update failed; rebuilding list", exc_info=True)
                applied = False
            if not applied:
                window.rebuild_connection_list()
            return True

        return False
    except Exception as e:
        logger.error(f"Error handling drop: {e}")
        return False


def _get_target_group_at_position(window, x, y):
    try:
        row = window.connection_list.get_row_at_y(int(y))
        if row and hasattr(row, "group_id"):
            return row.group_id
        elif row and hasattr(row, "connection"):
            connection = row.connection
            return window.group_manager.get_connection_group(connection.nickname)
        return None
    except Exception:
        return None


def _update_connection_autoscroll(window, y):
    """Update autoscroll velocity based on pointer position within the viewport."""
    scrolled = getattr(window, "connection_scrolled", None)
    if not scrolled:
        _stop_connection_autoscroll(window)
        return

    allocation = scrolled.get_allocation()
    height = allocation.height
    if height <= 0:
        _stop_connection_autoscroll(window)
        return

    margin = max(1.0, min(getattr(window, "_connection_autoscroll_margin", 48.0), height / 2))
    max_velocity = max(1.0, getattr(window, "_connection_autoscroll_max_velocity", 28.0))

    vadjustment = scrolled.get_vadjustment()
    adjustment_value = vadjustment.get_value() if vadjustment else 0.0
    viewport_y = max(0.0, min(height, y - adjustment_value))

    top_threshold = margin
    bottom_threshold = height - margin

    velocity = 0.0
    if viewport_y < top_threshold:
        distance = top_threshold - viewport_y
        velocity = -_calculate_autoscroll_velocity(distance, margin, max_velocity)
    elif viewport_y > bottom_threshold:
        distance = viewport_y - bottom_threshold
        velocity = _calculate_autoscroll_velocity(distance, margin, max_velocity)

    if velocity:
        _start_connection_autoscroll(window, velocity)
    else:
        _stop_connection_autoscroll(window)


def _calculate_autoscroll_velocity(distance, margin, max_velocity):
    """Scale the autoscroll velocity based on how deep the pointer is in the margin."""
    ratio = min(1.0, max(0.0, distance) / margin)
    return max_velocity * ratio


def _start_connection_autoscroll(window, velocity):
    """Ensure an autoscroll timeout is active with the requested velocity."""
    window._connection_autoscroll_velocity = float(velocity)

    timeout_id = getattr(window, "_connection_autoscroll_timeout_id", 0)
    if timeout_id:
        return

    interval = max(10, int(getattr(window, "_connection_autoscroll_interval_ms", 16)))

    def _step():
        return _connection_autoscroll_step(window)

    window._connection_autoscroll_timeout_id = GLib.timeout_add(interval, _step)


def _stop_connection_autoscroll(window):
    """Cancel any active autoscroll timeout and reset state."""
    timeout_id = getattr(window, "_connection_autoscroll_timeout_id", 0)
    if timeout_id:
        GLib.source_remove(timeout_id)
    window._connection_autoscroll_timeout_id = 0
    window._connection_autoscroll_velocity = 0.0


def _connection_autoscroll_step(window):
    scrolled = getattr(window, "connection_scrolled", None)
    if not scrolled:
        window._connection_autoscroll_timeout_id = 0
        window._connection_autoscroll_velocity = 0.0
        return False

    velocity = getattr(window, "_connection_autoscroll_velocity", 0.0)
    if not velocity:
        window._connection_autoscroll_timeout_id = 0
        return False

    adjustment = scrolled.get_vadjustment()
    if not adjustment:
        window._connection_autoscroll_timeout_id = 0
        window._connection_autoscroll_velocity = 0.0
        return False

    lower = adjustment.get_lower()
    upper = adjustment.get_upper() - adjustment.get_page_size()
    current = adjustment.get_value()

    if upper < lower:
        upper = lower

    new_value = max(lower, min(upper, current + velocity))

    if new_value != current:
        adjustment.set_value(new_value)

    # Keep the timeout running as long as velocity remains set
    if getattr(window, "_connection_autoscroll_velocity", 0.0):
        return True

    window._connection_autoscroll_timeout_id = 0
    return False


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _horizontal_clip(child: Gtk.Widget) -> Gtk.ScrolledWindow:
    """Wrap ``child`` so it can be allocated narrower than its content width.

    Overflow toolbars already hide excess actions into a "…" menu; this
    ScrolledWindow with EXTERNAL horizontal policy and ``min_content_width`` 0
    keeps the sidebar from flooring at the full button-row width. NEVER
    vertical policy keeps the row's natural height.
    """
    clip = Gtk.ScrolledWindow()
    clip.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER)
    clip.set_min_content_width(0)
    clip.set_propagate_natural_height(True)
    clip.set_hexpand(True)
    clip.set_child(child)
    return clip


def update_hide_hosts_button_visibility(window) -> None:
    """Offer Show Hostnames only while rows show user@hostname.

    Compact mode never shows the subtitle, so the toggle would do nothing
    visible in the sidebar there either. The View Options menu item hides
    itself while the action is disabled (``hidden-when=action-disabled``).
    """
    action = window.lookup_action('show-hostnames') if hasattr(window, 'lookup_action') else None
    if action is None:
        return
    config = getattr(window, 'config', None)
    relevant = False
    try:
        relevant = bool(
            config is not None
            and not _sidebar_is_compact(config)
            and config.get_setting('ui.sidebar_show_user_hostname', False)
        )
    except Exception:
        logger.debug("Failed to read hostname display settings", exc_info=True)
    action.set_enabled(relevant)


def _build_sidebar_header(window, sidebar_box):
    """Build the sidebar header-bar widgets (+ menu, search, view options).

    ``_assemble_sidebar_shell`` packs them into the sidebar's Adw.HeaderBar,
    so the title row carries the actions instead of a second button strip.
    """
    from sshpilot import icon_utils

    add_menu = Gio.Menu()
    add_menu.append(_('New Connection'), 'app.new-connection')
    add_menu.append(_('New Group'), 'win.create-group')
    # Its own section: a rule is made in Advanced Configuration and shows in
    # the Rules view, not in the connection list.
    rule_section = Gio.Menu()
    rule_section.append(_('New Connection - Advanced'), 'win.new-host-rule')
    add_menu.append_section(None, rule_section)
    add_button = Gtk.MenuButton()
    add_button.add_css_class('flat')
    add_button.set_can_focus(False)
    add_button.set_icon_name('list-add-symbolic')
    add_button.set_menu_model(add_menu)
    label_icon_button(add_button, _('New'), tooltip=_('New Connection, Group or Host Rule'))
    window._sidebar_add_button = add_button

    window.search_button = icon_utils.new_button_from_icon_name('system-search-symbolic')
    window.search_button.add_css_class('flat')
    shortcut = 'Cmd+F' if is_macos() else 'Ctrl+F'
    label_icon_button(
        window.search_button,
        _('Search Connections'),
        tooltip=_('Search Connections ({shortcut})').format(shortcut=shortcut),
    )
    window.search_button.connect('clicked', lambda *_: window.focus_search_entry())
    try:
        window.search_button.set_can_focus(False)
    except Exception:
        pass

    def _sync_show_hostnames_state():
        action = window.lookup_action('show-hostnames')
        if action is not None:
            action.set_state(GLib.Variant('b', not window._hide_hosts))

    def _toggle_hide_hosts(*_args):
        try:
            window._hide_hosts = not window._hide_hosts
            try:
                window.config.set_setting('ui.hide_hosts', window._hide_hosts)
            except Exception:
                pass
            for rows in window.connection_rows.values():
                for row in (rows if isinstance(rows, list) else [rows]):
                    if hasattr(row, 'apply_hide_hosts'):
                        row.apply_hide_hosts(window._hide_hosts)
            welcome_view = getattr(window, 'welcome_view', None)
            if welcome_view is not None and hasattr(welcome_view, 'apply_hide_hosts'):
                try:
                    welcome_view.apply_hide_hosts(window._hide_hosts)
                except Exception:
                    logger.debug("Failed to update Start page hostnames", exc_info=True)
            _sync_show_hostnames_state()
        except Exception:
            pass

    window._toggle_hide_hosts = _toggle_hide_hosts
    # Kept as a stateless alias for keyboard shortcuts; the menu uses the
    # stateful show-hostnames action so it can carry a check mark.
    if window.lookup_action('toggle-hide-hosts') is None:
        hide_action = Gio.SimpleAction.new('toggle-hide-hosts', None)
        hide_action.connect('activate', _toggle_hide_hosts)
        window.add_action(hide_action)
    if window.lookup_action('show-hostnames') is None:
        show_action = Gio.SimpleAction.new_stateful(
            'show-hostnames', None,
            GLib.Variant('b', not bool(getattr(window, '_hide_hosts', False))),
        )
        show_action.connect('activate', _toggle_hide_hosts)
        window.add_action(show_action)

    if window.lookup_action('filter-tag') is None:
        filter_action = Gio.SimpleAction.new_stateful(
            'filter-tag', GLib.VariantType.new('s'), GLib.Variant('s', '')
        )

        def _on_filter_tag(action, param):
            try:
                action.set_state(param)
                window._tag_filter = param.get_string() or None
                window.rebuild_connection_list()
            except Exception:
                logger.error("Failed to apply tag filter", exc_info=True)

        filter_action.connect('activate', _on_filter_tag)
        window.add_action(filter_action)

    # View options: sort + tag filter + show hostnames.
    view_button = window._build_sort_button()

    def _build_view_menu(btn):
        try:
            menu = Gio.Menu()

            sort_section = Gio.Menu()
            for preset_id in CONNECTION_SORT_MENU:
                item = Gio.MenuItem.new(CONNECTION_SORT_PRESETS[preset_id].title, None)
                item.set_action_and_target_value(
                    'win.sort-connections', GLib.Variant('s', preset_id)
                )
                sort_section.append_item(item)
            menu.append_section(_('Sort'), sort_section)

            tag_section = Gio.Menu()
            all_item = Gio.MenuItem.new(_('All Connections'), None)
            all_item.set_action_and_target_value(
                'win.filter-tag', GLib.Variant('s', '')
            )
            tag_section.append_item(all_item)

            tag_map = {}
            for conn in window.connection_manager.get_connections():
                try:
                    tag_map[conn.nickname] = effective_tags(
                        window.connection_manager.get_metadata(conn.nickname).get("tags", []),
                        getattr(conn, "protocol", None),
                    )
                except Exception:
                    pass
            for display_tag, nicknames in compute_tag_groups(tag_map):
                item = Gio.MenuItem.new(
                    f'{display_tag} ({len(nicknames)})', None
                )
                item.set_action_and_target_value(
                    'win.filter-tag', GLib.Variant('s', display_tag.casefold())
                )
                tag_section.append_item(item)
            menu.append_section(_('Filter by Tag'), tag_section)

            # Masks the user@hostname line; offered only while rows show it.
            # Skip the section when disabled, or its heading stays behind.
            hosts_action = window.lookup_action('show-hostnames')
            if hosts_action is None or hosts_action.get_enabled():
                privacy_section = Gio.Menu()
                # A plain action, so the label says what a click does
                # instead of carrying a check mark.
                label = (
                    _('Show user@hostname')
                    if getattr(window, '_hide_hosts', False)
                    else _('Hide user@hostname')
                )
                privacy_section.append_item(
                    Gio.MenuItem.new(label, 'win.toggle-hide-hosts')
                )
                menu.append_section(_('Privacy'), privacy_section)

            btn.set_menu_model(menu)
        except Exception:
            logger.error("Failed to build view options menu", exc_info=True)

    view_button.set_create_popup_func(_build_view_menu)
    window._sidebar_view_button = view_button

    # Main app menu (packed on the content header bar in setup_content_area).
    window.menu_button = Gtk.MenuButton()
    window.menu_button.add_css_class('flat')
    window.menu_button.set_can_focus(False)
    window.menu_button.set_icon_name('open-menu-symbolic')
    label_icon_button(window.menu_button, _('Main menu'), tooltip=_('Menu'))

    def _build_main_menu(btn):
        if btn.get_menu_model() is not None:
            return
        btn.set_menu_model(window.create_menu())
        window._install_main_menu_theme_selector()

    window.menu_button.set_create_popup_func(_build_main_menu)

    window._sidebar_header_start = [add_button]
    # pack_end order: the first item sits at the far end.
    window._sidebar_header_end = [view_button, window.search_button]
    update_hide_hosts_button_visibility(window)


def _build_sidebar_search(window, sidebar_box):
    """Build the collapsible connection search entry."""
    # Search container
    search_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    search_container.add_css_class('search-container')
    search_container.set_margin_start(2)
    search_container.set_margin_end(2)
    search_container.set_margin_bottom(6)
    
    # Search entry for filtering connections
    window.search_entry = Gtk.SearchEntry()
    window.search_entry.set_placeholder_text(_('Search connections'))
    # GTK does not expose placeholder text as an accessible name.
    set_accessible_name(window.search_entry, _('Search connections'))
    window.search_entry.connect('search-changed', window.on_search_changed)
    window.search_entry.connect('stop-search', window.on_search_stopped)
    search_key = Gtk.EventControllerKey()
    # Use the capture phase so Down/Up/Enter are handled before the
    # SearchEntry's internal text widget consumes them (otherwise arrow
    # keys move the cursor and Enter triggers default activation).
    search_key.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    search_key.connect('key-pressed', window._on_search_entry_key_pressed)
    window.search_entry.add_controller(search_key)
    # Prevent search entry from being the default focus widget
    window.search_entry.set_can_focus(True)
    window.search_entry.set_focus_on_click(False)
    search_container.append(window.search_entry)
    
    # Store reference to search container for showing/hiding
    window.search_container = search_container
    
    # Hide search container by default
    search_container.set_visible(False)
    
    sidebar_box.append(search_container)

def _create_sidebar_connection_list(window, sidebar_box):
    """Create the connection ListBox and wire selection/DnD."""
    # Connection list
    window.connection_scrolled = Gtk.ScrolledWindow()
    # NEVER horizontally so rows fit and ellipsize to the sidebar width.
    window.connection_scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    window.connection_scrolled.set_min_content_width(0)
    window.connection_scrolled.set_vexpand(True)
    window.connection_scrolled.set_hexpand(True)
    
    window.connection_list = Gtk.ListBox()
    window.connection_list.add_css_class("navigation-sidebar")
    _apply_sidebar_list_compact_class(
        window.connection_list, getattr(window, 'config', None)
    )
    _apply_sidebar_list_corner_class(
        window.connection_list, getattr(window, 'config', None)
    )
    # The sidebar has no visible heading, so name the list itself.
    set_accessible_name(window.connection_list, _('Connections'))
    window.connection_list.set_hexpand(True)
    window.connection_list.set_selection_mode(Gtk.SelectionMode.MULTIPLE)
    try:
        window.connection_list.set_can_focus(True)
    except Exception:
        pass
    
    
    # Connect signals
    window.connection_list.connect('row-selected', window.on_connection_selected)  # For button sensitivity
    window.connection_list.connect('row-activated', window.on_connection_activated)  # For Enter key/double-click

    # GTK auto-hides the window's focus-visible state after a few seconds of
    # keyboard inactivity, which makes a keyboard-selected connection row
    # look deselected (the focus ring vanishes) even though it still holds
    # focus and selection. Re-assert it while focus stays in the list.
    window.connect('notify::focus-visible', window._on_focus_visible_changed)

    # Arrow Up from the first row hops back to the search entry (capture
    # phase so we intercept before the ListBox's own boundary handling).
    nav_key = Gtk.EventControllerKey()
    nav_key.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    nav_key.connect('key-pressed', window._on_connection_list_nav_key)
    window.connection_list.add_controller(nav_key)
    
    # Make sure the connection list is focusable and can receive key events
    window.connection_list.set_focusable(True)
    window.connection_list.set_can_focus(True)
    # Manage focus manually so double-click activation can hand control to the terminal
    window.connection_list.set_focus_on_click(False)
    window.connection_list.set_activate_on_single_click(False)  # Require double-click to activate
    
    # Set connection list as the default focus widget for the sidebar
    # Queue this operation to avoid race conditions during startup
    def _set_sidebar_focus():
        if window.connection_list.get_parent() == sidebar_box:
            sidebar_box.set_focus_child(window.connection_list)
    
    window._queue_focus_operation(_set_sidebar_focus)
    
    # Set up drag and drop for reordering
    setup_connection_list_dnd(window)

def _attach_connection_list_context_menu(window):
    """Attach right-click context menu and middle-click open handlers."""
    # Right-click context menu using simple gesture without coordinate detection
    try:
        # Use a simple gesture but avoid all coordinate-based operations
        context_click = Gtk.GestureClick()
        context_click.set_button(Gdk.BUTTON_SECONDARY)  # Only handle right-click
        # Capture phase so this gesture handles the right-click before the
        # ListBox's own row handling.
        context_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

        def _build_and_show_menu(row):
            # Build a Gtk.PopoverMenu from the shared sidebar context menu helper.
            # Reset any batch-target snapshot from a previous menu.
            window._context_menu_connections = None
            window._context_menu_group_rows = None
            menu = IconContextMenu()

            def _on_popover_closed(popover, *_):
                # Only clear context state if this is still the active
                # popover — a newer right-click may have already replaced
                # it. Always unparent so popovers don't accumulate.
                if getattr(window, '_context_menu_popover', None) is popover:
                    window._context_menu_popover = None
                    window._context_menu_row = None
                    window._context_menu_connection = None
                    window._context_menu_connections = None
                    window._context_menu_group_rows = None
                try:
                    popover.unparent()
                except Exception:
                    pass

            if getattr(row, 'is_local_terminal_row', False):
                menu.add_section(
                    menu.add_item(
                        'utilities-terminal-symbolic',
                        _('Open Local Terminal'),
                        lambda: window.terminal_manager.show_local_terminal(),
                    ),
                )
            elif getattr(row, 'is_section_header', False):
                # Section chrome only toggles expand/collapse on activate.
                return
            elif getattr(row, 'is_tag_group', False):
                # Virtual tag groups: rename the tag or open members in
                # split view — no edit/delete/run (nothing to mutate).
                # The Untagged section is not a real tag: no rename.
                untagged = bool(getattr(row, 'group_info', {}).get('untagged'))
                menu.add_section(
                    None if untagged else menu.add_item('document-edit-symbolic', _('Rename Tag…'), lambda: window.on_rename_tag_action(row)),
                    menu.add_item('view-grid-symbolic', _('Open in Split View'), lambda: window._open_tag_group_split(row)),
                )
            elif hasattr(row, 'group_id'):
                group_info = window.group_manager.groups.get(row.group_id, {})
                is_nested = bool(group_info.get('parent_id'))
                # Right-clicking inside a multi-selection keeps it, so the menu
                # must say what it will act on. Only delete is a batch action;
                # the rest target one group and are hidden, mirroring the
                # multi-connection menu below.
                try:
                    selected_group_rows = [
                        r for r in window._get_selected_group_rows()
                        if not getattr(r, 'is_tag_group', False)
                    ]
                except Exception:
                    selected_group_rows = []
                multi_groups = len(selected_group_rows) > 1 and row in selected_group_rows
                # Snapshot the targets for the lifetime of this menu so the
                # delete acts on what was selected when the menu opened.
                window._context_menu_group_rows = (
                    list(selected_group_rows) if multi_groups else None
                )
                if multi_groups:
                    menu.add_section(
                        menu.add_item('user-trash-symbolic', _('Delete Groups'), lambda: window.on_delete_group_action(None, None)),
                    )
                else:
                    menu.add_section(
                        menu.add_item('document-edit-symbolic', _('Edit Group'), lambda: window.on_edit_group_action(None, None)),
                        menu.add_item('avatar-default-symbolic', _('Set Login Profile…'), lambda: window.on_set_group_login_profile_action(None, None)) if hasattr(window, 'on_set_group_login_profile_action') else None,
                        menu.add_item('view-grid-symbolic', _('Open in Split View'), lambda: window.on_open_group_in_split_view_action(None, None)),
                        menu.add_item('utilities-terminal-symbolic', _('Run Command…'), lambda: window.on_run_command_action()),
                        menu.add_item('edit-undo-symbolic', _('Ungroup'), lambda: window.on_move_group_to_root_action(None, None)) if is_nested else None,
                        menu.add_item('user-trash-symbolic', _('Delete Group'), lambda: window.on_delete_group_action(None, None)),
                    )
            else:
                conn = getattr(row, 'connection', None)
                # The right-click gesture has already collapsed the
                # selection to the clicked row unless it was part of a
                # multi-selection, so the selection reflects intent here.
                # Dedupe by connection: the same connection may be selected
                # through several rows (real group + tag group).
                try:
                    selected_conns = window._connections_from_rows(
                        window._get_selected_connection_rows()
                    )
                except Exception:
                    selected_conns = [conn] if conn else []
                multi = len(selected_conns) > 1
                # Snapshot the targets for the lifetime of this menu so
                # batch actions operate on exactly what was selected when
                # the menu opened, even if the selection changes before
                # the item callback runs.
                window._context_menu_connections = list(selected_conns) if multi else None

                # Protocol capabilities decide which per-host actions make
                # sense (all-capable for SSH, narrower for plugin protocols).
                conn_caps = capabilities_for(conn) if conn else frozenset()
                all_remote_command = bool(selected_conns) and all(
                    Capability.REMOTE_COMMAND in capabilities_for(c)
                    for c in selected_conns
                )

                if multi:
                    # Multi-selection: only actions that operate on all
                    # selected connections; per-host dialogs are hidden.
                    menu.add_section(
                        menu.add_item('list-add-symbolic', _('Open New Connections'), lambda: window.on_open_new_connection_action(None, None)),
                        menu.add_item('view-grid-symbolic', _('Open in Split View'), lambda: window.on_open_in_split_view_action(None, None)),
                        menu.add_item('utilities-terminal-symbolic', _('Run Command on Hosts…'), lambda: window.on_run_command_action()) if all_remote_command else None,
                    )
                else:
                    menu.add_section(
                        menu.add_item('list-add-symbolic', _('Open in new tab'), lambda: window.on_open_new_connection_action(None, None)),
                        menu.add_item('document-edit-symbolic', _('Edit'), lambda: window.on_edit_connection_action(None, None)),
                        menu.add_item('view-grid-symbolic', _('Open in Split View'), lambda: window.on_open_in_split_view_action(None, None)),
                        menu.add_item('utilities-terminal-symbolic', _('Run Command on Host…'), lambda: window.on_run_command_action()) if Capability.REMOTE_COMMAND in conn_caps else None,
                        menu.add_item('edit-copy-symbolic', _('Duplicate'), lambda: window.on_duplicate_connection_action(None, None)),
                        # A container, pod or serial console has no address: the
                        # fallback would copy the connection's own ID.
                        menu.add_item('edit-copy-symbolic', _('Copy Address'), lambda: window._copy_connection_address()) if (conn and (getattr(conn, 'protocol', 'ssh') == 'ssh' or getattr(conn, 'hostname', ''))) else None,
                        menu.add_item('utilities-terminal-symbolic', _('Copy SSH Command'), lambda: window.on_copy_ssh_command_action(None, None)) if (conn and getattr(conn, 'protocol', 'ssh') == 'ssh') else None,
                        # The connection's Host block, among the blocks that apply to it.
                        menu.add_item('document-properties-symbolic', _('Advanced Configuration'), lambda: window.on_advanced_config_for_connection_action()) if (conn and getattr(conn, 'protocol', 'ssh') == 'ssh') else None,
                        menu.add_item('info-outline-symbolic', _('Dashboard…'), lambda: window.on_machine_info_action()) if Capability.REMOTE_COMMAND in conn_caps else None,
                    )

                def _has_wol_mac(c):
                    try:
                        meta = window.connection_manager.get_metadata(c.nickname) if c else {}
                        return bool((meta or {}).get('wol_mac', '').strip())
                    except Exception:
                        return False

                wol_item = None
                if any(_has_wol_mac(c) for c in (selected_conns or [conn])):
                    wol_item = menu.add_item('network-wireless-symbolic', _('Wake on LAN'), lambda: window.on_wake_on_lan_action(None, None))
                if multi:
                    menu.add_section(wol_item)
                else:
                    menu.add_section(
                        menu.add_item('folder-symbolic', _('Manage Files'), lambda: window.on_manage_files_action(None, None)) if Capability.FILE_TRANSFER in conn_caps else None,
                        menu.add_item('dialog-password-symbolic', _('Copy Key to Server'), lambda: window.on_copy_key_to_server_action(None, None)) if Capability.KEY_DEPLOYMENT in conn_caps else None,
                        menu.add_item('dialog-password-symbolic', _('Manage authorized_keys…'), lambda: window.on_manage_authorized_keys_action(None, None)) if Capability.KEY_DEPLOYMENT in conn_caps else None,
                        wol_item,
                        # System terminal rides build_native_command(), an SSH-only path.
                        menu.add_item('utilities-terminal-symbolic', _('Open in System Terminal'), lambda: window.on_open_in_system_terminal_action(None, None)) if (getattr(conn, 'protocol', 'ssh') == 'ssh' and not should_hide_external_terminal_options()) else None,
                    )

                def _conn_groups(c):
                    try:
                        return window.group_manager.get_connection_groups(c.nickname) if c else []
                    except Exception:
                        return []

                current_groups = _conn_groups(conn)
                any_grouped = any(_conn_groups(c) for c in selected_conns) if multi else bool(current_groups)
                row_group_id = getattr(row, '_group_id', None)
                ungroup_label = _('Remove from Group') if (not multi and row_group_id and len(current_groups) > 1) else _('Ungroup')
                menu.add_section(
                    menu.add_item('folder-symbolic', _('Move to Group'), lambda: window.on_move_to_group_action(None, None)),
                    menu.add_item('list-add-symbolic', _('Copy to Group'), lambda: window.on_copy_to_group_action(None, None)),
                    menu.add_item('edit-undo-symbolic', ungroup_label, lambda: window.on_move_to_ungrouped_action(None, None)) if any_grouped else None,
                )
                # Login profiles are SSH-only; the action refuses anything else.
                if hasattr(window, 'on_assign_login_profile_action') and any(
                    getattr(c, 'protocol', 'ssh') == 'ssh'
                    for c in (selected_conns or ([conn] if conn else []))
                ):
                    menu.add_section(
                        menu.add_item('avatar-default-symbolic', _('Assign Login Profile…'), lambda: window.on_assign_login_profile_action(None, None)),
                    )

                try:
                    pin_targets = selected_conns if multi else ([conn] if conn else [])
                    all_pinned = bool(pin_targets) and all(
                        window.connection_manager.get_metadata(c.nickname).get("pinned", False)
                        for c in pin_targets
                    )
                    if all_pinned:
                        menu.add_section(
                            menu.add_item('starred-symbolic', _('Unpin from Start Page'), lambda: window._toggle_pin_connections(pin_targets)),
                        )
                    else:
                        menu.add_section(
                            menu.add_item('non-starred-symbolic', _('Pin to Start Page'), lambda: window._toggle_pin_connections(pin_targets)),
                        )
                except Exception:
                    pass

                # Plugin-contributed connection actions (single SSH host),
                # e.g. "Docker Console". The menu is rebuilt per right-click,
                # so actions registered at activate time appear here.
                try:
                    if not multi and conn and getattr(conn, 'protocol', 'ssh') == 'ssh':
                        ph = getattr(window, 'plugin_host', None)
                        actions = ph.ui.connection_actions() if ph is not None else []
                        if actions:
                            nick = getattr(conn, 'nickname', '')

                            # The menu closes only after the clicked item's
                            # callback returns, and an action may block on a
                            # modal prompt (Docker Console asks for a missing
                            # SSH password while building its page). Start it
                            # once the menu is gone so the menu doesn't stay up
                            # over the prompt.
                            def _run_later(fid, nk):
                                def _run():
                                    try:
                                        ph.ui.run_connection_action(fid, nk)
                                    except Exception:
                                        logger.exception("Plugin connection action %s failed", fid)
                                    return False
                                GLib.idle_add(_run)

                            menu.add_section(*[
                                menu.add_item(
                                    a.icon_name or 'application-x-executable-symbolic',
                                    a.label,
                                    lambda fid=a.full_id, nk=nick: _run_later(fid, nk),
                                )
                                for a in actions
                            ])
                except Exception:
                    logger.debug("Failed to add plugin connection actions", exc_info=True)

                menu.add_section(
                    menu.add_item('user-trash-symbolic', _('Delete'), lambda: window.on_delete_connection_action(None, None)),
                )

            popover = menu.show(row, on_closed=_on_popover_closed)
            window._context_menu_popover = popover

            # Disable the autohide modal grab. An autohide popover grabs all
            # input while open, so the next right-click on another row is
            # swallowed to dismiss this popover and never reaches our gesture
            # (a "dead click"). Without the grab, every right-click reaches the
            # handler, which closes this menu and opens the next one in a
            # single click. We handle dismissal ourselves (see below).
            try:
                popover.set_autohide(False)
            except Exception:
                pass

            # Escape closes the menu (autohide normally provides this).
            try:
                key_ctrl = Gtk.EventControllerKey()

                def _on_menu_key(_c, keyval, _code, _state):
                    if keyval == Gdk.KEY_Escape:
                        popover.popdown()
                        return True
                    return False

                key_ctrl.connect('key-pressed', _on_menu_key)
                popover.add_controller(key_ctrl)
            except Exception:
                pass

        def _on_right_click(gesture, n_press, x, y):
            try:
                logger.debug("Simple right-click detected - showing context menu for selected row")

                # Try to detect the clicked row, but fall back to selected row if detection fails
                row = window._pick_connection_list_row(x, y)
                if row is not None:
                    logger.debug("Using clicked row for context menu")

                # Fallback to selected row if click detection failed
                if not row:
                    try:
                        row = window.connection_list.get_selected_row()
                        if row:
                            logger.debug("Using currently selected row for context menu (fallback)")
                        else:
                            # If no selection, use first row
                            first_visible = window.connection_list.get_row_at_index(0)
                            if first_visible:
                                row = first_visible
                                logger.debug("Using first row for context menu (no selection)")
                    except Exception as e:
                        logger.debug(f"Failed to get selected row: {e}")

                if not row:
                    logger.debug("No row available for context menu")
                    return

                # Claim the event sequence so the right-click stops here and
                # is not also processed by the ListBox's own handling.
                try:
                    gesture.set_state(Gtk.EventSequenceState.CLAIMED)
                except Exception:
                    pass

                # Dismiss and detach any context menu still open from a
                # previous right-click before showing the new one. The menu is
                # non-autohide, so this right-click reaches us instead of being
                # swallowed to close the old popover, letting us replace it in a
                # single click.
                prev_popover = getattr(window, '_context_menu_popover', None)
                if prev_popover is not None:
                    window._context_menu_popover = None
                    try:
                        prev_popover.popdown()
                    except Exception:
                        pass
                    try:
                        if prev_popover.get_parent() is not None:
                            prev_popover.unparent()
                    except Exception:
                        pass

                # Highlight the right-clicked row so the UI reflects which
                # connection the context menu applies to. Mirror standard
                # file-manager behavior: right-clicking a row that isn't part
                # of the current selection selects just that row; right-
                # clicking within an existing multi-selection preserves it.
                try:
                    already_selected = row in window.connection_list.get_selected_rows()
                except Exception:
                    already_selected = False
                if not already_selected:
                    window._select_only_row(row)

                # Move the keyboard focus (focus ring) to the right-clicked row
                # too, otherwise it stays on a previously keyboard-focused row.
                try:
                    row.grab_focus()
                except Exception:
                    pass

                # Set context menu data
                window._context_menu_row = row
                window._context_menu_connection = getattr(row, 'connection', None)
                # Safe for tag rows too: the only consumer that acts on a
                # synthetic tag id is split view (which we want); edit/
                # delete/run all bail on groups.get('tag::…') -> None.
                window._context_menu_group_row = row if hasattr(row, 'group_id') else None

                _build_and_show_menu(row)

            except Exception as e:
                logger.error(f"Failed to create context menu: {e}")
        
        context_click.connect('pressed', _on_right_click)
        window.connection_list.add_controller(context_click)

        # Because the context menu is non-autohide (see _build_and_show_menu),
        # it no longer dismisses itself when the user clicks away. Close it on
        # any primary/middle press elsewhere in the window so it behaves like a
        # normal context menu. Presses on the popover's own menu items land on
        # a separate surface and do not reach this controller, so selecting an
        # item still works. Runs in the capture phase but never claims the
        # event, so normal click handling proceeds.
        def _dismiss_context_menu_on_press(gesture, n_press, x, y):
            pop = getattr(window, '_context_menu_popover', None)
            if pop is None:
                return
            window._context_menu_popover = None
            try:
                pop.popdown()
            except Exception:
                pass
            try:
                if pop.get_parent() is not None:
                    pop.unparent()
            except Exception:
                pass

        dismiss_click = Gtk.GestureClick()
        dismiss_click.set_button(0)  # any button
        dismiss_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

        def _on_dismiss_press(gesture, n_press, x, y):
            # The right-click handler manages replacing the menu itself; only
            # dismiss here for non-secondary buttons.
            try:
                if gesture.get_current_button() == Gdk.BUTTON_SECONDARY:
                    return
            except Exception:
                pass
            _dismiss_context_menu_on_press(gesture, n_press, x, y)

        dismiss_click.connect('pressed', _on_dismiss_press)
        window.add_controller(dismiss_click)

        middle_click = Gtk.GestureClick()
        middle_click.set_button(Gdk.BUTTON_MIDDLE)

        def _on_middle_click(gesture, n_press, x, y):
            if n_press != 1:
                return


            row = window._pick_connection_list_row(x, y)

            if not row:
                try:
                    row = window.connection_list.get_selected_row()
                except Exception:
                    row = None

            if not row:
                return

            # Middle click opens tabs: one for a connection row, one per member
            # for a group row (which confirms first when the group is a big one).
            # The pinned local-terminal row opens a local shell instead.
            if getattr(row, 'is_local_terminal_row', False):
                try:
                    window.terminal_manager.show_local_terminal()
                    gesture.set_state(Gtk.EventSequenceState.CLAIMED)
                except Exception:
                    logger.debug(
                        "Middle-click local terminal failed", exc_info=True
                    )
                return

            is_group = not hasattr(row, 'connection') and hasattr(row, 'group_id')
            if is_group:
                open_action = getattr(window, 'on_open_group_in_tabs_action', None)
            elif hasattr(row, 'connection'):
                open_action = getattr(window, 'on_open_new_connection_action', None)
            else:
                open_action = None
            if open_action is None:
                return

            previous_row = getattr(window, '_context_menu_row', None)
            previous_connection = getattr(window, '_context_menu_connection', None)
            previous_connections = getattr(window, '_context_menu_connections', None)
            previous_group_row = getattr(window, '_context_menu_group_row', None)

            try:
                window._context_menu_row = row
                window._context_menu_connection = getattr(row, 'connection', None)
                window._context_menu_group_row = row if is_group else None
                # Middle-click targets only the clicked row; a multi-select
                # snapshot from a still-open context menu must not win.
                window._context_menu_connections = None
                open_action(None, None)
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            finally:
                window._context_menu_row = previous_row
                window._context_menu_connection = previous_connection
                window._context_menu_connections = previous_connections
                window._context_menu_group_row = previous_group_row

        middle_click.connect('pressed', _on_middle_click)
        window.connection_list.add_controller(middle_click)
    except Exception:
        pass

def _attach_connection_list_shortcuts(window):
    """Attach Ctrl/Cmd+Enter shortcut to open selected connections."""
    # Add keyboard controller for Ctrl/⌘+Enter to open new connection
    try:
        key_controller = Gtk.ShortcutController()
        key_controller.set_scope(Gtk.ShortcutScope.LOCAL)
        
        def _on_ctrl_enter(widget, *args):
            try:
                window._open_new_connection_tabs(
                    window._connections_from_rows(
                        window._get_selected_connection_rows()
                    )
                )
            except Exception as e:
                logger.error(
                    f"Failed to open new connection with {get_primary_modifier_label()}+Enter: {e}"
                )
            return True
        
        trigger = '<Meta>Return' if is_macos() else '<Primary>Return'
        
        key_controller.add_shortcut(Gtk.Shortcut.new(
            Gtk.ShortcutTrigger.parse_string(trigger),
            Gtk.CallbackAction.new(_on_ctrl_enter)
        ))
        
        window.connection_list.add_controller(key_controller)
    except Exception as e:
        logger.debug(
            f"Failed to add {get_primary_modifier_label()}+Enter shortcut: {e}"
        )

def _build_sidebar_toolbar(window, sidebar_box):
    """Build connection and group toolbars at the bottom of the sidebar."""
    from sshpilot.overflow_toolbar import OverflowToolbar

    toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    toolbar.set_hexpand(True)
    toolbar.set_margin_start(6)
    toolbar.set_margin_end(6)
    toolbar.set_margin_top(6)
    toolbar.set_margin_bottom(6)
    toolbar.add_css_class('toolbar')
    try:
        min_h, nat_h, min_baseline, nat_baseline = toolbar.measure(
            Gtk.Orientation.VERTICAL, -1)
        window._toolbar_row_height = max(min_h, nat_h)

        def _on_toolbar_alloc(widget, allocation):
            try:
                window._toolbar_row_height = allocation.height
            except Exception:
                pass
        toolbar.connect('size-allocate', _on_toolbar_alloc)
    except Exception:
        window._toolbar_row_height = 36

    from sshpilot import icon_utils

    # Priority: edit + delete stay visible longest; the rest overflow first.
    window.connection_toolbar = OverflowToolbar(
        spacing=6,
        primary_count=2,
        accessible_name=_('Connection actions'),
    )

    window.edit_button = icon_utils.new_button_from_icon_name('document-edit-symbolic')
    window.edit_button.add_css_class('flat')
    window.edit_button.set_tooltip_text(_('Edit Connection'))
    window.edit_button.set_sensitive(False)
    window.edit_button.connect('clicked', window.on_edit_connection_clicked)
    window.connection_toolbar.add_item(window.edit_button)

    window.delete_button = icon_utils.new_button_from_icon_name('user-trash-symbolic')
    window.delete_button.add_css_class('flat')
    window.delete_button.set_tooltip_text(_('Delete Connection'))
    window.delete_button.set_sensitive(False)
    window.delete_button.connect('clicked', window.on_delete_connection_clicked)
    window.connection_toolbar.add_item(window.delete_button)

    window.copy_key_button = icon_utils.new_button_from_icon_name('dialog-password-symbolic')
    window.copy_key_button.add_css_class('flat')
    label_icon_button(
        window.copy_key_button,
        _('Copy Key to Server'),
        tooltip=_('Copy public key to server for passwordless login ({shortcut}+Shift+K)').format(
            shortcut=get_primary_modifier_label()),
    )
    window.copy_key_button.set_sensitive(False)
    window.copy_key_button.connect('clicked', window.on_copy_key_to_server_clicked)
    window.connection_toolbar.add_item(window.copy_key_button)

    window.scp_button = icon_utils.new_button_from_icon_name('vertical-arrows-long-symbolic')
    window.scp_button.add_css_class('flat')
    window.scp_button.set_tooltip_text(_('Transfer files with scp'))
    window.scp_button.set_sensitive(False)
    window.scp_button.connect('clicked', window.on_scp_button_clicked)
    window.connection_toolbar.add_item(window.scp_button)

    window.manage_files_button = icon_utils.new_button_from_icon_name('folder-symbolic')
    window.manage_files_button.add_css_class('flat')
    primary_label = get_primary_modifier_label()
    label_icon_button(
        window.manage_files_button,
        _("Manage Files"),
        tooltip=_("Open file manager for remote server ({shortcut}+Shift+O)").format(
            shortcut=primary_label),
    )
    window.manage_files_button.set_sensitive(False)
    window.manage_files_button.connect('clicked', window.on_manage_files_button_clicked)
    window.connection_toolbar.add_item(window.manage_files_button)

    if not should_hide_external_terminal_options():
        window.system_terminal_button = icon_utils.new_button_from_icon_name(
            'utilities-terminal-symbolic')
        window.system_terminal_button.add_css_class('flat')
        window.system_terminal_button.set_tooltip_text(
            _('Open connection in system terminal'))
        window.system_terminal_button.set_sensitive(False)
        window.system_terminal_button.connect(
            'clicked', window.on_system_terminal_button_clicked)
        window.connection_toolbar.add_item(window.system_terminal_button)

    window.group_toolbar = OverflowToolbar(
        spacing=6,
        primary_count=2,
        accessible_name=_('Group actions'),
    )

    window.rename_group_button = icon_utils.new_button_from_icon_name(
        'document-edit-symbolic')
    window.rename_group_button.add_css_class('flat')
    window.rename_group_button.set_tooltip_text(_('Rename Group'))
    window.rename_group_button.set_sensitive(False)
    window.rename_group_button.connect('clicked', window.on_rename_group_clicked)
    window.group_toolbar.add_item(window.rename_group_button)

    window.delete_group_button = icon_utils.new_button_from_icon_name(
        'user-trash-symbolic')
    window.delete_group_button.add_css_class('flat')
    window.delete_group_button.set_tooltip_text(_('Delete Group'))
    window.delete_group_button.set_sensitive(False)
    window.delete_group_button.connect('clicked', window.on_delete_group_clicked)
    window.group_toolbar.add_item(window.delete_group_button)

    window._empty_selection_toolbar = Gtk.Box(
        orientation=Gtk.Orientation.HORIZONTAL
    )
    window._empty_selection_toolbar.set_hexpand(True)

    window._sidebar_selection_toolbar = Gtk.Stack()
    window._sidebar_selection_toolbar.set_hexpand(True)
    window._sidebar_selection_toolbar.set_hhomogeneous(True)
    window._sidebar_selection_toolbar.set_vhomogeneous(True)
    window._sidebar_selection_toolbar.set_transition_type(
        Gtk.StackTransitionType.NONE
    )
    window._sidebar_selection_toolbar.add_named(
        window.connection_toolbar, 'connection'
    )
    window._sidebar_selection_toolbar.add_named(
        window.group_toolbar, 'group'
    )
    window._sidebar_selection_toolbar.add_named(
        window._empty_selection_toolbar, 'empty'
    )
    window._sidebar_selection_toolbar.set_visible_child_name('empty')

    toolbar.append(window._sidebar_selection_toolbar)

    window._sidebar_toolbar_box = toolbar
    window._sidebar_toolbar_clip = _horizontal_clip(toolbar)
    sidebar_box.append(window._sidebar_toolbar_clip)


def _build_sidebar_popup_header(window, sidebar_box):
    """Strip at the top of the sidebar content that carries the header-bar
    actions while the content floats in the hover/search popup (the sidebar
    header bar stays behind). Hidden while docked."""
    strip = Gtk.CenterBox()
    strip.add_css_class('sidebar-popup-header')
    strip.set_margin_start(6)
    strip.set_margin_end(6)
    strip.set_margin_top(6)
    strip.set_margin_bottom(6)
    start_box = Gtk.Box(spacing=6)
    end_box = Gtk.Box(spacing=6)
    strip.set_start_widget(start_box)
    strip.set_end_widget(end_box)
    strip.set_visible(False)
    window._sidebar_popup_header = strip
    window._sidebar_popup_header_start = start_box
    window._sidebar_popup_header_end = end_box
    sidebar_box.prepend(strip)


def set_sidebar_header_actions_floating(window, floating: bool) -> None:
    """Move the sidebar header-bar actions into the popup strip (floating) or
    back into the sidebar header bar."""
    header = getattr(window, 'sidebar_header_bar', None)
    strip = getattr(window, '_sidebar_popup_header', None)
    if header is None or strip is None:
        return
    start = list(getattr(window, '_sidebar_header_start', []))
    end = list(getattr(window, '_sidebar_header_end', []))
    start_box = window._sidebar_popup_header_start
    end_box = window._sidebar_popup_header_end
    if floating == strip.get_visible():
        return
    for widget in start + end:
        parent = widget.get_parent()
        if parent is None:
            continue
        if floating:
            header.remove(widget)
        else:
            parent.remove(widget)
    if floating:
        for widget in start:
            start_box.append(widget)
        # pack_end order puts the first item at the far end.
        for widget in reversed(end):
            end_box.append(widget)
    else:
        for widget in start:
            header.pack_start(widget)
        for widget in end:
            header.pack_end(widget)
    strip.set_visible(floating)


def _assemble_sidebar_shell(window, sidebar_box):
    """Wrap the sidebar content in HeaderBar + ToolbarView and attach it."""
    # Sidebar header: the title plus the connection-list actions. Window
    # controls live in the content title bar — a copy here would floor the
    # header (and the sidebar) much wider than the connection list needs.
    window.sidebar_header_bar = Adw.HeaderBar()
    window.sidebar_header_bar.add_css_class('flat')
    window.sidebar_header_bar.add_css_class('sidebar-title-row')
    window.sidebar_header_bar.set_show_start_title_buttons(False)
    window.sidebar_header_bar.set_show_end_title_buttons(False)

    sidebar_title_label = Gtk.Label(label='SSH Pilot')
    sidebar_title_label.add_css_class('title')
    window._sidebar_title_label = sidebar_title_label
    window.sidebar_header_bar.set_title_widget(sidebar_title_label)
    for widget in getattr(window, '_sidebar_header_start', []):
        window.sidebar_header_bar.pack_start(widget)
    for widget in getattr(window, '_sidebar_header_end', []):
        window.sidebar_header_bar.pack_end(widget)

    sidebar_toolbar_view = Adw.ToolbarView()
    # Same tone AdwOverlaySplitView / AdwNavigationSplitView apply via their
    # .sidebar-pane wrapper (sidebar-bg / backdrop / trailing hairline). The
    # deprecated .sidebar class only drew a border and cleared list fills.
    sidebar_toolbar_view.add_css_class('sidebar-pane')
    # The middle of rail, list and content: secondary-sidebar colours.
    sidebar_toolbar_view.add_css_class('secondary-pane')
    sidebar_toolbar_view.add_top_bar(window.sidebar_header_bar)
    sidebar_toolbar_view.set_content(sidebar_box)
    # Kept so the detachable sidebar popup can reparent sidebar_box out of here
    # and back (see search_popup.SearchPopup).
    window._sidebar_toolbar_view = sidebar_toolbar_view

    window._set_sidebar_widget(sidebar_toolbar_view)
    logger.debug("Set sidebar widget")

def build_sidebar(window):
    """Set up the sidebar with connection list"""
    sidebar_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    # Ensure sidebar box expands to use full allocated width from NavigationSplitView
    sidebar_box.set_hexpand(True)
    sidebar_box.set_vexpand(True)
    window._sidebar_box = sidebar_box

    from .sidebar_views import build_sidebar_view_stack

    _build_sidebar_header(window, sidebar_box)
    _build_sidebar_search(window, sidebar_box)
    _create_sidebar_connection_list(window, sidebar_box)
    _attach_connection_list_context_menu(window)
    _attach_connection_list_shortcuts(window)

    window.connection_scrolled.set_child(window.connection_list)
    # The list shares its place with the list of config sections
    # (sidebar_views).
    build_sidebar_view_stack(window, sidebar_box)

    _build_sidebar_toolbar(window, sidebar_box)
    _build_sidebar_popup_header(window, sidebar_box)
    _assemble_sidebar_shell(window, sidebar_box)


__all__ = [
    "ConnectionRow",
    "GroupRow",
    "SectionHeaderRow",
    "apply_interface_monospace_font",
    "apply_sidebar_monospace_font",
    "build_sidebar",
    "install_sidebar_css",
]
