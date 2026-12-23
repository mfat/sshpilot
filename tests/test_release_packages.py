"""A release is published only with every package, and survives dropped Mac jobs."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release_packages.py"
spec = importlib.util.spec_from_file_location("release_packages", SCRIPT)
packages = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packages)

MAC = "macos-pyinstaller.yml"
DROPPED = "The job was not acquired by Runner of type hosted even after multiple attempts"


class GitHub:
    """Each workflow plays its list of attempts: success, dropped or failure."""

    def __init__(self, **attempts):
        self.attempts = {name.replace("_", "-") + ".yml": list(plan)
                         for name, plan in attempts.items()}
        self.runs, self.started, self.reruns = {}, [], []

    def gh(self, *args):
        if args[:2] == ("workflow", "run"):
            self.started.append(args[2])
            self.runs[args[2]] = self.attempts[args[2]].pop(0)
        elif args[:2] == ("run", "rerun"):
            workflow = list(self.attempts)[int(args[2])]
            self.reruns.append(workflow)
            self.runs[workflow] = self.attempts[workflow].pop(0)
        else:
            raise AssertionError(args)
        return ""

    def api(self, path):
        names = list(self.attempts)
        if path.startswith("actions/workflows/"):
            workflow = path.split("/")[2]
            if workflow not in self.runs:
                return {"workflow_runs": []}
            result = self.runs[workflow]
            return {"workflow_runs": [{
                "id": names.index(workflow), "name": workflow, "html_url": "url",
                "status": "completed",
                "conclusion": "success" if result == "success" else "failure"}]}
        number = int(path.split("/")[2]) if path.startswith("actions/runs/") else int(path.split("/")[1])
        result = self.runs[names[number]]
        if path.startswith("actions/runs/"):
            return {"jobs": [
                {"id": number, "name": "other", "conclusion": "success", "runner_id": 7},
                {"id": number, "name": "package", "runner_id": 0 if result == "dropped" else 7,
                 "conclusion": "cancelled" if result == "dropped" else "failure"}]}
        return [{"message": DROPPED}] if result == "dropped" else []


@pytest.fixture
def run_build(monkeypatch):
    clock = [0.0]
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    monkeypatch.setattr(packages.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(packages.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def run(github, limit=3600):
        monkeypatch.setattr(packages, "gh", github.gh)
        monkeypatch.setattr(packages, "api", github.api)
        return packages.build("release/v1.2.3", "abc", list(github.attempts), limit)

    return run


def test_a_job_without_a_machine_is_tried_again(run_build):
    github = GitHub(build_deb=["success"], macos_pyinstaller=["dropped", "dropped", "success"])
    assert run_build(github)
    assert github.reruns == [MAC, MAC]
    assert github.started == ["build-deb.yml", MAC]


def test_a_failed_request_does_not_end_the_wait(run_build):
    github = GitHub(build_deb=["success"])
    api, calls = github.api, []

    def unreliable(path):
        calls.append(path)
        if len(calls) in (1, 3):
            raise packages.subprocess.CalledProcessError(1, ["gh"])
        return api(path)

    github.api = unreliable
    assert run_build(github)
    assert github.started == ["build-deb.yml"]


def test_a_real_failure_stops_the_release_at_once(run_build, capsys):
    github = GitHub(build_deb=["failure"], macos_pyinstaller=["success"])
    assert not run_build(github)
    assert github.reruns == []
    assert "build-deb.yml failed: package" in capsys.readouterr().out


def test_no_machine_within_the_limit_stops_the_release(run_build, capsys):
    github = GitHub(macos_pyinstaller=["dropped"] * 100)
    assert not run_build(github)
    assert "time limit: " + MAC in capsys.readouterr().out


def test_repeating_the_build_keeps_what_succeeded(run_build):
    github = GitHub(build_deb=["success"], macos_pyinstaller=["success"])
    github.runs["build-deb.yml"] = "success"
    assert run_build(github)
    assert github.started == [MAC]


def _downloads(root, names, size=packages.MIN_PACKAGE_SIZE):
    for name in names:
        path = root / "artifact" / name
        path.parent.mkdir(exist_ok=True)
        with path.open("wb") as file:
            file.truncate(size)


def test_only_the_complete_set_of_files_is_accepted(tmp_path):
    names = packages.expected_files("1.2.3")
    assert len(names) == 12
    _downloads(tmp_path, names | {"sshpilot-1.2.3-1.src.rpm", "build-env.txt"})
    assert set(packages.pick(tmp_path, "1.2.3")) == names

    mac = tmp_path / "artifact" / "sshPilot-macOS-1.2.3-aarch64.dmg"
    mac.unlink()
    with pytest.raises(SystemExit, match="Missing.*aarch64.dmg"):
        packages.pick(tmp_path, "1.2.3")
    assert len(packages.pick(tmp_path, "1.2.3", macos=False)) == 9


def test_a_truncated_package_is_refused(tmp_path):
    _downloads(tmp_path, packages.expected_files("1.2.3"))
    _downloads(tmp_path, ["sshpilot-1.2.3-linux-x86_64.AppImage"], size=900_000)
    with pytest.raises(SystemExit, match="Too small.*AppImage"):
        packages.pick(tmp_path, "1.2.3")


def test_the_signed_windows_installer_is_the_one_released(tmp_path):
    _downloads(tmp_path, packages.expected_files("1.2.3"))
    name = "SSHPilot-1.2.3-windows-x86_64-setup.exe"
    (tmp_path / "artifact" / name).unlink()
    for artifact in ("sshpilot-windows-unsigned", "sshpilot-windows"):
        folder = tmp_path / "windows.yml" / artifact
        folder.mkdir(parents=True)
        with (folder / name).open("wb") as file:
            file.truncate(packages.MIN_PACKAGE_SIZE)
    assert packages.pick(tmp_path, "1.2.3")[name].parent.name == "sshpilot-windows"
