"""Tests wait for conditions, not for a fixed time (docs/development/testing.md).

A sleep that waits for something fails on a slow machine, and so does an
``assert event.wait(1)``. ``tests/waiting.py`` has the replacements.
"""
import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
MARK = "# sleep: "
SHORTEST_LIMIT = 30


def _number(node):
    value = getattr(node, "value", None) if isinstance(node, ast.Constant) else None
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _is_sleep(call: ast.Call) -> bool:
    """``time.sleep(...)``, ``sleep(...)`` or ``threading.Event().wait(...)``."""
    func = call.func
    name = getattr(func, "attr", getattr(func, "id", ""))
    if name == "sleep":
        return True
    made = getattr(func, "value", None)
    return (
        name == "wait" and isinstance(made, ast.Call)
        and getattr(made.func, "attr", getattr(made.func, "id", "")) == "Event"
    )


def _short_wait(node) -> bool:
    """``assert event.wait(2)``. ``assert not event.wait(...)`` checks that
    nothing happened, and may be short."""
    if not (isinstance(node, ast.Assert) and isinstance(node.test, ast.Call)):
        return False
    call = node.test
    if getattr(call.func, "attr", "") not in {"wait", "wait_stopped"}:
        return False
    limits = [k.value for k in call.keywords if k.arg == "timeout"] + call.args[:1]
    limit = _number(limits[0]) if limits else None
    return limit is not None and limit < SHORTEST_LIMIT


def _problems(source: str) -> list[tuple[int, str]]:
    lines = source.splitlines()
    found = []

    def visit(node, in_loop):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            in_loop = False
        elif isinstance(node, (ast.For, ast.While, ast.AsyncFor)):
            in_loop = True  # polls a condition
        if isinstance(node, ast.Call) and _is_sleep(node) and not in_loop:
            _code, mark, reason = lines[node.lineno - 1].partition(MARK)
            if not (mark and reason.strip()):
                found.append((node.lineno, "fixed sleep"))
        if _short_wait(node):
            found.append((node.lineno, f"limit under {SHORTEST_LIMIT} s"))
        for child in ast.iter_child_nodes(node):
            visit(child, in_loop)

    visit(ast.parse(source), False)
    return found


def test_tests_wait_for_conditions():
    problems = [
        f"{path.relative_to(TESTS.parent)}:{line}: {what}"
        for path in sorted(TESTS.rglob("*.py"))
        if "manual" not in path.parts and path != TESTS / "waiting.py"
        for line, what in _problems(path.read_text(encoding="utf-8"))
    ]
    assert not problems, (
        "\n".join(problems)
        + "\n\nWait with wait_until / pump_until, or assert_never when nothing should "
        f"happen (tests/waiting.py). If time itself is meant, end the line with "
        f"'{MARK}<why>'. Give an asserted wait 60 s."
    )


def test_the_check_finds_what_it_should():
    def lines(source):
        return [line for line, _what in _problems(source)]

    assert lines("def test_a():\n    start()\n    time.sleep(1)\n    assert done") == [3]
    assert lines("def helper():\n    sleep(1)") == [2]
    assert lines("def test_a():\n    threading.Event().wait(0.1)") == [2]
    assert lines("def test_a():\n    time.sleep(1)  # sleep:  ") == [2]
    assert lines("for x in y:\n    def slow():\n        time.sleep(1)") == [3]
    assert lines("assert done.wait(2)\nassert server.wait_stopped(timeout=5)") == [1, 2]

    assert lines("def test_a():\n    time.sleep(1)  # sleep: a slow server") == []
    assert lines("while not done:\n    time.sleep(0.1)") == []
    assert lines("assert done.wait(60)\nassert not done.wait(0.1)\nassert done.wait()") == []
