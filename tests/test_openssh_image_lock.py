"""The test sshd image is built once, however many test processes want it."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: Like docker: a build takes the tag from the old image before the new has it.
RUNTIME = """#!/bin/sh
case $1 in
  image) test -e "$STORE/tag" ;;
  build) cat >/dev/null; echo x >> "$STORE/builds"; rm -f "$STORE/tag"; sleep 0.3; touch "$STORE/tag" ;;
esac
"""


@pytest.mark.skipif(os.name != "posix", reason="the test servers run on POSIX only")
def test_parallel_processes_build_the_image_once(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.write_text(RUNTIME)
    runtime.chmod(0o755)
    code = ("import os, sys; from tests.fixtures.openssh_image import IMAGE, openssh_image; "
            "assert openssh_image(sys.argv[1]) == IMAGE; "
            "assert os.path.exists(os.environ['STORE'] + '/tag'), 'the image is gone'")
    env = dict(os.environ, STORE=str(tmp_path), TMPDIR=str(tmp_path), PYTHONPATH=str(ROOT))
    users = [subprocess.Popen([sys.executable, "-c", code, str(runtime)], env=env, cwd=ROOT)
             for _ in range(6)]
    assert [user.wait(timeout=60) for user in users] == [0] * 6
    assert (tmp_path / "builds").read_text().count("x") == 1
