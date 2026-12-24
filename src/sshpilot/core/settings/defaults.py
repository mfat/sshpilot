"""GTK-free default application settings.

Plain dict defaults independent of Gio.Settings / GObject / widgets.
Translations and UI state do not belong here.
"""
from __future__ import annotations

import sys
from typing import Any, Dict

CONFIG_VERSION = 6

# Lines moved per discrete mouse-wheel notch (VTE history scroll).  macOS
# already accelerates wheel deltas, so one line per unit matches Terminal.app;
# X11, Wayland and Windows send an unaccelerated +-1 per notch, where 3 matches
# Konsole and Alacritty.
DEFAULT_WHEEL_SCROLL_LINES = 1 if sys.platform == 'darwin' else 3

# file_manager.terminal_panes values: which terminals sit below a file manager.
TERMINAL_PANE_CHOICES = ('none', 'remote', 'local', 'both')

# Sidebar group-colour treatments ('ui.group_color_display'), in the order the
# Preferences combo lists them.
GROUP_COLOR_DISPLAY_MODES = ('fill', 'badge', 'bar', 'dot', 'text', 'grip')


def get_default_config() -> Dict[str, Any]:
    """Return the canonical default configuration tree."""
    return {
        'config_version': CONFIG_VERSION,
        'shortcuts': {},
        # Built-in plugins that are off by default on a fresh install (the
        # user can enable them in Preferences ▸ Plugins). Only seeded when the
        # config file is first created; existing configs are left untouched.
        # Docker Console is on by default since 2026-12 (it was opt-in).
        'plugins': {
            'disabled': [],
        },
        # Lucide icons on a fresh install (since 2026-12). Like the plugins
        # above, only seeded when the file is first created: an existing
        # config without the key keeps the Adwaita icons ('default').
        'icon-theme': 'lucide',
        'terminal': {
            'theme': 'default',
            'font': 'Monospace 12',
            'scrollback_lines': 10000,
            # 'block' | 'ibeam' | 'underline' (VTE's own nicks).
            'cursor_shape': 'block',
            # 'system' (follow GTK) | 'on' | 'off'.
            'cursor_blink': 'system',
            # Colour IPs/MACs/VLANs/interfaces/status in output (see
            # terminal_highlight). Profile: 'generic' | 'cisco-ios' | 'junos'
            # | 'huawei-vrp'.
            'highlight_enabled': False,
            'highlight_profile': 'generic',
            'audible_bell': False,
            'term': None,
            'pass_through_mode': False,
            'copy_on_select': False,
            # Tell the user when a command that ran a while ends in a terminal
            # they are not looking at (needs a shell that reports commands).
            'notify_command_finished': True,
            # Show what programs in such a terminal ask to notify about
            # (OSC 9 and 777).
            'notify_from_programs': True,
            'paste_on_right_click': False,
            # Ask before several pasted lines that would each run at once
            # (terminal_paste_guard.py).
            'warn_multiline_paste': True,
            # Ask about several lines even where they would wait for Enter,
            # local terminals included. Counts only with the one above.
            'warn_multiline_paste_always': False,
            # Discrete mouse-wheel notches (VTE history scroll only).
            'wheel_scroll_lines': DEFAULT_WHEEL_SCROLL_LINES,
            'encoding': 'UTF-8',
            'macos_option_key_passthrough': False,
            # OSC 52 clipboard writes from remote programs: 'never' | 'ask'
            # | 'always' (see terminal_osc52), capped at this many KiB of
            # base64 per copy.
            'osc52_policy': 'ask',
            'osc52_max_kib': 1024,
        },
        'secrets': {
            # Secret storage backend: 'auto' (platform default), 'libsecret',
            # 'keyring', 'pass', 'bitwarden' (the bw CLI; covers self-hosted
            # Vaultwarden too), 'agent' ('agent' = don't store secrets), or a
            # registered custom backend. (Legacy 'vaultwarden' migrates to
            # 'bitwarden'.)
            'backend': 'auto',
            # Session-backed backend (Bitwarden, incl. self-hosted Vaultwarden):
            # minutes of idle before the cached unlock token is dropped and
            # re-unlock is required. 0 = keep until the app exits.
            'session_timeout': 0,
            # Bitwarden CLI account/profile: a path to a `bw` data directory
            # (BITWARDENCLI_APPDATA_DIR). Empty = the default account. Use a
            # separate data dir per account (e.g. a self-hosted Vaultwarden).
            'bitwarden': {
                'profile': '',
            },
            # KeePass (.kdbx) backend: path to the database file and an optional key
            # file. The master password is typed per launch (kept in memory).
            'keepassxc': {
                'database': '',
                'keyfile': '',
            },
        },
        'identity': {
            # Default SSH agent offered to connections. 'auto' = the OS/desktop
            # ssh-agent (inherited via SSH_AUTH_SOCK). A fixed-socket agent
            # (e.g. '1password', or 'custom') is written as a global `Host *`
            # IdentityAgent directive to ~/.ssh/config. The per-connection key is
            # set via IdentityFile, not here.
            'provider': 'auto',
            # Socket path for the 'custom' agent (written as IdentityAgent).
            'agent_socket': '',
        },
        'ui': {
            # Interface language as a locale code ('de'). Empty = follow the
            # system locale. Applied at startup by i18n.apply_language();
            # gettext caches its catalogue, so a change needs a restart.
            'language': '',
            # GSK renderer (Settings ▸ Advanced): 'auto' (GTK decides), 'gl',
            # 'vulkan' (not on macOS) or 'cairo'. Exported as GSK_RENDERER at
            # startup by renderer_preference.apply(); needs a restart.
            'renderer': 'auto',
            # macOS only (Settings ▸ Advanced ▸ Graphics), workarounds for
            # windows that show what is behind them (gaphor#4245):
            # GSK_DEBUG=full-redraw at startup, and a 1px corner on
            # maximized/full screen windows (window_corners.py, live).
            'full_redraw': False,
            'macos_rounded_corners': True,
            'show_hostname': True,
            'auto_focus_terminal': True,
            'confirm_close_tabs': True,
            'remember_window_size': True,
            'window_width': 1200,
            'window_height': 800,
            'sidebar_width': 300,
            # Connection-list presentation: 'full' (chrome + prefs) or
            # 'compact' (title-only flat rows; other sidebar toggles ignored).
            'sidebar_mode': 'full',
            # New installs: the drag grips carry the group colour. Existing
            # configs keep the mode they have (migration fills a missing key
            # with 'dot', the long-standing default).
            'group_color_display': 'grip',
            'group_color_child_rows': True,
            'use_group_color_in_tab': False,
            'use_group_color_in_terminal': False,
            'sidebar_show_user_hostname': False,
            'sidebar_show_group_count': False,
            'sidebar_show_connection_status': True,
            'sidebar_show_port_forwarding': True,
            'sidebar_show_connection_icon': True,
            # On for new installs (since 2026-12); existing configs keep theirs.
            'sidebar_show_group_icon': True,
            # Drag grips at the start of sidebar rows (Settings ▸ Sidebar).
            'sidebar_show_drag_handles': True,
            # Hover action buttons on sidebar rows (Settings ▸ Interface ▸ Sidebar)
            'sidebar_show_file_manager_button': True,
            # On for new installs only: existing configs lack the key, and the
            # call sites fall back to False, so upgraders keep their rows as-is.
            'sidebar_show_dashboard_button': True,
            'sidebar_show_split_view_button': False,
            # Pinned Local Terminal row at the top of the connection list
            'sidebar_show_local_terminal': False,
            'sidebar_flat_rows': True,
            # Rounded Corners switch off (Settings ▸ Sidebar ▸ Layout)
            'sidebar_square_rows': False,
            # When True, the whole UI uses a monospace face — the family from
            # terminal.font when set, otherwise Monospace.
            'monospace_font': False,
            # Sidebar behavior (Settings ▸ Sidebar ▸ Sidebar behavior)
            'sidebar_hide_on_startup': False,
            'sidebar_hide_on_terminal_open': False,  # legacy; see sidebar_on_terminal_open
            'sidebar_show_when_no_tabs': False,
            # Set by "Don't Show Again" on the start-up hover-reveal hint
            # (sidebar_peek_hint.py).
            'sidebar_peek_hint_dismissed': False,
            # Set by "Don't Show Again" on the Advanced Configuration
            # editor's caution banner (advanced_config_window.py).
            'advanced_config_caution_dismissed': False,
            # Set once the Colored Grips hint is answered (sidebar_grip_hint.py).
            'colored_grips_hint_dismissed': False,
            # What happens to the sidebar when a session opens:
            # 'none' | 'hide'. ('minimize' / icon strip is retired; migration
            # rewrites any persisted 'minimize' to 'none'.)
            'sidebar_on_terminal_open': 'none',
            # When the view rail is on screen: 'always' | 'with_sidebar' |
            # 'never' (sidebar_views.py).
            'view_rail': 'with_sidebar',
            # Header-bar button visibility (Settings ▸ Interface ▸ Header Bar)
            'headerbar_show_split_view': False,
            'headerbar_show_tab_button': True,
            'headerbar_show_commands': False,
            'headerbar_show_broadcast': True,
            'headerbar_show_terminal_theme': False,
            'headerbar_show_theme_toggle': False,
            'headerbar_show_local_terminal': True,
            # File transfers: always on Files tabs, elsewhere while one runs.
            'headerbar_show_transfers': True,
        },
        'welcome': {
            'background_color': None,  # None for default, or CSS string for custom
            'tile_color': None,  # None for default, or hex color for custom
        },
        'connections_meta': {},  # per-connection metadata
        'ssh': {
            # Empty = "Not set": no Compression option is sent.
            # ``yes`` / ``no`` inject ``-o Compression=<value>``.
            'compression': '',
            'auto_add_host_keys': True,
            'verbosity': 0,
            'debug_enabled': False,
            'use_isolated_config': False,
            'ssh_overrides': [],
            # Empty = "do not configure": no StrictHostKeyChecking option is
            # sent and OpenSSH resolves it from the user's SSH config.
            'strict_host_key_checking': '',
            # Global SSH override fields (daemon-owned). 0 disables the
            # corresponding ``-o`` option (matching compose_ssh_overrides).
            'connection_timeout': 0,
            # Free-form ``Keyword=value`` options sent last as ``-o`` arguments.
            'extra_options': [],
            # '' = not sent; 'inet' = IPv4 only; 'inet6' = IPv6 only.
            'address_family': '',
            # Re-enable old algorithms for legacy devices (weaker; off by default).
            'legacy_algorithms': False,
            # Keepalive sent with every connection so a dead link is detected
            # (~interval*count seconds) instead of the indicator staying green
            # forever. The switch and both numbers are edited in Preferences.
            # It is a fallback: a ServerAliveInterval anywhere in the SSH
            # configuration (the host's block, `Host *`, an included file)
            # wins, and then nothing is sent.
            'apply_default_keepalive': True,
            'default_keepalive_interval': 15,
            'default_keepalive_count': 3,
            # Preload a host's keyring-backed key(s) into ssh-agent on
            # connect so a passphrased key locked in gnome-keyring gets
            # unlocked and can sign (the agent is never disabled).
            'agent_preload_keys': True,
            'agent_preload_lifetime': 0,  # ssh-add -t <secs>; 0 = no expiry
        },
        'file_manager': {
            'open_externally': False,
            # Daemon TransferRuntime worker cap (OpenSSH). Dropbear SFTP
            # services still serialize to 1 regardless of this preference.
            'max_concurrent_transfers': 4,
            # Zoom steps of the built-in SFTP file manager, per view as in
            # Nautilus; indexes into file_manager/icon_levels.py. List is in
            # [0, 2] (default 1 = 32px), grid in [0, 4] (default 2 = 96px).
            'list_icon_level': 1,
            'grid_icon_level': 2,
            # Terminals a new file-manager tab opens below its panes: 'none',
            # 'remote', 'local' or 'both' (local under the Local pane, remote
            # under the Remote one). Each pane's terminal button toggles its own.
            'terminal_panes': 'none',
            # cd the terminal panes into the folder each file pane browses to.
            'terminal_follows_navigation': False,
            # A new file manager starts with the left pane hidden. The toolbar
            # toggle, F3 and the tab menu change only that file manager.
            'single_pane': False,
        },
        'security': {
            'store_passwords': True,
            'ssh_agent_forwarding': True,
        },
        'logging': {
            # 'info' (default) or 'debug'. CLI --verbose / --quiet always
            # win over this. Migrated from the legacy ssh.debug_enabled
            # key on first load (see _ensure_config_defaults).
            'level': 'info',
        },
        'command_blocks': {
            'folders': [],
            'commands': [],
            'defaults_loaded': False,
            'view_layout': 'list',
            'auto_hide_sidebar': False,
            'insert_only': False,
        },
    }
