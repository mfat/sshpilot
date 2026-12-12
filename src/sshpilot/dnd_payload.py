"""Internal drag-and-drop payloads as pasteboard-safe strings.

GTK's macOS backend serializes ``Gdk.ContentProvider`` values onto
NSPasteboard when a drag begins. ``GObject.TYPE_PYOBJECT`` (Python dicts)
has no pasteboard representation and aborts immediately with::

    -[%s localObject]: unrecognized selector sent to instance
    in NSCoreDragManager beginDraggingSessionWithItems:

See GitHub issues #704, #847, #876. The file-manager path already avoided
this by advertising a JSON string (PR #495); sidebar / split-view /
command-block drags must do the same.

Encode every in-app drag as a JSON string under ``format`` =
``sshpilot_internal_drag``, and receive it with ``Gtk.DropTarget`` typed as
``GObject.TYPE_STRING``.

On macOS, AppKit previews that string beside the cursor unless a custom
drag icon is attached via :func:`set_internal_drag_icon`.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from gi.repository import Gdk, GObject, Gtk, Pango

logger = logging.getLogger(__name__)

# Long connection names are cut with an ellipsis past this width.
DRAG_CHIP_MAX_CHARS = 28

DND_FORMAT = "sshpilot_internal_drag"


def encode_dnd_payload(payload: dict) -> str:
    """Serialize an internal drag payload to a pasteboard-safe JSON string."""
    return json.dumps(
        {"format": DND_FORMAT, "payload": payload},
        separators=(",", ":"),
        sort_keys=True,
    )


def content_provider_for_payload(payload: dict) -> Gdk.ContentProvider:
    """Return a ``TYPE_STRING`` content provider for *payload*."""
    return Gdk.ContentProvider.new_for_value(encode_dnd_payload(payload))


def set_internal_drag_icon(
    source: Gtk.DragSource,
    widget: Gtk.Widget,
    *,
    drag: Optional[Gdk.Drag] = None,
    icon_name: Optional[str] = None,
    label: Optional[str] = None,
) -> None:
    """Attach a drag preview that does not expose the JSON payload string.

    Internal drags advertise a pasteboard-safe JSON string. On macOS, AppKit
    previews string content as that text beside the cursor unless a custom
    icon is set. Prefer ``DragSource.set_icon`` over ``Gtk.DragIcon`` on
    macOS — ``DragIcon`` has tripped AppKit during
    ``beginDraggingSessionWithItems``.

    On other platforms, use a ``DragIcon`` when *drag* and *icon_name* are
    provided; otherwise fall back to a widget paintable. With *label*, the
    icon and text sit on an accent ``.drag-chip`` so the preview stays visible
    over a terminal whose colours match the app theme's foreground.
    """
    from .platform_utils import is_macos

    try:
        if is_macos() or drag is None or not icon_name:
            source.set_icon(Gtk.WidgetPaintable.new(widget), 0, 0)
            return
        icon = Gtk.DragIcon.get_for_drag(drag)
        image = Gtk.Image.new_from_icon_name(icon_name)
        if not label:
            image.set_icon_size(Gtk.IconSize.LARGE)
            icon.set_child(image)
            return
        chip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        chip.add_css_class("drag-chip")
        text = Gtk.Label(label=label)
        text.set_ellipsize(Pango.EllipsizeMode.END)
        text.set_max_width_chars(DRAG_CHIP_MAX_CHARS)
        chip.append(image)
        chip.append(text)
        icon.set_child(chip)
    except Exception as exc:
        logger.debug("Could not set drag icon: %s", exc)


def new_internal_drop_target(
    actions: Gdk.DragAction = Gdk.DragAction.MOVE | Gdk.DragAction.COPY,
) -> Gtk.DropTarget:
    """``DropTarget`` that accepts the JSON strings from our drag sources.

    Accepts MOVE and COPY by default: sidebar drags are MOVE, command-block
    drags are COPY, and GTK rejects a drop when source and target actions
    don't intersect.

    Only drags that started in this process are accepted. A ``TYPE_STRING``
    target is offered ``text/plain`` from any app, and text shaped like our
    payload -- a link or snippet on a web page -- opened sessions or typed
    a Command Block into a terminal, where it ran.
    """
    target = Gtk.DropTarget.new(type=GObject.TYPE_STRING, actions=actions)
    target.connect("accept", _accept_in_app_string_drop)
    try:
        target._sshpilot_in_app_only = True
    except (AttributeError, TypeError):
        pass
    return target


def claim_in_app_drops_ahead_of_children(target: Gtk.DropTarget) -> None:
    """Let *target* take in-app drags before any descendant drop target.

    The PyXterm backend embeds a WebKit web view, whose own drop target
    accepts any string and so swallows a sidebar drag before it can bubble
    up to the terminal or pane. Run in the CAPTURE phase to get ahead of it,
    but accept only drags that started in this process so text dragged in
    from other apps still reaches the terminal.
    """
    target.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    accept_only_in_app_drops(target)


def accept_only_in_app_drops(target: Gtk.DropTarget) -> None:
    """Make *target* ignore drags that started in another process.

    Targets from :func:`new_internal_drop_target` already do; this is for
    any other ``TYPE_STRING`` target, which would also take files and text
    dragged in from other apps.
    """
    if getattr(target, "_sshpilot_in_app_only", False) is True:
        return
    target.connect("accept", _accept_in_app_string_drop)


def _accept_in_app_string_drop(_target: Gtk.DropTarget, drop: Gdk.Drop) -> bool:
    # A drop from another process has no Gdk.Drag in ours.
    if drop.get_drag() is None:
        return False
    return bool(drop.get_formats().contain_gtype(GObject.TYPE_STRING))


def _unwrap_gvalue(value: Any) -> Any:
    if isinstance(value, GObject.Value):
        for getter in ("get_string", "get_boxed", "get_object", "get"):
            try:
                extracted = getattr(value, getter)()
                if extracted is not None:
                    return extracted
            except Exception:
                continue
        return None
    if hasattr(value, "get_value"):
        try:
            return value.get_value()
        except Exception:
            pass
    return value


def _payload_from_mapping(container: dict) -> Optional[dict]:
    if container.get("format") == DND_FORMAT:
        inner = container.get("payload")
        return inner if isinstance(inner, dict) else None
    # Bare payload dict (unit tests / in-process callers).
    if "type" in container:
        return container
    return None


def decode_dnd_payload(value: Any) -> Optional[dict]:
    """Return the inner payload dict, or ``None`` if *value* is not ours.

    Accepts:
    - JSON string from :func:`encode_dnd_payload`
    - bare payload ``dict`` (for unit tests)
    - ``GObject.Value`` wrapping either of the above
    """
    value = _unwrap_gvalue(value)
    if value is None:
        return None

    if isinstance(value, dict):
        return _payload_from_mapping(value)

    if isinstance(value, str):
        try:
            container = json.loads(value)
        except json.JSONDecodeError:
            return None
        if not isinstance(container, dict):
            return None
        return _payload_from_mapping(container)

    return None
