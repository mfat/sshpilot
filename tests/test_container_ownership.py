"""A test run sweeps its own containers and dead runs' ones, never a live run's."""
import io
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

if sys.platform == "win32":
    pytest.skip("the container fixture needs POSIX", allow_module_level=True)

from tests.fixtures import container_owner
from tests.fixtures import temporary_openssh as fixture

P = fixture.CONTAINER_NAME_PREFIX


@pytest.fixture
def runtime(monkeypatch):
    """A container runtime holding ``containers``: ``{name: labels}``."""
    containers = {}

    def run(_runtime, args, **_kwargs):
        if args[0] == "ps":
            return SimpleNamespace(returncode=0, stdout="\n".join(containers), stderr="")
        if args[0] == "inspect":
            return SimpleNamespace(returncode=0, stdout=json.dumps(containers[args[-1]]), stderr="")
        assert args[:2] == ("rm", "-f"), args
        del containers[args[2]]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(fixture, "_run_container", run)
    return containers


def _labels(owner, *, handoff=0, age=0):
    return {
        fixture.OWNER_LABEL: owner,
        fixture.CREATED_LABEL: str(int(time.time() - age)),
        fixture.HANDOFF_LABEL: str(handoff),
    }


def _run_elsewhere(wait):
    """Another run: a process and its owner id, still going if ``wait``."""
    code = ("from tests.fixtures.container_owner import new_owner; import sys; "
            "print(new_owner(), flush=True); " + ("sys.stdin.read()" if wait else ""))
    child = subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    owner = child.stdout.readline().strip()
    if not wait:
        child.communicate()
    return child, owner


def test_two_live_runs_and_a_dead_one(runtime):
    other, live = _run_elsewhere(wait=True)
    _gone, dead = _run_elsewhere(wait=False)
    try:
        mine = container_owner.new_owner()
        runtime.update({
            P + "mine": _labels(mine), P + "live": _labels(live), P + "dead": _labels(dead),
            P + "unlabelled": {}, "unrelated": {},
        })
        assert fixture.cleanup_orphaned_temporary_openssh(runtime="fake") == [P + "dead"]
        assert fixture.cleanup_owned_temporary_openssh(owner=mine, runtime="fake") == [P + "mine"]
        assert set(runtime) == {P + "live", P + "unlabelled", "unrelated"}
    finally:
        other.communicate()
    assert fixture.cleanup_orphaned_temporary_openssh(runtime="fake") == [P + "live"]


def test_a_handoff_outlives_its_starter_but_not_for_ever(runtime):
    _gone, dead = _run_elsewhere(wait=False)
    old = fixture.ABANDONED_AFTER_SECONDS + 60
    runtime.update({
        P + "fresh": _labels(dead, handoff=1), P + "old": _labels(dead, handoff=1, age=old),
    })
    assert fixture.cleanup_orphaned_temporary_openssh(runtime="fake") == [P + "old"]


def test_an_owner_in_another_pid_namespace_is_judged_by_age(runtime):
    old = fixture.ABANDONED_AFTER_SECONDS + 60
    runtime.update({
        P + "fresh": _labels("other-namespace|1|1"),
        P + "old": _labels("other-namespace|1|1", age=old),
    })
    assert fixture.cleanup_orphaned_temporary_openssh(runtime="fake") == [P + "old"]


@pytest.mark.parametrize("record", [PermissionError("no"), "", "1 (python) S 1 2", "1 (x) " + "a " * 30],
                         ids=["unreadable", "empty", "cut short", "malformed"])
@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="reads /proc")
def test_a_failed_lookup_does_not_condemn_a_live_run(runtime, monkeypatch, record):
    mine = container_owner.new_owner()
    _gone, dead = _run_elsewhere(wait=False)
    old = fixture.ABANDONED_AFTER_SECONDS + 60
    runtime.update({P + "live": _labels(mine), P + "old": _labels(mine, age=old)})

    def read(*_args, **_kwargs):
        if isinstance(record, Exception):
            raise record
        return io.StringIO(record)

    with monkeypatch.context() as patched:
        patched.setattr(container_owner, "open", read, raising=False)
        assert container_owner.owner_is_alive(mine) is None
        # Judged by age alone, as any owner that cannot be looked up.
        assert fixture.cleanup_orphaned_temporary_openssh(runtime="fake") == [P + "old"]
    runtime[P + "dead"] = _labels(dead)
    assert fixture.cleanup_orphaned_temporary_openssh(runtime="fake") == [P + "dead"]
    assert set(runtime) == {P + "live"}


def test_a_reused_pid_is_another_owner():
    namespace, pid, started = container_owner.new_owner().split("|")
    assert container_owner.owner_is_alive("|".join((namespace, pid, started))) is True
    assert container_owner.owner_is_alive("|".join((namespace, pid, started + "0"))) is False


def test_workers_share_the_owner_of_their_run():
    # Set by conftest in the controller and inherited, so it names a process
    # that is running this test or started the worker that is.
    assert container_owner.owner_is_alive(container_owner.current_owner()) is True
    pid = int(os.environ[container_owner.OWNER_ENV].split("|")[1])
    assert pid == (os.getppid() if "PYTEST_XDIST_WORKER" in os.environ else os.getpid())
