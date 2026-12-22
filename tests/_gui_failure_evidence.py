"""What a GUI test must not cause, and what it leaves behind when it fails.

GTK reports misuse (a widget removed from the wrong parent, a bad style rule)
as a log message and carries on, so a test passes over it. ``GtkMessages``
collects those messages for the autouse fixture in ``tests/conftest.py``, which
fails the test that caused them.
"""
from __future__ import annotations

import logging
import os
import re
import traceback
from pathlib import Path

#: Messages that are not ours to fix: (pattern, file it must come from or None,
#: why). Keep each one narrow.
KNOWN: tuple[tuple[str, str | None, str], ...] = (
    (r"gdk_monitor_get_geometry: assertion 'GDK_IS_MONITOR", None,
     "GTK 4.14 on X11, inside popup(), with the parent window on a monitor"),
    (r"g_object_unref: assertion 'G_IS_OBJECT", "/keyring/backends/libsecret.py",
     "libsecret 0.21.8, when keyring opens a session and there is no Secret Service"),
)


def _is_known(text: str) -> bool:
    """GLib calls the log handler in place, so the caller is still on the stack."""
    callers = [frame.filename.replace(os.sep, "/") for frame in traceback.extract_stack()]
    return any(
        re.search(pattern, text)
        and (source is None or any(name.endswith(source) for name in callers))
        for pattern, source, _why in KNOWN
    )


class GtkMessages(logging.Handler):
    """Criticals and style errors, from the app's own ``gtk`` logger.

    ``main._install_gtk_log_capture`` feeds it from both GLib logging paths.
    GTK sends style errors down the structured one, which a plain
    ``GLib.log_set_handler`` never sees.
    """

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.found: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        text = record.getMessage()
        if record.levelno < logging.ERROR and "Theme parser error" not in text:
            return
        if not _is_known(text):
            self.found.append(text)

    def __enter__(self) -> "GtkMessages":
        from sshpilot.main import _install_gtk_log_capture

        _install_gtk_log_capture()
        logging.getLogger("gtk").addHandler(self)
        return self

    def __exit__(self, *_exc) -> None:
        logging.getLogger("gtk").removeHandler(self)


def save_screenshots(test_name: str) -> list[Path]:
    """Every window on screen as a PNG in ``$SSHPILOT_GUI_ARTIFACTS``, if set."""
    folder = os.environ.get("SSHPILOT_GUI_ARTIFACTS")
    if not folder:
        return []
    from gi.repository import Gtk

    Path(folder).mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^\w.-]+", "_", test_name)[:120]
    saved = []
    windows = Gtk.Window.get_toplevels()
    for index in range(windows.get_n_items()):
        window = windows.get_item(index)
        width, height = window.get_width(), window.get_height()
        if not window.get_mapped() or not width or not height:
            continue
        snapshot = Gtk.Snapshot()
        Gtk.WidgetPaintable.new(window).snapshot(snapshot, width, height)
        node = snapshot.to_node()
        if node is None:
            continue
        path = Path(folder) / f"{stem}-{index}.png"
        window.get_renderer().render_texture(node, None).save_to_png(str(path))
        saved.append(path)
    return saved
