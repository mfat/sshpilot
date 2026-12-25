"""Window buttons in the window's leading top corner (#1478).

With the desktop's buttons on the leading side ("close,minimize,maximize:"),
they belong in the corner of the *window*, as in GNOME Files. That corner is
made of two widgets here: the view rail, narrower than the buttons, and the
header beside it. So the buttons float in an overlay above both; the rail
starts below them and the header beside it keeps the rest of their width free:

* sidebar docked: the sidebar's title row (which makes the sidebar wider);
* only the rail on screen: the content title bar;
* neither (sidebar hidden, terminal fullscreen): the content title bar *is*
  the corner, and its own ``Gtk.WindowControls`` show the buttons.

Trailing buttons are always the content title bar's.
"""

from __future__ import annotations

import logging
import weakref

from gi.repository import Gtk

logger = logging.getLogger(__name__)

#: Height of the content title bar, and of the band kept free on the rail.
TITLEBAR_HEIGHT = 46
#: Gap between the buttons and the first widget after them; also the edge
#: padding and spacing of an ``Adw.HeaderBar``.
_GAP = 6


def decoration_layout_without_app_icon(layout: str | None) -> str:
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


def _natural_width(widget) -> int:
    return int(widget.measure(Gtk.Orientation.HORIZONTAL, -1)[1])


class WindowCorner:
    """Places the leading window buttons of *window*, and applies the
    desktop's button layout, now and whenever it changes."""

    def __init__(self, window, overlay: Gtk.Overlay) -> None:
        self._window = weakref.ref(window)
        self._layout = ':'
        self.controls = Gtk.WindowControls.new(Gtk.PackType.START)
        from .window import maybe_set_native_controls
        maybe_set_native_controls(self.controls, False)
        self.controls.set_valign(Gtk.Align.CENTER)
        self.controls.set_margin_start(_GAP)
        # Carries the background of the header beside it, so that the rail's
        # edge does not run through the buttons.
        self.box = Gtk.WindowHandle()
        self.box.add_css_class('content-titlebar')  # its flat window buttons
        self.box.add_css_class('window-corner')
        self.box.set_child(self.controls)
        self.box.set_halign(Gtk.Align.START)
        self.box.set_valign(Gtk.Align.START)
        self.box.set_size_request(-1, TITLEBAR_HEIGHT)
        overlay.add_overlay(self.box)

        self._follow_button_layout()
        self.controls.connect('notify::empty', self._on_changed)
        window.view_rail.connect('notify::visible', self._on_changed)
        sidebar = window.split_view.get_start_child()
        if sidebar is not None:
            sidebar.connect('notify::visible', self._on_sidebar_visible)
        # Widths are final once the styles apply.
        window.connect('map', self._on_changed)
        self.sync()

    # --- the desktop's button layout ----------------------------------------

    def _follow_button_layout(self) -> None:
        settings = Gtk.Settings.get_default()
        if settings is None:
            self.apply_layout(None)
            return
        # The settings object outlives the window: hold neither from it.
        ref = weakref.ref(self)

        def changed(source, _pspec):
            corner = ref()
            if corner is None or corner._window() is None:
                source.disconnect(handler)
                return
            corner.apply_layout(source.get_property('gtk-decoration-layout'))

        handler = settings.connect('notify::gtk-decoration-layout', changed)
        self.apply_layout(settings.get_property('gtk-decoration-layout'))

    def apply_layout(self, layout: str | None) -> None:
        window = self._window()
        if window is None:
            return
        self._layout = decoration_layout_without_app_icon(layout)
        self.controls.set_decoration_layout(self._layout)
        window._window_controls_end.set_decoration_layout(self._layout)
        self.sync()

    # --- placement ----------------------------------------------------------

    def _on_changed(self, *_args) -> None:
        self.sync()

    def _on_sidebar_visible(self, *_args) -> None:
        window = self._window()
        # Collapsing happens while the split view is being allocated; the
        # window calls sync() right after (_on_sidebar_collapsed_changed).
        if window is not None and not getattr(window.split_view, '_allocating', False):
            self.sync()

    def sync(self) -> None:
        """Put the buttons where the rail and the sidebar leave the corner."""
        window = self._window()
        if window is None:
            return
        from .sidebar_views import RAIL_NEVER, rail_mode

        has_buttons = not self.controls.get_empty()
        rail = window.view_rail
        rail_shown = rail.get_visible()
        sidebar = window.split_view.get_start_child()
        docked = sidebar is not None and sidebar.get_visible()
        in_corner = has_buttons and (rail_shown or docked)

        if rail_shown:
            # Measured as 0 while hidden, so kept for the sidebar below.
            window._view_rail_width = _natural_width(rail)
        width = _GAP + _natural_width(self.controls) if has_buttons else 0

        self.box.set_visible(in_corner)
        self.box.set_size_request(
            window._view_rail_width if rail_shown else -1, TITLEBAR_HEIGHT)
        if docked:
            self.box.add_css_class('beside-sidebar')
        else:
            self.box.remove_css_class('beside-sidebar')

        window._view_rail_corner_space.set_visible(in_corner)

        # Kept while the sidebar is away too: whether it fits is judged by its
        # width docked, or a narrow window would dock and collapse it by turns.
        rail_docked = (0 if rail_mode(window) == RAIL_NEVER
                       else int(getattr(window, '_view_rail_width', 0)))
        # The header bar adds its own padding before, and spacing after.
        self._reserve(window._sidebar_corner_space,
                      width - rail_docked - _GAP if has_buttons else 0)
        # The title bar adds its padding, and the spacing after the (then empty)
        # controls before this one.
        self._reserve(window._content_corner_space,
                      width - window._view_rail_width - 2 * _GAP
                      if in_corner and not docked and rail_shown else 0)

        # Emptied rather than hidden: buttons made in hidden controls get a
        # negative size when first shown, which GTK warns about.
        layout = ':' if in_corner else self._layout
        if window._window_controls_start.get_decoration_layout() != layout:
            window._window_controls_start.set_decoration_layout(layout)

    @staticmethod
    def _reserve(space: Gtk.Widget, width: int) -> None:
        space.set_size_request(max(0, width), -1)
        space.set_visible(width > 0)
