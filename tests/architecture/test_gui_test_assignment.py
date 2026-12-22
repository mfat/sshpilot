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


def _named_in_workflows() -> set[str]:
    found = set()
    for workflow in WORKFLOWS.glob("*.yml"):
        lines = workflow.read_text(encoding="utf-8").splitlines()
        code = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
        found |= set(re.findall(r"tests/[\w/]+\.py", code))
    return found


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


def test_every_gui_file_has_a_ci_job_or_a_reason():
    gui, in_ci, local = _gui_files(), _named_in_workflows(), _local_only()
    assert not sorted(gui - in_ci - set(local)), (
        "no CI job runs these; add them to one, or to tests/gui_local_only.txt with the reason"
    )
    assert not sorted(set(local) - gui), "tests/gui_local_only.txt: no such GUI test file"
    assert not sorted(set(local) & in_ci), "tests/gui_local_only.txt: a CI job runs these"
    assert not [path for path, reason in local.items() if not reason], "give the reason"


def test_workflows_name_existing_test_files():
    assert not sorted(p for p in _named_in_workflows() if not (ROOT / p).is_file())
