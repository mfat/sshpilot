"""SynchronizedFeed: a widget is given a synchronized redraw in one piece."""

from sshpilot.terminal_model_common import SynchronizedFeed

ON, OFF = b"\x1b[?2026h", b"\x1b[?2026l"


def _feed():
    now = [0.0]
    return SynchronizedFeed(lambda: now[0]), now


def test_ordinary_output_passes_at_once():
    feed, _now = _feed()
    assert feed.filter(b"abc\x1b[") == b"abc\x1b["
    assert feed.filter(b"31mred") == b"31mred"
    assert not feed.holding


def test_a_redraw_arrives_whole():
    feed, _now = _feed()
    assert feed.filter(b"before" + ON + b"half") == b"before"
    assert feed.holding
    assert feed.filter(b" and half") == b""
    assert feed.filter(b"!" + OFF + b"after") == ON + b"half and half!" + OFF + b"after"
    assert not feed.holding


def test_every_split_gives_the_same_bytes_and_never_half_a_redraw():
    stream = b"a" + ON + b"one" + OFF + b"b" + ON + b"two" + OFF + b"c"
    for size in range(1, len(stream) + 1):
        feed, _now = _feed()
        pieces = [feed.filter(stream[i:i + size]) for i in range(0, len(stream), size)]
        assert b"".join(pieces) == stream
        assert not feed.holding
        for word in (b"one", b"two"):
            assert sum(word in piece for piece in pieces) == 1, size


def test_the_next_redraw_can_begin_in_the_same_output():
    feed, _now = _feed()
    assert feed.filter(ON + b"one" + OFF + ON + b"two") == ON + b"one" + OFF
    assert feed.holding
    assert feed.release() == ON + b"two"


def test_a_redraw_left_open_is_shown_after_the_timeout():
    feed, now = _feed()
    assert feed.filter(ON + b"x") == b""
    now[0] = SynchronizedFeed.TIMEOUT
    assert feed.remaining() == 0
    assert feed.filter(b"y") == ON + b"xy"
    assert not feed.holding


def test_a_huge_redraw_is_not_kept(monkeypatch):
    monkeypatch.setattr(SynchronizedFeed, "LIMIT", 10)
    feed, _now = _feed()
    assert feed.filter(ON + b"0123456789") == ON + b"0123456789"
    assert not feed.holding
