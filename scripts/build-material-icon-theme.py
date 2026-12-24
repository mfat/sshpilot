#!/usr/bin/env python3
"""Bundle Google's Material Symbols for the Material icon theme.

    git clone --depth 1 --filter=blob:none --sparse \\
        https://github.com/google/material-design-icons /tmp/mdi
    git -C /tmp/mdi sparse-checkout set variablefont
    scripts/build-material-icon-theme.py /tmp/mdi

Writes src/sshpilot/resources/material-symbols/: the three Material Symbols
variable fonts (Outlined, Rounded, Sharp) cut down to the glyphs in ICONS
below with every axis kept (fill, grade, optical size, weight), icons.json
(GTK icon name -> glyph), and the Apache-2.0 licence.

The app draws the theme for the options chosen in Settings from these fonts
at run time (sshpilot.material_icon_theme): every combination of the axes
prebuilt would come to well over 100 MB.

Needs fontTools.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "src" / "sshpilot" / "resources" / "material-symbols"
STYLES = ("Outlined", "Rounded", "Sharp")
AXES = ("FILL", "GRAD", "opsz", "wght")

# GTK icon name -> Material Symbols glyph, with options:
#   fill: always drawn filled (True) or outlined (False), whatever Settings says
#   flip: "h" mirrored left-right (the -rtl variants GTK looks up first),
#         "v" upside down
# The same names as the Lucide theme draws; what neither draws (brand marks,
# the solid colour dots, the symlink badge) keeps the default look. EasyEnv's
# mark is drawn as well, its bands as wide as Material's lines at each weight,
# grade and optical size (see _easyenv below).
ICONS: dict[str, tuple[str, dict]] = {}


def _add(glyph: str, *names: str, **opts) -> None:
    for name in names:
        if name in ICONS:
            raise SystemExit(f"{name} is mapped twice")
        ICONS[name] = (glyph, opts)


# Navigation.
_add("chevron_left", "go-previous-symbolic", "pan-start-symbolic")
_add("chevron_right", "go-next-symbolic", "pan-end-symbolic")
_add("keyboard_arrow_up", "go-up-symbolic", "pan-up-symbolic",
     "adw-expander-arrow-symbolic")  # libadwaita rotates it; drawn pointing up
_add("keyboard_arrow_down", "go-down-symbolic", "pan-down-symbolic")
_add("chevron_right", "go-previous-symbolic-rtl", "pan-start-symbolic-rtl")
_add("chevron_left", "go-next-symbolic-rtl", "pan-end-symbolic-rtl")
_add("vertical_align_top", "top-large-symbolic")
_add("vertical_align_bottom", "bottom-large-symbolic", "go-bottom-symbolic")
_add("home", "go-home-symbolic")
_add("open_in_new", "external-link-symbolic", "adw-external-link-symbolic")

# Header controls. GTK's own window controls (minimize, maximize, restore,
# close) are left alone: they ask for the window-* names, which no bundled
# theme draws. The app's close buttons ask for sshpilot-close instead.
_add("close", "sshpilot-close-symbolic", "split-pane-close-symbolic",
     "process-stop-symbolic")
_add("remove", "list-remove-symbolic", "value-decrease-symbolic")
_add("menu", "open-menu-symbolic")
_add("more_vert", "view-more-symbolic")
_add("more_horiz", "view-more-horizontal-symbolic")
_add("dock_to_left", "sidebar-show-symbolic")
_add("add_box", "adw-tab-new-symbolic")
_add("keep", "view-pin-symbolic", "adw-tab-unpin-symbolic")
_add("tab_move", "split-pane-unsplit-symbolic")  # "Move to Own Tab"

# Editing.
_add("add", "list-add-symbolic", "plus-large-symbolic", "value-increase-symbolic")
_add("content_copy", "edit-copy-symbolic")
_add("content_cut", "edit-cut-symbolic")
_add("content_paste", "edit-paste-symbolic")
_add("undo", "edit-undo-symbolic")
_add("redo", "edit-redo-symbolic")
_add("delete", "user-trash-symbolic", "edit-delete-symbolic")
_add("backspace", "edit-clear-symbolic")  # the backspace key, as GTK's own
_add("backspace", "edit-clear-symbolic-rtl", flip="h")
_add("cleaning_services", "edit-clear-all-symbolic")  # Docker: clear the log
_add("search", "system-search-symbolic", "edit-find-symbolic")
_add("edit", "document-edit-symbolic", "adw-entry-edit-symbolic")
_add("check", "object-select-symbolic", "adw-entry-apply-symbolic",
     "emblem-ok-symbolic", "success-small-symbolic")
_add("drag_indicator", "list-drag-handle-symbolic")
_add("label", "tag-symbolic")
# A favourite must look like one with Fill on or off.
_add("star", "non-starred-symbolic", fill=False)
_add("star", "starred-symbolic", fill=True)

# Files and documents.
_add("folder", "folder-symbolic")
# The file manager: the "Manage Files" buttons, its tabs, window and panes.
_add("folder_open", "folder-open-symbolic", "document-open-symbolic",
     "file-cabinet-symbolic", "folder-remote-symbolic")
_add("create_new_folder", "folder-new-symbolic")
_add("download", "folder-download-symbolic")   # Docker: pull an image
_add("description", "text-x-generic-symbolic")
_add("note_add", "document-new-symbolic")
_add("edit_document", "text-editor-symbolic")
_add("upload_file", "document-send-symbolic")  # Upload
_add("sensors", "radio-wave-symbolic")         # Broadcast Command
# Advanced Configuration: a wrench, as the default icons' document-with-wrench.
_add("build", "document-properties-symbolic", "document-config-rail-symbolic")
_add("save", "document-save-symbolic")
_add("history", "document-open-recent-symbolic")
_add("inventory_2", "archive-symbolic")
_add("article", "view-paged-symbolic")         # Docker: Logs
_add("arrow_upward", "arrow1-up-symbolic")
_add("arrow_downward", "arrow1-down-symbolic")
_add("swap_vert", "vertical-arrows-long-symbolic")  # SCP transfer

# Views and layout.
_add("refresh", "view-refresh-symbolic")
_add("visibility", "view-reveal-symbolic")
_add("visibility_off", "view-conceal-symbolic")
_add("open_in_full", "view-fullscreen-symbolic")
_add("close_fullscreen", "view-restore-symbolic")
_add("zoom_in", "zoom-in-symbolic")
_add("zoom_out", "zoom-out-symbolic")
_add("fit_screen", "zoom-fit-best-symbolic")
_add("grid_view", "view-grid-symbolic")
_add("view_list", "view-list-symbolic")
# One pane, two side by side, two stacked.
_add("square", "view-single-pane-symbolic")
_add("view_column_2", "view-dual-symbolic", "terminal-split-horizontal-symbolic")
_add("splitscreen", "terminal-split-vertical-symbolic")
# Material has one sort picture (descending); ascending is it upside down.
_add("sort", "view-sort-descending-symbolic")
_add("sort", "view-sort-ascending-symbolic", flip="v")
# Advanced Configuration views.
_add("account_tree", "sshpilot-advcfg-directives-symbolic")
_add("checklist", "sshpilot-advcfg-effective-symbolic")
_add("code", "sshpilot-advcfg-raw-symbolic")

# Media (Docker start/pause/stop).
_add("play_arrow", "media-playback-start-symbolic")
_add("pause", "media-playback-pause-symbolic")
_add("stop", "media-playback-stop-symbolic")

# Messages and status.
_add("info", "dialog-information-symbolic", "info-outline-symbolic",
     "help-about-symbolic")
_add("warning", "dialog-warning-symbolic", "warning-outline-symbolic")
_add("error", "dialog-error-symbolic", "error-outline-symbolic")
_add("help", "dialog-question-symbolic", "help-browser-symbolic")
_add("check_circle", "check-round-outline2-symbolic")
_add("keyboard_capslock", "caps-lock-symbolic")
# Connection state in the sidebar, recoloured green/amber/red.
_add("gpp_good", "wired-lock-closed-symbolic")
_add("shield", "wired-lock-dots-symbolic")
_add("gpp_bad", "wired-lock-none-symbolic")

# Security and identity.
_add("lock", "channel-secure-symbolic")
_add("key", "dialog-password-symbolic")
_add("admin_panel_settings", "security-high-symbolic")  # "System port (requires root)"
_add("person", "avatar-default-symbolic")      # login profiles
_add("group", "system-users-symbolic")

# Hosts, network and machine.
# A remote machine and a saved connection: Material's server rack (dns).
_add("dns", "network-server-symbolic", "connections-rail-symbolic",
     "sshpilot-connection-symbolic")
_add("computer", "computer-symbolic")              # this computer
_add("lan", "network-symbolic", "network-workgroup-symbolic",
     "sliders-symbolic")                          # SSH Options
_add("wifi", "network-wireless-symbolic")
_add("settings_ethernet", "network-idle-symbolic")     # wired interface
_add("swap_horiz", "network-transmit-receive-symbolic")
_add("power_off", "network-offline-symbolic")          # RDP: disconnected
_add("forward", "mail-forward-symbolic")               # port forwarding
_add("route", "connector-symbolic")
_add("conversion_path", "execute-to-symbolic")         # route through jump hosts
_add("hearing", "ear-symbolic")                        # forward: listens
_add("target", "target-symbolic")                      # forward: connects to
_add("power_settings_new", "system-shutdown-symbolic")  # Wake-on-LAN
_add("language", "web-browser-symbolic")
_add("terminal", "utilities-terminal-symbolic")
_add("code_blocks", "application-x-executable-symbolic")  # a command
_add("memory", "processor-symbolic")                   # Material's chip
_add("memory_alt", "memory-symbolic")
_add("hard_drive", "drive-harddisk-symbolic")
_add("speed", "speedometer-symbolic")
_add("schedule", "clock-symbolic")

# Settings and its pages.
_add("settings", "settings-symbolic", "emblem-system-symbolic",
     "settings-rail-symbolic")
_add("tune", "applications-system-symbolic", "preferences-system-symbolic")  # "Advanced"
_add("brush", "brush-monitor-symbolic")        # General, terminal theme
_add("palette", "color-symbolic")              # Appearance
_add("keyboard_command_key", "modifier-key-symbolic")  # Command Snippets
_add("extension", "application-x-addon-symbolic")  # Plugins
_add("upgrade", "software-update-available-symbolic")
_add("keyboard", "input-keyboard-symbolic", "preferences-desktop-keyboard-symbolic",
     "preferences-desktop-keyboard-shortcuts-symbolic")
_add("contrast", "dark-mode-symbolic")
_add("light_mode", "weather-clear-symbolic")
_add("dark_mode", "weather-clear-night-symbolic")


OPTICAL_SIZES = (20, 24, 40, 48)
GRADES = (-25, 0, 200)
WEIGHTS = (100, 200, 300, 400, 500, 600, 700)


def _line_width(font_path: Path, codepoint: int, opsz: int, grade: int, weight: int) -> float:
    """Material's line width on the 24 grid: half the gap between the outer
    and inner outline of its outlined square."""
    from fontTools.pens.recordingPen import DecomposingRecordingPen
    from fontTools.ttLib import TTFont
    from fontTools.varLib.instancer import instantiateVariableFont

    font = instantiateVariableFont(TTFont(font_path), {
        "wght": weight, "opsz": opsz, "FILL": 0, "GRAD": grade})
    glyphs = font.getGlyphSet()
    pen = DecomposingRecordingPen(glyphs)
    glyphs[font.getBestCmap()[codepoint]].draw(pen)
    contours, current = [], []
    for op, points in pen.value:
        if op == "moveTo":
            current = [points[0]]
        elif op in ("lineTo", "qCurveTo", "curveTo"):
            current += list(points)
        else:
            contours.append(current)
            current = []
    widths = sorted(max(x for x, _ in c) - min(x for x, _ in c) for c in contours if c)
    return (widths[-1] - widths[-2]) / 2 / 40  # 960 units -> 24 grid


def _easyenv(out: Path, codepoints: dict) -> dict:
    """EasyEnv's mark at Material's line width for every optical size, grade
    and weight: the widths, snapped to quarter units, and one drawing each."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import icon_theme_easyenv

    font = out / "MaterialSymbolsRounded.ttf"
    square = int(codepoints["square"], 16)
    widths = {f"{o},{g},{w}": round(_line_width(font, square, o, g, w) * 4) / 4
              for o in OPTICAL_SIZES for g in GRADES for w in WEIGHTS}
    drawn = icon_theme_easyenv.drawings(widths.values())
    return {"name": icon_theme_easyenv.NAME, "widths": widths,
            "drawings": {f"{w:g}": d for w, d in drawn.items()}}


def _font_file(variablefont: Path, style: str, suffix: str) -> Path:
    return variablefont / f"MaterialSymbols{style}[{','.join(AXES)}].{suffix}"


def main() -> int:
    from fontTools import subset
    from fontTools.ttLib import TTFont

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("checkout", type=Path,
                        help="a checkout of google/material-design-icons (variablefont/ is enough)")
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    variablefont = args.checkout / "variablefont"

    codepoints = {}
    for style in STYLES:
        lines = _font_file(variablefont, style, "codepoints").read_text().split("\n")
        style_codes = dict(line.split() for line in lines if line.strip())
        if codepoints and style_codes != codepoints:
            raise SystemExit(f"{style}: its glyph names differ from the other styles")
        codepoints = style_codes
    glyphs = sorted({glyph for glyph, _ in ICONS.values()})
    missing = [glyph for glyph in glyphs if glyph not in codepoints]
    if missing:
        raise SystemExit("not in these fonts: " + ", ".join(missing))
    unicodes = [int(codepoints[glyph], 16) for glyph in glyphs]

    commit = subprocess.run(["git", "-C", str(args.checkout), "rev-parse", "HEAD"],
                            capture_output=True, text=True).stdout.strip() or "unknown"

    if args.out.exists():
        shutil.rmtree(args.out)
    args.out.mkdir(parents=True)
    for style in STYLES:
        options = subset.Options()
        options.layout_features = []       # icons are reached by code point
        options.drop_tables += ["GSUB", "GPOS", "GDEF"]
        options.name_IDs = ["*"]           # keep the copyright and licence names
        options.notdef_outline = False
        font = TTFont(_font_file(variablefont, style, "ttf"))
        subsetter = subset.Subsetter(options)
        subsetter.populate(unicodes=unicodes)
        subsetter.subset(font)
        kept = {axis.axisTag for axis in font["fvar"].axes}
        if kept != set(AXES):
            raise SystemExit(f"{style}: the cut-down font lost axes: {set(AXES) - kept}")
        font.save(args.out / f"MaterialSymbols{style}.ttf")

    icons = {name: {"glyph": glyph, "codepoint": codepoints[glyph], **opts}
             for name, (glyph, opts) in sorted(ICONS.items())}
    (args.out / "icons.json").write_text(
        json.dumps({"source": f"google/material-design-icons {commit}",
                    "styles": list(STYLES), "icons": icons,
                    "easyenv": _easyenv(args.out, codepoints)}, indent=1) + "\n",
        encoding="utf-8")
    shutil.copyfile(args.checkout / "LICENSE", args.out / "LICENSE")
    sizes = sum(p.stat().st_size for p in args.out.glob("*.ttf")) // 1024
    print(f"{len(ICONS)} icons from {len(glyphs)} glyphs, 3 styles ({sizes} KB) -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
