"""ANT-2026-4Z8XTKEI: stored window sizes reach GTK only as sane ints."""

import pytest

from sshpilot.core.settings.migration import ensure_config_defaults, window_dimension


@pytest.mark.parametrize("bad", ["wide", None, [1], {"a": 1}, 99999999999, True, float("inf"), float("nan"), -5, 0])
def test_bad_window_values_become_defaults_or_are_clamped(bad):
    value = window_dimension(bad, 1200)
    assert type(value) is int and 1 <= value <= 16384


def test_migration_repairs_stored_sizes():
    config = {"ui": {"window_width": "wide", "window_height": 99999999999, "sidebar_width": None}}
    config, updated = ensure_config_defaults(config)
    assert updated
    assert config["ui"]["window_width"] == 1200
    assert config["ui"]["window_height"] == 16384
    assert "sidebar_width" not in config["ui"]


def test_migration_keeps_good_sizes():
    config = {"ui": {"window_width": 1000, "window_height": 700, "sidebar_width": 280}}
    config, _ = ensure_config_defaults(config)
    assert (config["ui"]["window_width"], config["ui"]["window_height"], config["ui"]["sidebar_width"]) == (1000, 700, 280)
