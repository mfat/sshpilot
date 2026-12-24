"""Searchable index of the rows on the Settings pages.

Omni-search offers individual settings without building the Settings window
(its pages take hundreds of milliseconds to build), so the rows are listed
here. Settings' own search walks the live rows instead and takes only the
extra keywords from this table.

Titles are the exact msgids the pages use; ``tests/test_gui_settings_search.py``
fails when a row is added, renamed or removed on a page without updating this
table. Rows on the Shortcuts and Plugins pages are generated, so only Settings'
own search finds them.

A titled group with no rows (radio buttons, a palette, a custom editor) is
indexed as one entry by its group title.
"""

from __future__ import annotations

import gettext
import sys
from dataclasses import dataclass
from typing import Optional, Tuple

from .i18n import N_

_ = gettext.gettext


@dataclass(frozen=True)
class SettingEntry:
    page_id: str
    group: Optional[str]  # msgid, None for a group without a title
    title: str  # msgid
    keywords: Optional[str] = None  # semicolon-separated msgid

    def keyword_list(self) -> Tuple[str, ...]:
        """English and translated keywords."""
        if not self.keywords:
            return ()
        words = [*self.keywords.split(";"), *_(self.keywords).split(";")]
        return tuple(dict.fromkeys(word.strip() for word in words if word.strip()))


# Page id -> title msgid, as registered by PreferencesWindow.add_page_to_layout.
PAGE_TITLES = {
    "general": N_("General"),
    "appearance": N_("Appearance"),
    "sidebar": N_("Sidebar"),
    "terminal": N_("Terminal"),
    "file-management": N_("File Management"),
    "shortcuts": N_("Shortcuts"),
    "ssh-options": N_("SSH Options"),
    "security-&-credentials": N_("Security & Credentials"),
    "updates": N_("Updates"),
    "plugins": N_("Plugins"),
    "command-snippets": N_("Command Snippets"),
    "advanced": N_("Advanced"),
}

# Pages whose rows are generated (one per shortcut or plugin).
GENERATED_PAGES = frozenset({"shortcuts", "plugins"})

# Translators: the keywords are semicolon-separated search terms for one
# setting, matched in addition to its title. Translate each term; keep the
# semicolons.
SETTINGS = (
    SettingEntry("general", None, N_("App Startup"),
                 N_("startup;start page;restore session;saved session;launch")),
    SettingEntry("general", None, N_("Session"), N_("Saved session")),
    SettingEntry("general", None, N_("Show Sidebar"),
                 N_("hide sidebar;collapse sidebar;layout")),
    SettingEntry("general", N_("Language"), N_("Interface Language"),
                 N_("language;locale;translation")),
    SettingEntry("general", N_("Header Bar Buttons"), N_("Split View Button")),
    SettingEntry("general", N_("Header Bar Buttons"), N_("Tab Overview Button")),
    SettingEntry("general", N_("Header Bar Buttons"), N_("Command Snippets Button")),
    SettingEntry("general", N_("Header Bar Buttons"), N_("Broadcast Command Button")),
    SettingEntry("general", N_("Header Bar Buttons"), N_("Terminal Theme Button")),
    SettingEntry("general", N_("Header Bar Buttons"), N_("Theme Menu")),
    SettingEntry("general", N_("Header Bar Buttons"), N_("Local Terminal Button")),
    SettingEntry("general", N_("Header Bar Buttons"), N_("Transfers Button")),
    SettingEntry("general", N_("Window"), N_("Remember Window Size"),
                 N_("window size;startup")),
    SettingEntry("general", N_("Status Bar"), N_("Show Host Status Bar"),
                 N_("status bar;cpu;memory;disk;load;network;uptime")),
    SettingEntry("general", N_("Status Bar"), N_("Hostname")),
    SettingEntry("general", N_("Status Bar"), N_("Connection Status")),
    SettingEntry("general", N_("Status Bar"), N_("File Manager Button")),
    SettingEntry("general", N_("Status Bar"), N_("Monospace Font")),
    SettingEntry("general", N_("Status Bar"), N_("Icons Instead of Text")),
    SettingEntry("general", N_("Status Bar"), N_("Numbers")),
    SettingEntry("general", N_("Status Bar"), N_("Dimmed Text")),
    SettingEntry("general", N_("Status Bar"), N_("OSD Style")),
    SettingEntry("general", N_("Status Bar Monitors"), N_("CPU")),
    SettingEntry("general", N_("Status Bar Monitors"), N_("Memory")),
    SettingEntry("general", N_("Status Bar Monitors"), N_("Disk")),
    SettingEntry("general", N_("Status Bar Monitors"), N_("System Load")),
    SettingEntry("general", N_("Status Bar Monitors"), N_("Network")),
    SettingEntry("general", N_("Status Bar Monitors"), N_("Uptime")),
    SettingEntry("general", N_("Closing Tabs and Quitting"), N_("Ask before closing a tab"),
                 N_("close;terminate;ask")),
    SettingEntry("general", N_("Closing Tabs and Quitting"), N_("Ask before quitting"),
                 N_("quit;exit")),
    SettingEntry("appearance", None, N_("Application Theme"),
                 N_("dark mode;light mode;dark theme;light theme;style")),
    SettingEntry("appearance", None, N_("Icon Theme"), N_("icons;symbols;Lucide")),
    # Lucide's stroke and Material's weight: one title, one row shown per theme.
    SettingEntry("appearance", None, N_("Icon Line Width"),
                 N_("stroke;thickness;icons;weight;bold;thin;Material")),
    SettingEntry("appearance", None, N_("Icon Style"), N_("Material;outlined;rounded;sharp")),
    SettingEntry("appearance", None, N_("Filled Icons"), N_("Material;fill;solid")),
    # Grade and optical size live in its dialog.
    SettingEntry("appearance", None, N_("More Icon Options"),
                 N_("Material;grade;emphasis;optical size;opsz")),
    SettingEntry("appearance", None, N_("Interface Icon Size"),
                 N_("icons;size;bigger;larger;smaller")),
    SettingEntry("appearance", None, N_("Monospace Font"), N_("font;typeface")),
    SettingEntry("appearance", N_("Color Overrides"), N_("Accent Color"),
                 N_("accent colour;highlight color")),
    SettingEntry("appearance", N_("Color Overrides"), N_("Reset to Default")),
    SettingEntry("appearance", N_("Group Appearance"), N_("Sidebar Group Colors"),
                 N_("group colours;folder colors")),
    SettingEntry("appearance", N_("Group Appearance"), N_("Use Group Color for Child Rows")),
    SettingEntry("appearance", N_("Group Appearance"), N_("Show Group Color in Tabs")),
    SettingEntry("appearance", N_("Group Appearance"), N_("Use Group Color in Terminals"),
                 N_("terminal background")),
    SettingEntry("sidebar", N_("Layout"), N_("Sidebar Mode"), N_("compact;full")),
    SettingEntry("sidebar", N_("Layout"), N_("Row Style"), N_("cards;flat")),
    SettingEntry("sidebar", N_("Layout"), N_("Rounded Corners"),
                 N_("corners;square;rounded")),
    SettingEntry("sidebar", N_("Layout"), N_("Local Terminal Row")),
    SettingEntry("sidebar", N_("Row Details"), N_("Display user@hostname"),
                 N_("username;hostname")),
    SettingEntry("sidebar", N_("Row Details"), N_("Display Connection Count in Groups")),
    SettingEntry("sidebar", N_("Row Details"), N_("Display Connection Status")),
    SettingEntry("sidebar", N_("Row Details"), N_("Display Port Forwarding Icon")),
    SettingEntry("sidebar", N_("Row Details"), N_("Display Connection Icon")),
    SettingEntry("sidebar", N_("Row Details"), N_("Display Group Icon")),
    SettingEntry("sidebar", N_("Row Details"), N_("Display Drag Handles")),
    SettingEntry("sidebar", N_("Row Buttons"), N_("File Manager Button")),
    SettingEntry("sidebar", N_("Row Buttons"), N_("Dashboard Button")),
    SettingEntry("sidebar", N_("Row Buttons"), N_("Split View Button")),
    SettingEntry("sidebar", N_("Behavior"),
                 N_("Hide Sidebar When a Tab Opens"),
                 N_("hide sidebar;collapse sidebar;terminal tab")),
    SettingEntry("sidebar", N_("Behavior"), N_("Show When No Tab Is Open")),
    SettingEntry("sidebar", N_("Behavior"), N_("View Rail")),
    SettingEntry("sidebar", N_("Behavior"), N_("Peek at the Hidden Sidebar"),
                 N_("hover;reveal;peek;show sidebar")),
    SettingEntry("terminal", None, N_("Preferred Terminal"),
                 N_("external terminal;built-in terminal;terminal emulator")),
    SettingEntry("terminal", None, N_("Color Scheme"),
                 N_("terminal theme;colors;colours;palette")),
    SettingEntry("terminal", N_("Appearance"), N_("Font"), N_("font size;typeface")),
    SettingEntry("terminal", N_("Appearance"), N_("Scrollback Lines"),
                 N_("history;scroll back;buffer")),
    SettingEntry("terminal", N_("Appearance"), N_("Encoding"), N_("charset;utf-8")),
    SettingEntry("terminal", N_("Cursor"), N_("Cursor Shape"), N_("block;underline;i-beam")),
    SettingEntry("terminal", N_("Cursor"), N_("Cursor Blinking"), N_("blink")),
    SettingEntry(
        "terminal", N_("Highlighting"), N_("Highlight Network Output"),
        N_("syntax;color;colour;cisco;junos;huawei;ip;mac;vlan"),
    ),
    SettingEntry("terminal", N_("Highlighting"), N_("Highlight Profile"), N_("cisco;junos;huawei")),
    SettingEntry("terminal", N_("Backend"), N_("Terminal Backend"), N_("vte;xterm.js")),
    SettingEntry("terminal", N_("Keyboard"), N_("Terminal Shortcut Pass-through")),
    SettingEntry("terminal", N_("Keyboard"), N_("Command autocomplete"),
                 N_("suggestions;history")),
    SettingEntry("terminal", N_("Keyboard"), N_("Suggest from remote history")),
    SettingEntry("terminal", N_("Paste"), N_("Ask before pasting multiple lines"),
                 N_("clipboard")),
    SettingEntry("terminal", N_("Paste"), N_("Always ask"), N_("clipboard")),
    SettingEntry("terminal", N_("Mouse"), N_("Copy on selection"), N_("clipboard")),
    SettingEntry("terminal", N_("Mouse"), N_("Paste on right-click"), N_("clipboard")),
    SettingEntry("terminal", N_("Mouse"), N_("Mouse wheel scroll lines"),
                 N_("scroll speed;scrolling")),
    SettingEntry("terminal", N_("Remote Clipboard"), N_("Allow remote programs to copy"),
                 N_("clipboard;osc 52")),
    SettingEntry("terminal", N_("Remote Clipboard"), N_("Maximum copy size (KiB)"),
                 N_("clipboard")),
    SettingEntry("terminal", N_("Notifications"), N_("Notify when a command finishes")),
    SettingEntry("terminal", N_("Notifications"), N_("Show notifications from remote programs")),
    SettingEntry("file-management", N_("File Manager Options"),
                 N_("Open File Manager in Separate Window"), N_("sftp")),
    SettingEntry("file-management", N_("File Manager Options"), N_("Start With One Pane")),
    SettingEntry("file-management", N_("File Manager Options"), N_("Concurrent Transfers"),
                 N_("uploads;downloads;sftp")),
    SettingEntry("file-management", N_("Terminal Panes"), N_("Visible Terminals")),
    SettingEntry("file-management", N_("Terminal Panes"), N_("Follow Folder Navigation")),
    SettingEntry("ssh-options", None, N_("Override SSH Configuration"),
                 N_("ssh config;ssh_config;override")),
    SettingEntry("ssh-options", N_("Overrides"), N_("Connect Timeout (s)")),
    SettingEntry("ssh-options", N_("Application Behavior"), N_("Keepalive"),
                 N_("dropped connections;serveralive")),
    SettingEntry("ssh-options", N_("Application Behavior"), N_("ServerAlive Interval (s)"),
                 N_("keepalive")),
    SettingEntry("ssh-options", N_("Application Behavior"), N_("ServerAlive CountMax"),
                 N_("keepalive")),
    SettingEntry("ssh-options", N_("Overrides"), N_("StrictHostKeyChecking"),
                 N_("host key;known hosts")),
    SettingEntry("ssh-options", N_("Overrides"), N_("Compression")),
    SettingEntry("ssh-options", N_("Overrides"), N_("AddressFamily"),
                 N_("ipv4;ipv6")),
    SettingEntry("ssh-options", N_("Additional Options"), N_("Add Option"),
                 N_("custom options;extra;proxycommand")),
    SettingEntry("ssh-options", N_("Application Behavior"), N_("Enable SSH connection multiplexing"),
                 N_("controlmaster;controlpersist")),
    SettingEntry("ssh-options", N_("Application Behavior"), N_("Legacy device compatibility"),
                 N_("old devices;no matching;kex;cipher;ssh-rsa")),
    SettingEntry("ssh-options", N_("Application Behavior"), N_("SSH Verbosity (-v)"),
                 N_("verbose;debug")),
    SettingEntry("ssh-options", N_("Application Behavior"), N_("Enable SSH Debug Logging"),
                 N_("verbose;logs")),
    SettingEntry("ssh-options", None, N_("Reset Advanced SSH Settings")),
    SettingEntry("security-&-credentials", N_("Secret Storage"), N_("Secret storage backend"),
                 N_("passwords;keyring;bitwarden;keepass;rbw;vault")),
    SettingEntry("security-&-credentials", N_("Secret Storage"), N_("Bitwarden status")),
    SettingEntry("security-&-credentials", N_("Secret Storage"), N_("rbw status")),
    SettingEntry("security-&-credentials", N_("Secret Storage"),
                 N_("bw data directory (account/profile)"), N_("bitwarden")),
    SettingEntry("security-&-credentials", N_("Secret Storage"), N_("KeePass database (.kdbx)")),
    SettingEntry("security-&-credentials", N_("Secret Storage"), N_("Key file (optional)"),
                 N_("keepass")),
    SettingEntry("security-&-credentials", N_("Secret Storage"),
                 N_("Vault lock timeout (minutes)"), N_("master password;lock")),
    SettingEntry("security-&-credentials", N_("Secret Storage"), N_("Saved master password")),
    SettingEntry("security-&-credentials", N_("Secret Storage"), N_("No secret storage")),
    SettingEntry("security-&-credentials", N_("SSH Identity"), N_("Default SSH agent"),
                 N_("ssh-agent;identityagent;keys")),
    SettingEntry("security-&-credentials", N_("SSH Identity"),
                 N_("Custom agent socket (IdentityAgent)"), N_("ssh-agent")),
    SettingEntry("updates", N_("Update Notifications"), N_("Check for updates on startup")),
    SettingEntry("command-snippets", N_("Behavior"), N_("Insert Only (no execute)"),
                 N_("snippets;paste")),
    SettingEntry("advanced", N_("Operation Mode"), N_("Default Mode"),
                 N_("operation mode;ssh config;known hosts")),
    SettingEntry("advanced", N_("Operation Mode"), N_("Isolated Mode"),
                 N_("operation mode;ssh config;known hosts")),
    SettingEntry("advanced", N_("Background Service"),
                 N_("Idle shutdown (seconds)"), N_("daemon;timeout")),
    SettingEntry("advanced", N_("Background Service"), N_("Service status"),
                 N_("daemon")),
    SettingEntry("advanced", N_("Background Service"),
                 N_("Restart background service"), N_("daemon")),
    SettingEntry("advanced", N_("Graphics"), N_("Renderer"),
                 N_("rendering;drawing;OpenGL;Vulkan;GPU;software;GSK_RENDERER")),
    # macOS only, like the rows (window_corners, renderer_preference).
    *((
        SettingEntry("advanced", N_("Graphics"), N_("Rounded Window Corners"),
                     N_("glitch;redraw;transparent;maximized;full screen")),
        SettingEntry("advanced", N_("Graphics"), N_("Full Redraw"),
                     N_("glitch;redraw;transparent;GSK_DEBUG")),
    ) if sys.platform == "darwin" else ()),
    SettingEntry("advanced", N_("Logging"), N_("Log Level"), N_("debug;logs")),
)

# Live rows that are details of another row rather than settings of their own
# (the per-mode file paths inside the Operation Mode expanders), and the
# sidebar preview, which shows settings rather than being one.
NOT_INDEXED = frozenset({
    ("appearance", N_("Preview")),
    # Shown only when the file exists.
    ("advanced", N_("Configuration file")),
    ("advanced", N_("Known hosts")),
    ("advanced", N_("Imported hosts")),
})


def entry_for(page_id: str, title: str) -> Optional[SettingEntry]:
    """The entry for a live row, by page and its (translated) title."""
    for entry in SETTINGS:
        if entry.page_id == page_id and _(entry.title) == title:
            return entry
    return None
