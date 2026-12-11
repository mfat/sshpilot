"""
Configuration Manager for sshPilot
Handles application settings, themes, and preferences
"""

import json
import logging
import os
import shutil
import tempfile
from copy import deepcopy
from typing import Any, Dict, List, Optional, Tuple


from gi.repository import Gio, GObject
from .platform.fs import makedirs_private
from .platform.locking import settings_transaction_lock
from .platform_utils import get_config_dir
from .custom_terminal_themes import (
    CUSTOM_THEMES_SETTING,
    load_custom_themes,
    new_custom_theme_key,
    normalize_terminal_theme,
)
from sshpilot.core.settings import (
    window_dimension,
    CONFIG_VERSION as _CORE_CONFIG_VERSION,
    SettingsFileError,
    ensure_config_defaults as _ensure_config_defaults_core,
    get_default_config as _get_default_config_core,
    ssh_config_from_settings as _ssh_config_from_settings_core,
    upgrade_settings,
)
from sshpilot.core.settings.defaults import TERMINAL_PANE_CHOICES

logger = logging.getLogger(__name__)

# Increment this whenever the configuration format changes
CONFIG_VERSION = _CORE_CONFIG_VERSION


class Config(GObject.Object):
    """Configuration manager for sshPilot"""
    
    __gsignals__ = {
        'setting-changed': (GObject.SignalFlags.RUN_FIRST, None, (str, object)),
    }
    
    def __init__(self):
        super().__init__()
        
        # config.json is the only settings store: the daemon and core read it
        # directly, so a second store would split the settings between them.
        self.config_file = os.path.join(get_config_dir(), 'config.json')
        self.config_data = self.load_json_config()
        # config.json is also mutated by the daemon. Track the tree observed
        # at load time so frontend saves can merge only their changed keys.
        self._config_snapshot = deepcopy(self.config_data)
        self._import_legacy_gsettings()
        
        self.terminal_themes = self.load_builtin_themes()
        self.builtin_theme_keys = frozenset(self.terminal_themes)
        self._reload_custom_themes()

    def _import_legacy_gsettings(self) -> None:
        """Move values a stale ``io.github.mfat.sshpilot`` schema holds into JSON.

        Older builds read and wrote some keys through GSettings whenever that
        schema was installed, so user changes to them live in dconf. Each
        user-set key is copied into config.json and then reset in dconf, which
        makes the import run once without a marker key.
        """
        try:
            source = Gio.SettingsSchemaSource.get_default()
            schema = source.lookup('io.github.mfat.sshpilot', True) if source else None
            if schema is None:
                return
            settings = Gio.Settings.new_full(schema, None, None)
            imported = []
            for gsettings_key in schema.list_keys():
                user_value = settings.get_user_value(gsettings_key)
                if user_value is None:
                    continue
                # Legacy lookups mapped ``a.b`` to ``a-b``; only JSON keys that
                # mapped onto a schema key were ever stored in dconf.
                section, _, name = gsettings_key.partition('-')
                section_data = self.config_data.get(section)
                if isinstance(section_data, dict) and name in section_data:
                    section_data[name] = user_value.unpack()
                    imported.append(gsettings_key)
            if not imported:
                return
            self.save_json_config()
            for gsettings_key in imported:
                settings.reset(gsettings_key)
            Gio.Settings.sync()
            logger.info("Imported legacy GSettings keys into config.json: %s",
                        ", ".join(imported))
        except Exception as e:
            logger.warning(f"Could not import legacy GSettings values: {e}")

    def load_json_config(self) -> Dict[str, Any]:
        """Load configuration from JSON file.

        An older tree is upgraded in memory (``core.settings.versioning``);
        the daemon upgrades the file itself, keeping a backup, when it starts.
        A file this build cannot use — malformed, newer, or with no upgrade
        path — is left untouched and the session runs on defaults;
        ``save_json_config`` re-checks the file and refuses to write over it.
        """
        try:
            if not os.path.exists(self.config_file):
                # Create default config
                default_config = self.get_default_config()
                self.save_json_config(default_config)
                return default_config
            with open(self.config_file, encoding="utf-8") as f:
                config = json.load(f)
            if not isinstance(config, dict):
                raise SettingsFileError("The settings file is not a settings object")
            config, _stored = upgrade_settings(config)
        except (SettingsFileError, ValueError) as e:
            logger.error(
                "config.json not loaded (%s); using defaults and leaving the file unchanged",
                e,
            )
            return self.get_default_config()
        except Exception as e:
            logger.error(f"Failed to load JSON config: {e}")
            return self.get_default_config()
        config, updated = self._ensure_config_defaults(config)
        if updated:
            self.save_json_config(config)
        return config

    def _require_current_file_on_disk(self) -> None:
        """Raise unless config.json is absent or a usable current-version tree.

        Called under the transaction lock before any write. An older file is
        the daemon's to upgrade (it keeps the original as a backup first); a
        malformed or newer one must survive unchanged.
        """
        if not os.path.exists(self.config_file):
            return
        try:
            with open(self.config_file, encoding="utf-8") as handle:
                on_disk = json.load(handle)
        except (OSError, ValueError) as exc:
            raise SettingsFileError("config.json is unreadable") from exc
        if not isinstance(on_disk, dict):
            raise SettingsFileError("config.json is not a settings object")
        _tree, stored = upgrade_settings(on_disk)
        if stored != CONFIG_VERSION:
            raise SettingsFileError(
                f"config.json is still at version {stored}; not writing until it is upgraded"
            )

    def read_json_config_strict(self) -> Dict[str, Any]:
        """Read JSON state without replacing malformed input with defaults.

        Authoritative daemon reload uses this path so a partial external write
        cannot turn the last-known-good connection snapshot into defaults.
        Read-only: an older tree is upgraded in memory, and a newer or
        unknown version raises like malformed input.
        """

        if not os.path.exists(self.config_file):
            return self.get_default_config()
        with open(self.config_file, encoding="utf-8") as config_file:
            config = json.load(config_file)
        if not isinstance(config, dict):
            raise ValueError("configuration root must be an object")
        config, _stored = upgrade_settings(config)
        config, _updated = self._ensure_config_defaults(config)
        return config

    def reload_json_cache_strict(self) -> Dict[str, Any]:
        """Refresh ``config_data`` from the authoritative JSON file in place.

        Used after a daemon-owned mutation (SSH overrides) so the legacy
        in-memory cache reflects the authoritative file instead of a stale tree
        that a later ``save_json_config`` would clobber daemon state with.

        Strict, read-only: raises on malformed input, performs no save, and
        emits no mutation signals.
        """
        config = self.read_json_config_strict()
        self.config_data = config
        self._config_snapshot = deepcopy(config)
        self._reload_custom_themes()
        return config

    def save_json_config(
        self,
        config_data: Optional[Dict[str, Any]] = None,
        *,
        raise_on_error: bool = False,
    ) -> bool:
        """Atomically save configuration JSON with restrictive permissions."""
        try:
            explicit = config_data is not None
            if config_data is None:
                config_data = self.config_data

            with settings_transaction_lock(self.config_file):
                # Never write over a file this build cannot use, or an older
                # one before the daemon has backed it up and upgraded it.
                # Raises -> save refused, file unchanged.
                self._require_current_file_on_disk()
                if not explicit:
                    config_data = self._merge_config_changes_with_disk(config_data)

                directory = os.path.dirname(self.config_file) or '.'
                makedirs_private(directory)
                try:
                    os.chmod(directory, 0o700)
                except OSError:
                    pass
                if os.path.lexists(self.config_file) and os.path.islink(self.config_file):
                    raise OSError("refusing to replace a symlinked configuration file")

                backup_file = f"{self.config_file}.bak"
                if os.path.exists(self.config_file) and not os.path.exists(backup_file):
                    shutil.copy2(self.config_file, backup_file)
                    os.chmod(backup_file, 0o600)

                fd, temporary = tempfile.mkstemp(
                    dir=directory,
                    prefix='.sshpilot-config-',
                    suffix='.tmp',
                )
                try:
                    if hasattr(os, 'fchmod'):  # absent on Windows before 3.13
                        os.fchmod(fd, 0o600)
                    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                        json.dump(config_data, handle, indent=2)
                        handle.write('\n')
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temporary, self.config_file)
                except Exception:
                    try:
                        os.unlink(temporary)
                    except OSError:
                        pass
                    raise

                os.chmod(self.config_file, 0o600)
                try:
                    directory_fd = os.open(directory, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    pass
                self.config_data = config_data
                self._config_snapshot = deepcopy(config_data)

            logger.debug("Configuration saved to JSON file")
            return True
        except Exception as e:
            logger.error(f"Failed to save JSON config: {e}")
            if raise_on_error:
                raise
            return False

    def _merge_config_changes_with_disk(self, current: Dict[str, Any]) -> Dict[str, Any]:
        """Apply this process's changed keys to the latest daemon tree.

        The lock is held by :meth:`save_json_config`. This is a semantic
        patch merge, not a reload-before-write workaround: the baseline and
        changed tree identify exactly which keys this frontend changed, while
        unrelated daemon keys are retained from the locked current file.
        """
        baseline = getattr(self, "_config_snapshot", None)
        if not isinstance(baseline, dict) or not os.path.exists(self.config_file):
            return current
        try:
            with open(self.config_file, encoding='utf-8') as handle:
                latest = json.load(handle)
            if not isinstance(latest, dict):
                return current
        except (OSError, ValueError):
            return current

        def merge(base, changed, target):
            if isinstance(base, dict) and isinstance(changed, dict) and isinstance(target, dict):
                for key in set(base) | set(changed):
                    if key not in changed:
                        target.pop(key, None)
                    elif key not in base:
                        target[key] = deepcopy(changed[key])
                    elif base[key] != changed[key]:
                        if isinstance(base[key], dict) and isinstance(changed[key], dict):
                            child = target.get(key)
                            if not isinstance(child, dict):
                                child = {}
                                target[key] = child
                            merge(base[key], changed[key], child)
                        else:
                            target[key] = deepcopy(changed[key])
                return target
            return deepcopy(changed)

        return merge(baseline, current, latest)

    # Shortcut helpers (get_shortcut_overrides / get_shortcut_override /
    # set_shortcut_override) live further down — the canonical versions read
    # config_data directly and persist + emit change signals.

    def get_default_config(self) -> Dict[str, Any]:
        """Get default configuration values"""
        return _get_default_config_core()

    def load_builtin_themes(self) -> Dict[str, Dict[str, str]]:
        """Load built-in terminal themes"""
        return {
            'default': {
                'name': 'Default',
                'foreground': '#FFFFFF',
                'background': '#000000',
                'cursor_color': '#FFFFFF',
                'highlight_background': '#4A90E2',
                'highlight_foreground': '#FFFFFF',
                'palette': [
                    '#000000', '#CC0000', '#4E9A06', '#C4A000',
                    '#3465A4', '#75507B', '#06989A', '#D3D7CF',
                    '#555753', '#EF2929', '#8AE234', '#FCE94F',
                    '#729FCF', '#AD7FA8', '#34E2E2', '#EEEEEC'
                ]
            },
            'dark': {
                'name': 'Dark',
                'foreground': '#F8F8F2',
                'background': '#282A36',
                'cursor_color': '#F8F8F2',
                'highlight_background': '#44475A',
                'highlight_foreground': '#F8F8F2',
                'palette': [
                    '#000000', '#FF5555', '#50FA7B', '#F1FA8C',
                    '#BD93F9', '#FF79C6', '#8BE9FD', '#BFBFBF',
                    '#4D4D4D', '#FF6E67', '#5AF78E', '#F4F99D',
                    '#CAA9FA', '#FF92D0', '#9AEDFE', '#E6E6E6'
                ]
            },
            'light': {
                'name': 'Light',
                'foreground': '#2E3436',
                'background': '#FFFFFF',
                'cursor_color': '#2E3436',
                'highlight_background': '#C4E3F3',
                'highlight_foreground': '#2E3436',
                'palette': [
                    '#2E3436', '#CC0000', '#4E9A06', '#C4A000',
                    '#3465A4', '#75507B', '#06989A', '#D3D7CF',
                    '#555753', '#EF2929', '#8AE234', '#FCE94F',
                    '#729FCF', '#AD7FA8', '#34E2E2', '#EEEEEC'
                ]
            },
            'black_on_white': {
                'name': 'Black on White',
                'foreground': '#000000',
                'background': '#FFFFFF',
                'cursor_color': '#000000',
                'highlight_background': '#C4E3F3',
                'highlight_foreground': '#000000',
                'palette': [
                    '#000000', '#CC0000', '#4E9A06', '#C4A000',
                    '#3465A4', '#75507B', '#06989A', '#D3D7CF',
                    '#555753', '#EF2929', '#8AE234', '#FCE94F',
                    '#729FCF', '#AD7FA8', '#34E2E2', '#EEEEEC'
                ]
            },
            'solarized_dark': {
                'name': 'Solarized Dark',
                'foreground': '#839496',
                'background': '#002B36',
                'cursor_color': '#839496',
                'highlight_background': '#073642',
                'highlight_foreground': '#839496',
                'palette': [
                    '#073642', '#DC322F', '#859900', '#B58900',
                    '#268BD2', '#D33682', '#2AA198', '#EEE8D5',
                    '#002B36', '#CB4B16', '#586E75', '#657B83',
                    '#839496', '#6C71C4', '#93A1A1', '#FDF6E3'
                ]
            },
            'solarized_light': {
                'name': 'Solarized Light',
                'foreground': '#657B83',
                'background': '#FDF6E3',
                'cursor_color': '#657B83',
                'highlight_background': '#EEE8D5',
                'highlight_foreground': '#657B83',
                'palette': [
                    '#073642', '#DC322F', '#859900', '#B58900',
                    '#268BD2', '#D33682', '#2AA198', '#EEE8D5',
                    '#002B36', '#CB4B16', '#586E75', '#657B83',
                    '#839496', '#6C71C4', '#93A1A1', '#FDF6E3'
                ]
            },
            'monokai': {
                'name': 'Monokai',
                'foreground': '#F8F8F2',
                'background': '#272822',
                'cursor_color': '#F8F8F0',
                'highlight_background': '#49483E',
                'highlight_foreground': '#F8F8F2',
                'palette': [
                    '#272822', '#F92672', '#A6E22E', '#F4BF75',
                    '#66D9EF', '#AE81FF', '#A1EFE4', '#F8F8F2',
                    '#75715E', '#F92672', '#A6E22E', '#F4BF75',
                    '#66D9EF', '#AE81FF', '#A1EFE4', '#F9F8F5'
                ]
            },
            'dracula': {
                'name': 'Dracula',
                'foreground': '#F8F8F2',
                'background': '#282A36',
                'cursor_color': '#F8F8F0',
                'highlight_background': '#44475A',
                'highlight_foreground': '#F8F8F2',
                'palette': [
                    '#000000', '#FF5555', '#50FA7B', '#F1FA8C',
                    '#BD93F9', '#FF79C6', '#8BE9FD', '#BFBFBF',
                    '#4D4D4D', '#FF6E67', '#5AF78E', '#F4F99D',
                    '#CAA9FA', '#FF92D0', '#9AEDFE', '#E6E6E6'
                ]
            },
            'nord': {
                'name': 'Nord',
                'foreground': '#D8DEE9',
                'background': '#2E3440',
                'cursor_color': '#D8DEE9',
                'highlight_background': '#4C566A',
                'highlight_foreground': '#ECEFF4',
                'palette': [
                    '#3B4252', '#BF616A', '#A3BE8C', '#EBCB8B',
                    '#81A1C1', '#B48EAD', '#88C0D0', '#E5E9F0',
                    '#4C566A', '#BF616A', '#A3BE8C', '#EBCB8B',
                    '#81A1C1', '#B48EAD', '#8FBCBB', '#ECEFF4'
                ]
            },
            # Additional popular themes
            'gruvbox_dark': {
                'name': 'Gruvbox Dark',
                'foreground': '#EBDBB2',
                'background': '#282828',
                'cursor_color': '#EBDBB2',
                'highlight_background': '#3C3836',
                'highlight_foreground': '#EBDBB2',
                'palette': [
                    '#282828', '#CC241D', '#98971A', '#D79921',
                    '#458588', '#B16286', '#689D6A', '#A89984',
                    '#928374', '#FB4934', '#B8BB26', '#FABD2F',
                    '#83A598', '#D3869B', '#8EC07C', '#EBDBB2'
                ]
            },
            'one_dark': {
                'name': 'One Dark',
                'foreground': '#ABB2BF',
                'background': '#282C34',
                'cursor_color': '#528BFF',
                'highlight_background': '#3E4451',
                'highlight_foreground': '#ABB2BF',
                'palette': [
                    '#282C34', '#E06C75', '#98C379', '#E5C07B',
                    '#61AFEF', '#C678DD', '#56B6C2', '#ABB2BF',
                    '#5C6370', '#E06C75', '#98C379', '#E5C07B',
                    '#61AFEF', '#C678DD', '#56B6C2', '#FFFFFF'
                ]
            },
            'tomorrow_night': {
                'name': 'Tomorrow Night',
                'foreground': '#C5C8C6',
                'background': '#1D1F21',
                'cursor_color': '#AEAFAD',
                'highlight_background': '#373B41',
                'highlight_foreground': '#C5C8C6',
                'palette': [
                    '#1D1F21', '#CC6666', '#B5BD68', '#F0C674',
                    '#81A2BE', '#B294BB', '#8ABEB7', '#C5C8C6',
                    '#969896', '#CC6666', '#B5BD68', '#F0C674',
                    '#81A2BE', '#B294BB', '#8ABEB7', '#FFFFFF'
                ]
            },
            'material_dark': {
                'name': 'Material Dark',
                'foreground': '#EEFFFF',
                'background': '#263238',
                'cursor_color': '#FFCC00',
                'highlight_background': '#314549',
                'highlight_foreground': '#EEFFFF',
                'palette': [
                    '#000000', '#FF5370', '#C3E88D', '#FFCB6B',
                    '#82AAFF', '#C792EA', '#89DDFF', '#EEFFFF',
                    '#546E7A', '#FF5370', '#C3E88D', '#FFCB6B',
                    '#82AAFF', '#C792EA', '#89DDFF', '#FFFFFF'
                ]
            },
            'rose_pine': {
                'name': 'Rosé Pine',
                'foreground': '#e0def4',
                'background': '#191724',
                'cursor_color': '#524f67',
                'highlight_background': '#26233a',
                'highlight_foreground': '#e0def4',
                'palette': [
                    '#191724', '#eb6f92', '#31748f', '#f6c177',
                    '#9ccfd8', '#c4a7e7', '#ebbcba', '#e0def4',
                    '#6e6a86', '#eb6f92', '#31748f', '#f6c177',
                    '#9ccfd8', '#c4a7e7', '#ebbcba', '#e0def4'
                ]
            },
            'rose_pine_moon': {
                'name': 'Rosé Pine Moon',
                'foreground': '#e0def4',
                'background': '#232136',
                'cursor_color': '#56526e',
                'highlight_background': '#393552',
                'highlight_foreground': '#e0def4',
                'palette': [
                    '#232136', '#eb6f92', '#3e8fb0', '#f6c177',
                    '#9ccfd8', '#c4a7e7', '#ea9a97', '#e0def4',
                    '#6e6a86', '#eb6f92', '#3e8fb0', '#f6c177',
                    '#9ccfd8', '#c4a7e7', '#ea9a97', '#e0def4'
                ]
            },
            'rose_pine_dawn': {
                'name': 'Rosé Pine Dawn',
                'foreground': '#464261',
                'background': '#faf4ed',
                'cursor_color': '#cecacd',
                'highlight_background': '#f2e9e1',
                'highlight_foreground': '#464261',
                'palette': [
                    '#faf4ed', '#b4637a', '#286983', '#ea9d34',
                    '#56949f', '#907aa9', '#d7827e', '#464261',
                    '#9893a5', '#b4637a', '#286983', '#ea9d34',
                    '#56949f', '#907aa9', '#d7827e', '#464261'
                ]
            },
            'catppuccin_latte': {
                'name': 'Catppuccin Latte',
                'foreground': '#4c4f69',
                'background': '#eff1f5',
                'cursor_color': '#dc8a78',
                'highlight_background': '#ccd0da',
                'highlight_foreground': '#4c4f69',
                'palette': [
                    '#5c5f77', '#d20f39', '#40a02b', '#df8e1d',
                    '#1e66f5', '#8839ef', '#179299', '#acb0be',
                    '#6c6f85', '#d20f39', '#40a02b', '#df8e1d',
                    '#1e66f5', '#8839ef', '#179299', '#bcc0cc'
                ]
            },
            'catppuccin_frappe': {
                'name': 'Catppuccin Frappé',
                'foreground': '#c6d0f5',
                'background': '#303446',
                'cursor_color': '#f2d5cf',
                'highlight_background': '#414559',
                'highlight_foreground': '#c6d0f5',
                'palette': [
                    '#51576d', '#e78284', '#a6d189', '#e5c890',
                    '#8caaee', '#ca9ee6', '#81c8be', '#b5bfe2',
                    '#626880', '#e78284', '#a6d189', '#e5c890',
                    '#8caaee', '#ca9ee6', '#81c8be', '#a5adce'
                ]
            },
            'catppuccin_macchiato': {
                'name': 'Catppuccin Macchiato',
                'foreground': '#cad3f5',
                'background': '#24273a',
                'cursor_color': '#f4dbd6',
                'highlight_background': '#363a4f',
                'highlight_foreground': '#cad3f5',
                'palette': [
                    '#494d64', '#ed8796', '#a6da95', '#eed49f',
                    '#8aadf4', '#c6a0f6', '#8bd5ca', '#b8c0e0',
                    '#5b6078', '#ed8796', '#a6da95', '#eed49f',
                    '#8aadf4', '#c6a0f6', '#8bd5ca', '#a5adcb'
                ]
            },
            'catppuccin_mocha': {
                'name': 'Catppuccin Mocha',
                'foreground': '#cdd6f4',
                'background': '#1e1e2e',
                'cursor_color': '#f5e0dc',
                'highlight_background': '#313244',
                'highlight_foreground': '#cdd6f4',
                'palette': [
                    '#45475a', '#f38ba8', '#a6e3a1', '#f9e2af',
                    '#89b4fa', '#cba6f7', '#94e2d5', '#bac2de',
                    '#585b70', '#f38ba8', '#a6e3a1', '#f9e2af',
                    '#89b4fa', '#cba6f7', '#94e2d5', '#a6adc8'
                ]
            }
        }

    def get_setting(self, key: str, default=None):
        """Get a setting value"""
        try:
            value = self.config_data
            for k in key.split('.'):
                if isinstance(value, dict) and k in value:
                    value = value[k]
                else:
                    return default
            return value
        except Exception as e:
            logger.error(f"Failed to get setting {key}: {e}")
            return default

    def set_setting(self, key: str, value: Any):
        """Set a setting value"""
        try:
            keys = key.split('.')
            current = self.config_data
            for k in keys[:-1]:
                if k not in current or not isinstance(current[k], dict):
                    current[k] = {}
                current = current[k]
            current[keys[-1]] = value
            self.save_json_config()
            
            # Emit signal
            self.emit('setting-changed', key, value)
            
            logger.debug(f"Setting {key} = {value}")
            
        except Exception as e:
            logger.error(f"Failed to set setting {key}: {e}")

    def get_terminal_profile(self, theme_name: Optional[str] = None) -> Dict[str, str]:
        """Get terminal theme profile"""
        if theme_name is None:
            theme_name = self.get_setting('terminal.theme', 'default')
        
        if theme_name in self.terminal_themes:
            theme = self.terminal_themes[theme_name].copy()
        else:
            logger.warning(f"Theme {theme_name} not found, using default")
            theme = self.terminal_themes['default'].copy()
        
        # Add font setting
        theme['font'] = self.get_setting('terminal.font', 'Monospace 12')
        
        return theme

    def get_available_themes(self) -> Dict[str, str]:
        """Get list of available themes"""
        return {name: theme['name'] for name, theme in self.terminal_themes.items()}

    # --- Per-connection metadata helpers ---
    def bind_connection_identities(self, connections) -> None:
        """No-op retained for backwards compatibility."""
        return None

    def get_connection_meta(self, key: str) -> Dict[str, Any]:
        """Return metadata for a connection by nickname / ID."""
        try:
            meta_all = self.get_setting('connections_meta', {})
            if isinstance(meta_all, dict):
                value = meta_all.get(str(key or ''), {})
                return value if isinstance(value, dict) else {}
        except Exception:
            pass
        return {}

    def set_connection_meta(self, key: str, meta: Dict[str, Any]):
        """Store metadata for a connection by nickname / ID."""
        try:
            meta_all = self.get_setting('connections_meta', {})
            if not isinstance(meta_all, dict):
                meta_all = {}
            meta_all[str(key or '')] = meta or {}
            self.set_setting('connections_meta', meta_all)
        except Exception:
            logger.error(f"Failed to persist connection meta for {key}")

    def pin_connection(self, nickname: str) -> None:
        """Mark a connection as pinned to the start page."""
        meta = self.get_connection_meta(nickname)
        meta['pinned'] = True
        self.set_connection_meta(nickname, meta)

    def unpin_connection(self, nickname: str) -> None:
        """Remove a connection's pinned flag."""
        meta = self.get_connection_meta(nickname)
        meta.pop('pinned', None)
        self.set_connection_meta(nickname, meta)

    def is_pinned(self, nickname: str) -> bool:
        """Return True if the connection is pinned to the start page."""
        return bool(self.get_connection_meta(nickname).get('pinned', False))

    def get_pinned_nicknames(self) -> list:
        """Return pinned display nicknames."""
        try:
            meta_all = self.get_setting('connections_meta', {})
            if not isinstance(meta_all, dict):
                return []
            return [
                k for k, v in meta_all.items()
                if isinstance(v, dict) and v.get('pinned')
            ]
        except Exception:
            return []

    def get_connection_tags(self, nickname: str) -> list:
        """Return the list of string tags for a connection (empty if none)."""
        tags = self.get_connection_meta(nickname).get('tags', [])
        if isinstance(tags, list):
            return [str(t).strip() for t in tags if str(t).strip()]
        return []

    def set_connection_tags(self, nickname: str, tags: list) -> None:
        """Persist tags for a connection; removes the key when empty."""
        meta = self.get_connection_meta(nickname)
        cleaned = [str(t).strip() for t in (tags or []) if str(t).strip()]
        if cleaned:
            meta['tags'] = cleaned
        else:
            meta.pop('tags', None)
        self.set_connection_meta(nickname, meta)

    def get_all_tags(self) -> list:
        """Return all distinct tags across connections with usage counts.

        Case-insensitive merge (first-seen casing wins), sorted alphabetically.
        Returns a list of (display_tag, connection_count) tuples.
        """
        from .tag_groups import compute_tag_groups

        tag_map = {}
        meta_all = self.get_setting('connections_meta', {})
        if isinstance(meta_all, dict):
            for connection_key, meta in meta_all.items():
                if isinstance(meta, dict) and isinstance(meta.get('tags'), list):
                    nickname = connection_key
                    tag_map[nickname] = meta['tags']
        return [(tag, len(nicks)) for tag, nicks in compute_tag_groups(tag_map)]

    def rename_tag(self, old_tag: str, new_tag: str) -> int:
        """Rename *old_tag* to *new_tag* on every connection.

        Matches case-insensitively and de-duplicates per connection (renaming
        onto an existing tag merges). Returns the number of connections
        changed.
        """
        from .tag_groups import rename_tag_in_list

        old_key = str(old_tag).casefold()
        new_name = str(new_tag).strip()
        if not new_name:
            return 0
        changed_count = 0
        meta_all = self.get_setting('connections_meta', {})
        if not isinstance(meta_all, dict):
            return 0
        for nickname, meta in list(meta_all.items()):
            if not isinstance(meta, dict):
                continue
            tags = meta.get('tags')
            if not isinstance(tags, list) or not tags:
                continue
            new_tags, changed = rename_tag_in_list(tags, old_key, new_name)
            if changed:
                self.set_connection_tags(nickname, new_tags)
                changed_count += 1
        return changed_count

    def _reload_custom_themes(self) -> None:
        """Rebuild ``terminal_themes`` as the built-ins plus valid custom themes."""
        if not hasattr(self, 'builtin_theme_keys'):
            return  # still in __init__, before the built-ins are loaded
        themes = {
            key: theme
            for key, theme in self.terminal_themes.items()
            if key in self.builtin_theme_keys
        }
        themes.update(
            load_custom_themes(
                self.get_setting(CUSTOM_THEMES_SETTING, {}), self.builtin_theme_keys
            )
        )
        self.terminal_themes = themes

    def custom_theme_keys(self) -> List[str]:
        """Keys of the loaded custom themes, oldest first."""
        return [key for key in self.terminal_themes if key not in self.builtin_theme_keys]

    def is_custom_theme(self, key: str) -> bool:
        return key in self.terminal_themes and key not in self.builtin_theme_keys

    def _store_custom_themes(self, themes: Dict[str, Dict[str, Any]]) -> None:
        # Update the catalog before the setting signal fires, so listeners
        # that rebuild pickers or repaint terminals see the new themes.
        self.terminal_themes = {
            key: theme
            for key, theme in self.terminal_themes.items()
            if key in self.builtin_theme_keys
        }
        self.terminal_themes.update(themes)
        self.set_setting(CUSTOM_THEMES_SETTING, deepcopy(themes))

    def save_custom_theme(
        self, theme_data: Dict[str, Any], key: Optional[str] = None
    ) -> Optional[str]:
        """Add a custom theme, or replace the one stored under *key*.

        Returns the theme's key, or ``None`` when *theme_data* is invalid or
        *key* names a built-in theme.
        """
        theme = normalize_terminal_theme(theme_data)
        if theme is None or (key is not None and key in self.builtin_theme_keys):
            return None
        themes = {k: self.terminal_themes[k] for k in self.custom_theme_keys()}
        if key is None:
            key = new_custom_theme_key(theme['name'], set(self.terminal_themes))
        themes[key] = theme
        self._store_custom_themes(themes)
        logger.info("Saved custom terminal theme %s", key)
        return key

    def add_custom_theme(self, name: str, theme_data: Dict[str, str]):
        """Add a custom theme under the key *name* (used by config import)."""
        if name in self.builtin_theme_keys:
            return
        if self.save_custom_theme(theme_data, key=name) is None:
            logger.warning("Ignored invalid custom theme: %s", name)

    def remove_custom_theme(self, name: str):
        """Remove a custom theme; a terminal using it falls back to the default."""
        if not self.is_custom_theme(name):
            return
        # Switch first, so nothing repaints with a theme that is already gone.
        if self.get_setting('terminal.theme', 'default') == name:
            self.set_setting('terminal.theme', 'default')
        themes = {
            k: self.terminal_themes[k] for k in self.custom_theme_keys() if k != name
        }
        self._store_custom_themes(themes)
        logger.info("Removed custom terminal theme %s", name)

    def get_window_geometry(self) -> Dict[str, int]:
        """Get saved window geometry (the default size when not remembering it)"""
        remember = self.get_setting('ui.remember_window_size', True)
        width = window_dimension(self.get_setting('ui.window_width', 1200), 1200)
        height = window_dimension(self.get_setting('ui.window_height', 800), 800)
        return {
            'width': width if remember else 1200,
            'height': height if remember else 800,
            'sidebar_width': window_dimension(self.get_setting('ui.sidebar_width', 300), 300),
        }

    def save_window_geometry(self, width: int, height: int, sidebar_width: Optional[int] = None):
        """Save window geometry"""
        if self.get_setting('ui.remember_window_size', True):
            self.set_setting('ui.window_width', width)
            self.set_setting('ui.window_height', height)
            if sidebar_width is not None:
                self.set_setting('ui.sidebar_width', sidebar_width)

    def get_ssh_config(self) -> Dict[str, Any]:
        """Get SSH configuration values with sensible defaults.

        All advanced options persisted under the ``ssh.`` namespace are
        returned so that downstream builders (terminal, file manager, command
        helpers, etc.) can honour the user's preferences. The coercion itself
        lives in ``core.settings`` so the daemon's headless settings shim
        produces exactly the same dict.
        """

        return _ssh_config_from_settings_core(self.get_setting)

    def get_file_manager_config(self) -> Dict[str, Any]:
        """Return configuration relevant to the built-in SFTP file manager."""

        defaults = self.get_default_config().get('file_manager', {})

        def _get_bool(key: str) -> bool:
            value = self.get_setting(f'file_manager.{key}', defaults.get(key, False))
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in {'1', 'true', 'yes', 'on'}:
                    return True
                if lowered in {'0', 'false', 'no', 'off'}:
                    return False
            return bool(value)

        def _get_concurrent_transfers() -> int:
            default_value = int(defaults.get('max_concurrent_transfers', 4) or 4)
            raw_value = self.get_setting(
                'file_manager.max_concurrent_transfers', default_value
            )
            if raw_value in (None, ''):
                return default_value
            try:
                coerced = int(raw_value)
            except (TypeError, ValueError):
                return default_value
            return max(1, min(10, coerced))

        def _get_icon_level(key: str, max_level: int) -> int:
            default_value = int(defaults.get(key, 1))
            raw_value = self.get_setting(f'file_manager.{key}', default_value)
            try:
                coerced = int(raw_value)
            except (TypeError, ValueError):
                return default_value
            return max(0, min(max_level, coerced))

        def _get_terminal_panes() -> str:
            default = defaults.get('terminal_panes', 'none')
            value = self.get_setting('file_manager.terminal_panes', default)
            return value if value in TERMINAL_PANE_CHOICES else default

        return {
            'terminal_panes': _get_terminal_panes(),
            'terminal_follows_navigation': _get_bool('terminal_follows_navigation'),
            'open_externally': _get_bool('open_externally'),
            'single_pane': _get_bool('single_pane'),
            'max_concurrent_transfers': _get_concurrent_transfers(),
            'list_icon_level': _get_icon_level('list_icon_level', 2),
            'grid_icon_level': _get_icon_level('grid_icon_level', 4),
        }

    def get_security_config(self) -> Dict[str, Any]:
        """Get security configuration"""
        return {
            'store_passwords': self.get_setting('security.store_passwords', True),
            'ssh_agent_forwarding': self.get_setting('security.ssh_agent_forwarding', True),
        }

    # Resource monitoring removed

    def reset_to_defaults(self):
        """Reset all settings to defaults"""
        try:
            self.config_data = self.get_default_config()
            self.save_json_config()
            self._reload_custom_themes()
            
            logger.info("Configuration reset to defaults")
            
        except Exception as e:
            logger.error(f"Failed to reset configuration: {e}")

    def export_config(self, file_path: str) -> bool:
        """Export configuration to file"""
        try:
            config_data = self.config_data.copy()
            
            config_data['custom_themes'] = {
                key: self.terminal_themes[key] for key in self.custom_theme_keys()
            }
            
            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(config_data, f, indent=2)
            
            logger.info(f"Configuration exported to {file_path}")
            return True
            
        except Exception as e:
            logger.error(f"Failed to export configuration: {e}")
            return False

    def import_config(self, file_path: str) -> bool:
        """Import configuration from file"""
        try:
            with open(file_path, encoding="utf-8") as f:
                imported_config = json.load(f)
            
            # Import custom themes
            if 'custom_themes' in imported_config:
                for name, theme in imported_config['custom_themes'].items():
                    self.add_custom_theme(name, theme)
                del imported_config['custom_themes']
            
            # Import settings
            for key, value in imported_config.items():
                self.set_setting(key, value)
            
            logger.info(f"Configuration imported from {file_path}")
            return True

        except Exception as e:
            logger.error(f"Failed to import configuration: {e}")
            return False

    # --- Shortcut override helpers ---
    def _ensure_config_defaults(self, config: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        """Ensure newly added keys exist in the provided config dict."""
        return _ensure_config_defaults_core(config)


    def get_shortcut_overrides(self) -> Dict[str, List[str]]:
        """Return a mapping of action names to user-defined shortcut overrides."""
        overrides = self.config_data.get('shortcuts')
        changed = False
        if not isinstance(overrides, dict):
            overrides = {}
            self.config_data['shortcuts'] = overrides
            changed = True

        cleaned: Dict[str, List[str]] = {}
        for action_name, accels in overrides.items():
            if isinstance(accels, list):
                valid_accels = [str(accel) for accel in accels if isinstance(accel, str)]
                if valid_accels != accels:
                    changed = True
                cleaned[action_name] = valid_accels
            elif accels is None:
                changed = True
            else:
                changed = True

        if changed:
            self.config_data['shortcuts'] = cleaned
            self.save_json_config()
            self.emit('setting-changed', 'shortcuts', self._clone_shortcut_overrides(cleaned))

        return self._clone_shortcut_overrides(cleaned)

    def get_shortcut_override(self, action_name: str) -> Optional[List[str]]:
        """Return the stored accelerators for the given action, if any."""
        overrides = self.get_shortcut_overrides()
        shortcuts = overrides.get(action_name)
        if shortcuts is None:
            return None
        return list(shortcuts)

    def set_shortcut_override(self, action_name: str, shortcuts: Optional[List[str]]):
        """Persist user-defined accelerators for a specific action.

        Passing ``None`` removes the stored override, while an empty list is treated
        as an explicit request to disable shortcuts for the action.
        """
        overrides = self.config_data.get('shortcuts')
        if not isinstance(overrides, dict):
            overrides = {}
            self.config_data['shortcuts'] = overrides

        if shortcuts is None:
            if action_name in overrides:
                del overrides[action_name]
                self.save_json_config()
                self.emit('setting-changed', f'shortcuts.{action_name}', None)
                self.emit('setting-changed', 'shortcuts', self._clone_shortcut_overrides(overrides))
            return

        normalized: List[str] = [str(accel) for accel in shortcuts if isinstance(accel, str)]
        overrides[action_name] = normalized
        self.save_json_config()
        self.emit('setting-changed', f'shortcuts.{action_name}', list(normalized))
        self.emit('setting-changed', 'shortcuts', self._clone_shortcut_overrides(overrides))

    def clear_shortcut_overrides(self):
        """Remove all stored shortcut overrides."""
        self.config_data['shortcuts'] = {}
        self.save_json_config()
        self.emit('setting-changed', 'shortcuts', {})

    def _clone_shortcut_overrides(self, overrides: Dict[str, List[str]]) -> Dict[str, List[str]]:
        """Return a shallow copy of the override mapping with cloned accelerator lists."""
        return {action: list(accels) for action, accels in overrides.items()}
