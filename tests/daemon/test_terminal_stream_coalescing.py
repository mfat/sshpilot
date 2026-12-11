"""Many tiny PTY reads do not become many replay chunks."""

from sshpilot.daemon.terminal_stream import TerminalReplayBuffer


def test_byte_at_a_time_output_is_kept_in_few_chunks():
    # ANT-2026-ZZLF11VV: two million one-byte chunks fitted the byte limit.
    buffer = TerminalReplayBuffer(max_bytes=2 * 1024 * 1024)
    for _ in range(200_000):
        buffer.append(b"x")
    assert len(buffer._chunks) <= 200_000 // 4096 + 2
    replay = buffer.replay(0, 10_000_000)
    assert b"".join(chunk for _seq, chunk in replay.chunks) == b"x" * 200_000
