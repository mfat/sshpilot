#!/usr/bin/env python3
"""Fail unless a pytest JUnit report holds exactly the expected test cases.

    python3 scripts/check_gui_report.py report.xml tests/test_gui_a.py ...
    python3 scripts/check_gui_report.py --record report.xml ...

A GUI test that is skipped or not collected leaves the run green, and so does
a case dropped from a parameter list. The cases of each file are therefore
kept in tests/gui_ci_cases.txt, parameters included, and compared one by one.
After adding or removing a test, run its whole file with
``scripts/run-gui-tests.sh --junitxml=report.xml <file>`` and ``--record`` the
report: the change to the list then shows in review.
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path

CASES = Path(__file__).resolve().parents[1] / "tests" / "gui_ci_cases.txt"
HEADER = """\
# Every case CI must run of the files checked by scripts/check_gui_report.py.
# Written by its --record option; do not edit by hand.
"""


def read_cases(path: Path = CASES) -> set[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return {line for line in lines if line and not line.startswith("#")}


def file_of(case: str) -> str:
    return case.split("::", 1)[0]


def read_report(report: str) -> tuple[set[str], set[str]]:
    """The node ids that ran, and those skipped."""
    ran, skipped = set(), set()
    for case in ET.parse(report).getroot().iter("testcase"):
        # "tests.gui.test_x" or "tests.gui.test_x.TestClass": the module is
        # the last part named like a test file.
        parts = case.get("classname", "").split(".")
        end = max((i for i, part in enumerate(parts) if part.startswith("test_")), default=-1) + 1
        node = "::".join(["/".join(parts[:end]) + ".py", *parts[end:], case.get("name", "")])
        (skipped if case.find("skipped") is not None else ran).add(node)
    return ran, skipped


def problems(report: str, files: list[str], expected: set[str]) -> list[str]:
    ran, skipped = read_report(report)
    out = [f"skipped: {case}" for case in sorted(skipped)]
    for path in files:
        wanted = {case for case in expected if file_of(case) == path}
        got = {case for case in ran | skipped if file_of(case) == path}
        if not wanted:
            out.append(f"no expected cases recorded for {path}")
        out += [f"not run: {case}" for case in sorted(wanted - got)]
        out += [f"not recorded in {CASES.name}: {case}" for case in sorted(got - wanted)]
    return out


def record(reports: list[str], path: Path = CASES) -> None:
    """Replace the recorded cases of every file the reports cover."""
    cases = read_cases(path) if path.is_file() else set()
    for report in reports:
        ran, skipped = read_report(report)
        if skipped:
            sys.exit(f"{report}: not recorded, it has skipped tests: {sorted(skipped)}")
        files = {file_of(case) for case in ran}
        cases = {case for case in cases if file_of(case) not in files} | ran
    path.write_text(HEADER + "".join(f"{case}\n" for case in sorted(cases)), encoding="utf-8")


def main(argv: list[str]) -> int:
    if argv[:1] == ["--record"] and len(argv) > 1:
        record(argv[1:])
        return 0
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    found = problems(argv[0], argv[1:], read_cases())
    for line in found:
        print(line)
    print(f"{argv[0]}: {len(found)} problem(s) in {len(argv) - 1} file(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
