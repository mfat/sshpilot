"""cmd.exe cuts a multi-line askpass prompt; the helper recovers it.

The command line below is the one Win32-OpenSSH 10.0p2 gave cmd.exe for an
unknown host key, captured on Windows 10 (argv[1] seen by the helper was only
the first line).
"""

import sys

from sshpilot.core.interaction import PromptKind, classify_prompt
from sshpilot.daemon import askpass_helper
from sshpilot.daemon.interaction_broker import InteractionBroker

FIRST_LINE = "The authenticity of host '[157.90.5.37]:85 ([157.90.5.37]:85)' can't be established."
FULL_PROMPT = (
    FIRST_LINE
    + "\nED25519 key fingerprint is SHA256:eMc7VDUpf0fG6MOHgwFOJ5FdfGqFxGMwacs8TCtbIyU."
    + "\nThis key is not known by any other names."
    + "\nAre you sure you want to continue connecting (yes/no/[fingerprint])? "
)
CMD_LINE = (
    'C:\\Windows\\system32\\cmd.exe /c ""C:\\Users\\matt\\AppData\\Local\\Temp\\'
    'sshpilot-interaction-1-x\\askpass.cmd" "' + FULL_PROMPT + '""'
)


def test_cut_prompt_is_recovered_from_cmd_command_line() -> None:
    assert classify_prompt(FIRST_LINE) is None
    recovered = askpass_helper.prompt_from_command_line(CMD_LINE, FIRST_LINE)
    assert recovered == FULL_PROMPT
    assert classify_prompt(recovered) is PromptKind.HOST_KEY
    parsed = InteractionBroker._parse_host_key_askpass_prompt(
        recovered, hostname="157.90.5.37", port=85
    )
    assert parsed is not None
    assert parsed.hostname == "157.90.5.37"
    assert parsed.fingerprint == "SHA256:eMc7VDUpf0fG6MOHgwFOJ5FdfGqFxGMwacs8TCtbIyU"


def test_command_line_without_a_cut_is_not_used() -> None:
    # The helper's own command line (and the venv redirector's) repeats the
    # cut prompt with nothing after it.
    own = '"python.exe" -I "askpass_helper.py" "' + FIRST_LINE
    assert askpass_helper.prompt_from_command_line(own, FIRST_LINE) == ""
    single = "alice@example.test's password:"
    line = 'cmd.exe /c ""askpass.cmd" "' + single + '""'
    assert askpass_helper.prompt_from_command_line(line, single) == ""
    assert askpass_helper.prompt_from_command_line("unrelated", FIRST_LINE) == ""
    assert askpass_helper.prompt_from_command_line(CMD_LINE, "") == ""


def test_full_prompt_leaves_other_platforms_alone(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert askpass_helper._full_prompt(FIRST_LINE) == FIRST_LINE


def test_full_prompt_survives_a_failing_ancestor_walk(monkeypatch) -> None:
    def broken(*_args, **_kwargs):
        raise OSError("no access")
        yield  # pragma: no cover

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(askpass_helper, "_windows_ancestor_command_lines", broken)
    assert askpass_helper._full_prompt(FIRST_LINE) == FIRST_LINE
