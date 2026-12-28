#!/usr/bin/env python3
"""Fail unless a pytest JUnit report holds exactly the expected test cases.

    python3 scripts/check_gui_report.py report.xml tests/test_gui_a.py ...
    python3 scripts/check_gui_report.py --job paste report.xml tests/gui/test_a.py ...
    python3 scripts/check_gui_report.py --record [--job paste] report.xml ...

A GUI test that is skipped or not collected leaves the run green, and so does
a case dropped from a parameter list or filtered out by the job. The cases of
each file are therefore kept in tests/gui_ci_cases.txt, parameters included,
and compared one by one. After adding or removing a test, run its whole file
with ``scripts/run-gui-tests.sh --junitxml=report.xml <file>`` and
``--record`` the report: the change to the list then shows in review.

A file whose cases are split between jobs (terminal backends that need
different libraries) is kept in tests/gui_ci_split_cases.txt instead, as
"job: case", and checked with ``--job``.

Options: ``report.xml`` may be a folder of reports. ``--allow-skips FILE``
accepts a skip whose reason contains a line of FILE. ``--recorded-only``
leaves out named files that have no recorded cases.
"""
from __future__ import annotations

import argparse
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import NamedTuple

TESTS = Path(__file__).resolve().parents[1] / "tests"
CASES = TESTS / "gui_ci_cases.txt"
SPLIT_CASES = TESTS / "gui_ci_split_cases.txt"
HEADER = """\
# Every case CI must run of the files checked by scripts/check_gui_report.py.
# Written by its --record option; do not edit by hand.
"""
SPLIT_HEADER = """\
# "job: case" for test files whose cases are split between CI jobs, checked by
# scripts/check_gui_report.py --job. Written by its --record option.
"""


class Report(NamedTuple):
    ran: set[str]
    skipped: dict[str, str]  # case -> reason
    failed: set[str]
    deselected: set[str]


def read_cases(path: Path = CASES) -> set[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return {line for line in lines if line and not line.startswith("#")}


def file_of(case: str) -> str:
    return case.split("::", 1)[0]


def read_split_cases(path: Path = SPLIT_CASES) -> dict[str, set[str]]:
    """job -> its cases."""
    jobs: dict[str, set[str]] = {}
    for line in read_cases(path):
        job, _, case = line.partition(": ")
        jobs.setdefault(job, set()).add(case)
    return jobs


def read_report(report: str) -> Report:
    """What ran (failures included), was skipped, failed or was filtered out."""
    path = Path(report)
    if path.is_dir():
        parts = [read_report(str(item)) for item in sorted(path.glob("*.xml"))]
        if not parts:
            raise FileNotFoundError(f"no report in {report}")
        return Report(
            set().union(*(part.ran for part in parts)),
            {case: why for part in parts for case, why in part.skipped.items()},
            set().union(*(part.failed for part in parts)),
            set().union(*(part.deselected for part in parts)),
        )
    out = Report(set(), {}, set(), set())
    for case in ET.parse(report).getroot().iter("testcase"):
        # "tests.gui.test_x" or "tests.gui.test_x.TestClass": the module is
        # the last part named like a test file.
        parts = case.get("classname", "").split(".")
        end = max((i for i, part in enumerate(parts) if part.startswith("test_")), default=-1) + 1
        node = "::".join(["/".join(parts[:end]) + ".py", *parts[end:], case.get("name", "")])
        skipped = case.find("skipped")
        if skipped is not None:
            out.skipped[node] = f"{skipped.get('message', '')} {skipped.text or ''}".strip()
        else:
            out.ran.add(node)
        if case.find("failure") is not None or case.find("error") is not None:
            out.failed.add(node)
    # Written by tests/conftest.py: JUnit does not say what a filter left out.
    left_out = Path(f"{report}.deselected")
    if left_out.is_file():
        out.deselected.update(left_out.read_text(encoding="utf-8").splitlines())
    return out


def problems(report: str, files: list[str], expected: set[str],
             allowed_skips: tuple[str, ...] = ()) -> list[str]:
    try:
        found = read_report(report)
    except (OSError, ET.ParseError) as error:
        return [f"no report: {error}"]
    out = [
        f"skipped: {case}" for case, why in sorted(found.skipped.items())
        if file_of(case) in files and not any(reason in why for reason in allowed_skips)
    ]
    out += [f"failed: {case}" for case in sorted(found.failed) if file_of(case) in files]
    for path in files:
        wanted = {case for case in expected if file_of(case) == path}
        got = {case for case in found.ran | set(found.skipped) if file_of(case) == path}
        if not wanted:
            out.append(f"no expected cases recorded for {path}")
        out += [
            f"{'deselected' if case in found.deselected else 'not run'}: {case}"
            for case in sorted(wanted - got)
        ]
        out += [f"not recorded: {case}" for case in sorted(got - wanted)]
    return out


def record(reports: list[str], path: Path = CASES, job: str = "") -> None:
    """Replace the recorded cases of every file the reports cover."""
    cases = read_cases(path) if path.is_file() else set()
    prefix = f"{job}: " if job else ""
    for report in reports:
        found = read_report(report)
        if found.skipped:
            sys.exit(f"{report}: not recorded, it has skipped tests: {sorted(found.skipped)}")
        if found.failed:
            sys.exit(f"{report}: not recorded, it has failed tests: {sorted(found.failed)}")
        files = {file_of(case) for case in found.ran}
        cases = {
            case for case in cases
            if not (case.startswith(prefix) and file_of(case[len(prefix):]) in files)
        } | {prefix + case for case in found.ran}
    header = SPLIT_HEADER if job else HEADER
    path.write_text(header + "".join(f"{case}\n" for case in sorted(cases)), encoding="utf-8")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--job", default="")
    parser.add_argument("--record", action="store_true")
    parser.add_argument("--allow-skips", type=Path)
    parser.add_argument("--recorded-only", action="store_true")
    parser.add_argument("report")
    parser.add_argument("files", nargs="*")
    args = parser.parse_args(argv)
    if args.record:
        record([args.report, *args.files], SPLIT_CASES if args.job else CASES, args.job)
        return 0
    if not args.files:
        parser.error("name the test files")
    expected = read_split_cases().get(args.job, set()) if args.job else read_cases()
    files = args.files
    if args.recorded_only:
        files = [path for path in files if path in {file_of(case) for case in expected}]
    allowed = tuple(sorted(read_cases(args.allow_skips))) if args.allow_skips else ()
    found = problems(args.report, files, expected, allowed)
    label = f"{args.job or args.report}: {len(found)} problem(s) in {len(files)} file(s)"
    print("\n".join([*found, label]))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join([f"**{label}**", "", *(f"- `{line}`" for line in found), "", ""]))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
