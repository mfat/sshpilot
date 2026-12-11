"""Unit tests for the plugin-install integrity helpers (SHA-256 verification)."""

import hashlib
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

try:
    from sshpilot.preferences import PreferencesWindow as P
except Exception:  # pragma: no cover - GTK import issues in some environments
    P = None

pytestmark = pytest.mark.skipif(P is None, reason="preferences module unimportable")


def test_sha256_file_matches_hashlib(tmp_path):
    f = tmp_path / "pkg.zip"
    f.write_bytes(b"sshpilot plugin payload")
    assert P._sha256_file(str(f)) == hashlib.sha256(b"sshpilot plugin payload").hexdigest()


def test_verify_sha256_none_when_no_expected(tmp_path):
    f = tmp_path / "pkg.zip"
    f.write_bytes(b"x")
    assert P._verify_sha256(str(f), None) is None
    assert P._verify_sha256(str(f), "   ") is None


def test_verify_sha256_match_is_case_and_space_insensitive(tmp_path):
    f = tmp_path / "pkg.zip"
    f.write_bytes(b"x")
    digest = hashlib.sha256(b"x").hexdigest()
    assert P._verify_sha256(str(f), "  " + digest.upper() + " ") is True
    assert P._verify_sha256(str(f), "deadbeef") is False


@pytest.mark.parametrize(
    "plugin_id",
    ["../../../../.config/autostart", "/tmp/abs", "a/b", ".", "..", "a\\b",
     "Upper", "sp ace", "-leading-dash", "_leading_underscore", 7],
)
def test_install_refuses_an_id_that_is_not_one_plain_name(tmp_path, monkeypatch, plugin_id):
    # ANT-2026-D3F5IX1W: the manifest id named the install directory, so a
    # path id copied the package (or replaced a folder) outside the plugin dir.
    import json
    from types import SimpleNamespace

    from sshpilot.preferences import PreferencesWindow

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "plugin.json").write_text(json.dumps({"id": plugin_id, "api_version": 1}))
    (src / "__init__.py").write_text("")
    alerts, consents = [], []
    stub = SimpleNamespace(
        _alert=lambda heading, body: alerts.append(heading),
        _plugin_consent=lambda **kw: consents.append(kw),
        _locate_manifest_dir=lambda path: path,
    )
    PreferencesWindow._install_plugin_from_dir(stub, src)
    assert alerts and consents == []


def test_install_accepts_a_conforming_id(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from sshpilot.plugins.api import API_VERSION
    from sshpilot.preferences import PreferencesWindow

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "plugin.json").write_text(json.dumps({"id": "handy-notes_2", "api_version": API_VERSION[0]}))
    (src / "__init__.py").write_text("")
    alerts, consents = [], []
    stub = SimpleNamespace(
        _alert=lambda heading, body: alerts.append((heading, body)),
        _plugin_consent=lambda **kw: consents.append(kw),
        _locate_manifest_dir=lambda path: path,
    )
    PreferencesWindow._install_plugin_from_dir(stub, src)
    assert alerts == [] and len(consents) == 1
