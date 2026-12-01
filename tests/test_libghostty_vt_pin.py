"""Every Linux package bundles the gtkghostty terminal widget.

Its libghostty-vt is gtkghostty's prebuilt archive, pinned by SHA-256 in
packaging/windows/libghostty-vt/build.py (PREBUILT_LINUX) and committed in
packaging/libghostty-vt, so that builds without network access (COPR from the
RPM spec, Launchpad from debian/) have it too. These tests keep the committed
archives, the pins and the packaging in step.
"""

import hashlib
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD_PY = ROOT / "packaging" / "windows" / "libghostty-vt" / "build.py"
SPEC = ROOT / "packaging" / "fedora" / "rpm.spec"
DEBIAN_RULES = ROOT / "debian" / "rules"
DEBIAN_CONTROL = ROOT / "debian" / "control"

HOW_TO_FIX = ("when PREBUILT_LINUX in packaging/windows/libghostty-vt/build.py changes, "
              "commit the same archives in packaging/libghostty-vt")


def _build_module():
    spec = importlib.util.spec_from_file_location("libghostty_vt_build", BUILD_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_committed_archives_match_the_pins():
    build = _build_module()
    assert build.PREBUILT_DIR == ROOT / "packaging" / "libghostty-vt"
    for machine, (url, sha256) in build.PREBUILT_LINUX.items():
        archive = build.PREBUILT_DIR / url.rsplit("/", 1)[1]
        assert archive.is_file(), f"{archive.relative_to(ROOT)} is missing; {HOW_TO_FIX}"
        actual = hashlib.sha256(archive.read_bytes()).hexdigest()
        assert actual == sha256, f"{archive.name} does not match its pin; {HOW_TO_FIX}"


def test_no_stale_archives_are_committed():
    build = _build_module()
    pinned = {url.rsplit("/", 1)[1] for url, _ in build.PREBUILT_LINUX.values()}
    committed = {path.name for path in build.PREBUILT_DIR.glob("*.tar.gz")}
    assert committed == pinned, f"committed {sorted(committed)}, pinned {sorted(pinned)}"


def test_rpm_requires_the_widget_and_builds_only_where_an_archive_exists():
    text = SPEC.read_text(encoding="utf-8")
    assert re.search(r"^\s*-Dgtkghostty=enabled\b", text, re.M), \
        "the RPM spec must build gtkghostty unconditionally"
    assert "build.py --prebuilt" in text
    arches = re.search(r"^ExclusiveArch:\s*(.+)$", text, re.M)
    assert arches, "the RPM spec has no ExclusiveArch"
    assert set(arches.group(1).split()) == set(_build_module().PREBUILT_LINUX)


def test_deb_requires_the_widget_and_builds_only_where_an_archive_exists():
    rules = DEBIAN_RULES.read_text(encoding="utf-8")
    assert "-Dgtkghostty=enabled" in rules, "debian/rules must build gtkghostty unconditionally"
    assert "build.py --prebuilt" in rules
    arches = re.search(r"^Architecture:\s*(.+)$", DEBIAN_CONTROL.read_text(encoding="utf-8"), re.M)
    debian_names = {"x86_64": "amd64", "aarch64": "arm64"}
    expected = {debian_names[machine] for machine in _build_module().PREBUILT_LINUX}
    assert set(arches.group(1).split()) == expected
