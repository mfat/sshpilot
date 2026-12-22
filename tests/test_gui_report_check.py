"""scripts/check_gui_report.py notices every way a GUI case goes missing."""
import importlib.util
import re
from pathlib import Path

import pytest

from tests.architecture.test_gui_test_assignment import _tests_in

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "check_gui_report", ROOT / "scripts" / "check_gui_report.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

FILE = "tests/test_gui_x.py"
CASES = {f"{FILE}::test_pages[ssh-pages0]", f"{FILE}::test_pages[rdp-pages1]",
         f"{FILE}::TestIt::test_plain"}


def _report(tmp_path, cases, skipped=()):
    def element(case):
        path, *names = case.split("::", 2)
        name, bracket, rest = names[-1].partition("[")
        owner = ".".join([path[:-3].replace("/", "."), *names[:-1]])
        body = "<skipped/>" if case in skipped else ""
        return f'<testcase classname="{owner}" name="{name}{bracket}{rest}">{body}</testcase>'
    report = tmp_path / "report.xml"
    report.write_text(
        f"<testsuites><testsuite>{''.join(map(element, sorted(cases)))}</testsuite></testsuites>")
    return str(report)


def test_a_full_report_passes(tmp_path):
    assert check.problems(_report(tmp_path, CASES), [FILE], CASES) == []


@pytest.mark.parametrize("lost", sorted(CASES))
def test_one_lost_case_fails(tmp_path, lost):
    assert check.problems(_report(tmp_path, CASES - {lost}), [FILE], CASES) == [f"not run: {lost}"]


def test_a_skip_an_unrecorded_case_and_an_unrecorded_file_fail(tmp_path):
    case = f"{FILE}::test_pages[ssh-pages0]"
    assert check.problems(_report(tmp_path, CASES, {case}), [FILE], CASES) == [f"skipped: {case}"]
    [new] = check.problems(_report(tmp_path, CASES), [FILE], CASES - {case})
    assert new.startswith("not recorded") and new.endswith(case)
    assert check.problems(_report(tmp_path, CASES), ["tests/test_gui_y.py"], CASES)


def test_recording_replaces_only_the_files_in_the_report(tmp_path):
    listing = tmp_path / "cases.txt"
    other = "tests/test_gui_y.py::test_kept"
    listing.write_text(f"{other}\n{FILE}::test_removed\n")
    check.record([_report(tmp_path, CASES)], listing)
    assert check.read_cases(listing) == CASES | {other}


def test_the_recorded_list_names_the_tests_there_are():
    """A test added or removed without recording it fails here, before CI."""
    recorded = {re.sub(r"\[.*", "", case, flags=re.S) for case in check.read_cases()}
    files = {check.file_of(case) for case in recorded}
    workflow = (ROOT / ".github" / "workflows" / "gui-contracts.yml").read_text(encoding="utf-8")
    assert files == set(re.findall(r"tests/[\w/]+\.py", workflow))
    assert recorded == set().union(*map(_tests_in, files)), (
        "run the file and record it: see scripts/check_gui_report.py"
    )
