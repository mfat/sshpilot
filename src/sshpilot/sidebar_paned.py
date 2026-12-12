"""Resizable sidebar split view.

The window used to host the connection sidebar in an ``AdwOverlaySplitView``,
which computes the sidebar width itself (a fraction of the window, clamped to a
min/max) and offers the user no way to resize it. ``SidebarPaned`` replaces it
with a ``Gtk.Paned`` so the divider can be dragged, while still answering the
split-view API the rest of the window already drives:

``get_sidebar_width`` / ``get_resting_sidebar_width``
    The live width, and the width the sidebar would rest at (what the search
    popup uses for its panel width).
``set_show_sidebar`` / ``get_show_sidebar``
    Sidebar visibility, mapped to the start child's visibility.
``set_sidebar`` / ``set_content``
    Aliases for the start/end child.

A width the user drags to is remembered (``user_width``) and wins over the
fraction-derived width from then on. The owner is told about it through
``on_user_resize`` so it can be persisted; the callback is debounced so a drag
writes the setting once. ``on_drag`` fires on every divider move while the
pointer is dragging (not on layout reflow), so the owner can pause the tips
banner for the duration of the gesture.

Icon-strip ("minimal") mode and divider-driven mode switches were removed; a
drag into the wall simply stops at the sidebar's content floor.

Overlay presentation (``AdwOverlaySplitView.collapsed``) has no ``Gtk.Paned``
equivalent — see ``docs/sidebar-modes.md``.
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

import gi

gi.require_version('Gtk', '4.0')
from gi.repository import GLib, Gtk

logger = logging.getLogger(__name__)

#: Space the content side keeps when the user drags the divider right.
_CONTENT_MIN_WIDTH = 320

#: Hard floor for the divider, for the case where the window is too narrow to
#: give both the sidebar its content minimum and the content side its own.
_ABSOLUTE_MIN_WIDTH = 44

#: Thin (non-wide) Gtk.Paned handle, counted against the content side.
_HANDLE_WIDTH = 1

#: Quiet period after the last divider move before the width is persisted.
_PERSIST_DELAY_MS = 400

#: Widest the sidebar makes itself before the user has ever sized it. Only the
#: automatic (fraction-of-window) width is capped — a dragged width is not.
DEFAULT_MAX_WIDTH = 400


def drag_ceiling(split_width: int, max_width: int, content_min: int = 0) -> int:
    """Widest the user may drag the sidebar in a ``split_width``-wide split.

    The content side keeps ``_CONTENT_MIN_WIDTH``, or its own measured
    minimum when that is wider; before the first allocation (``split_width``
    0) the configured maximum is all there is to go on.
    """
    if split_width <= 0:
        return max(_ABSOLUTE_MIN_WIDTH, int(max_width))
    keep = max(_CONTENT_MIN_WIDTH, int(content_min))
    return max(_ABSOLUTE_MIN_WIDTH, int(split_width) - keep)


def content_cap(split_width: int, content_min: int) -> Optional[int]:
    """Widest the sidebar may be without pushing the content side below its
    minimum, or None before the first allocation.

    Unlike the drag floor this always wins: when the window is too narrow for
    both, the sidebar is squeezed (and clipped) rather than the content side,
    whose title row carries the window controls.
    """
    if split_width <= 0:
        return None
    # GtkPaned keeps at least 1px for the start child (see SidebarPaned).
    return max(1, int(split_width) - int(content_min))


def resolve_position(
    split_width: int,
    *,
    min_width: int,
    max_width: int,
    fraction: float,
    user_width: Optional[int],
    content_min: int = 0,
) -> int:
    """Divider position for one set of constraints.

    ``min_width`` is what the sidebar's own content needs; a sidebar whose
    content asks for more than ``max_width`` gets what it asks for, because the
    maximum only caps the width the sidebar picks *for itself*. Otherwise a
    width the user dragged to wins over the fraction-of-window default, and only
    the drag ceiling bounds it — again, the maximum does not.

    Kept as a module-level pure function so the geometry is unit testable
    without building a GTK widget.
    """
    min_width = int(min_width)
    max_width = int(max_width)
    if max_width <= min_width:
        position = max(_ABSOLUTE_MIN_WIDTH, min_width)
    else:
        ceiling = drag_ceiling(split_width, max_width, content_min)
        floor = max(_ABSOLUTE_MIN_WIDTH, min(min_width, ceiling))
        if user_width is not None:
            position = max(floor, min(int(user_width), ceiling))
        else:
            automatic = int(fraction * split_width) if split_width > 0 else max_width
            position = max(floor, min(automatic, min(max_width, ceiling)))
    cap = content_cap(split_width, content_min)
    return position if cap is None else min(position, cap)


class _ClipStart(Gtk.Widget):
    """Single-child bin that keeps the child's *start* edge when squeezed.

    ``Gtk.Paned`` shrinks a start child by allocating its minimum size flush
    with the divider, so what gets cut off is the left of the sidebar. A split
    view clips the other way. This bin lays the child out at its minimum from
    x=0 and hides the overflow.

    It deliberately reports no real horizontal minimum (1 px, see do_measure): a bin that
    forwarded the child's minimum would just be pushed off to the left by the
    paned itself, which is the very thing being fixed. The sidebar's real floor
    is enforced by :class:`SidebarPaned`, which will not let a drag go below
    what the sidebar's content needs.
    """

    __gtype_name__ = 'SshPilotClipStart'

    def __init__(self, child: Optional[Gtk.Widget] = None) -> None:
        super().__init__()
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self._child: Optional[Gtk.Widget] = None
        if child is not None:
            self.set_child(child)

    def set_child(self, child: Optional[Gtk.Widget]) -> None:
        if self._child is child:
            return
        if self._child is not None:
            self._child.unparent()
        self._child = child
        if child is not None:
            child.set_parent(self)

    def get_child(self) -> Optional[Gtk.Widget]:
        return self._child

    def do_measure(self, orientation, for_size):  # noqa: D102 - GTK vfunc
        child = self._child
        if child is None:
            return (0, 0, -1, -1)
        if orientation == Gtk.Orientation.HORIZONTAL:
            _minimum, natural, _a, _b = child.measure(orientation, for_size)
            # 1, not 0: GtkPaned never gives its start child less than 1px
            # (see SidebarPaned.__init__), so claim it.
            return (1, max(1, natural), -1, -1)
        # Height for the width the child will actually be given, not for the
        # squeezed width this bin was asked about.
        child_min, _n, _a, _b = child.measure(Gtk.Orientation.HORIZONTAL, -1)
        return child.measure(
            orientation, max(for_size, child_min) if for_size >= 0 else -1)

    def do_size_allocate(self, width, height, baseline):  # noqa: D102 - GTK vfunc
        if self._child is None:
            return
        minimum, _natural, _a, _b = self._child.measure(
            Gtk.Orientation.HORIZONTAL, height)
        self._child.allocate(max(width, minimum), height, baseline, None)

    def do_dispose(self):  # noqa: D102 - GTK vfunc
        # GTK4 requires children to be unparented before the parent finalizes.
        if self._child is not None:
            self._child.unparent()
            self._child = None
        Gtk.Widget.do_dispose(self)


class SidebarPaned(Gtk.Paned):
    """Horizontal ``Gtk.Paned`` that speaks the split-view width API."""

    __gtype_name__ = 'SshPilotSidebarPaned'

    def __init__(
        self,
        *,
        max_width: int = DEFAULT_MAX_WIDTH,
        fraction: float = 0.25,
        user_width: Optional[int] = None,
        on_user_resize: Optional[Callable[[int], None]] = None,
        on_drag: Optional[Callable[[int], None]] = None,
        on_collapsed_changed: Optional[Callable[[bool], None]] = None,
        collapse_floor: Optional[Callable[[], int]] = None,
        docking_cost: Optional[Callable[[], int]] = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL)
        self.add_css_class('sidebar-paned')
        # A thin handle draws the same hairline a split view puts between the
        # sidebar and the content, so the two panes stay edge to edge; GTK gives
        # the handle a wider input area than it paints, so it stays grabbable.
        self.set_wide_handle(False)
        # The sidebar keeps its width when the window resizes; the content side
        # takes the slack. That also makes an unprompted position change a
        # divider drag rather than a reflow.
        self.set_resize_start_child(False)
        # The sidebar is wrapped in a _ClipStart bin with a token 1px minimum,
        # so the paned never has to squeeze the child itself; the floor a drag
        # stops at is measured off the sidebar's content and enforced in
        # _target_position / _on_position_notify. Not shrinkable, so that 1px
        # counts in the paned's own minimum: a shrinkable start child's minimum
        # is dropped there, yet gtk_paned_compute_position still gives it
        # MAX (1, ...) px, and the content side came up 1px short whenever the
        # paned was measured at its minimum width (#1423).
        self.set_shrink_start_child(False)
        self.set_resize_end_child(True)
        # The content side is never squeezed below its minimum: that would
        # clip the title row from the right and take the window controls with
        # it. A window too narrow for both sides squeezes the sidebar instead
        # (see the content cap in resolve_position / _on_position_notify).
        self.set_shrink_end_child(False)

        self._max_width = int(max_width)
        self._fraction = float(fraction)
        self._user_width = int(user_width) if user_width else None
        self._on_user_resize = on_user_resize
        self._on_drag = on_drag
        self._on_collapsed_changed = on_collapsed_changed
        self._show_sidebar = True
        # Collapsed: too narrow to dock the sidebar without clipping it, so it
        # leaves the layout (see _should_collapse). Independent of
        # _show_sidebar, which is the user's choice and survives a collapse.
        self._collapsed = False
        # What the sidebar's content needs, wherever it currently is. The
        # owner may float the sidebar out of this paned (and a hidden one
        # still counts), so it can supply a measure that does not depend on
        # where the sidebar is parented; the default measures it in place.
        self._collapse_floor_func = collapse_floor
        # Width this paned would lose to something that comes back beside it
        # when the sidebar docks (the view rail). See _should_collapse.
        self._docking_cost_func = docking_cost

        self._applying = False      # position is being set by us, not dragged
        self._allocating = False    # inside size-allocate: reflow, not a drag
        self._last_alloc_width = 0
        self._persist_source = 0

        self.set_position(self._target_position(0))
        self.connect('notify::position', self._on_position_notify)
        self.connect('destroy', self._on_destroy)

    # --- geometry -----------------------------------------------------------

    def _drag_ceiling(self, width: int) -> int:
        """Widest the user may drag the sidebar in a ``width``-wide split."""
        return drag_ceiling(width, self._max_width, self._content_side_min())

    def _content_side_min(self) -> int:
        """Width the content side needs, plus the handle between the panes."""
        content = self.get_end_child()
        if content is None or not content.get_visible():
            return 0
        try:
            minimum, _natural, _a, _b = content.measure(
                Gtk.Orientation.HORIZONTAL, -1)
            return int(minimum) + _HANDLE_WIDTH
        except Exception:
            logger.debug("content measure failed", exc_info=True)
            return 0

    def _content_min_width(self) -> int:
        """The narrowest the sidebar's own content can be laid out."""
        sidebar = self.get_sidebar()
        if sidebar is None:
            return 0
        try:
            minimum, _natural, _a, _b = sidebar.measure(
                Gtk.Orientation.HORIZONTAL, -1)
            return int(minimum)
        except Exception:
            logger.debug("sidebar content measure failed", exc_info=True)
            return 0

    def _collapse_floor(self) -> int:
        """Sidebar floor for the collapse decision."""
        func = self._collapse_floor_func or self._floor
        try:
            return int(func())
        except Exception:
            logger.debug('collapse floor measure failed', exc_info=True)
            return 0

    def _docking_cost(self) -> int:
        if self._docking_cost_func is None:
            return 0
        try:
            return max(0, int(self._docking_cost_func()))
        except Exception:
            logger.debug('docking cost measure failed', exc_info=True)
            return 0

    def _should_collapse(self, width: int) -> bool:
        """Whether a ``width``-wide split is too narrow to dock the sidebar.

        It is, once the sidebar could only stay by being squeezed below what
        its own content needs: the content side keeps the same room a drag
        leaves it (``drag_ceiling``). GNOME apps collapse the same way, with
        an ``AdwOverlaySplitView`` breakpoint; measuring instead of a fixed
        breakpoint keeps the window's minimum width what the content needs.
        """
        if width <= 0:
            return self._collapsed
        floor = self._collapse_floor()
        if floor <= 0:
            return False
        keep = max(_CONTENT_MIN_WIDTH, self._content_side_min())
        # Judge the width the split would have with the sidebar docked.
        # Collapsing can widen it (the view rail leaves with the sidebar), and
        # taking that room for enough docked and collapsed it without end.
        return width - self._docking_cost() < floor + keep

    def _set_collapsed_state(self, collapsed: bool) -> None:
        if collapsed == self._collapsed:
            return
        self._collapsed = collapsed
        holder = self.get_start_child()
        if holder is not None:
            holder.set_visible(self._show_sidebar and not collapsed)
        if self._on_collapsed_changed is not None:
            # Out of size-allocate: the owner re-docks/hides widgets.
            GLib.idle_add(self._notify_collapsed, collapsed)

    def _notify_collapsed(self, collapsed: bool) -> bool:
        if collapsed == self._collapsed and self._on_collapsed_changed is not None:
            try:
                self._on_collapsed_changed(collapsed)
            except Exception:
                logger.debug('sidebar on_collapsed_changed failed', exc_info=True)
        return GLib.SOURCE_REMOVE

    def _floor(self) -> int:
        """Narrowest a *drag* may leave the sidebar: what its own content needs,
        so nothing inside it ever has to be clipped.

        There is no configured minimum behind this. The sidebar used to carry
        one (180px, inherited from ``AdwOverlaySplitView``'s default
        ``min-sidebar-width``) on top of the measured minimum, which only ever
        held the divider back from a width the content was fine with.
        """
        return self._content_min_width()

    def _free_position(self, width: int) -> int:
        """Divider position for a ``width``-wide split."""
        return resolve_position(
            width,
            min_width=self._floor(),
            max_width=self._max_width,
            fraction=self._fraction,
            user_width=self._user_width,
            content_min=self._content_side_min(),
        )

    def _target_position(self, width: int) -> int:
        """Resting divider position for a ``width``-wide split."""
        return self._free_position(width)

    def _sync_position(self, width: Optional[int] = None) -> None:
        if width is None:
            width = self.get_width()
        target = self._target_position(width)
        if target == self.get_position():
            return
        self._applying = True
        try:
            self.set_position(target)
        finally:
            self._applying = False

    def do_size_allocate(self, width, height, baseline):  # noqa: D102 - GTK vfunc
        self._allocating = True
        try:
            self._set_collapsed_state(self._should_collapse(width))
            if width > 0 and width != self._last_alloc_width:
                self._last_alloc_width = width
                self._sync_position(width)
            elif (width > 0 and self._show_sidebar and not self._collapsed
                  and self.get_position() != self._target_position(width)):
                # Same window width, but the sidebar's content floor moved —
                # a row grew a status lock, or lost it. Follow it, so a
                # sidebar dragged down to its floor is never clipped and
                # returns to the dragged width once the extra width goes.
                self._sync_position(width)
            Gtk.Paned.do_size_allocate(self, width, height, baseline)
        finally:
            self._allocating = False

    def _emit_drag(self, position: int) -> None:
        """Tell the owner the divider is being dragged (live, not debounced)."""
        if self._on_drag is None:
            return
        try:
            self._on_drag(int(position))
        except Exception:
            logger.debug('sidebar on_drag failed', exc_info=True)

    def _on_position_notify(self, *_args) -> None:
        """Clamp the divider and remember a dragged width."""
        if self._applying:
            return
        width = self.get_width()
        position = self.get_position()
        dragging = not self._allocating and width > 0
        if not self._show_sidebar or self._collapsed:
            self._sync_position(width)
            return
        content_min = self._content_side_min()
        ceiling = drag_ceiling(width, self._max_width, content_min)
        floor = max(_ABSOLUTE_MIN_WIDTH, min(self._floor(), ceiling))
        clamped = max(floor, min(position, ceiling))
        cap = content_cap(width, content_min)
        if cap is not None and clamped >= cap:
            # The window is too narrow for the sidebar's width. Gtk.Paned
            # clamps the divider here itself, and that notify arrives after
            # do_size_allocate has returned, so it looks like a drag; a squeeze
            # must not overwrite the remembered width.
            clamped = cap
            dragging = False
        if clamped != position:
            self._applying = True
            try:
                self.set_position(clamped)
            finally:
                self._applying = False
        # A move during allocation is the layout reflowing, not the user; only a
        # drag redefines the remembered width.
        if not dragging:
            return
        self._emit_drag(clamped)
        if clamped != self._user_width:
            self._user_width = clamped
            self._schedule_persist()

    # --- persistence --------------------------------------------------------

    def _schedule_persist(self) -> None:
        if self._on_user_resize is None:
            return
        if self._persist_source:
            GLib.source_remove(self._persist_source)
        self._persist_source = GLib.timeout_add(_PERSIST_DELAY_MS, self._persist)

    def _persist(self) -> bool:
        self._persist_source = 0
        if self._on_user_resize is not None and self._user_width:
            try:
                self._on_user_resize(int(self._user_width))
            except Exception:
                logger.debug('Failed to persist sidebar width', exc_info=True)
        return GLib.SOURCE_REMOVE

    def _on_destroy(self, *_args) -> None:
        if self._persist_source:
            GLib.source_remove(self._persist_source)
            self._persist_source = 0

    # --- split-view compatible API -----------------------------------------

    def set_sidebar(self, widget: Optional[Gtk.Widget]) -> None:
        # Wrapped so a squeeze keeps the sidebar's leading edge (see _ClipStart).
        if widget is None:
            self.set_start_child(None)
            return
        holder = self.get_start_child()
        if not isinstance(holder, _ClipStart):
            holder = _ClipStart()
            self.set_start_child(holder)
        holder.set_child(widget)
        # Visibility may have been decided (hide-on-startup) before the sidebar
        # widget existed; apply it to the holder that carries it.
        holder.set_visible(self._show_sidebar and not self._collapsed)

    def get_sidebar(self) -> Optional[Gtk.Widget]:
        holder = self.get_start_child()
        if isinstance(holder, _ClipStart):
            return holder.get_child()
        return holder

    def set_content(self, widget: Optional[Gtk.Widget]) -> None:
        self.set_end_child(widget)

    def get_content(self) -> Optional[Gtk.Widget]:
        return self.get_end_child()

    def set_show_sidebar(self, show: bool) -> None:
        show = bool(show)
        self._show_sidebar = show
        child = self.get_start_child()
        if child is not None:
            child.set_visible(show and not self._collapsed)
        if show and not self._collapsed:
            self._sync_position()

    def get_show_sidebar(self) -> bool:
        """The user's choice; a collapsed sidebar is not docked either way
        (see ``get_collapsed``)."""
        return self._show_sidebar

    def get_sidebar_width(self) -> int:
        """Current sidebar width in pixels (the divider position)."""
        return int(self.get_position())

    def get_resting_sidebar_width(self) -> int:
        """Width the sidebar rests at for the current window size."""
        return int(self._free_position(self.get_width()))

    @property
    def user_width(self) -> Optional[int]:
        """The width the user last dragged to, if any."""
        return self._user_width

    # Collapsing follows the width only (see _should_collapse); unlike
    # AdwOverlaySplitView it cannot be forced, and the overlay presentation is
    # the owner's (the window floats the sidebar in its search popup).
    def set_collapsed(self, collapsed: bool) -> None:
        return None

    def get_collapsed(self) -> bool:
        """True while the split is too narrow to dock the sidebar."""
        return self._collapsed
