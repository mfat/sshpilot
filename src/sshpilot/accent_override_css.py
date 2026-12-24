"""Custom accent colors shared by startup and preferences."""

from __future__ import annotations

import re

# What Gdk.RGBA.to_string() writes, plus hex and named colours.
_COLOR_RE = re.compile(
    r"#[0-9A-Fa-f]{3,8}|rgba?\(\s*[0-9.%]+(?:\s*,\s*[0-9.%]+){2,3}\s*\)|[A-Za-z]{1,32}"
)


def build_accent_override_css(accent_color: str) -> str:
    """Apply the accent to ordinary lists, leaving sidebar selection to GTK."""
    color = str(accent_color).strip()
    # The value is pasted into application-wide CSS, and it can come from an
    # imported backup: anything but a colour (``red; @import url(...)``) would
    # add rules of its own, and an @import of a device file hangs GTK.
    if not _COLOR_RE.fullmatch(color):
        raise ValueError("accent color override is not a colour")
    return "\n".join(
        [
            f"@define-color accent_color {color};",
            f"@define-color accent_bg_color {color};",
            "@define-color accent_fg_color white;",
            f"@define-color theme_selected_bg_color {color};",
            "@define-color theme_selected_fg_color white;",
            f"@define-color theme_unfocused_selected_bg_color {color};",
            "@define-color theme_unfocused_selected_fg_color white;",
            "",
            "list:not(.navigation-sidebar) > row:not(.navigation-sidebar):selected {",
            "  background-color: @theme_selected_bg_color;",
            "  color: @theme_selected_fg_color;",
            "}",
            "",
        ]
    )
