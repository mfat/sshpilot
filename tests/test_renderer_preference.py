"""Settings > Advanced > Renderer: exporting GSK_RENDERER for GTK, and only GTK."""

import json

import pytest

from sshpilot import renderer_preference as rp
from sshpilot.daemon import launcher


@pytest.fixture
def clean(monkeypatch, tmp_path):
    monkeypatch.delenv(rp.ENV, raising=False)
    monkeypatch.delenv(rp.MARKER_ENV, raising=False)
    monkeypatch.setattr(rp, "_applied", None)
    import sshpilot.i18n as i18n
    monkeypatch.setattr(i18n, "get_config_dir", lambda: str(tmp_path))
    return tmp_path


def _save(config_dir, renderer):
    (config_dir / "config.json").write_text(json.dumps({"ui": {"renderer": renderer}}))


def test_macos_offers_no_vulkan():
    assert rp.choices("darwin") == ["auto", "gl", "cairo"]
    assert rp.choices("linux") == ["auto", "gl", "vulkan", "cairo"]
    assert rp.choices("win32") == ["auto", "gl", "vulkan", "cairo"]


def test_saved_choice_is_exported_with_its_marker(clean, monkeypatch):
    import os
    _save(clean, "cairo")
    assert rp.apply() == "cairo"
    assert os.environ[rp.ENV] == "cairo"
    assert os.environ[rp.MARKER_ENV] == "cairo"
    assert rp.environment_override() is None  # the app's own, not the user's
    # Idempotent: a second call (main after prelaunch) changes nothing.
    _save(clean, "gl")
    assert rp.apply() == "cairo"


def test_automatic_missing_or_unknown_exports_nothing(clean):
    import os
    assert rp.apply() is None  # no config file
    _save(clean, "auto")
    assert rp.apply() is None
    _save(clean, "metal")
    assert rp.apply() is None
    assert rp.ENV not in os.environ


def test_vulkan_is_ignored_on_macos(clean, monkeypatch):
    import os
    monkeypatch.setattr(rp.sys, "platform", "darwin")
    assert rp.apply("vulkan") is None
    assert rp.ENV not in os.environ


def test_user_set_variable_wins(clean, monkeypatch):
    import os
    monkeypatch.setenv(rp.ENV, "vulkan")
    _save(clean, "cairo")
    assert rp.apply() is None
    assert os.environ[rp.ENV] == "vulkan"
    assert rp.environment_override() == "vulkan"


def test_daemon_does_not_inherit_the_apps_choice():
    env = launcher._child_environment({rp.ENV: "cairo", rp.MARKER_ENV: "cairo", "PATH": "/bin"})
    assert rp.ENV not in env and rp.MARKER_ENV not in env


def test_daemon_keeps_a_user_set_variable():
    assert launcher._child_environment({rp.ENV: "vulkan"})[rp.ENV] == "vulkan"
    # The user changed it after the app exported its own: theirs passes.
    env = launcher._child_environment({rp.ENV: "vulkan", rp.MARKER_ENV: "cairo"})
    assert env[rp.ENV] == "vulkan" and rp.MARKER_ENV not in env


class _Window:
    def __init__(self, realized=False):
        self.realized = realized
        self.handlers = {}

    def get_realized(self):
        return self.realized

    def connect_after(self, name, fn):
        self.handlers[name] = fn
        return 7

    def disconnect(self, _handler):
        self.handlers.clear()


def test_unexported_once_the_first_window_realizes(clean):
    import os
    rp.apply("cairo")
    window = _Window()
    rp.forget_after_first_window(window)
    assert os.environ[rp.ENV] == "cairo"  # GTK has not read it yet
    window.handlers["realize"](window)
    assert rp.ENV not in os.environ and rp.MARKER_ENV not in os.environ
    assert rp.applied() == "cairo"  # still reported to diagnostics
    assert window.handlers == {}


def test_nothing_to_unexport_without_a_preference(clean, monkeypatch):
    import os
    monkeypatch.setenv(rp.ENV, "gl")  # the user's
    window = _Window()
    rp.forget_after_first_window(window)
    assert window.handlers == {}
    assert os.environ[rp.ENV] == "gl"
