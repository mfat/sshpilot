"""scripts/install-plugin.sh installs only inside the plugins folder."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None, reason="needs bash"
)

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install-plugin.sh"


def _install(tmp_path, plugin_id):
    source = tmp_path / "source"
    source.mkdir()
    (source / "__init__.py").write_text("")
    (source / "plugin.json").write_text(json.dumps({"id": plugin_id}))
    return subprocess.run(
        ["bash", str(_SCRIPT), str(source)],
        env={**os.environ, "XDG_DATA_HOME": str(tmp_path / "data")},
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_a_valid_id_is_installed(tmp_path):
    assert _install(tmp_path, "my-plugin_2").returncode == 0
    assert (tmp_path / "data/sshpilot/plugins/my-plugin_2/plugin.json").is_file()


@pytest.mark.parametrize("plugin_id", ["../../../out", "/abs", "a/b", "..", "Upper", "a\nb"])
def test_an_unsafe_id_is_refused(tmp_path, plugin_id):
    assert _install(tmp_path, plugin_id).returncode != 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["source"]
