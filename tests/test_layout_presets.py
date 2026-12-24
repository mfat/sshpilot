"""App Startup: three choices over the stored startup settings."""

import pytest

from sshpilot.layout_presets import (
    STARTUP_BEHAVIOR_KEY,
    STARTUP_SESSION_KEY,
    choose_startup,
    choose_startup_session,
    startup_choice,
    startup_session_index,
)


class _Config:
    def __init__(self, behavior=None, session=None):
        self.settings = {}
        if behavior is not None:
            self.settings[STARTUP_BEHAVIOR_KEY] = behavior
        if session is not None:
            self.settings[STARTUP_SESSION_KEY] = session
        self.writes = []

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key, value):
        self.settings[key] = value
        self.writes.append(key)


@pytest.mark.parametrize('behavior, choice', [
    (None, 'welcome'), ('welcome', 'welcome'), ('terminal', 'terminal'),
    ('previous-session', 'restore'), ('saved-session', 'restore'),
])
def test_every_stored_value_is_one_choice(behavior, choice):
    config = _Config(behavior, 'Work')
    assert startup_choice(config) == choice
    choose_startup(config, choice)
    assert config.writes == [], 'choosing what is chosen changes nothing'


def test_choosing_what_opens():
    config = _Config()
    choose_startup(config, 'terminal')
    assert config.settings == {STARTUP_BEHAVIOR_KEY: 'terminal'}
    choose_startup(config, 'restore')
    assert config.settings == {STARTUP_BEHAVIOR_KEY: 'previous-session'}
    choose_startup(config, 'welcome')
    assert config.settings == {STARTUP_BEHAVIOR_KEY: 'welcome'}


def test_choosing_the_session():
    config, names = _Config('previous-session'), ['Admin', 'Work']
    assert startup_session_index(config, names) == 0
    choose_startup_session(config, names, 2)
    assert config.settings == {
        STARTUP_BEHAVIOR_KEY: 'saved-session', STARTUP_SESSION_KEY: 'Work'}
    assert startup_session_index(config, names) == 2
    choose_startup_session(config, names, 0)
    assert config.settings[STARTUP_BEHAVIOR_KEY] == 'previous-session'


def test_the_session_shown_is_the_one_that_opens():
    assert startup_session_index(_Config('saved-session', 'Gone'), ['Admin']) == 0
    assert startup_session_index(_Config('saved-session'), ['Admin', 'Work']) == 1
    assert startup_session_index(_Config('saved-session'), []) == 0
