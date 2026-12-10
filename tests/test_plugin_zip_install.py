"""Installing a plugin from a ZIP file: one read, bounded unpacking."""

import io
import zipfile

from sshpilot import preferences as prefs


class _Window:
    _install_plugin_from_zip = prefs.PreferencesWindow._install_plugin_from_zip

    def __init__(self):
        self.alerts = []
        self.installed = []

    def _alert(self, title, body):
        self.alerts.append(body)

    def _install_plugin_from_dir(self, tmp, **kwargs):
        self.installed.append((tmp, kwargs["sha256"]))


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_the_hashed_bytes_are_the_extracted_bytes(tmp_path, monkeypatch):
    # ANT-2026-2AO7WTGM: the path was hashed, then re-read for extraction.
    import hashlib

    path = tmp_path / "plugin.zip"
    good = _zip({"plugin.json": b"{}"})
    path.write_bytes(good)
    real_open = open
    reads = []

    def counting_open(file, mode="r", *args, **kwargs):
        if str(file) == str(path):
            reads.append(mode)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)
    window = _Window()
    window._install_plugin_from_zip(path)
    assert reads == ["rb"]
    assert window.installed[0][1] == hashlib.sha256(good).hexdigest()


def test_an_archive_expanding_beyond_any_plugin_is_refused(tmp_path, monkeypatch):
    # ANT-2026-1V1U2X99: unpacked, without limit, before the trust prompt.
    monkeypatch.setattr(prefs, "_PLUGIN_UNPACKED_MAX_BYTES", 1000)
    path = tmp_path / "bomb.zip"
    path.write_bytes(_zip({"big": b"\0" * 5000}))
    window = _Window()
    window._install_plugin_from_zip(path)
    assert window.installed == []
    assert window.alerts
