"""The checker that keeps the integration job from passing with security
tests skipped (tests/ci_complete.py), and that the job really asks it."""
from __future__ import annotations

import xml.etree.ElementTree as ElementTree
from pathlib import Path

from tests import ci_complete

REPO = Path(__file__).resolve().parent.parent
AUTH_ORDER = "tests/daemon/test_auth_order_real_login.py::test_password_moved_to_the_top_is_attempted_first"
IN_A_CLASS = "tests/test_combined_auth.py::TestCombinedAuthConnection::test_neither_stored_fails"


def _report(changed: dict[str, str] | None = None, left_out: tuple[str, ...] = ()) -> ElementTree.Element:
    """A JUnit report where every listed test passed, but for `changed`
    (test -> the XML pytest writes inside its case) and `left_out`."""
    cases = []
    for test in sorted(ci_complete.TESTS - set(left_out)):
        classname, name = ci_complete.junit_id(test).split("::")
        inner = (changed or {}).get(test, "")
        cases.append(f'<testcase classname="{classname}" name="{name}" time="1">{inner}</testcase>')
    return ElementTree.fromstring(f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>")


def _after(**kwargs) -> list[str]:
    return ci_complete.problems_after(ci_complete.results_of(_report(**kwargs)))


def test_a_run_where_every_listed_test_passed_is_complete():
    assert _after() == []


def test_a_skipped_security_test_is_a_problem():
    skipped = '<skipped type="pytest.skip" message="the current user is not known">x</skipped>'
    assert _after(changed={AUTH_ORDER: skipped}) == [
        f"test {AUTH_ORDER}: skipped: the current user is not known"
    ]


def test_a_failed_security_test_is_a_problem():
    assert _after(changed={IN_A_CLASS: '<failure message="assert 1 == 2">x</failure>'}) == [
        f"test {IN_A_CLASS}: failure: assert 1 == 2"
    ]


def test_a_security_test_that_did_not_run_is_a_problem():
    assert _after(left_out=(AUTH_ORDER,)) == [f"test did not run: {AUTH_ORDER}"]


def test_a_test_that_passed_and_then_broke_cleaning_up_is_a_problem():
    report = _report()
    classname, name = ci_complete.junit_id(AUTH_ORDER).split("::")
    again = ElementTree.SubElement(report[0], "testcase", classname=classname, name=name)
    ElementTree.SubElement(again, "error", message="sshd would not stop")
    assert ci_complete.problems_after(ci_complete.results_of(report)) == [
        f"test {AUTH_ORDER}: error: sshd would not stop"
    ]


def test_everything_in_place_before_the_run_is_complete():
    found = sorted(ci_complete.TESTS | set(ci_complete.NOT_ON_LINUX))
    assert ci_complete.problems_before(found, lambda tool: f"/usr/bin/{tool}", "tester") == []


def test_a_missing_tool_and_an_unknown_user_are_problems():
    problems = ci_complete.problems_before(
        sorted(ci_complete.TESTS), lambda tool: None if tool == "sshd" else tool, ""
    )
    assert problems == ["tool not installed: sshd", "the user the tests run as has no login name"]


def test_a_listed_test_that_is_gone_and_a_new_one_not_listed_are_problems():
    new = "tests/daemon/test_auth_order_real_login.py::test_added_later"
    found = sorted(ci_complete.TESTS - {AUTH_ORDER}) + [new]
    assert ci_complete.problems_before(found, lambda tool: tool, "tester") == [
        f"test not collected: {AUTH_ORDER}",
        f"test not listed in ci_complete.py: {new}",
    ]


def test_every_listed_file_exists_and_defines_its_tests():
    for test in sorted(ci_complete.TESTS | set(ci_complete.NOT_ON_LINUX)):
        path, *_, name = test.split("::")
        assert f"def {name}(" in (REPO / path).read_text(encoding="utf-8"), test


def test_the_integration_job_asks_the_checker_before_and_after_the_run():
    workflow = (REPO / ".github/workflows/test-environment.yml").read_text(encoding="utf-8")
    before = workflow.index("tests/ci_complete.py --before")
    run = workflow.index("--junitxml=", before)
    after = workflow.index("tests/ci_complete.py --after", run)
    assert before < run < after
