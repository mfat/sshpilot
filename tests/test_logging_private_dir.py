"""Log folders are owner-only."""

import os
import stat


def test_log_directory_is_owner_only(tmp_path):
    # ANT-2026-ZXL6U8GE: debug logs (knock sequences) were in a 0755 folder.
    from sshpilot.logging_support import _private_log_directory

    if os.name == "nt":
        return
    existing = tmp_path / "logs"
    existing.mkdir(mode=0o755)
    _private_log_directory(existing)
    assert stat.S_IMODE(existing.stat().st_mode) == 0o700
