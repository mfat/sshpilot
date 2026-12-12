"""A host's probe answer cannot make the Host Info parser slow."""

import time

from sshpilot.core.host_info.parser import parse_host_info, parse_who


def test_who_line_of_open_parentheses_is_linear():
    # ANT-2026-9Y0TPD5U
    started = time.process_time()
    parse_who("alice pts/0 " + "(" * 200_000 + "\n")
    assert time.process_time() - started < 1
    (session,) = parse_who("alice pts/0 2026-12-11 10:00 (10.0.0.5)\n")
    assert session.origin == "10.0.0.5" and session.since == "2026-12-11 10:00"


def test_one_long_string_is_not_attached_to_every_row_unbounded():
    # ANT-2026-BVJ9IS6D: mount options x df rows.
    df = "\n".join(f"/dev/sd{i} 100 50 50 50% /" for i in range(5000))
    raw = ("===OSTYPE===\nLinux\n===DF===\nFilesystem 1K-blocks Used Available Use% Mounted\n"
           + df + "\n===MOUNTS===\n/dev/sda / ext4 " + "o," * 400_000 + "rw 0 0\n")
    started = time.process_time()
    snapshot = parse_host_info(raw)
    assert time.process_time() - started < 3
    assert len(snapshot.filesystems) <= 256
    assert all(len(fs.options) <= 2048 for fs in snapshot.filesystems)
