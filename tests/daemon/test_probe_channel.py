"""One login for repeated commands where OpenSSH cannot share a connection.

``/bin/sh`` stands in for ``ssh host /bin/sh``: the same pipes, no network.
"""

import os
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from sshpilot.api.errors import SshPilotError
from sshpilot.daemon.operation_runtime import OperationCancelled
from sshpilot.daemon.probe_channel import ProbeChannels

pytestmark = pytest.mark.skipif(os.name == "nt", reason="needs a local /bin/sh")


class _Host:
    """Opens local shells and keeps count, as a host would count logins."""

    def __init__(self, script=None):
        self.script = script
        self.opened = []

    def __call__(self):
        argv = ["/bin/sh"] if self.script is None else ["/bin/sh", "-c", self.script]
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0, start_new_session=True,
        )
        process._sshpilot_process_group = True
        self.opened.append(process)
        return process


@pytest.fixture
def channels():
    made = []

    def make(**options):
        made.append(ProbeChannels(**options))
        return made[-1]

    yield make
    for item in made:
        item.close_all(final=True)


def _run(pool, host, command, *, key="web", identity="web:22", timeout=20.0,
         limit=65536, background=True, cancel=None):
    return pool.run(
        key, identity, command,
        SimpleNamespace(timeout_seconds=timeout, output_limit_bytes=limit),
        cancel_event=cancel or threading.Event(),
        background=background, open_process=host,
    )


def _wait_for(condition):
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_many_commands_share_one_login(channels):
    pool, host = channels(), _Host()
    for number in range(5):
        assert _run(pool, host, f"/bin/sh -c 'echo {number}; exit 0'") == (
            0, f"{number}\n", "", False, False
        )
    assert _run(pool, host, "printf no-newline")[1] == "no-newline"
    assert _run(pool, host, "true")[:2] == (0, "")
    assert len(host.opened) == 1


def test_a_failing_command_reports_its_own_status_and_keeps_the_login(channels):
    pool, host = channels(), _Host()
    assert _run(pool, host, "/bin/sh -c 'echo partial; exit 7'")[:2] == (7, "partial\n")
    assert _run(pool, host, "echo ok")[:2] == (0, "ok\n")
    assert len(host.opened) == 1


def test_a_greeting_before_the_shell_is_not_part_of_the_answer(channels):
    pool, host = channels(), _Host("echo Welcome; exec /bin/sh")
    assert _run(pool, host, "echo data")[1] == "data\n"


def test_output_is_bounded_and_the_login_survives_it(channels):
    pool, host = channels(), _Host()
    code, out, _err, truncated, timed_out = _run(
        pool, host, "/bin/sh -c 'head -c 3000000 /dev/zero | tr \"\\\\0\" x'", limit=1000
    )
    assert (code, out, truncated, timed_out) == (0, "x" * 1000, True, False)
    assert _run(pool, host, "echo after")[1] == "after\n"
    assert len(host.opened) == 1


def test_a_login_that_fails_answers_as_ssh_does(channels):
    pool, host = channels(), _Host("echo 'Permission denied (publickey).' >&2; exit 255")
    code, out, err, _truncated, timed_out = _run(pool, host, "echo hi")
    assert (code, out, err, timed_out) == (
        255, "", "Permission denied (publickey).\n", False
    )
    # The caller decides when to try again; saving a password must not wait.
    _run(pool, host, "echo hi")
    assert len(host.opened) == 2


def test_a_host_that_keeps_hanging_up_is_not_logged_in_to_every_time(channels):
    pool, host = channels(), _Host("echo 'This account is for backups.'; exit 0")
    assert _run(pool, host, "echo hi")[:2] == (0, "This account is for backups.\n")
    for _ in range(3):
        with pytest.raises(SshPilotError):
            _run(pool, host, "echo hi")
    assert len(host.opened) == 1
    # Somebody pressed Refresh: that is always worth a login.
    _run(pool, host, "echo hi", background=False)
    assert len(host.opened) == 2


def test_a_login_that_ended_while_unused_is_replaced_at_once(channels):
    pool, host = channels(reopen_seconds=0.2), _Host()
    _run(pool, host, "true")
    host.opened[0].kill()
    host.opened[0].wait()
    time.sleep(0.3)
    assert _run(pool, host, "echo back")[:2] == (0, "back\n")
    assert len(host.opened) == 2


def test_a_command_is_never_sent_twice(channels, tmp_path):
    """Its answer was lost, but it may well have run: that is not a retry."""
    pool, host = channels(), _Host()
    _run(pool, host, "true")
    log = tmp_path / "log"
    code = _run(pool, host, f"echo once >> {log}; kill -9 $PPID; sleep 5")[0]
    assert code != 0
    assert log.read_text() == "once\n"
    assert len(host.opened) == 1


@pytest.mark.parametrize(
    "command, answer",
    [
        ("echo done # comment", (0, "done\n")),
        ("echo )", (2, "")),
        ("exit 4", (4, "")),
        ("echo \"$__sshpilot_command\"", (0, "\n")),
        ("cat", (0, "")),
        ("printf 'a\\n\\n'", (0, "a\n\n")),
    ],
)
def test_a_command_cannot_break_the_framing(channels, command, answer):
    pool, host = channels(), _Host()
    assert _run(pool, host, command, timeout=5)[:2] == answer
    assert _run(pool, host, "echo next", timeout=5)[:2] == (0, "next\n")
    assert len(host.opened) == 1


def test_a_command_does_not_change_what_the_next_one_sees(channels, tmp_path):
    pool, host = channels(), _Host()
    _run(pool, host, f"cd {tmp_path}; export SEEN=1; SET=1")
    assert _run(pool, host, "pwd")[1] != f"{tmp_path}\n"
    assert _run(pool, host, "echo [$SEEN$SET]")[1] == "[]\n"


def test_a_command_that_keeps_printing_still_times_out(channels):
    pool, host = channels(), _Host()
    started = time.monotonic()
    result = _run(pool, host, "while :; do echo tick; sleep 0.02; done", timeout=0.3)
    assert result[4] is True
    assert time.monotonic() - started < 3


def test_an_edited_connection_gets_a_new_login(channels):
    pool, host = channels(), _Host()
    _run(pool, host, "true", identity="web:22")
    _run(pool, host, "true", identity="web:2222")
    assert len(host.opened) == 2
    assert host.opened[0].poll() is not None


def test_connections_do_not_share_a_login(channels):
    pool, host = channels(), _Host()
    _run(pool, host, "true", key="web")
    _run(pool, host, "true", key="db")
    assert len(host.opened) == 2


def test_a_stuck_command_times_out_and_ends_the_login(channels):
    pool, host = channels(), _Host()
    _run(pool, host, "true")
    assert _run(pool, host, "sleep 600", timeout=0.2)[4] is True
    assert host.opened[0].poll() is not None


def _run_until_cancelled(pool, host, command, when):
    cancel, raised = threading.Event(), []

    def work():
        try:
            _run(pool, host, command, cancel=cancel)
        except OperationCancelled as error:
            raised.append(error)

    thread = threading.Thread(target=work)
    thread.start()
    _wait_for(when)
    cancel.set()
    thread.join(20)
    assert raised and not thread.is_alive()


def test_cancelling_a_command_ends_the_login_and_the_command(channels, tmp_path):
    pool, host = channels(), _Host()
    _run(pool, host, "true")
    started, done = tmp_path / "started", tmp_path / "done"
    _run_until_cancelled(
        pool, host, f"touch {started}; sleep 1; touch {done}", started.exists
    )
    assert host.opened[0].poll() is not None
    # Nothing queues behind the cancelled command.
    assert _run(pool, host, "echo fresh")[:2] == (0, "fresh\n")
    time.sleep(1.5)
    assert not done.exists()


def test_cancelling_while_logging_in_stops_the_login(channels):
    pool, host = channels(), _Host("sleep 600")
    _run_until_cancelled(pool, host, "echo hi", lambda: host.opened)
    _wait_for(lambda: host.opened[0].poll() is not None)


def test_an_unused_login_is_closed(channels):
    pool, host = channels(idle_seconds=0.1), _Host()
    _run(pool, host, "true")
    _wait_for(lambda: host.opened[0].poll() is not None)
    # Closed by us, not dropped by the host: nothing to wait for.
    assert _run(pool, host, "echo again")[1] == "again\n"


def test_shutdown_ends_every_login_and_opens_no_more(channels):
    pool, host = channels(), _Host()
    _run(pool, host, "true", key="web")
    _run(pool, host, "true", key="db")
    pool.close_all(final=True)
    assert all(process.poll() is not None for process in host.opened)
    with pytest.raises(OperationCancelled):
        _run(pool, host, "true", key="web")
    assert len(host.opened) == 2


def test_after_a_configuration_change_the_next_command_logs_in_again(channels):
    pool, host = channels(), _Host()
    _run(pool, host, "true")
    pool.close_all()
    assert _run(pool, host, "echo new")[1] == "new\n"
    assert len(host.opened) == 2


def test_the_remote_shell_ends_with_the_connection(channels):
    """Nothing is left on the host when ssh dies without a goodbye."""
    pool, host = channels(), _Host()
    _run(pool, host, "true")
    host.opened[0].stdin.close()
    _wait_for(lambda: host.opened[0].poll() is not None)
