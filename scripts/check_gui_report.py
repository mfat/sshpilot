#!/usr/bin/env python3
"""Fail unless a pytest JUnit report holds every test of the given files.

    python3 scripts/check_gui_report.py report.xml tests/test_gui_a.py ...

A GUI test that is skipped or not collected leaves the run green. A minimum
count does not notice either once other tests are added, so this reads the
test functions out of each file and looks for each of them in the report.
"""
from __future__ import annotations

import ast
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def tests_in(path: str) -> set[tuple[str, str]]:
    """``{(junit classname, function name)}`` of every test in the file."""
    module = path.removesuffix(".py").replace("/", ".")
    found = set()
    for node in ast.parse(Path(path).read_text(encoding="utf-8")).body:
        owner, body = module, [node]
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            owner, body = f"{module}.{node.name}", node.body
        found |= {
            (owner, item.name) for item in body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name.startswith("test_")
        }
    return found


def problems(report: str, files: list[str]) -> list[str]:
    ran, out = set(), []
    for case in ET.parse(report).getroot().iter("testcase"):
        key = (case.get("classname", ""), case.get("name", "").split("[", 1)[0])
        if case.find("skipped") is not None:
            out.append(f"skipped: {key[0]}::{case.get('name')}")
        ran.add(key)
    for path in files:
        expected = tests_in(path)
        if not expected:
            out.append(f"no tests in {path}")
        out += [f"not run: {owner}::{name}" for owner, name in sorted(expected - ran)]
    return out


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    found = problems(argv[0], argv[1:])
    for line in found:
        print(line)
    print(f"{argv[0]}: {len(found)} problem(s) in {len(argv) - 1} file(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
