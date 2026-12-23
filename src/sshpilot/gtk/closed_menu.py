"""Take a menu that has closed out of its parent without crashing older GTK.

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
