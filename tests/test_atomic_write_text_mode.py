"""atomic_write_text sets the mode on its own file, never by path."""

import os
import stat

from sshpilot import ssh_config_utils


def test_mode_is_set_before_the_rename(tmp_path, monkeypatch):
    # ANT-2026-K8IO6ZWY: chmod(path) after the rename followed whatever
    # another user had renamed into that name.
    target = tmp_path / "file.txt"
    target.write_text("old")
    os.chmod(target, 0o640)
    chmod_calls = []
    monkeypatch.setattr(ssh_config_utils.os, "chmod",
                        lambda *args, **kwargs: chmod_calls.append(args))
    ssh_config_utils.atomic_write_text(str(target), "new")
    assert target.read_text() == "new"
    if hasattr(os, "fchmod"):
        assert chmod_calls == []
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o640
