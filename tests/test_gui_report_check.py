"""scripts/check_gui_report.py notices every way a GUI case goes missing."""
import ast
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.architecture.test_gui_test_assignment import _named_in_workflows, _tests_in

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "check_gui_report", ROOT / "scripts" / "check_gui_report.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

FILE = "tests/test_gui_x.py"
CASES = {f"{FILE}::test_pages[ssh-pages0]", f"{FILE}::test_pages[rdp-pages1]",
         f"{FILE}::TestIt::test_plain"}


def _report(tmp_path, cases, skipped=(), failed=(), deselected=()):
    def element(case):
        path, *names = case.split("::", 2)
        name, bracket, rest = names[-1].partition("[")
        owner = ".".join([path[:-3].replace("/", "."), *names[:-1]])
        body = '<skipped message="no display"/>' if case in skipped else ""
        body += "<failure/>" if case in failed else ""
        return f'<testcase classname="{owner}" name="{name}{bracket}{rest}">{body}</testcase>'
    report = tmp_path / "report.xml"
    report.write_text(
        f"<testsuites><testsuite>{''.join(map(element, sorted(cases)))}</testsuite></testsuites>")
    if deselected:
        (tmp_path / "report.xml.deselected").write_text("".join(f"{c}\n" for c in deselected))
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


def test_each_way_a_case_is_lost_has_its_name(tmp_path):
    first, second, third = sorted(CASES)
    report = _report(tmp_path, {second, third}, {second}, {third}, {first})
    assert check.problems(report, [FILE], CASES) == [
        f"skipped: {second}", f"failed: {third}", f"deselected: {first}"]
    assert f"skipped: {second}" not in check.problems(report, [FILE], CASES, ("no display",))


def test_a_missing_report_fails(tmp_path):
    [line] = check.problems(str(tmp_path / "none.xml"), [FILE], CASES)
    assert line.startswith("no report")
    (tmp_path / "empty").mkdir()
    [line] = check.problems(str(tmp_path / "empty"), [FILE], CASES)
    assert line.startswith("no report")


def test_a_split_matrix_passes_and_the_wrong_backend_fails(tmp_path):
    vte, pyte = f"{FILE}::test_tab[vte]", f"{FILE}::test_tab[pyte]"
    listing = tmp_path / "split.txt"
    for job, case in (("one", vte), ("two", pyte)):
        check.record([_report(tmp_path, {case})], listing, job)
    jobs = check.read_split_cases(listing)
    assert jobs == {"one": {vte}, "two": {pyte}}
    assert check.problems(_report(tmp_path, {vte}), [FILE], jobs["one"]) == []
    assert check.problems(_report(tmp_path, {vte}), [FILE], jobs["two"]) == [
        f"not run: {pyte}", f"not recorded: {vte}"]


def test_what_a_filter_leaves_out_is_written_next_to_the_report(tmp_path):
    source = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    start = source.index("_deselected_nodeids: list = []")
    (tmp_path / "conftest.py").write_text(
        "import os\nfrom pathlib import Path\n"
        + source[start:source.index("def _cleanup_integration_containers")]
        + "def pytest_sessionfinish(session):\n    _write_deselected(session.config)\n",
        encoding="utf-8")
    (tmp_path / "test_a.py").write_text("def test_one(): pass\ndef test_two(): pass\n")
    left_out = tmp_path / "r.xml.deselected"

    def run(*options):
        subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:hypothesispytest",
             "--junitxml=r.xml", *options], cwd=tmp_path, check=True, capture_output=True)

    run("-k", "one")
    assert left_out.read_text() == "test_a.py::test_two\n"
    run()
    assert not left_out.exists()


def _recorded_by_file():
    cases = set(check.read_cases()).union(*check.read_split_cases().values())
    return cases, {check.file_of(case) for case in cases}


def test_the_recorded_lists_name_the_tests_there_are():
    """A test added or removed without recording it fails here, before CI."""
    cases, files = _recorded_by_file()
    recorded = {re.sub(r"\[.*", "", case, flags=re.S) for case in cases}
    assert recorded == set().union(*map(_tests_in, files)), (
        "run the file and record it: see scripts/check_gui_report.py"
    )


#: Run only by windows.yml, which writes no report.
WINDOWS_ONLY = {
    "tests/gui/test_builtin_local_shell.py",
    "tests/gui/test_gtkghostty_backend.py",
    "tests/gui/test_preferences_backend_choices.py",
    "tests/gui/test_pyte_view_scroll.py",
}


def test_every_gui_file_with_parameters_is_recorded():
    _cases, files = _recorded_by_file()
    in_ci = {name.partition("::")[0] for name in _named_in_workflows()}
    with_parameters = {
        path for path in in_ci
        if (path.startswith("tests/gui/") or "/test_gui_" in path)
        and "mark.parametrize" in (ROOT / path).read_text(encoding="utf-8")
        and path != "tests/test_gui_report_check.py"
    }
    assert not sorted(with_parameters - files - WINDOWS_ONLY), "record its cases"
    assert not sorted(files & WINDOWS_ONLY)


#: No job runs these: the gtkghostty widget is built for the Flatpak only, and
#: its sandbox has no xdotool.
NOT_IN_CI = {
    "test_backend_reports_selections_and_hosts_shortcuts_on_its_focus[gtkghostty]",
    "test_mouse_selection_copies_and_pastes_with_real_input[gtkghostty]",
}


def test_the_jobs_together_cover_every_terminal_backend():
    source = (ROOT / "tests" / "gui" / "test_terminal_backends.py").read_text(encoding="utf-8")
    [backends] = [ast.literal_eval(node.value) for node in ast.parse(source).body
                  if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "BACKENDS"]
    covered = {}
    for case in set().union(*check.read_split_cases().values()):
        name, bracket, parameter = case.partition("::")[2].partition("[")
        if bracket and parameter[:-1] in backends:
            covered.setdefault(name, set()).add(parameter[:-1])
    assert len(covered) == 7
    missing = {f"{name}[{b}]" for name, found in covered.items() for b in set(backends) - found}
    assert missing == NOT_IN_CI


def test_each_recorded_file_is_checked_by_a_workflow():
    """In the job it is recorded for."""
    checked = {"": set()}
    for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
        text = workflow.read_text(encoding="utf-8").replace("\\\n", " ")
        for line in text.splitlines():
            if "check_gui_report.py" not in line:
                continue
            job = re.search(r"--job (\S+)", line)
            files = set(re.findall(r"tests/[\w/]+\.py", line))
            if "$FILES" in line:
                files |= set(re.findall(r"tests/[\w/]+\.py", text))
            checked.setdefault(job[1] if job else "", set()).update(files)
    recorded = {"": {check.file_of(case) for case in check.read_cases()}}
    for job, cases in check.read_split_cases().items():
        recorded[job] = {check.file_of(case) for case in cases}
    for job, files in recorded.items():
        assert not sorted(files - checked.get(job, set())), job or "no job"
