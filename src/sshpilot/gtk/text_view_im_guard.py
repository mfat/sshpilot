"""Keep the ibus input method away from text fields whose window is gone.

GTK 4.24 crashes the app on X11 when a window holding a text field closes
while ibus is the input method. Two late callbacks reach ibus after the
window's surface is gone, and ibus 1.5.35 looks the surface up without
checking it and dereferences NULL on X11:

* a text view updates the input method's cursor position from an idle
  callback that unrealizing does not remove (GH #1374, closing the SSH config
  editor);
* ibus itself, on focus-in, sends the cursor position from an idle callback.
  A field focused just before its window closes crashes the app that way
  (GH #1470, closing Advanced Configuration), entries included.

Text views and ``Gtk.Text`` (the editable inside entries, entry rows, search
entries, spin buttons and password entries) keep their input method client
until they are disposed, not unrealized, and the app keeps its windows'
widgets alive past ``destroy()``.

Pointing an unrealized field at GTK's built-in input method stops both: the
multicontext drops its ibus delegate at once and clears that delegate's
widget, so the late callbacks find no widget, or reach the built-in method,
which ignores cursor positions. The field gets its own input method back when
it is realized again.

An emission hook rather than a handler per field: text fields come from many
dialogs and plugins, and this way none is missed.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

__all__ = ["install_text_view_im_guard"]

# GTK's own input method; it ignores the cursor location it is given.
PARKED_IM_MODULE = "gtk-im-context-simple"
# Set on views this guard parked, holding the input method they had before.
_SAVED_ATTR = "_sshpilot_parked_im_module"

_installed = False


def _guarded_types():
    from gi.repository import Gtk

    return (Gtk.TextView, Gtk.Text)


def _on_unrealize(widget, *_args) -> bool:
    if isinstance(widget, _guarded_types()):
        try:
            current = widget.get_property("im-module")
            if current != PARKED_IM_MODULE:
                setattr(widget, _SAVED_ATTR, current)
                widget.set_property("im-module", PARKED_IM_MODULE)
        except Exception as exc:
            logger.debug("Could not park a text field's input method: %s", exc)
    return True  # keep the hook installed


def _on_realize(widget, *_args) -> bool:
    if isinstance(widget, _guarded_types()) and hasattr(widget, _SAVED_ATTR):
        try:
            widget.set_property("im-module", getattr(widget, _SAVED_ATTR))
            delattr(widget, _SAVED_ATTR)
        except Exception as exc:
            logger.debug("Could not restore a text field's input method: %s", exc)
    return True


def install_text_view_im_guard() -> bool:
    """Watch every text field's realize/unrealize. Safe to call again.

    Returns True once the hooks are in place.
    """
    global _installed
    if not _installed:
        from gi.repository import GObject, Gtk

        # The signals belong to GtkWidget, so one hook per signal sees every
        # widget; the callbacks pick out the text fields. The class must
        # exist before its signals can be looked up.
        GObject.type_class_ref(Gtk.TextView)
        GObject.add_emission_hook(Gtk.TextView, "unrealize", _on_unrealize)
        GObject.add_emission_hook(Gtk.TextView, "realize", _on_realize)
        _installed = True
    return True
