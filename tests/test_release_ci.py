"""Release CI must not skip source tests on the strength of a commit title."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


@pytest.mark.skipif(os.name != "posix" or not shutil.which("jq") or not shutil.which("bash"),
                    reason="Release gate runs on Linux with bash and jq")
def test_release_requires_latest_green_push_including_gui(tmp_path):
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\ncat "$RUNS"\n')
    gh.chmod(0o755)
    runs = tmp_path / "runs.json"
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", RUNS=str(runs),
               GITHUB_REPOSITORY="example/project", GITHUB_STEP_SUMMARY=str(tmp_path / "summary"))

    def accepted(results):
        runs.write_text(json.dumps({"workflow_runs": results}))
        return subprocess.run(
            ["bash", SCRIPTS / "check-release-ci.sh", "abc", "main"], env=env, cwd=tmp_path,
        ).returncode == 0

    def green(name):
        return {"path": f".github/workflows/{name}.yml", "status": "completed", "conclusion": "success"}

    required = [green(name) for name in ("tests", "test-environment", "gui-contracts", "windows")]
    gui = green("gui-tests")
    assert not accepted(required)
    assert accepted([gui, *required])
    assert not accepted([{**gui, "conclusion": "failure"}, gui, *required])
    assert not accepted([{**gui, "status": "in_progress"}, gui, *required])


@pytest.mark.skipif(not shutil.which("git"), reason="Release metadata comparison needs git")
def test_release_only_reuses_ci_for_a_metadata_bump(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    def write(name, text):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    git("init", "-q")
    git("config", "user.name", "CI")
    git("config", "user.email", "ci@example.invalid")
    git("config", "commit.gpgsign", "false")
    init = "src/sshpilot/__init__.py"
    for version in ("1.0.0", "1.0.1"):
        write(init, f'__version__ = "{version}"\n')
        write("meson.build", f"  version: '{version}',\n")
        write("README.md", f"/releases/download/v{version}/\n")
        write("data/sshpilot.1", f'.TH APP 1 "sshpilot {version}"\n')
        write("data/sshpilot-agent.1", f'.TH AGENT 1 "sshpilot {version}"\n')
        history = "" if version == "1.0.0" else "sshpilot (1.0.0-1) unstable\n"
        write("debian/changelog", f"sshpilot ({version}-1) unstable\n" + history)
        entries = "" if version == "1.0.0" else "* previous - 1.0.0-1\n"
        write("packaging/fedora/rpm.spec", "Version:        %{?version}%{!?version:" + version
              + "}\n%changelog\n* previous - " + version + "-1\n" + entries)
        old = '' if version == "1.0.0" else '    <release version="1.0.0">    </release>\n'
        write("data/io.github.mfat.sshpilot.metainfo.xml.in",
              f'<component><releases>\n    <release version="{version}">    </release>\n'
              + old + '</releases></component>')
        git("add", ".")
        git("commit", "-qm", f"Bump version to {version}")

    check = [sys.executable, SCRIPTS / "check_release_metadata.py", "1.0.1", "--base",
             git("rev-parse", "HEAD^")]
    subprocess.run(check, cwd=tmp_path, check=True)
    write(init, '__version__ = "1.0.1"\nprint("untested")\n')
    git("commit", "--amend", "-a", "--no-edit")
    result = subprocess.run(check, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode and "Non-version change" in result.stderr


@pytest.mark.skipif(os.name != "posix" or not shutil.which("jq") or not shutil.which("bash"),
                    reason="Release gate runs on Linux with bash and jq")
def test_release_gate_looks_past_commits_a_workflow_ignores(tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(ROOT / ".github" / "workflows", repo / ".github" / "workflows")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    def commit(name):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        with (repo / name).open("a", encoding="utf-8") as file:
            file.write("x\n")
        git("add", ".")
        git("commit", "-qm", name)
        return git("rev-parse", "HEAD")

    git("init", "-q")
    for key, value in (("user.name", "CI"), ("user.email", "ci@example.invalid"),
                       ("commit.gpgsign", "false")):
        git("config", key, value)
    commit("start")
    code, docs = commit("src/a.py"), commit("README.md")
    arch = commit("packaging/ArchLinux/PKGBUILD")
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\nfor a; do case $a in head_sha=*) f=$RUNS/${a#*=};; esac; done\n'
                  'if [ -f "$f" ]; then cat "$f"; else echo \'{"workflow_runs": []}\'; fi\n')
    gh.chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", RUNS=str(tmp_path),
               GITHUB_REPOSITORY="example/project", GITHUB_STEP_SUMMARY=str(tmp_path / "summary"))

    def ran(sha, names, conclusion="success"):
        (tmp_path / sha).write_text(json.dumps({"workflow_runs": [
            {"path": f".github/workflows/{name}.yml", "status": "completed",
             "conclusion": conclusion} for name in names]}))

    def accepted(sha):
        return subprocess.run(["bash", SCRIPTS / "check-release-ci.sh", sha, "main"],
                              env=env, cwd=repo).returncode == 0

    every = ["tests", "test-environment", "gui-contracts", "gui-tests", "windows"]
    ran(code, every)
    assert accepted(docs), "README alone can reuse the last tested code"
    assert accepted(arch), "no workflow runs for the PKGBUILD alone"
    ran(docs, ["tests"], "failure")
    assert not accepted(arch), "a recorded failure still blocks release"
    ran(docs, [])
    for missing in every:
        ran(code, [name for name in every if name != missing])
        assert not accepted(docs), f"{missing} never ran on the code"
    ran(code, every, "failure")
    assert not accepted(docs)

    ran(code, every)
    assert accepted(commit("docs/development/testing.md"))
    assert accepted(commit("AGENTS.md"))
    generated = commit("docs/api/generated/model-index.md")
    assert not accepted(generated), "generated API files require validation"
    ran(generated, ["tests"])
    assert accepted(generated)
    assert not accepted(commit("src/sshpilot/main.py"))
