"""The Flathub manifest ships one OpenSSH release, ssh-copy-id included (#1485)."""

import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = yaml.safe_load((ROOT / "flatpak" / "io.github.mfat.sshpilot.yaml").read_text())
MODULES = {m["name"]: m for m in MANIFEST["modules"] if isinstance(m, dict)}


def test_ssh_copy_id_comes_from_the_bundled_openssh():
    assert "ssh-copy-id" not in MODULES
    assert any(
        "contrib/ssh-copy-id /app/bin/ssh-copy-id" in command
        for command in MODULES["openssh"]["build-commands"]
    )


def test_the_build_checks_the_current_post_quantum_key_names():
    assert any(
        "ssh-mldsa44-ed25519,ssh-mldsa44-ed25519-cert" in command
        for command in MODULES["openssh"]["build-commands"]
    )


def test_the_diagnostic_build_has_each_module_once(tmp_path):
    """It reuses the manifest's OpenSSH instead of adding another."""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/flatpak-full-device.yml").read_text()
    )
    script = next(
        step["run"] for job in workflow["jobs"].values() for step in job["steps"]
        if step.get("name") == "Prepare standalone test manifest"
    )
    code = script.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    target = tmp_path / "flatpak" / "io.github.mfat.sshpilot.yaml"
    target.parent.mkdir()
    target.write_text((ROOT / "flatpak" / target.name).read_text())
    subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, check=True,
        env={**os.environ, "SOURCE_SHA": "a" * 40},
    )
    generated = yaml.safe_load(target.read_text())
    names = [m["name"] if isinstance(m, dict) else m for m in generated["modules"]]
    assert len(names) == len(set(names))
    assert {"libcbor", "libfido2", "openssh"} <= set(names)
    assert generated["modules"][-1]["sources"][0]["commit"] == "a" * 40
    assert "--filesystem=host" in generated["finish-args"]
