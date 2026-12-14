"""#1462: the SSH config sshPilot writes must be private on Windows.

OpenSSH for Windows refuses ``~/.ssh/config`` ("Bad owner or permissions")
when another account may write it. A new file inherits the folder's ACL, so
the writers make the temporary file private before it takes the config's
name.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from sshpilot import backup_archive
from sshpilot.core.connections import ssh_config_store
from sshpilot.platform.windows import acl


def test_config_save_makes_the_new_file_private_before_the_rename(monkeypatch, tmp_path):
    target = tmp_path / "config"
    target.write_text("Host old\n", encoding="utf-8")
    seen = []

    def record(path):
        # Called on the temporary file, while the config still has its old text.
        seen.append((str(path), target.read_text(encoding="utf-8")))
        return True

    monkeypatch.setattr(ssh_config_store, "restrict_to_current_user", record)
    ssh_config_store._atomic_write_text(target, "Host new\n")

    assert target.read_text(encoding="utf-8") == "Host new\n"
    assert len(seen) == 1
    temporary, text_then = seen[0]
    assert temporary != str(target)
    assert temporary.startswith(str(tmp_path))
    assert text_then == "Host old\n"


def test_backup_restore_makes_private_files_private(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(acl, "restrict_to_current_user", lambda path: seen.append(path) or True)
    target = tmp_path / "config"
    backup_archive._atomic_write_bytes(str(target), b"Host a\n", 0o600)
    assert len(seen) == 1 and seen[0] != str(target)
    backup_archive._atomic_write_bytes(str(tmp_path / "shared"), b"x", 0o644)
    assert len(seen) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")
def test_config_in_a_shared_folder_is_written_private(tmp_path):
    folder = tmp_path / "ssh"
    folder.mkdir()
    acl.drop_owner_rights(folder)
    # Users may modify everything in the folder: the case OpenSSH refuses.
    subprocess.run(
        ["icacls", str(folder), "/grant", "*S-1-5-32-545:(OI)(CI)(M)"],
        check=True, capture_output=True,
    )
    target = folder / "config"
    ssh_config_store._atomic_write_text(target, "Host probe\n")

    # Windows PowerShell started from PowerShell 7 (CI's ``shell: pwsh``)
    # inherits its PSModulePath and cannot load Get-Acl ("module could not
    # be loaded"); without the variable it uses its own module folders.
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    probe = subprocess.run(
        ["powershell", "-NoProfile", "-Command", f"(Get-Acl -LiteralPath '{target}').Sddl"],
        capture_output=True, text=True, env=env,
    )
    assert probe.returncode == 0, probe.stderr
    sddl = probe.stdout
    dacl = sddl.split("D:", 1)[1]
    assert ";BU)" not in dacl  # BUILTIN\Users
    assert ";OW)" not in dacl  # OWNER RIGHTS
    assert dacl.startswith("P")  # nothing inherited from the folder
