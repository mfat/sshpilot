"""Settings migration and default backfill (GTK-free)."""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from .defaults import GROUP_COLOR_DISPLAY_MODES, get_default_config


_MAX_WINDOW_DIMENSION = 16384


def window_dimension(value: Any, default: Optional[int]) -> Optional[int]:
    """A stored window or sidebar size as a sane int, else ``default``."""
    if type(value) is bool:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if number <= 0:
        return default
    return min(number, _MAX_WINDOW_DIMENSION)


def ensure_config_defaults(config: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Ensure newly added keys exist in *config*. Returns (config, updated)."""
    updated = False

    shortcuts = config.get('shortcuts')
    if not isinstance(shortcuts, dict):
        config['shortcuts'] = {}
        updated = True

    terminal_cfg = config.get('terminal')
    if not isinstance(terminal_cfg, dict):
        config['terminal'] = get_default_config().get('terminal', {}).copy()
        terminal_cfg = config['terminal']
        updated = True
    if 'pass_through_mode' not in terminal_cfg:
        terminal_cfg['pass_through_mode'] = False
        updated = True
    elif not isinstance(terminal_cfg['pass_through_mode'], bool):
        terminal_cfg['pass_through_mode'] = bool(terminal_cfg['pass_through_mode'])
        updated = True
    if 'term' not in terminal_cfg:
        terminal_cfg['term'] = None
        updated = True
    else:
        term_value = terminal_cfg['term']
        normalized_term = None
        if isinstance(term_value, str):
            normalized_term = term_value.strip() or None
        elif term_value is None:
            normalized_term = None
        if normalized_term != term_value:
            terminal_cfg['term'] = normalized_term
            updated = True

    encoding_value = terminal_cfg.get('encoding')
    if isinstance(encoding_value, str):
        normalized_encoding = encoding_value.strip()
        if not normalized_encoding:
            normalized_encoding = 'UTF-8'
        if normalized_encoding != encoding_value:
            terminal_cfg['encoding'] = normalized_encoding
            updated = True
    else:
        terminal_cfg['encoding'] = 'UTF-8'
        updated = True

    # macOS Option key passthrough (new setting)
    if 'macos_option_key_passthrough' not in terminal_cfg:
        terminal_cfg['macos_option_key_passthrough'] = False
        updated = True
    elif not isinstance(terminal_cfg['macos_option_key_passthrough'], bool):
        terminal_cfg['macos_option_key_passthrough'] = bool(
            terminal_cfg['macos_option_key_passthrough']
        )
        updated = True

    file_manager_defaults = get_default_config().get('file_manager', {})
    file_manager_cfg = config.get('file_manager')
    if not isinstance(file_manager_cfg, dict):
        config['file_manager'] = file_manager_defaults.copy()
        updated = True
    else:
        for obsolete_key in (
            'force_internal',
            'first_run_prompt_shown',
            # Frontend OpenSSH SFTP backend keepalives/timeouts — unused since
            # the daemon owns the SFTP path (SSH ServerAlive* settings apply).
            'sftp_keepalive_interval',
            'sftp_keepalive_count_max',
            'sftp_connect_timeout',
        ):
            if obsolete_key in file_manager_cfg:
                file_manager_cfg.pop(obsolete_key, None)
                updated = True

        if 'open_externally' not in file_manager_cfg:
            file_manager_cfg['open_externally'] = bool(
                file_manager_defaults.get('open_externally', False)
            )
            updated = True
        elif not isinstance(file_manager_cfg['open_externally'], bool):
            file_manager_cfg['open_externally'] = bool(file_manager_cfg['open_externally'])
            updated = True

        concurrent_default = int(
            file_manager_defaults.get('max_concurrent_transfers', 4) or 4
        )
        concurrent_value = file_manager_cfg.get(
            'max_concurrent_transfers', concurrent_default
        )
        try:
            concurrent_coerced = int(concurrent_value)
        except (TypeError, ValueError):
            concurrent_coerced = concurrent_default
        concurrent_coerced = max(1, min(10, concurrent_coerced))
        if file_manager_cfg.get('max_concurrent_transfers') != concurrent_coerced:
            file_manager_cfg['max_concurrent_transfers'] = concurrent_coerced
            updated = True

        # The single pre-Nautilus zoom step (list 16/24/32/48/64px, grid
        # 48/72/96/128/192px) becomes the nearest per-view Nautilus step.
        legacy_icon_size = file_manager_cfg.pop('icon_size_level', None)
        if legacy_icon_size is not None:
            updated = True
            try:
                legacy_step = max(0, min(4, int(legacy_icon_size)))
            except (TypeError, ValueError):
                legacy_step = None
            if legacy_step is not None:
                file_manager_cfg.setdefault('list_icon_level', (0, 1, 1, 2, 2)[legacy_step])
                file_manager_cfg.setdefault('grid_icon_level', (0, 1, 2, 2, 3)[legacy_step])

        for level_key, max_level in (('list_icon_level', 2), ('grid_icon_level', 4)):
            level_default = int(file_manager_defaults.get(level_key, 1))
            level_value = file_manager_cfg.get(level_key, level_default)
            try:
                coerced_level = int(level_value)
            except (TypeError, ValueError):
                coerced_level = level_default
            clamped_level = max(0, min(max_level, coerced_level))
            if file_manager_cfg.get(level_key) != clamped_level:
                file_manager_cfg[level_key] = clamped_level
                updated = True

    # --- Logging level: migrate from legacy ssh.debug_enabled --------
    logging_cfg = config.get('logging')
    if not isinstance(logging_cfg, dict):
        logging_cfg = {}
        config['logging'] = logging_cfg
        updated = True
    if logging_cfg.get('level') not in ('info', 'debug'):
        # One-shot migration: if the old hidden ssh.debug_enabled key was
        # True, preserve that as the new 'debug' level. Otherwise default
        # to 'info'.
        legacy_ssh = config.get('ssh') if isinstance(config.get('ssh'), dict) else {}
        legacy_debug = bool(legacy_ssh.get('debug_enabled', False)) if legacy_ssh else False
        logging_cfg['level'] = 'debug' if legacy_debug else 'info'
        updated = True

    ui_cfg = config.get('ui')
    if not isinstance(ui_cfg, dict):
        default_ui = get_default_config().get('ui', {}).copy()
        config['ui'] = default_ui
        ui_cfg = default_ui
        updated = True
    display_value = ui_cfg.get('group_color_display') if isinstance(ui_cfg, dict) else None
    if display_value is None:
        # Configs from before the key: keep the dots they always showed
        # (new installs start from get_default_config(), Colored Grips).
        ui_cfg['group_color_display'] = 'dot'
        updated = True
    else:
        if not isinstance(display_value, str):
            display_value = str(display_value)
        normalized = display_value.lower()
        if normalized not in GROUP_COLOR_DISPLAY_MODES:
            normalized = 'fill'
        if ui_cfg.get('group_color_display') != normalized:
            ui_cfg['group_color_display'] = normalized
            updated = True

    # A restored backup can carry any JSON here; GTK needs plain ints, and a
    # wrong type kept the main window from opening on every start.
    for key, default in (('window_width', 1200), ('window_height', 800),
                         ('sidebar_width', None)):
        if key not in ui_cfg:
            continue
        fixed = window_dimension(ui_cfg[key], default)
        if fixed is None:
            del ui_cfg[key]
            updated = True
        elif fixed != ui_cfg[key] or type(ui_cfg[key]) is not int:
            ui_cfg[key] = fixed
            updated = True

    if 'use_group_color_in_tab' not in ui_cfg:
        ui_cfg['use_group_color_in_tab'] = False
        updated = True
    elif not isinstance(ui_cfg['use_group_color_in_tab'], bool):
        ui_cfg['use_group_color_in_tab'] = bool(ui_cfg['use_group_color_in_tab'])
        updated = True

    if 'use_group_color_in_terminal' not in ui_cfg:
        ui_cfg['use_group_color_in_terminal'] = False
        updated = True
    elif not isinstance(ui_cfg['use_group_color_in_terminal'], bool):
        ui_cfg['use_group_color_in_terminal'] = bool(ui_cfg['use_group_color_in_terminal'])
        updated = True

    # ``connection_sort_last`` used to persist the sidebar sort preset. The sort
    # is a UI-only overlay that the daemon projection drops on every refresh, so
    # restoring it made the button advertise an order that was never applied.
    if 'connection_sort_last' in ui_cfg:
        del ui_cfg['connection_sort_last']
        updated = True

    # Renamed: sidebar-only monospace → whole-interface monospace.
    if 'sidebar_monospace_font' in ui_cfg:
        if 'monospace_font' not in ui_cfg:
            ui_cfg['monospace_font'] = bool(ui_cfg.get('sidebar_monospace_font'))
        del ui_cfg['sidebar_monospace_font']
        updated = True
    elif 'monospace_font' not in ui_cfg:
        ui_cfg['monospace_font'] = False
        updated = True
    elif not isinstance(ui_cfg.get('monospace_font'), bool):
        ui_cfg['monospace_font'] = bool(ui_cfg.get('monospace_font'))
        updated = True

    # Sidebar presentation mode: 'full' | 'compact'. Icon-strip ("minimal")
    # is retired — existing installs that persisted it (or minimize-on-
    # terminal-open) wake up in full mode.
    if 'sidebar_mode' not in ui_cfg:
        ui_cfg['sidebar_mode'] = 'full'
        updated = True
    else:
        mode = str(ui_cfg.get('sidebar_mode', 'full')).lower()
        if mode == 'minimal' or mode not in ('full', 'compact'):
            mode = 'full'
        if ui_cfg.get('sidebar_mode') != mode:
            ui_cfg['sidebar_mode'] = mode
            updated = True
    if str(ui_cfg.get('sidebar_on_terminal_open', 'none')).lower() == 'minimize':
        ui_cfg['sidebar_on_terminal_open'] = 'none'
        updated = True
    if ui_cfg.get('sidebar_minimize_on_connect'):
        ui_cfg['sidebar_minimize_on_connect'] = False
        updated = True

    ssh_cfg = config.get('ssh')
    if not isinstance(ssh_cfg, dict):
        default_ssh = get_default_config().get('ssh', {}).copy()
        config['ssh'] = default_ssh
        updated = True
        ssh_cfg = config['ssh']
    elif 'apply_advanced' in ssh_cfg:
        del ssh_cfg['apply_advanced']
        updated = True
    if 'use_isolated_config' not in ssh_cfg:
        ssh_cfg['use_isolated_config'] = False
        updated = True
    elif not isinstance(ssh_cfg['use_isolated_config'], bool):
        ssh_cfg['use_isolated_config'] = bool(ssh_cfg['use_isolated_config'])
        updated = True

    if not isinstance(config.get('command_blocks'), dict):
        config['command_blocks'] = get_default_config()['command_blocks'].copy()
        updated = True
    else:
        cb = config['command_blocks']
        if not isinstance(cb.get('folders'), list):
            cb['folders'] = []
            updated = True
        if not isinstance(cb.get('commands'), list):
            cb['commands'] = []
            updated = True
        if 'insert_only' not in cb:
            cb['insert_only'] = False
            updated = True
        if 'auto_hide_sidebar' not in cb:
            cb['auto_hide_sidebar'] = False
            updated = True

    return config, updated
