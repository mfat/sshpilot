"""Validate the tagged version and bound CI reuse to a single release edit."""

import argparse
import re
import subprocess
import xml.etree.ElementTree as ET

INIT = "src/sshpilot/__init__.py"
SPEC = "packaging/fedora/rpm.spec"
XML = "data/io.github.mfat.sshpilot.metainfo.xml.in"
MAN = ("data/sshpilot.1", "data/sshpilot-agent.1")
FILES = {INIT, SPEC, XML, *MAN, "meson.build", "debian/changelog", "README.md"}


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def read(revision, name):
    return subprocess.check_output(["git", "show", f"{revision}:{name}"]).decode()


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def check(version, base=None):
    require(re.fullmatch(r"\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?", version), "Invalid version")
    files = {name: read("HEAD", name) for name in FILES}
    markers = {
        INIT: '__version__ = "{}"',
        "meson.build": "  version: '{}',",
        SPEC: "Version:        %{{?version}}%{{!?version:{}}}",
    }
    for name, marker in markers.items():
        require(marker.format(version) in files[name], f"Wrong version in {name}")
    require(files["debian/changelog"].startswith(f"sshpilot ({version}-1) "), "Wrong Debian version")
    release = ET.fromstring(files[XML]).find("releases/release")
    require(release is not None and release.get("version") == version, "Wrong AppStream version")
    for name in MAN:
        require(f'"sshpilot {version}"' in files[name].splitlines()[0], f"Wrong version in {name}")
    require(f"/releases/download/v{version}/" in files["README.md"], "Wrong README links")
    if base is None:
        return

    require(git("show", "-s", "--format=%P", "HEAD") == base, "Expected one bump on tested SHA")
    changed = set(git("diff", "--name-only", "--no-renames", base, "HEAD").splitlines())
    require(changed == FILES, f"Unexpected release paths: {changed ^ FILES}")
    require(not git("diff", "--summary", base, "HEAD"), "File type or mode changed")

    def previous(name):
        return read(base, name)

    old = re.search(r'^__version__ = "([^"]+)"$', previous(INIT), re.M).group(1)
    require(old != version, "Version did not change")
    for name in (INIT, "meson.build", SPEC):
        before, after = previous(name), files[name]
        if name == SPEC:
            before, history = before.split("%changelog\n", 1)
            after, entries = after.split("%changelog\n", 1)
            require(entries.endswith(history) and entries.splitlines()[0].endswith(f" - {version}-1"),
                    "Unexpected RPM changelog")
        expected = before.replace(markers[name].format(old), markers[name].format(version), 1)
        require(after == expected, f"Non-version change in {name}")
    require(files["debian/changelog"].endswith(previous("debian/changelog")), "Debian history changed")
    require(files["README.md"] == previous("README.md").replace(old, version), "README changed")
    for name in MAN:
        require(files[name].split("\n", 1)[1] == previous(name).split("\n", 1)[1], f"{name} changed")
    start = files[XML].index('    <release version=')
    end = files[XML].index("    </release>\n", start) + len("    </release>\n")
    require(files[XML][:start] + files[XML][end:] == previous(XML), "AppStream history changed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("--base", help="Tested commit before an automated version bump")
    args = parser.parse_args()
    check(args.version, args.base)
