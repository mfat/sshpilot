"""The Docker Console built-in plugin is on by default on a fresh install, and
a user who disables it in Preferences ▸ Plugins keeps it off."""

from sshpilot.config import Config
from sshpilot.plugins.loader import load_plugins


class FakeConfig:
    def __init__(self, settings=None):
        self._settings = dict(settings or {})

    def get_setting(self, key, default=None):
        return self._settings.get(key, default)


def test_docker_manager_enabled_by_default():
    # get_default_config() returns a literal dict and does not touch instance
    # state, so a bare instance is enough to read the defaults.
    defaults = Config.get_default_config(Config.__new__(Config))
    assert 'docker-manager' not in defaults['plugins']['disabled']


def test_docker_manager_loaded_by_default():
    loaded = load_plugins(app_config=FakeConfig(), connection_manager=None)
    assert any(getattr(p, 'plugin_id', None) == 'docker-manager' for p in loaded)


def test_docker_manager_not_loaded_when_disabled():
    cfg = FakeConfig({'plugins.disabled': ['docker-manager']})
    loaded = load_plugins(app_config=cfg, connection_manager=None)
    assert not any(getattr(p, 'plugin_id', None) == 'docker-manager' for p in loaded)
    # The default disable must not take SSH (or any required plugin) down with it.
    assert any(getattr(p, 'plugin_id', None) == 'ssh' for p in loaded)
