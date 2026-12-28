"""The Flathub manifest ships one OpenSSH release, ssh-copy-id included (#1485)."""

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


def test_the_diagnostic_build_uses_the_same_release():
    tag = MODULES["openssh"]["sources"][0]["tag"]
    workflow = (ROOT / ".github/workflows/flatpak-full-device.yml").read_text()
    assert workflow.count(f"tag: {tag}") == 2
