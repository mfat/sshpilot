"""Every icon the Docker Console names ships with the app.

Windows, macOS and desktops without the Adwaita icon theme only have the
icons bundled in the app's resources. A name that is only in the system
theme (the host options gear was ``emblem-system-symbolic``) shows a
missing-icon placeholder there.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "src" / "sshpilot" / "plugins" / "builtin" / "docker_manager"
RESOURCES = ROOT / "src" / "sshpilot" / "resources"


def _icon_names() -> set[str]:
    names: set[str] = set()
    for path in PLUGIN.glob("*.py"):
        names |= set(re.findall(r"""["']([a-z0-9-]+-symbolic)["']""", path.read_text(encoding="utf-8")))
    return names


def test_docker_console_icons_are_bundled():
    names = _icon_names()
    assert len(names) > 20  # the scan found the plugin's icons
    xml = (RESOURCES / "sshpilot.gresource.xml").read_text(encoding="utf-8")
    missing = sorted(
        name for name in names
        if not (RESOURCES / "icons" / "scalable" / "actions" / f"{name}.svg").is_file()
        or f"icons/scalable/actions/{name}.svg" not in xml
    )
    assert not missing, f"not bundled with the app: {missing}"
