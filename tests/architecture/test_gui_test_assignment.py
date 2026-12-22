"""Every GUI test is collected, and is run by CI or known not to be.

In GUI mode ``tests/conftest.py`` collects only ``test_gui_*.py`` and
``tests/gui/``. A GUI test anywhere else is dropped without a word, and one no
workflow names is run by nobody: both have hidden broken tests for weeks.
"""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCAL_ONLY = ROOT / "tests" / "gui_local_only.txt"
WORKFLOWS = ROOT / ".github" / "workflows"


def _is_gui(path: Path) -> bool:
    """Marks a test ``gui`` or asks for real GTK, in code (not in a comment)."""
    text = path.read_text(encoding="utf-8")
    if "gui" not in text:
        return False
    return any(
        (isinstance(node, ast.Attribute) and node.attr == "gui"
         and isinstance(node.value, ast.Attribute) and node.value.attr == "mark")
        or (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "requires_gui")
        for node in ast.walk(ast.parse(text))
    )


def _gui_files() -> set[str]:
    return {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests").rglob("test_*.py") if _is_gui(path)
    }


def _tests_in(path: str, root: Path = ROOT) -> set[str]:
    """``path::name`` of every test function, ``path::Class::name`` in a class."""
    found = set()
    for node in ast.parse((root / path).read_text(encoding="utf-8")).body:
        in_class = isinstance(node, ast.ClassDef) and node.name.startswith("Test")
        prefix = f"{path}::{node.name}" if in_class else path
        found |= {
            f"{prefix}::{item.name}" for item in (node.body if in_class else [node])
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name.startswith("test_")
        }
    return found


def _named_in_workflows(folder: Path = WORKFLOWS) -> set[str]:
    """What the workflows name: a file, or single tests of one (``path::test``)."""
    found = set()
    for workflow in folder.glob("*.yml"):
        lines = workflow.read_text(encoding="utf-8").splitlines()
        code = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
        found |= set(re.findall(r"tests/[\w/]+\.py(?:::\w+)*", code))
    return found


def _covered(tests: set[str], names: set[str]) -> set[str]:
    """The tests selected by ``names``: whole files, classes or single tests."""
    return {test for test in tests if any(test == n or test.startswith(n + "::") for n in names)}


def _local_only() -> dict[str, str]:
    entries = {}
    for line in LOCAL_ONLY.read_text(encoding="utf-8").splitlines():
        path, _, reason = line.partition("#")
        if path.strip():
            entries[path.strip()] = reason.strip()
    return entries


def test_gui_tests_are_where_they_are_collected():
    lost = sorted(
        path for path in _gui_files()
        if not path.startswith("tests/gui/") and not Path(path).name.startswith("test_gui")
    )
    assert not lost, f"never collected in GUI mode; name them test_gui_*.py: {lost}"


def test_every_gui_test_has_a_ci_job_or_a_reason():
    tests = set().union(*map(_tests_in, _gui_files()))
    in_ci, local = _covered(tests, _named_in_workflows()), _local_only()
    assert not sorted(tests - in_ci - _covered(tests, set(local))), (
        "no CI job runs these; add them to one, or to tests/gui_local_only.txt with the reason"
    )
    assert not [n for n in local if not _covered(tests, {n})], "gui_local_only.txt: no such test"
    assert not sorted(_covered(in_ci, set(local))), "gui_local_only.txt: a CI job runs these"
    assert not [name for name, reason in local.items() if not reason], "give the reason"


def test_workflows_name_existing_tests():
    for name in sorted(_named_in_workflows()):
        path, _, selector = name.partition("::")
        assert (ROOT / path).is_file(), name
        assert not selector or _covered(_tests_in(path), {name}), name


def test_a_workflow_that_selects_one_test_leaves_the_others_unassigned(tmp_path):
    (tmp_path / "test_two.py").write_text("def test_a(): pass\ndef test_ab(): pass\n")
    (tmp_path / "job.yml").write_text('run: pytest "tests/test_two.py::test_a"\n')
    (tmp_path / "tests").mkdir()
    (tmp_path / "test_two.py").rename(tmp_path / "tests" / "test_two.py")
    tests = _tests_in("tests/test_two.py", tmp_path)
    assert tests == {"tests/test_two.py::test_a", "tests/test_two.py::test_ab"}
    assert tests - _covered(tests, _named_in_workflows(tmp_path)) == {"tests/test_two.py::test_ab"}
