"""RDP editor: mark the settings that open a connection in FreeRDP's window.

The embedded RDP tab (gtk4-frdp) does not support every setting; with
"Tab when possible" a connection using one of them opens in FreeRDP's window
(``rdp_view_policy``). Each such row carries a "Not supported in tab mode"
pill, so the reason is visible where the setting is, not only in a passing
toast.
"""

from __future__ import annotations

import logging
from gettext import gettext as _
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


def _tab_support() -> Optional[frozenset]:
    """The optional settings the tab supports, or None without RDP tabs."""

    try:
        from .rdp_tab import embedded_rdp_available, embedded_rdp_supported_options

        if not embedded_rdp_available():
            return None
        return embedded_rdp_supported_options()
    except Exception:
        logger.debug("RDP tab support unknown", exc_info=True)
        return None


def mark_window_only_rows(
    widgets: Dict[str, Tuple[Any, Any, Callable[[], Any], Any]],
    *,
    tab_support: Callable[[], Optional[frozenset]] = _tab_support,
) -> Dict[str, Any]:
    """Mark each RDP row the tab cannot honour ("Not supported in tab mode").

    ``widgets`` is the editor's ``key -> (spec, row, getter, setter)``.
    "Scale mode" shows it only while "Full screen" is chosen. Without RDP
    tabs every connection opens in the window, so nothing is marked.
    Returns the pills by field key.
    """

    supported = tab_support()
    if supported is None:
        return {}
    from .advanced_config_widgets import ensure_shared_css, pill
    from .rdp_view_policy import window_only_fields

    ensure_shared_css()
    pills: Dict[str, Any] = {}
    for key in window_only_fields(supported):
        entry = widgets.get(key)
        if entry is None:
            continue
        _spec, row, getter, _setter = entry
        label = pill(_("Not supported in tab mode"))
        label._tooltip = _("Connections using this setting open in a FreeRDP window "
                           "instead of a tab.")
        try:
            row.add_suffix(label)
        except Exception:
            logger.debug("Cannot mark RDP row %r", key, exc_info=True)
            continue
        pills[key] = label
        if key == "display_mode":
            def sync(*_args, label=label, getter=getter):
                label.set_visible(getter() == "fullscreen")

            sync()
            row.connect("notify::selected", sync)
    return pills
