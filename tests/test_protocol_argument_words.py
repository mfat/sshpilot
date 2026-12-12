"""Plugin fields that become command-line words cannot add options."""

import pytest

from sshpilot.plugins.builtin._session_failure import BuiltinProtocolError
from sshpilot.plugins.builtin._shell import require_argument_word


@pytest.mark.parametrize("value", ["-c", "--server=https://x", "a b", "x\n-y", ""])
def test_option_looking_values_are_refused(value):
    # ANT-2026-AWOZ0IDA: a pod "-c" made the command kubectl options.
    with pytest.raises(BuiltinProtocolError):
        require_argument_word(value, "pod")


def test_serial_device_and_baud_are_plain():
    # ANT-2026-1AP8D4HY: screen reads ",exec ..." in its arguments.
    assert require_argument_word("/dev/ttyUSB0", "device", pattern=r"/[^,]+") == "/dev/ttyUSB0"
    for bad in ("/dev/ttyUSB0,exec sh", "ttyUSB0"):
        with pytest.raises(BuiltinProtocolError):
            require_argument_word(bad, "device", pattern=r"/[^,]+")
    with pytest.raises(BuiltinProtocolError):
        require_argument_word("9600,exec x", "baud", pattern=r"[0-9]{1,8}")
    assert require_argument_word("web-1", "container") == "web-1"


def test_overlong_command_field_is_refused_before_parsing():
    # ANT-2026-TARFQGGR: one multi-megabyte word kept a daemon command worker
    # busy for minutes inside shlex.
    import time

    from sshpilot.plugins.builtin._shell import command_split_diagnostic, split_command

    value = "a" * 2_000_000
    started = time.process_time()
    assert command_split_diagnostic(value)
    with pytest.raises(Exception):
        split_command(value, "extra_rdp_args")
    assert time.process_time() - started < 1
    assert split_command("/cert:ignore +clipboard", "extra_rdp_args") == ["/cert:ignore", "+clipboard"]
