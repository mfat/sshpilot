"""GTK / graphics diagnostics for bug reports.

Two pieces, both feeding Help ▸ Export Diagnostics and Report a Problem:

* :class:`GtkMessageTally` counts the GTK/GLib warnings, criticals and errors
  the ``gtk`` logger records during the session (see
  ``main._install_gtk_log_capture``), grouped by message, so a report says at
  a glance which GTK problem happened and how often, without reading the log.
* :func:`collect_gtk_snapshot` describes how GTK is drawing: windowing
  backend, the GSK renderer each window realized, the GL driver (only when a
  window already draws with GL), monitors and scales, theme settings and the
  environment variables that change GTK's rendering.

GTK may only be touched on the main thread. :func:`gtk_snapshot` runs the
collection there and may be called from any thread: a worker waits (bounded)
for the main loop to answer.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import os
import re
import sys
import threading
import time
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# Environment variables that change how GTK picks a backend, renders or
# themes. Values are reported as set (none of them carries a secret).
GTK_ENV_VARS = (
    "GSK_RENDERER", "GSK_DEBUG", "GSK_GPU_DISABLE", "GSK_CACHE_TIMEOUT",
    "GDK_BACKEND", "GDK_DEBUG", "GDK_DISABLE", "GDK_GL_DISABLE",
    "GDK_VULKAN_DISABLE", "GDK_SCALE", "GDK_DPI_SCALE",
    "GTK_THEME", "GTK_DEBUG", "GTK_A11Y", "GTK_IM_MODULE", "GTK_CSD",
    "ADW_DEBUG_COLOR_SCHEME", "ADW_DISABLE_PORTAL",
    "G_DEBUG", "LIBGL_ALWAYS_SOFTWARE", "MESA_LOADER_DRIVER_OVERRIDE",
    "__GLX_VENDOR_LIBRARY_NAME", "__EGL_VENDOR_LIBRARY_FILENAMES",
    "WAYLAND_DISPLAY", "DISPLAY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP",
)

_SNAPSHOT_TIMEOUT = 5.0


# --------------------------------------------------------------------------
# Message tally
# --------------------------------------------------------------------------

# Parts of a GLib-formatted line that differ between repeats of one message.
_TIMESTAMP_RE = re.compile(r"\b\d{1,2}:\d{2}:\d{2}\.\d{3}:?\s*")
_PROCESS_RE = re.compile(r"^\((?:[^():]+):\d+\):\s*")
_POINTER_RE = re.compile(r"0x[0-9a-fA-F]{6,}")


def _normalize(text: str) -> str:
    text = _PROCESS_RE.sub("", text.strip())
    text = _TIMESTAMP_RE.sub("", text)
    text = _POINTER_RE.sub("0x…", text)
    return " ".join(text.split())


_GLIB_LEVEL_NAMES = {
    logging.WARNING: "warning",
    logging.ERROR: "critical",
    logging.CRITICAL: "error",
}


class GtkMessageTally(logging.Handler):
    """Count warning-and-above records of the ``gtk`` logger by message."""

    MAX_DISTINCT = 200

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._lock_ = threading.Lock()
        self._entries: Dict[tuple, dict] = {}
        self._by_level: Dict[str, int] = {}
        self._total = 0
        self._dropped = 0
        self._started = time.time()

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < self.level:
            return
        try:
            text = _normalize(record.getMessage())
        except Exception:
            return
        now = time.time()
        # Back to GLib's names: main._install_gtk_log_capture logs a GLib
        # critical as ERROR and a GLib error as CRITICAL.
        level = _GLIB_LEVEL_NAMES.get(record.levelno, record.levelname.lower())
        with self._lock_:
            self._total += 1
            self._by_level[level] = self._by_level.get(level, 0) + 1
            key = (level, text)
            entry = self._entries.get(key)
            if entry is None:
                if len(self._entries) >= self.MAX_DISTINCT:
                    self._dropped += 1
                    return
                entry = self._entries[key] = {
                    "level": level, "message": text, "count": 0,
                    "first": now, "last": now,
                }
            entry["count"] += 1
            entry["last"] = now

    def summary(self, limit: int = 50) -> dict:
        with self._lock_:
            entries = [dict(e) for e in self._entries.values()]
            out = {
                "since": _iso(self._started),
                "total": self._total,
                "by_level": dict(self._by_level),
                "distinct": len(entries),
                "not_grouped": self._dropped,
            }
        # Most frequent first; ties by most recent.
        entries.sort(key=lambda e: (-e["count"], -e["last"]))
        for entry in entries:
            entry["first"] = _iso(entry["first"])
            entry["last"] = _iso(entry["last"])
        out["messages"] = entries[:limit]
        return out

    def reset(self) -> None:
        with self._lock_:
            self._entries.clear()
            self._by_level.clear()
            self._total = 0
            self._dropped = 0
            self._started = time.time()


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


_tally: Optional[GtkMessageTally] = None
_tally_lock = threading.Lock()


def install_message_tally() -> GtkMessageTally:
    """Attach the tally to the ``gtk`` logger once and return it."""
    global _tally
    with _tally_lock:
        if _tally is None:
            _tally = GtkMessageTally()
            logging.getLogger("gtk").addHandler(_tally)
        return _tally


def message_summary(limit: int = 50) -> dict:
    """The session's GTK problems, or a note that nothing was counting."""
    tally = _tally
    if tally is None:
        return {"installed": False}
    out = tally.summary(limit)
    out["installed"] = True
    return out


# --------------------------------------------------------------------------
# GTK snapshot (main thread only)
# --------------------------------------------------------------------------

def _type_name(obj) -> Optional[str]:
    if obj is None:
        return None
    try:
        return obj.__gtype__.name
    except Exception:
        return type(obj).__name__


def _call(obj, name, *args, default=None):
    fn = getattr(obj, name, None)
    if not callable(fn):
        return default
    try:
        return fn(*args)
    except Exception:
        return default


def _enum_name(value) -> str:
    nick = getattr(value, "value_nick", None) or getattr(value, "first_value_nick", None)
    if nick:
        return nick
    names = getattr(value, "value_names", None)
    if names:
        return "|".join(names)
    return str(value)


def _rect(rect) -> Optional[dict]:
    if rect is None:
        return None
    return {"x": rect.x, "y": rect.y, "width": rect.width, "height": rect.height}


def _monitor_info(monitor) -> dict:
    refresh = _call(monitor, "get_refresh_rate")  # millihertz, 0 = unknown
    return {
        "type": _type_name(monitor),
        "description": _call(monitor, "get_description"),
        "manufacturer": _call(monitor, "get_manufacturer"),
        "model": _call(monitor, "get_model"),
        "connector": _call(monitor, "get_connector"),
        "geometry": _rect(_call(monitor, "get_geometry")),
        "scale_factor": _call(monitor, "get_scale_factor"),
        "scale": _call(monitor, "get_scale"),
        "refresh_rate_hz": round(refresh / 1000.0, 2) if refresh else None,
        "size_mm": [_call(monitor, "get_width_mm"), _call(monitor, "get_height_mm")],
        "valid": _call(monitor, "is_valid"),
    }


def _monitors(display) -> List[dict]:
    model = _call(display, "get_monitors")
    if model is None:
        return []
    out = []
    for index in range(model.get_n_items()):
        monitor = model.get_item(index)
        if monitor is not None:
            out.append(_monitor_info(monitor))
    return out


def _toplevel_state(surface) -> List[str]:
    try:
        from gi.repository import Gdk
        state = surface.get_state()
    except Exception:
        return []
    names = []
    for name in ("MAXIMIZED", "FULLSCREEN", "MINIMIZED", "TILED", "FOCUSED",
                 "STICKY", "ABOVE", "BELOW"):
        flag = getattr(Gdk.ToplevelState, name, None)
        if flag is not None and state & flag:
            names.append(name.lower())
    return names


def _window_info(window, display) -> dict:
    surface = _call(window, "get_surface")
    renderer = _call(window, "get_renderer")
    info = {
        "type": _type_name(window),
        "visible": _call(window, "get_visible"),
        "mapped": _call(window, "get_mapped"),
        "renderer": _type_name(renderer),
        "renderer_realized": _call(renderer, "is_realized"),
        "size": [_call(window, "get_width"), _call(window, "get_height")],
    }
    if surface is not None:
        info.update({
            "surface": _type_name(surface),
            "surface_size": [_call(surface, "get_width"), _call(surface, "get_height")],
            "scale_factor": _call(surface, "get_scale_factor"),
            "scale": _call(surface, "get_scale"),
            "state": _toplevel_state(surface),
        })
        monitor = _call(display, "get_monitor_at_surface", surface)
        if monitor is not None:
            info["monitor"] = _call(monitor, "get_connector") or _call(monitor, "get_model")
    return info


def _app_windows() -> list:
    from gi.repository import Gtk
    windows = []
    app = None
    try:
        app = Gtk.Application.get_default() if hasattr(Gtk.Application, "get_default") else None
    except Exception:
        app = None
    if app is None:
        try:
            from gi.repository import Gio
            app = Gio.Application.get_default()
        except Exception:
            app = None
    if app is not None and hasattr(app, "get_windows"):
        windows = list(app.get_windows())
    if not windows:
        try:
            model = Gtk.Window.get_toplevels()
            windows = [model.get_item(i) for i in range(model.get_n_items())]
        except Exception:
            windows = []
    return [w for w in windows if w is not None]


_GL_VENDOR, _GL_RENDERER, _GL_VERSION = 0x1F00, 0x1F01, 0x1F02


def _gl_library_candidates(use_es: bool) -> List[str]:
    if sys.platform == "darwin":
        return ["/System/Library/Frameworks/OpenGL.framework/OpenGL"]
    if sys.platform == "win32":
        return ["opengl32"]
    names = ["GLESv2", "GL", "OpenGL"] if use_es else ["OpenGL", "GL", "GLESv2"]
    found = []
    for name in names:
        path = ctypes.util.find_library(name)
        if path:
            found.append(path)
    found += ["libOpenGL.so.0", "libGL.so.1", "libGLESv2.so.2"]
    return found


def _gl_strings(use_es: bool) -> dict:
    """GL_VENDOR/RENDERER/VERSION of the context current on this thread."""
    for candidate in _gl_library_candidates(use_es):
        try:
            if sys.platform == "win32":
                lib = ctypes.WinDLL(candidate)  # type: ignore[attr-defined]
            else:
                lib = ctypes.CDLL(candidate)
            get_string = lib.glGetString
        except (OSError, AttributeError):
            continue
        get_string.restype = ctypes.c_char_p
        get_string.argtypes = [ctypes.c_uint]
        values = {}
        for key, enum in (("vendor", _GL_VENDOR), ("renderer", _GL_RENDERER),
                          ("version", _GL_VERSION)):
            raw = get_string(enum)
            if raw:
                values[key] = raw.decode("utf-8", "replace")
        if values:
            return values
    return {}


def _gl_info(display, renderers: List[Optional[str]]) -> dict:
    """Describe GTK's GL driver, but only when a window already draws with GL.

    Bringing GL up for the report on a session that renders without it could
    trigger the very driver problem being reported, so that case is skipped.
    """
    if not any(name and "GL" in name.upper() for name in renderers):
        return {"probed": False, "reason": "no window draws with GL"}
    if not hasattr(display, "create_gl_context"):
        return {"probed": False, "reason": "GTK too old"}
    from gi.repository import Gdk
    info: dict = {"probed": True}
    context = None
    try:
        context = display.create_gl_context()
        context.realize()
        version = _call(context, "get_version")
        if version:
            info["context_version"] = "%d.%d" % tuple(version)[:2]
        info["use_es"] = _call(context, "get_use_es")
        info["legacy"] = _call(context, "is_legacy")
        api = _call(context, "get_api")
        if api is not None:
            info["api"] = _enum_name(api)
        info["context"] = _type_name(context)
        context.make_current()
        info.update(_gl_strings(bool(info.get("use_es"))))
    except Exception as exc:
        info["error"] = "%s: %s" % (type(exc).__name__, exc)
    finally:
        try:
            Gdk.GLContext.clear_current()
        except Exception:
            pass
    return info


def _settings_info() -> dict:
    from gi.repository import Gtk
    out: dict = {}
    settings = Gtk.Settings.get_default()
    if settings is not None:
        for prop in ("gtk-theme-name", "gtk-icon-theme-name", "gtk-font-name",
                     "gtk-application-prefer-dark-theme", "gtk-xft-dpi",
                     "gtk-xft-antialias", "gtk-xft-hinting", "gtk-xft-rgba",
                     "gtk-hint-font-metrics", "gtk-enable-animations",
                     "gtk-decoration-layout"):
            try:
                out[prop] = settings.get_property(prop)
            except Exception:
                continue
    try:
        from gi.repository import Adw
        manager = Adw.StyleManager.get_default()
        out["adw"] = {
            "dark": manager.get_dark(),
            "color_scheme": _enum_name(manager.get_color_scheme()),
            "high_contrast": manager.get_high_contrast(),
            "system_supports_color_schemes": manager.get_system_supports_color_schemes(),
        }
    except Exception:
        pass
    return out


def _renderer_preference_info() -> dict:
    """Settings ▸ Advanced ▸ Renderer, and whether it took effect.

    The exported GSK_RENDERER is removed once the first window has its
    renderer, so the environment section alone cannot tell.
    """
    try:
        from . import renderer_preference as pref
    except Exception:
        return {}
    out = {
        "setting": pref.configured_renderer(),
        "applied": pref.applied(),
        "environment_override": pref.environment_override(),
    }
    if sys.platform == "darwin":
        out["vulkan_bundled"] = pref.vulkan_bundled()
        out["applied_from_automatic"] = pref.applied_from_automatic()
    if pref.full_redraw_supported():
        out["full_redraw"] = {
            "setting": pref.configured_full_redraw(),
            "applied": pref.full_redraw_applied(),
            "environment_override": pref.debug_environment_override(),
        }
    try:
        from . import window_corners
        if window_corners.supported():
            out["rounded_corners"] = window_corners.is_installed()
    except Exception:
        pass
    return out


def collect_gtk_snapshot() -> dict:
    """Describe GTK's display, renderers, GL, monitors and settings.

    Main thread only. Every probe degrades to a missing field, never an error.
    """
    from gi.repository import Gdk

    out: dict = {
        "environment": {name: os.environ[name] for name in GTK_ENV_VARS
                        if name in os.environ},
    }
    display = Gdk.Display.get_default()
    if display is None:
        out["display"] = None
        return out
    out["display"] = {
        "type": _type_name(display),
        "name": _call(display, "get_name"),
        "composited": _call(display, "is_composited"),
        "rgba": _call(display, "is_rgba"),
        "input_shapes": _call(display, "supports_input_shapes"),
        "shadow_width": _call(display, "supports_shadow_width"),
    }
    out["monitors"] = _monitors(display)
    windows = []
    for window in _app_windows():
        try:
            windows.append(_window_info(window, display))
        except Exception as exc:
            windows.append({"error": "%s: %s" % (type(exc).__name__, exc)})
    out["windows"] = windows
    out["gl"] = _gl_info(display, [w.get("renderer") for w in windows])
    out["renderer_preference"] = _renderer_preference_info()
    try:
        out["settings"] = _settings_info()
    except Exception as exc:
        out["settings"] = {"error": str(exc)}
    return out


def _on_main_thread() -> bool:
    try:
        from gi.repository import GLib
        return GLib.MainContext.default().is_owner() or threading.current_thread() is threading.main_thread()
    except Exception:
        return threading.current_thread() is threading.main_thread()


def gtk_snapshot(timeout: float = _SNAPSHOT_TIMEOUT) -> dict:
    """:func:`collect_gtk_snapshot` from any thread, plus the message tally."""
    if _on_main_thread():
        try:
            snapshot = collect_gtk_snapshot()
        except Exception as exc:
            snapshot = {"error": "%s: %s" % (type(exc).__name__, exc)}
    else:
        from gi.repository import GLib
        result: dict = {}
        done = threading.Event()

        def _collect():
            try:
                result["value"] = collect_gtk_snapshot()
            except Exception as exc:
                result["value"] = {"error": "%s: %s" % (type(exc).__name__, exc)}
            finally:
                done.set()
            return False

        GLib.idle_add(_collect)
        if done.wait(timeout):
            snapshot = result["value"]
        else:
            snapshot = {"error": "main thread did not answer within %.0f s" % timeout}
    snapshot["messages"] = message_summary()
    return snapshot


def renderer_summary(snapshot: dict) -> str:
    """One line for the clipboard header: backend, renderer(s), GL driver."""
    display = snapshot.get("display") or {}
    backend = display.get("type") or "?"
    renderers = sorted({w.get("renderer") for w in snapshot.get("windows", [])
                        if w.get("renderer")})
    parts = [backend, "/".join(renderers) or "no renderer"]
    gl = snapshot.get("gl") or {}
    if gl.get("renderer"):
        parts.append(gl["renderer"])
    forced = (snapshot.get("environment") or {}).get("GSK_RENDERER")
    if forced:
        parts.append("GSK_RENDERER=%s" % forced)
    pref = snapshot.get("renderer_preference") or {}
    if pref.get("applied"):
        parts.append("setting=%s" % pref["applied"])
    if (pref.get("full_redraw") or {}).get("applied"):
        parts.append("full-redraw")
    if pref.get("rounded_corners"):
        parts.append("rounded-corners")
    return " · ".join(parts)
