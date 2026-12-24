"""Text a server or an imported file controls is parsed in linear time."""

import time

import pytest


def _fast(fn, *args):
    started = time.process_time()
    result = fn(*args)
    assert time.process_time() - started < 1.0
    return result


def test_terminal_permission_denied_check():
    # ANT-2026-9LSOV8QG
    from sshpilot.core.ssh_diagnostics import _is_terminal_permission_denied

    assert not _fast(_is_terminal_permission_denied, "@" * 200_000 + ":")
    assert _is_terminal_permission_denied("alice@h: permission denied (publickey).")


def test_include_line():
    # ANT-2026-S44TMD0S
    from sshpilot.core.ssh_config_forward_strip import _INCLUDE_RE

    match = _fast(_INCLUDE_RE.match, "Include x" + " " * 200_000 + "y")
    assert match.group(4).endswith("y")


def test_asbru_name_and_forwards():
    # ANT-2026-S4ZDYUEY
    from sshpilot.core.import_export import asbru

    assert _fast(asbru._clean_display_name, "web" + " " * 200_000 + "x").endswith("x")
    assert asbru._clean_display_name("web - copy") == "web"
    _fast(lambda: list(asbru.parse_forwards_from_options("-L [" * 100_000)))


@pytest.mark.parametrize("text", [
    "-----BEGIN RSA PRIVATE KEY-----" * 20_000,
    "SSHPILOT_" + "TOKEN" * 40_000,
])
def test_log_sanitizer(text):
    # ANT-2026-4NP0CQL4
    from sshpilot.logging_support import sanitize_log_text

    _fast(sanitize_log_text, text)


def test_log_sanitizer_still_redacts():
    from sshpilot.logging_support import sanitize_log_text

    key = "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----"
    assert "abc" not in sanitize_log_text(f"x {key} y")
    assert "abc" not in sanitize_log_text("-----BEGIN OPENSSH PRIVATE KEY-----\nabc")
    assert "s3cret" not in sanitize_log_text("SSHPILOT_ASKPASS_TOKEN=s3cret")
    assert sanitize_log_text("SSHPILOT_DEBUG=1") == "SSHPILOT_DEBUG=1"
