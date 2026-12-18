"""Settings ▸ Advanced ▸ Renderer: which GSK renderer GTK draws with.

GTK has no API to pick a renderer; it reads ``GSK_RENDERER`` once, when the
first window realizes its renderer, and keeps that choice for the process
(measured: unsetting it afterwards changes nothing for later windows). So:

* :func:`apply` exports the saved choice before GTK can create a renderer
  (from ``daemon_prelaunch`` and again before ``main`` imports GTK;
  idempotent). A ``GSK_RENDERER`` the user set themselves always wins.
* :data:`MARKER_ENV` records the value the app exported, so the daemon
  launcher drops it from the daemon's environment (``daemon.launcher``) and a
  user-set value still passes through.
* :func:`forget_after_first_window` removes both from this process's
  environment once the first window has its renderer, so local shells and
  programs started later do not inherit the app's choice.

Stdlib only until :func:`configured_renderer` reads the config, which on
Linux/macOS goes through GLib (see ``i18n.get_config_dir``).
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

AUTO = "auto"
GL = "gl"
VULKAN = "vulkan"
CAIRO = "cairo"

_ALL = (AUTO, GL, VULKAN, CAIRO)

_applied: Optional[str] = None


def choices(platform: Optional[str] = None) -> List[str]:
    """Renderer ids offered on *platform* (default: this one), in UI order.

    GTK's macOS backend has no Vulkan renderer.
    """
    platform = sys.platform if platform is None else platform
    if platform == "darwin":
        return [AUTO, GL, CAIRO]
    return list(_ALL)


def normalize(value) -> str:
    value = str(value or "").strip().lower()
    return value if value in _ALL else AUTO


def configured_renderer() -> str:
    """The saved choice, read straight from config.json (no Config object)."""
    try:
        if sys.platform != "win32":
            from .gi_versions import require_gui_versions

            require_gui_versions()
        from .i18n import get_config_dir

        with open(os.path.join(get_config_dir(), "config.json"), encoding="utf-8") as f:
            data = json.load(f)
        return normalize((data.get("ui") or {}).get("renderer"))
    except FileNotFoundError:
        return AUTO
    except Exception as exc:  # malformed config: the app repairs it later
        logger.debug("Could not read the renderer preference: %s", exc)
        return AUTO


def environment_override() -> Optional[str]:
    """``GSK_RENDERER`` as the user set it, or ``None`` if the app set it."""
    value = os.environ.get(ENV)
    if not value:
        return None
    if os.environ.get(MARKER_ENV) == value:
        return None
    return value


def apply(choice: Optional[str] = None) -> Optional[str]:
    """Export the saved renderer for GTK; return what was exported, if anything."""
    global _applied
    if _applied is not None:
        return _applied
    if environment_override() is not None:
        return None
    choice = normalize(configured_renderer() if choice is None else choice)
    if choice == AUTO or choice not in choices():
        return None
    os.environ[ENV] = choice
    os.environ[MARKER_ENV] = choice
    _applied = choice
    logger.info("Renderer set to %r by the preference", choice)
    return choice


def applied() -> Optional[str]:
    return _applied


def child_environment(environment: dict) -> dict:
    """Drop the app-exported renderer from a child's environment (in place)."""
    marker = environment.pop(MARKER_ENV, None)
    if marker and environment.get(ENV) == marker:
        environment.pop(ENV, None)
    return environment


def _forget() -> None:
    child_environment(os.environ)  # os.environ supports pop/get


def forget_after_first_window(window) -> None:
    """Unexport the renderer once *window* has realized its renderer."""
    if _applied is None:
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
