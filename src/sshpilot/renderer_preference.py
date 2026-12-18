"""Settings ▸ Advanced ▸ Graphics: how GTK draws, chosen before GTK starts.

Two preferences become environment variables GTK reads once, when the first
window realizes its renderer, and keeps for the process (measured for
GSK_RENDERER; GSK_DEBUG is parsed in a g_once in gsk/gskdebug.c):

* Renderer (``ui.renderer``) -> ``GSK_RENDERER``.
* Full Redraw (``ui.full_redraw``, macOS only) -> ``GSK_DEBUG=full-redraw``:
  GTK repaints the whole window every frame instead of the changed region.
  Works around the macOS glitch where a window shows what is behind it
  (gaphor/gaphor#4245, GTK work item 8214); costs speed and power.

* :func:`apply` exports them before GTK can create a renderer (from
  ``daemon_prelaunch`` and again before ``main`` imports GTK; idempotent).
  A variable the user set themselves always wins.
* A marker per variable records the value the app exported, so the daemon
  launcher drops it from the daemon's environment (``daemon.launcher``) and a
  user-set value still passes through.
* :func:`forget_after_first_window` removes them from this process's
  environment once the first window has its renderer, so local shells and
  programs started later do not inherit the app's choice.

Stdlib only until the config is read, which on Linux/macOS goes through GLib
(see ``i18n.get_config_dir``).
"""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import List, Optional

logger = logging.getLogger(__name__)

CONFIG_KEY = "ui.renderer"
ENV = "GSK_RENDERER"
MARKER_ENV = "SSHPILOT_SET_GSK_RENDERER"

FULL_REDRAW_CONFIG_KEY = "ui.full_redraw"
DEBUG_ENV = "GSK_DEBUG"
DEBUG_MARKER_ENV = "SSHPILOT_SET_GSK_DEBUG"
FULL_REDRAW = "full-redraw"

# (variable, marker) pairs the app may export; daemon.launcher repeats them.
EXPORTS = ((ENV, MARKER_ENV), (DEBUG_ENV, DEBUG_MARKER_ENV))

AUTO = "auto"
GL = "gl"
VULKAN = "vulkan"
CAIRO = "cairo"

_ALL = (AUTO, GL, VULKAN, CAIRO)

_applied: Optional[str] = None
_full_redraw_applied = False
_from_automatic = False
_done = False


# Where the macOS Vulkan build ships MoltenVK's driver manifest
# (packaging/pyinstaller/pyinstaller.sh); the Vulkan loader searches it first.
MOLTENVK_MANIFEST = ("Resources", "vulkan", "icd.d", "MoltenVK_icd.json")


def vulkan_bundled() -> bool:
    """Whether this macOS app bundle ships MoltenVK (the "-vulkan" DMG).

    Homebrew's GTK is built without Vulkan; the Vulkan DMG builds it with
    Vulkan and adds MoltenVK, so the bundled manifest marks that build.
    """
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return False
    try:
        contents = os.path.dirname(os.path.dirname(os.path.realpath(sys.executable)))
        return os.path.isfile(os.path.join(contents, *MOLTENVK_MANIFEST))
    except Exception:
        return False


def choices(platform: Optional[str] = None,
            macos_vulkan: Optional[bool] = None) -> List[str]:
    """Renderer ids offered on *platform* (default: this one), in UI order.

    On macOS, Vulkan only in the build that ships MoltenVK.
    """
    platform = sys.platform if platform is None else platform
    if platform == "darwin":
        if macos_vulkan is None:
            macos_vulkan = vulkan_bundled()
        return [AUTO, GL, VULKAN, CAIRO] if macos_vulkan else [AUTO, GL, CAIRO]
    return list(_ALL)


def normalize(value) -> str:
    value = str(value or "").strip().lower()
    return value if value in _ALL else AUTO


def full_redraw_supported(platform: Optional[str] = None) -> bool:
    """Full Redraw is offered on macOS only (where the glitch is)."""
    return (sys.platform if platform is None else platform) == "darwin"


def _saved_ui() -> dict:
    """The saved ``ui`` settings, read straight from config.json (no Config)."""
    try:
        if sys.platform != "win32":
            from .gi_versions import require_gui_versions

            require_gui_versions()
        from .i18n import get_config_dir

        with open(os.path.join(get_config_dir(), "config.json"), encoding="utf-8") as f:
            data = json.load(f)
        ui = data.get("ui") if isinstance(data, dict) else None
        return ui if isinstance(ui, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # malformed config: the app repairs it later
        logger.debug("Could not read the graphics preferences: %s", exc)
        return {}


def configured_renderer() -> str:
    return normalize(_saved_ui().get("renderer"))


def configured_full_redraw() -> bool:
    return bool(_saved_ui().get("full_redraw", False))


def _user_value(env: str, marker: str) -> Optional[str]:
    value = os.environ.get(env)
    if not value or os.environ.get(marker) == value:
        return None
    return value


def environment_override() -> Optional[str]:
    """``GSK_RENDERER`` as the user set it, or ``None`` if the app set it."""
    return _user_value(ENV, MARKER_ENV)


def debug_environment_override() -> Optional[str]:
    """``GSK_DEBUG`` as the user set it, or ``None`` if the app set it."""
    return _user_value(DEBUG_ENV, DEBUG_MARKER_ENV)


def _export(env: str, marker: str, value: str) -> None:
    os.environ[env] = value
    os.environ[marker] = value


def automatic_renderer() -> Optional[str]:
    """What Automatic means here, when it is not GTK's own choice.

    The macOS Vulkan DMG exists to draw through Vulkan, but GTK only picks
    Vulkan by itself on Wayland, so there Automatic asks for it. If GTK's
    Vulkan renderer cannot start, GTK warns and falls back to OpenGL
    (gsk_renderer_new_for_surface_full walks on to its usual choices).
    """
    if sys.platform == "darwin" and vulkan_bundled():
        return VULKAN
    return None


def apply(choice: Optional[str] = None,
          full_redraw: Optional[bool] = None) -> Optional[str]:
    """Export the saved graphics preferences for GTK (once per process).

    Returns the renderer exported, if any.
    """
    global _applied, _full_redraw_applied, _from_automatic, _done
    if _done:
        return _applied
    _done = True
    ui = _saved_ui() if choice is None or full_redraw is None else {}
    if choice is None:
        choice = ui.get("renderer")
    if full_redraw is None:
        full_redraw = bool(ui.get("full_redraw", False))

    choice = normalize(choice)
    if choice == AUTO and automatic_renderer():
        choice = automatic_renderer()
        _from_automatic = True
    if environment_override() is None and choice != AUTO and choice in choices():
        _export(ENV, MARKER_ENV, choice)
        _applied = choice
        logger.info("Renderer set to %r by the preference", choice)
    if full_redraw and full_redraw_supported() and debug_environment_override() is None:
        _export(DEBUG_ENV, DEBUG_MARKER_ENV, FULL_REDRAW)
        _full_redraw_applied = True
        logger.info("Full redraw turned on by the preference")
    return _applied


def applied() -> Optional[str]:
    return _applied


def applied_from_automatic() -> bool:
    """Whether the exported renderer is what Automatic means in this build."""
    return _from_automatic and _applied is not None


def full_redraw_applied() -> bool:
    return _full_redraw_applied


def child_environment(environment) -> dict:
    """Drop the app-exported variables from a child's environment (in place)."""
    for env, marker in EXPORTS:
        value = environment.pop(marker, None)
        if value and environment.get(env) == value:
            environment.pop(env, None)
    return environment


def _forget() -> None:
    child_environment(os.environ)  # os.environ supports pop/get


def forget_after_first_window(window) -> None:
    """Unexport the preferences once *window* has realized its renderer."""
    if _applied is None and not _full_redraw_applied:
        return
    if window.get_realized():
        _forget()
        return

    def _on_realize(*_args):
        _forget()
        try:
            window.disconnect(handler)
        except Exception:
            pass

    handler = window.connect_after("realize", _on_realize)
