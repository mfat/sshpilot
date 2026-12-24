"""The shell's folder and commands, read from terminal output."""

import types

import pytest

from sshpilot.terminal_shell_reports import (
    FINISHED,
    FOLDER,
    PROMPT,
    STARTED,
    TITLE,
    ShellReportScanner,
    ShellTracker,
    events_from_termprops,
)

STREAM = (
    b"\x1b]0;me@web: ~/src\x07\x1b]7;file://web/srv/a%20b\x1b\\\x1b]133;A\x1b\\$ make\r\n"
    b"\x1b]133;C;cmdline=make\x07out\x1b]52;c;QUJD\x07put\x1b]133;D;2\x07"
    b"\x1b]133;A;k=s\x07\x1b]133;D\x07"
    b"\x1b]666;vte.shell.preexec!\x1b\\\x1b]666;vte.shell.postexec=3\x1b\\"
    b"\x1b]666;vte.shell.precmd!\x1b\\"
)
EVENTS = [
    (TITLE, "me@web: ~/src"), (FOLDER, "file://web/srv/a%20b"), (PROMPT, None),
    (STARTED, None), (FINISHED, 2), (FINISHED, None),
    (STARTED, None), (FINISHED, 3), (PROMPT, None),
]


@pytest.mark.parametrize("size", [1, 2, 3, 7, len(STREAM)])
def test_reports_are_found_however_the_output_is_split(size):
    scanner = ShellReportScanner()
    found = []
    for i in range(0, len(STREAM), size):
        found += scanner.feed(STREAM[i:i + size])
    assert found == EVENTS


def test_cancelled_and_endless_sequences_are_dropped():
    scanner = ShellReportScanner()
    assert scanner.feed(b"\x1b]7;file://web/x\x18") == []
    assert scanner.feed(b"\x1b]7;file://web/x\x1b[0m\x07") == []
    for _ in range(40):
        assert scanner.feed(b"\x1b]7;" + b"x" * 1000 if _ == 0 else b"x" * 1000) == []
    assert scanner._tail == b""
    assert scanner.feed(b"\x1b]7;file://web/y\x07") == [(FOLDER, "file://web/y")]


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


def test_folder_of_another_host_is_not_this_servers(clock):
    shell = ShellTracker(clock)
    shell.note_folder_uri("file://web.example.com/srv/app")
    shell.note_folder_uri("file://db/var/lib")
    assert shell.folder is None
    shell.note_folder_uri("file://WEB/srv/app")
    assert shell.folder == "/srv/app"


def test_titles_name_the_host_too(clock):
    shell = ShellTracker(clock)
    shell.note_title("me@web: /srv", "/srv")
    clock.now += 60
    # The second server reports its folder; the first only ever set titles.
    shell.note_folder_uri("file://db/var/lib")
    assert shell.folder is None
    shell.note_title("me@web: /srv", "/srv")
    assert shell.folder == "/srv"

    shell = ShellTracker(clock)
    shell.note_folder_uri("file://web/srv")
    clock.now += 60
    shell.note_title("me@db: /var", "/var")
    assert shell.folder is None
    shell.note_folder_uri("file://web/srv")
    assert shell.folder == "/srv"


def test_a_nickname_in_the_title_is_not_another_host(clock):
    shell = ShellTracker(clock)
    for _ in range(3):
        shell.note_title("me@production: /srv", "/srv")
        shell.note_folder_uri("file://ip-10-0-0-5/srv")
        assert shell.folder == "/srv"
        clock.now += 60


@pytest.mark.parametrize("uri", ["file:///srv", "file://localhost/srv"])
def test_a_folder_without_a_host_is_taken_as_it_is(uri):
    shell = ShellTracker()
    shell.note_folder_uri(uri)
    assert shell.folder == "/srv"


@pytest.mark.parametrize("uri", ["", "http://web/srv", "file://web", "file://[bad/x"])
def test_other_uris_are_ignored(uri):
    shell = ShellTracker()
    shell.note_folder_uri(uri)
    assert shell.folder is None


def test_command_state_and_duration(clock):
    shell = ShellTracker(clock)
    assert shell.note_command_event(FINISHED, 0) is None  # nothing had started
    shell.note_command_event(PROMPT)
    shell.note_command_event(STARTED)
    assert shell.command_running and shell.saw_prompt
    clock.now += 12
    done = shell.note_command_event(FINISHED, 1)
    assert (done.seconds, done.failed, shell.command_running) == (12, True, False)
    # An ssh whose remote shell shows a prompt: not running, and not announced.
    shell.note_command_event(STARTED)
    assert shell.note_command_event(PROMPT) is None
    assert not shell.command_running


@pytest.mark.parametrize("running, event, kinds", [
    (False, {"preexec": True, "postexec": 0, "precmd": True}, [STARTED, FINISHED, PROMPT]),
    (True, {"preexec": True, "postexec": 0, "precmd": True}, [FINISHED, PROMPT, STARTED]),
    (True, {"postexec": 0}, [FINISHED]),
    (False, {"title": "x"}, []),
])
def test_merged_emulator_events_get_their_order_back(running, event, kinds):
    assert [kind for kind, _value in events_from_termprops(event, running)] == kinds


def test_replayed_output_announces_nothing(clock):
    from sshpilot.terminal import TerminalWidget

    told = []
    widget = types.SimpleNamespace(
        _shell=ShellTracker(clock), _shell_scanner=ShellReportScanner(),
        get_root=lambda: types.SimpleNamespace(
            notify_command_finished=lambda _t, done: told.append(done.exit_code)),
    )
    widget._note_command_event = types.MethodType(TerminalWidget._note_command_event, widget)
    for replay in (True, False):
        TerminalWidget.scan_shell_reports(
            widget, b"\x1b]133;C\x07\x1b]133;D;5\x07", replay=replay)
    assert told == [5]
