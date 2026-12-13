"""How many lines of history a terminal keeps (``terminal.scrollback_lines``).

GTK-free, shared by the terminal, its backends and Preferences.
"""

from __future__ import annotations

from typing import Any

DEFAULT_SCROLLBACK_LINES = 10000
# Every backend keeps the whole history in memory; a million lines is a few
# hundred MB in the worst case, so the setting stops there.
MAX_SCROLLBACK_LINES = 1_000_000


def clamp_scrollback_lines(value: Any) -> int:
    """*value* as a line count in ``0..MAX_SCROLLBACK_LINES``; anything that
    is not a number gives the default."""
    try:
        lines = int(value)
    except (TypeError, ValueError):
        return DEFAULT_SCROLLBACK_LINES
    return max(0, min(lines, MAX_SCROLLBACK_LINES))
