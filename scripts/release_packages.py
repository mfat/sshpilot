#!/usr/bin/env python3
"""Build a release's packages before it is published, and collect the files.

    release_packages.py build   --ref release/v1.2.3 --sha SHA [--no-macos]
    release_packages.py collect --sha SHA --version 1.2.3 --out DIR [--no-macos]

``build`` starts the package workflows on REF, waits for all of them and fails
if one does. GitHub drops a job that got no machine within 15 minutes, which
happens with Macs; such a job is started again until the time limit. A run
that already succeeded for SHA is kept, so ``build`` can simply be repeated.

``collect`` downloads what those runs built and accepts only the exact set of
files a release has.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MACOS = ("macos-pyinstaller.yml", "macos-pyinstaller-x86.yml")
WORKFLOWS = ("build-deb.yml", "build-rpm.yml", "build-appimage.yml", "windows.yml",
             "flatpak-tests.yml", *MACOS)
#: Artifacts with release files. The signed Windows installer replaces the
#: unsigned one, which has the same name.
ARTIFACTS = {
    "build-deb.yml": ("debian-packages-*",),
    "build-rpm.yml": ("rpm-packages-*",),
    "build-appimage.yml": ("appimage-*",),
    "windows.yml": ("sshpilot-windows", "sshpilot-windows-unsigned", "sshpilot-windows-portable"),
    "macos-pyinstaller.yml": ("sshpilot-*-dmg",),
    "macos-pyinstaller-x86.yml": ("sshpilot-*-dmg",),
}
#: v6.5.6 shipped a 0.9 MB AppImage; the smallest real package is about 8 MB.
MIN_PACKAGE_SIZE = 5_000_000
POLL_SECONDS = 60
#: Give GitHub time to find a Mac before asking again.
RETRY_SECONDS = 240


def expected_files(version, macos=True):
    names = {
        f"sshpilot_{version}-1_amd64.deb",
        f"sshpilot_{version}-1_arm64.deb",
        f"sshpilot-{version}-1.x86_64.rpm",
        f"sshpilot-{version}-1.aarch64.rpm",
        f"sshpilot-{version}-linux-x86_64.AppImage",
        f"sshpilot-{version}-linux-x86_64.AppImage.sha256",
        f"sshpilot-{version}-linux-x86_64.AppImage.zsync",
        f"SSHPilot-{version}-windows-x86_64-setup.exe",
        f"SSHPilot-{version}-windows-x86_64-portable.zip",
    }
    if macos:
        names |= {
            f"sshPilot-macOS-{version}-aarch64.dmg",
            f"sshPilot-macOS-{version}-aarch64-vulkan.dmg",
            f"sshPilot-macOS-{version}-x86_64.dmg",
        }
    return names


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True)


def api(path):
    return json.loads(gh("api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"))


def newest_run(workflow, sha):
    """The newest manual run of *workflow* on *sha*, or None."""
    runs = api(f"actions/workflows/{workflow}/runs"
               f"?head_sha={sha}&event=workflow_dispatch&per_page=1")["workflow_runs"]
    return runs[0] if runs else None


def dropped(job):
    """Whether GitHub gave *job* up without ever finding a machine for it."""
    return job["conclusion"] in ("cancelled", "failure") and not job["runner_id"] and any(
        "not acquired by Runner" in note["message"]
        for note in api(f"check-runs/{job['id']}/annotations"))


def failed_for_good(run):
    """Names of the jobs whose failure another attempt would not cure."""
    jobs = api(f"actions/runs/{run['id']}/jobs?filter=latest&per_page=100")["jobs"]
    bad = [job for job in jobs if job["conclusion"] not in ("success", "skipped")]
    # Jobs that needed a dropped one are skipped. A run that failed with no
    # job to blame is not one to repeat for hours.
    return [job["name"] for job in bad if not dropped(job)] if bad else [run["name"]]


def build(ref, sha, workflows, limit):
    deadline = time.monotonic() + limit
    waiting = dict.fromkeys(workflows)  # workflow -> state last reported
    previous, retry_at = {}, {}

    while waiting:
        for workflow in list(waiting):
            try:
                run = newest_run(workflow, sha)
                if workflow not in previous:
                    if run is None or run["conclusion"] not in (None, "success"):
                        gh("workflow", "run", workflow, "--ref", ref,
                           "--repo", os.environ["GITHUB_REPOSITORY"])
                        print(f"{workflow}: started", flush=True)
                        previous[workflow] = run and run["id"]
                        continue
                    previous[workflow] = None
                if run is None or run["id"] == previous[workflow]:
                    continue  # not listed yet
                state = f"{run['status']} {run['conclusion'] or ''}".strip()
                if state != waiting[workflow]:
                    print(f"{workflow}: {state} {run['html_url']}", flush=True)
                    waiting[workflow] = state
                if run["status"] != "completed":
                    continue
                if run["conclusion"] == "success":
                    del waiting[workflow]
                    continue
                if workflow not in retry_at:
                    bad = failed_for_good(run)
                    if bad:
                        print(f"::error::{workflow} failed: {', '.join(bad)} ({run['html_url']})")
                        return False
                    print(f"{workflow}: GitHub had no machine; trying again", flush=True)
                    retry_at[workflow] = time.monotonic() + RETRY_SECONDS
                elif time.monotonic() >= retry_at[workflow]:
                    gh("run", "rerun", str(run["id"]), "--failed",
                       "--repo", os.environ["GITHUB_REPOSITORY"])
                    del retry_at[workflow]
            except subprocess.CalledProcessError as error:
                # One failed request must not end hours of waiting.
                print(f"::warning::{workflow}: {error}; asking again", flush=True)
        if waiting:
            if time.monotonic() >= deadline:
                print(f"::error::Not built within the time limit: {', '.join(waiting)}")
                return False
            time.sleep(POLL_SECONDS)
    return True


def pick(downloaded, version, macos=True):
    """The release's files among *downloaded*: exactly the expected ones."""
    expected = expected_files(version, macos)
    found = {}
    # "…-unsigned" sorts after the signed artifact, which is thus kept.
    for path in sorted(Path(downloaded).rglob("*")):
        if path.is_file() and path.name in expected:
            found.setdefault(path.name, path)
    missing = expected - found.keys()
    if missing:
        raise SystemExit(f"Missing release files: {', '.join(sorted(missing))}")
    small = [name for name, path in found.items()
             if not name.endswith((".sha256", ".zsync"))
             and path.stat().st_size < MIN_PACKAGE_SIZE]
    if small:
        raise SystemExit(f"Too small to be complete: {', '.join(sorted(small))}")
    return found


def collect(sha, version, out, workflows, macos):
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as tmp:
        for workflow in workflows:
            if workflow not in ARTIFACTS:
                continue
            run = newest_run(workflow, sha)
            if run is None or run["conclusion"] != "success":
                raise SystemExit(f"{workflow} has no successful run for {sha}")
            patterns = [part for name in ARTIFACTS[workflow] for part in ("--pattern", name)]
            gh("run", "download", str(run["id"]), "--dir", f"{tmp}/{workflow}",
               "--repo", os.environ["GITHUB_REPOSITORY"], *patterns)
        files = pick(tmp, version, macos)
        Path(out).mkdir(parents=True, exist_ok=True)
        for name, path in sorted(files.items()):
            print(f"{path.stat().st_size:>12} {name}")
            shutil.move(path, Path(out) / name)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "collect"):
        command = commands.add_parser(name)
        command.add_argument("--sha", required=True)
        which = command.add_mutually_exclusive_group()
        which.add_argument("--no-macos", action="store_true")
        if name == "build":
            which.add_argument("--only-macos", action="store_true")
            command.add_argument("--ref", required=True)
            command.add_argument("--hours", type=float, default=4)
        else:
            command.add_argument("--version", required=True)
            command.add_argument("--out", required=True)
    args = parser.parse_args()
    workflows = [name for name in WORKFLOWS if not (args.no_macos and name in MACOS)]
    if args.command == "collect":
        collect(args.sha, args.version, args.out, workflows, not args.no_macos)
        return 0
    if args.only_macos:
        workflows = list(MACOS)
    return 0 if build(args.ref, args.sha, workflows, args.hours * 3600) else 1


if __name__ == "__main__":
    sys.exit(main())
