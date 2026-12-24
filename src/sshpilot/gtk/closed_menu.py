"""Open a menu, and take a closed one out of its parent, without crashing GTK.

GTK before 4.16.13 / 4.18 (Ubuntu 24.04 has 4.14) can crash when a menu is
unparented as it closes: laying the window out again, it asks the menu the
pointer was last in for its surface, and uses it without checking that there
still is one (gtk_window_native_layout).
"""
from __future__ import annotations

from gi.repository import GLib, Gtk

#: Long enough for the display to report where the pointer is now.
_DELAY_MS = 1000


def gtk_survives_detached_menus() -> bool:
    """Whether a menu may be unparented as soon as it closes."""
    version = (Gtk.get_major_version(), Gtk.get_minor_version(), Gtk.get_micro_version())
    return version >= (4, 18, 0) or (4, 16, 13) <= version < (4, 17, 0)


def detach_closed_menu(popover) -> None:
    """Unparent *popover*, which has closed: now, or where GTK could crash on
    that, once the pointer has left it. May be called more than once."""
    parent = popover.get_parent()
    if parent is None:
        return
    if gtk_survives_detached_menus():
        popover.unparent()
        return
    if getattr(popover, "_sshpilot_detaching", False):
        return
    popover._sshpilot_detaching = True

    def _detach(*_args) -> bool:
        if popover.get_parent() is not None:
            popover.unparent()
        return GLib.SOURCE_REMOVE

    # A parent that goes away first must not keep it as a child.
    parent.connect("destroy", _detach)
    # Low priority: after the pointer events that are still waiting.
    GLib.timeout_add(_DELAY_MS, _detach, priority=GLib.PRIORITY_LOW)


def popup_when_idle(popover, shown=None) -> None:
    """Open *popover* once GTK is idle, then call *shown*.

    The row it hangs off can be gone by then: a list drawn again replaces its
    rows. GTK crashes on opening a menu that is in no window, so that one is
    reported "closed" instead, and its owner lets go of it as usual.
    """
    parent = popover.get_parent()

    def _leave(_parent) -> None:
        # Freed with the menu still on it, the row would leave it a dangling
        # parent.
        if popover.get_parent() is not None:
            popover.unparent()

    if parent is not None:
        parent.connect("destroy", _leave)

    def _popup() -> bool:
        if popover.get_root() is None:
            popover.emit("closed")
            return GLib.SOURCE_REMOVE
        popover.popup()
        if shown is not None:
            shown()
        return GLib.SOURCE_REMOVE

    GLib.idle_add(_popup)
