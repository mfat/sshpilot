"""tests/windows_posix_only.txt names real tests and does not grow unnoticed."""
import ast
from pathlib import Path

from tests.windows_exceptions import load_windows_posix_only

ROOT = Path(__file__).resolve().parents[1]

# Tests expected to fail on Windows. Lower it when one is made portable; a new
# exception has to raise it here, where a reviewer sees it.
MOST_EXPECTED_FAILURES = 248


def test_every_entry_names_a_test():
    nodes, modules = load_windows_posix_only()
    functions, missing = {}, [path for path in modules if not (ROOT / path).is_file()]
    for nodeid in nodes:
        path, _, name = nodeid.partition("::")
        if path not in functions:
            file = ROOT / path
            functions[path] = {
                node.name for node in ast.walk(ast.parse(file.read_text(encoding="utf-8")))
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            } if file.is_file() else set()
        if name.split("[", 1)[0].split("::")[-1] not in functions[path]:
            missing.append(nodeid)
    assert not missing, f"no such test: {missing}"


def test_the_list_of_expected_failures_only_shrinks():
    nodes, _modules = load_windows_posix_only()
    expected = [nodeid for nodeid, (kind, _why) in nodes.items() if kind != "symlink"]
    assert len(expected) == MOST_EXPECTED_FAILURES
