#!/usr/bin/env python3
"""For the integration job on Linux: that the security tests are there and really ran.

    ci_complete.py --before           every tool those tests use is installed, the
                                      user they run as is known, and every test
                                      below is collected
    ci_complete.py --after JUNIT_XML  the run that wrote JUNIT_XML ran them all;
                                      none skipped, none failed

A test skips where a tool is missing or sshd cannot start: fine on a
developer's machine, not in the job that is the gate for logging in. pytest
reports a run with skips as a success, so the job asks this file as well.

A test added to one of the files below must be listed here too, either in
TESTS or, with the reason, in NOT_ON_LINUX; --before fails until it is.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ElementTree

TOOLS = ["dbus-daemon", "docker", "ssh", "ssh-add", "ssh-agent", "ssh-keygen", "ssh-keyscan", "sshd", "sshpass"]

_LISTED = {
    "tests/daemon/test_auth_order_real_login.py": [
        "test_with_nothing_set_the_key_logs_in_and_no_password_is_asked",
        "test_password_moved_to_the_top_is_attempted_first",
        "test_a_method_unchecked_here_is_never_attempted",
        "test_reset_gives_the_order_back_to_openssh",
        "test_an_earlier_block_wins_exactly_as_the_editor_warns",
        "test_a_method_switched_off_here_is_not_attempted_though_listed",
    ],
    "tests/daemon/test_interaction_broker.py": [
        "test_frozen_build_askpass_helper_round_trips_a_real_secret",
        "test_askpass_helper_disconnect_cancels_pending_interaction",
    ],
    "tests/daemon/test_interaction_openssh.py": [
        "test_encrypted_key_and_unknown_host_use_typed_interactions",
        "test_stored_passphrase_autofills_without_pythonpath",
        "test_accept_persists_known_hosts_according_to_openssh",
        "test_accept_allows_openssh_to_persist_user_known_hosts",
    ],
    "tests/daemon/test_password_auth_container.py": [
        "test_password_auth_wrong_then_correct_with_isolated_sshd",
        "test_password_auth_reconnect_uses_stored_secret_only_after_success",
    ],
    "tests/integration/test_background_probe_secrets.py": [
        "test_samples_over_an_open_connection_never_ask_the_password_manager",
        "test_a_background_login_does_not_open_the_password_manager",
        "test_a_background_login_still_uses_a_store_that_never_prompts",
    ],
    "tests/integration/test_ssh_readiness_openssh.py": [
        "test_direct_plain_key_login_is_authenticated",
        "test_unreachable_target_is_trusted_failure",
        "test_control_master_client_reports_mux_session",
    ],
    "tests/integration/test_stored_secret_autofill.py": [
        "test_saved_password_logs_in_without_a_prompt",
        "test_saved_passphrase_unlocks_the_key_without_a_prompt",
        "test_without_saved_secrets_the_user_is_asked",
        "test_server_prompt_reaches_the_broker_verbatim_and_runs_nothing",
    ],
    "tests/test_certificate_key_matching.py": [
        "test_live_sshd_matches_nonstandard_cert_to_key",
    ],
    "tests/test_combined_auth.py": [
        "TestCombinedAuthConnection::test_both_stored_succeeds_combined_auth",
        "TestCombinedAuthConnection::test_both_stored_wrong_password_fails_combined_auth",
        "TestCombinedAuthConnection::test_only_passphrase_fails_no_password",
        "TestCombinedAuthConnection::test_only_password_fails_encrypted_key_unusable",
        "TestCombinedAuthConnection::test_neither_stored_fails",
        "TestCombinedAuthConnection::test_pubkey_only_host_ignores_wrong_saved_password",
        "TestCombinedAuthConnection::test_password_only_host_succeeds_with_saved_password",
        "TestCombinedAuthConnection::test_publickey_then_keyboard_interactive_password_succeeds",
        "TestCombinedAuthConnection::test_publickey_then_keyboard_interactive_otp_is_not_answered_by_saved_password",
        "TestCombinedAuthConnection::test_unencrypted_key_with_password_succeeds",
        "TestCombinedAuthConnection::test_both_secrets_supplied_together_succeeds",
    ],
}
FILES = sorted(_LISTED)
TESTS = {f"{path}::{name}" for path, names in _LISTED.items() for name in names}

# Integration tests in FILES that cannot run in the Linux job, and why.
NOT_ON_LINUX = {
    "tests/daemon/test_interaction_broker.py::test_windows_askpass_launcher_is_readable_by_its_owner":
        "checks Windows file permissions; the Windows job runs it",
}


def username() -> str:
    """The login name the tests will find, as they look for it."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from tests.daemon.integration_environment import current_username

    return current_username()


def collected() -> list[str]:
    """The integration tests pytest finds in FILES."""
    listing = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-o", "addopts=", "-p", "no:cacheprovider",
         "-m", "integration", *FILES],
        capture_output=True, text=True, check=False,
    )
    if listing.returncode != 0:
        raise SystemExit(f"::error::pytest could not collect the security tests:\n{listing.stdout}{listing.stderr}")
    return [line.strip() for line in listing.stdout.splitlines() if "::" in line]


def problems_before(found: list[str], has_tool, user: str) -> list[str]:
    problems = [f"tool not installed: {tool}" for tool in TOOLS if not has_tool(tool)]
    if not user:
        problems.append("the user the tests run as has no login name")
    problems += [f"test not collected: {name}" for name in sorted(TESTS - set(found))]
    problems += [f"test not listed in {os.path.basename(__file__)}: {name}"
                 for name in sorted(set(found) - TESTS - set(NOT_ON_LINUX))]
    return problems


def junit_id(test: str) -> str:
    """How a JUnit report names a test: "tests.a.test_b.Class::test_c"."""
    path, *classes, name = test.split("::")
    return ".".join([path.removesuffix(".py").replace("/", "."), *classes]) + "::" + name


def results_of(report: ElementTree.Element) -> dict[str, str]:
    """Each test in a JUnit report and how it ended: OK, or what went wrong."""
    results: dict[str, str] = {}
    for case in report.iter("testcase"):
        key = f"{case.get('classname')}::{case.get('name')}"
        # A test that passed and then broke while cleaning up is reported twice.
        for outcome in case:
            if outcome.tag in ("skipped", "failure", "error"):
                results[key] = f"{outcome.tag}: {outcome.get('message') or ''}".strip()
        results.setdefault(key, "OK")
    return results


def problems_after(results: dict[str, str]) -> list[str]:
    problems = []
    for test in sorted(TESTS):
        result = results.get(junit_id(test))
        if result is None:
            problems.append(f"test did not run: {test}")
        elif result != "OK":
            problems.append(f"test {test}: {result}")
    return problems


def main() -> int:
    arguments = sys.argv[1:]
    if arguments == ["--before"]:
        problems = problems_before(collected(), shutil.which, username())
    elif len(arguments) == 2 and arguments[0] == "--after":
        try:
            report = ElementTree.parse(arguments[1]).getroot()
        except (OSError, ElementTree.ParseError) as error:
            print(f"::error::no test results to check: {error}")
            return 1
        problems = problems_after(results_of(report))
    else:
        print(__doc__)
        return 2
    for problem in problems:
        print(f"::error::{problem}")
    if not problems:
        print(f"{len(TESTS)} security tests: {'all there' if arguments[0] == '--before' else 'all ran and passed'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
