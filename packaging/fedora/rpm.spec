Name:           sshpilot
Version:        %{?version}%{!?version:6.6.11}
Release:        1%{?dist}
Summary:        Manage your servers with ease

License:        GPL-3.0-or-later
URL:            https://github.com/mfat/sshpilot
Source0:        %{url}/archive/refs/tags/v%{version}.tar.gz#/%{name}-%{version}.tar.gz

# Not noarch: the RDP tab's gtk4-frdp library (subprojects/gtk4-frdp) is
# compiled into the package, privately under %%{_libdir}/sshpilot.
# x86_64 and aarch64: the CPUs packaging/libghostty-vt has libghostty-vt for.
ExclusiveArch:  x86_64 aarch64
# 0.60 for the built-in python.purelibdir option used in %%build.
BuildRequires:  meson >= 0.60
BuildRequires:  ninja-build
BuildRequires:  python3-devel
# Compiles the .blp sources into the .ui files bundled in the GResource.
# blueprint-compiler resolves widget types from the GIR files, so the -devel
# packages for every namespace the .blp files 'using' are build-time deps.
BuildRequires:  blueprint-compiler
BuildRequires:  gtk4-devel
BuildRequires:  libadwaita-devel
# glib-compile-resources, for the GResource bundle.
BuildRequires:  glib2-devel
BuildRequires:  gettext
# Both validators are run by `meson test` during %%check.
BuildRequires:  desktop-file-utils
BuildRequires:  appstream
# gnome.post_install() resolves these at configure time (icon cache + desktop
# database refresh); without them meson setup fails.
BuildRequires:  gtk-update-icon-cache
# hardlink(1), for the Lucide icon themes' identical files (see %%install).
BuildRequires:  /usr/bin/hardlink
# gtk4-frdp, built into %%{_libdir}/sshpilot for RDP connections in a tab.
BuildRequires:  gcc
BuildRequires:  pkgconfig(freerdp3) >= 3.11
BuildRequires:  pkgconfig(freerdp-client3) >= 3.11
BuildRequires:  pkgconfig(winpr3) >= 3.11
BuildRequires:  pkgconfig(gobject-introspection-1.0)

# The bundled gtk4-frdp is private to the app: it provides nothing to other
# packages, and what it links against is recommended below rather than
# required -- where it cannot load, RDP opens in FreeRDP's window (rdp_tab.py).
%global __provides_exclude_from ^%{_libdir}/%{name}/.*$
%global __requires_exclude_from ^%{_libdir}/%{name}/.*$
# The bundled gtkghostty widget's copy of libghostty-vt is linked by Zig, which writes
# no GNU build-id note and offers no switch for one in libghostty's build;
# rpmbuild would otherwise refuse the package over it.
%global _missing_build_ids_terminate_build 0


# Define _metainfodir for openSUSE compatibility (not defined by default on openSUSE)
%{!?_metainfodir:%global _metainfodir %{_datadir}/metainfo}

# No explicit `Requires: python3`: the guidelines call for depending on the
# interpreter through the generated /usr/bin/python3 dependency instead, and a
# manual one would duplicate it.
Requires:       python3-gobject
# The cairo-1.0 typelib, without which Gtk-4.0 does not import. Fedora ships
# it here and pulls it in only as a weak dependency, so an install with
# install_weak_deps=False had no working GTK (scripts/test-installed-package.sh).
Requires:       gobject-introspection
# 4.14 for the bundled gtk4-frdp and gtkghostty; libadwaita 1.5 alone needs 4.13.4.
Requires:       gtk4 >= 4.14
# 1.5 for Adw.Dialog / Adw.AlertDialog, both used unguarded.
Requires:       libadwaita >= 1.5
Requires:       vte291-gtk4 >= 0.70
Requires:       gtksourceview5 >= 5.0
Requires:       python3-cryptography
# Secret storage. python3-keyring rather than python3-secretstorage: keyring is
# what the code imports (secret_storage.py), and it pulls in whichever backend
# the platform needs.
Requires:       python3-keyring
# port_utils.py and wol.py.
Requires:       python3-psutil
Requires:       python3-pyyaml
Requires:       libsecret
Requires:       sshpass
Requires:       openssh-askpass
# Not optional: the embedded PyXterm terminal backend renders through a WebKit
# WebView (xterm_shell.py builds the page, terminal_backends.py drives it over a
# script-message handler). Without this the backend cannot start at all.
Requires:       webkitgtk6.0
# Optional: KeePass (.kdbx) secret backend (degrades gracefully if absent).
Recommends:     python3-pykeepass
# Optional: draws the Material Symbols icon theme (not offered if absent).
Recommends:     python3-fonttools
# For the built-in telnet protocol plugin (degrades gracefully if absent)
Recommends:     telnet
# For the built-in RDP protocol plugin: FreeRDP 3 (sdl-freerdp/xfreerdp);
# degrades gracefully if absent
Recommends:     freerdp
# What the bundled gtk4-frdp (RDP connections in a tab) links against.
Recommends:     freerdp-libs >= 3.11
# Deliberately absent: python3-certifi is only consulted by builds with no
# system CA store (the macOS bundle); update_checker.py falls back to the stdlib
# default context, which is the correct one here. python3-flask and
# python3-flask-socketio went with the old pyxtermjs server, replaced by the
# in-process PTY bridge -- nothing imports them any more.

%description
SSH Pilot is a user-friendly SSH connection manager featuring built-in tabbed
terminal, remote file management, key transfer, port forwarding and more. It's
an alternative to Putty, Termius and Mobaxterm.

%prep
%autosetup -n %{name}-%{version}

# Meson installs the launcher, the Python package, the compiled GResource, the
# desktop entry and AppStream metainfo (merged from the .in templates), the icon
# and sshpilot-agent / sshpilot-daemon. Nothing is replayed by hand here.
%build
# Keep the payload out of %%{python3_sitelib}. That path carries the Python minor
# version (…/python3.14/site-packages), so a noarch RPM built once and installed
# on a distro with any other Python would put its files where no interpreter
# looks -- installing cleanly and then failing to import. The previous spec
# papered over this by filtering the python(abi) dependency, which removed the
# error without removing the breakage. Both the launcher and sshpilot-agent
# locate the package here.
#
# python.purelibdir is Meson's own option, deliberately not one declared by this
# project: COPR builds this spec against the release tarball named in Source0,
# which for any tag older than the change is a tree with no such option in it,
# and meson setup would abort with "Unknown option". A built-in works on every
# tarball, including ones that predate this comment.
#
# The gtkghostty terminal widget is part of every build. Its libghostty-vt is
# the archive committed in packaging/libghostty-vt (gtkghostty's CI builds it
# from Ghostty's signed release; build.py checks the pinned SHA-256), so COPR
# needs no network for it. A build that cannot bundle it fails here.
python3 packaging/windows/libghostty-vt/build.py --prebuilt --prefix %{_builddir}/ghostty-vt
export PKG_CONFIG_PATH=%{_builddir}/ghostty-vt/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}
%meson -Dpython.purelibdir=%{_datadir}/%{name} \
  -Dgtkghostty=enabled
%meson_build

# po/LINGUAS now lists de, so %%find_lang below does find the installed .mo and
# the manifest is no longer empty. This stays for the case it was written for:
# a build whose LINGUAS is empty again (a tarball predating the translation, or
# one whose catalogues failed to build) produces an empty list, and rpm treats
# an empty %%files manifest as fatal by default -- failing the build over the
# *absence* of a problem. This macro is exactly that switch -- "Should empty
# %%files manifest file terminate a build?" -- and clearing it downgrades the
# error to a warning.
#
# The guard given up is narrow: every other entry in %%files is an explicit path
# that rpm still verifies, and the unpackaged-files check that caught the
# missing man pages is untouched.
#
# Set here rather than in %%install so it is parsed before %%files reads it.
%global _empty_manifest_terminate_build 0

%install
%meson_install

# Each Lucide icon theme (one per line width) needs a file per icon name, and
# several names share one drawing: rpmlint fails the package on that much
# identical data (files-duplicated-waste, >100 kB) unless the copies are hard
# links. Per directory, so no link crosses directories.
for dir in %{buildroot}%{_datadir}/%{name}/sshpilot/resources/icon-themes/*/scalable/actions; do
    hardlink -q "$dir"
done

# Byte-compile explicitly: the automatic pass only walks %%{python3_sitelib},
# and the payload deliberately lives outside it. Skipping this does not just
# cost one slow first start -- %%{_datadir} is not user-writable, so the
# interpreter cannot save __pycache__ and recompiles every module on *every*
# launch. Guarded so a distro without python-rpm-macros still builds.
%{?py_byte_compile:%py_byte_compile %{python3} %{buildroot}%{_datadir}/%{name}}

# The bundled gtk4-frdp's and gtkghostty's unversioned .so links are
# development files.
rm -f %{buildroot}%{_libdir}/%{name}/libgtk4-frdp-4.0.so
rm -f %{buildroot}%{_libdir}/%{name}/libgtkghostty-1.so

%find_lang %{name} || touch %{name}.lang

# Runs the desktop-entry and AppStream validators defined in data/meson.build.
%check
%meson_test


%files -f %{name}.lang
%license LICENSE*
# The bundled gtk4-frdp: GPL-3.0-or-later, with FreeRDP-derived parts (NOTICE).
%license subprojects/gtk4-frdp/NOTICE
# The bundled gtkghostty terminal widget: LGPL-2.1-or-later (NOTICE);
# libghostty-vt's MIT licence ships next to it in %%{_libdir}/%%{name}.
%license subprojects/gtkghostty/COPYING
%license subprojects/gtkghostty/NOTICE
%doc README*
%{_bindir}/sshpilot
%{_bindir}/sshpilot-agent
%{_bindir}/sshpilot-daemon
%{_datadir}/%{name}/
%{_libdir}/%{name}/
%{_datadir}/io.github.mfat.sshpilot/
%{_datadir}/applications/io.github.mfat.sshpilot.desktop
%{_metainfodir}/io.github.mfat.sshpilot.metainfo.xml
%{_datadir}/icons/hicolor/scalable/apps/io.github.mfat.sshpilot.svg
# Glob the compression suffix: rpm gzips man pages, but which suffix it uses is
# a distro policy, not something this spec should hardcode.
%{_mandir}/man1/sshpilot.1*
%{_mandir}/man1/sshpilot-agent.1*

%changelog
* Wed Dec 30 2026 mFat <newmfat@gmail.com> - 6.6.11-1
SSH Pilot 6.6.11 lets you test a connection before you save it, tells you when a port forward or key did not work, and fixes imported connections being ignored.
New Features:
- Test a connection while you edit it: the app logs in with what you entered and says what worked or why it failed.
- See which login methods a server accepts, from the Authentication page of the connection editor.
- A banner in the terminal now tells you when a port forward could not be opened, a key could not be used, or SSH has another warning.
- When a server's identity has changed, the banner can open the Known Hosts Editor for you.
- Start a new stack in Docker Console from a project folder or compose file on the host.
- Windows now uses a new terminal by default; if you chose a terminal in Settings, it stays.
Fixes:
- Fixed imported connections being ignored or using the wrong settings.
- Fixed connections showing as connected before the login had finished.
- Fixed a terminal not opening when one of its forwarded ports was already in use on a shared connection.
- Fixed Host Info and other background tasks taking a connection's forwarded ports.
- Fixed the login stopping at a key file that could not be read instead of trying the next key.
- Fixed lost connections being blamed on a port forward that had failed earlier.
- Fixed large backups to Bitwarden failing, and all backups to Bitwarden or a server now say what was left out.
- Fixed restoring a backup damaging the last line of your known hosts.
- Fixed Docker Console losing some compose files of a stack, and logging in to the host again and again.
- Fixed Command shortcuts, such as paste, not working in the Mac terminal with a non-Latin keyboard layout.
- Fixed saved passwords on the Mac that could not be replaced or removed after an app update.
- On the Mac, the app no longer offers to remember the master password of a password manager, because macOS would ask for permission again after each update; one you saved earlier still works.
- Opening KeePass files and locking Bitwarden are now safer.

* Mon Dec 28 2026 mFat <newmfat@gmail.com> - 6.6.10-1
SSH Pilot 6.6.10 opens the file pane in the folder your terminal is in, works with the newest version of OpenSSH, and fixes crashes on older systems.
New Features:
- The file pane now opens in the folder your terminal is in, when the server reports it.
- Show or hide the file pane, or take it to the terminal's current folder, from the terminal's right-click menu.
Fixes:
- Fixed the Flatpak version rejecting SSH settings written for the newest version of OpenSSH.
- Fixed Mosh connections failing with the newest version of OpenSSH when the username has a backslash or dollar sign.
- Fixed a crash on older systems, such as Ubuntu 24.04, after choosing a host or a suggestion from a list.
- Fixed pinned tabs being lost or moved to another tab when you quit the app right after starting it.
- Fixed the window buttons being in the wrong place when your desktop shows them on the left.
- Fixed a shortcut's switch staying on in Settings after you cancelled choosing the keys.

* Thu Dec 24 2026 mFat <newmfat@gmail.com> - 6.6.9-1
SSH Pilot 6.6.9 lets you pin tabs so they come back every time, and tells you when a long command finishes in a tab you are not looking at.
New Features:
- Pin a tab from its right-click menu and it comes back the next time you start the app.
- Choose what the app opens with more easily: the Start page, a terminal or your last session, in the new App Startup settings.
- Get a message when a long command finishes or fails in a tab you are not looking at. This works with servers whose shell reports its commands.
- Programs on a server can now send you notifications, and a tab is marked when its bell rings. You can turn notifications off in the Terminal settings.
- When you close a tab, the app now warns you if it knows a command is still running there.
- With the gtkghostty terminal, jump to the previous or next command from the right-click menu.
Fixes:
- Fixed files dropped on a terminal being uploaded to the wrong folder after you connected from one server to another inside the tab.
- Fixed your previous session being lost when you quit the app right after starting it.
- Fixed your previous session sometimes not being restored in Isolated Mode.
- Fixed a crash when a right-click menu opened just as the sidebar list was updating.
- Fixed selected connections being hard to read in the sidebar with some themes, such as those of Zorin OS.
- Fixed the app asking before quitting when only idle local terminals were open, with some terminal types.

* Wed Dec 23 2026 mFat <newmfat@gmail.com> - 6.6.8-1
SSH Pilot 6.6.8 lets you move between split panes from the keyboard and fixes the connection editor sometimes undoing what you typed.
New Features:
- New Next Pane and Previous Pane shortcuts move through all the panes of a split view. Choose their keys in the shortcut settings.
- Ctrl+Tab and Ctrl+Shift+Tab can now be used as shortcuts, for example to switch tabs.
- Connection names in the sidebar now use the full width, so long names are cut off less.
- For connections other than SSH, the editor now shows the name they will get if you do not type one.
Fixes:
- Fixed the connection editor sometimes putting back the old values while you were typing, mostly on slower computers.
- Fixed a crash when closing a right-click menu on some older Linux systems, such as Ubuntu 24.04.
- Fixed split view shortcuts such as F6 doing nothing after you assigned them.
- Fixed the keyboard getting stuck when moving to an empty split pane.
- Fixed a plugin's sign-in window sometimes staying open after you signed in, on some older Linux systems.
- Other small fixes in Settings and the file manager.

* Tue Dec 22 2026 mFat <newmfat@gmail.com> - 6.6.7-1
SSH Pilot 6.6.7 makes pasting into terminals safer and fixes new servers sometimes not showing up properly.
New Features:
- Pasting a single command into a device that runs it immediately now waits for you to press Enter.
- A new Always Ask setting shows the warning before every paste of several lines, in any terminal.
- The experimental gtkghostty terminal now works with screen readers and can show images.
Fixes:
- The warning before pasting several lines now also appears when you paste with the middle mouse button or inside full-screen programs.
- The paste warning now closes if its terminal is disconnected or replaced, so text never lands in the wrong session.
- Fixed servers losing their tags when the SSH config was changed while the app was reading it.
- Fixed a new SSH config file sometimes not being noticed until it was changed again.
- Fixed the sidebar briefly disappearing when you open the file manager in a smaller window.
- Security improvements for downloads, restoring backups and the Windows version.

* Tue Dec 22 2026 mFat <newmfat@gmail.com> - 6.6.6-1
SSH Pilot 6.6.6 makes it easier to run a command on many servers at once.
New Features:
- Broadcast Command shows how many terminals it will reach and lets you choose them.
- Broadcast has its own button in the header bar and in split views.
- Send a saved snippet to all your terminals, right away or after checking it.
- Open Command Snippets from the main menu, a terminal's right-click menu or with Ctrl+Shift+P.
- Get a warning before pasting several lines into a device that would run them immediately.
- Search the keyboard shortcuts in Settings by name or keys.
- Full screen remote desktops now open in a tab instead of a separate window.
Fixes:
- Fixed a split view terminal going blank after right-clicking its tab.
- One disconnected terminal no longer stops a broadcast from reaching the others.
- Broadcasts no longer reach a terminal that is still asking for a password.
- Broadcasting a snippet now shows its output.
- Insert Only no longer runs part of a snippet with several lines.
- Split view title bars are easier to see in light mode.
- Fixed accented and non-Latin text copied from a remote desktop on some systems.
- Other small fixes in Docker Console, full screen mode and the shortcuts overview.

* Mon Dec 21 2026 mFat <newmfat@gmail.com> - 6.6.5-1
- Fixes and improvements to built-in terminal on Windows

* Sat Dec 19 2026 mFat <newmfat@gmail.com> - 6.6.4-1
- Redesigned SFTP file manager with a new pathbar and favorites support

* Fri Dec 18 2026 mFat <newmfat@gmail.com> - 6.6.3-1
SSH Pilot 6.6.3 adds icon themes, an interface icon size setting and new graphics options.
New Features:
- Choose between three icon themes: Lucide, Adwaita and Material Symbols.
- Lucide is now the default icon theme.
- Interface Icon Size makes the interface's icons 16, 18, 20 or 24 px, and each icon theme remembers its own size.
- Settings: Advanced > Graphics > Renderer lets you choose how the app draws its windows (Automatic, OpenGL, Vulkan or Software), which can help with glitches or blank areas on macOS.
- macOS: two new switches in Advanced > Graphics help when parts of a window are left unpainted.
- macOS: Apple Silicon releases now include a second download that draws with Vulkan.

* Thu Dec 17 2026 mFat <newmfat@gmail.com> - 6.6.2-1
SSH Pilot 6.6.2 adds a customizable status bar, a Save & Connect option and a revamped EasyEnv plugin.
New Features:
- Added a customizable status bar: show live resource monitors, start the dashboard or file manager right from status bar.
- Added "Save & Connect" option to connection dialog.
- New connections are now automatically selected after saving. Press enter to connect.
- Revamped EasyEnv plugin - Deploy remote machines right from SSH Pilot (requires an EasyEnv account)
Fixes:
- Dashboard works more reliably on Windows, avoiding repeated logins

* Tue Dec 15 2026 mFat <newmfat@gmail.com> - 6.6.1-1
SSH Pilot 6.6.1 lets plugins add their own views to the rail and opens more remote desktops in a tab.
New Features:
- Plugins: a plugin can now add its own view to the rail, next to Connections and Configuration. EasyEnv Workspaces 2.7.0 uses it to show your workspaces in the sidebar.
- Plugins: plugins can open a server without adding it to your connection list, and can remove servers they added that no longer exist.
- Remote desktop: connections that use remote desktop scaling or a shared folder now open in a tab instead of a separate window.
- Remote desktop: the connection editor marks the settings that make a connection open in a separate window.
Fixes:
- Plugins: fixed plugins being unable to create groups or put connections in them.

* Mon Dec 14 2026 mFat <newmfat@gmail.com> - 6.6.0-1
SSH Pilot 6.6.0 brings a redesigned Docker Console and a Clear Screen option in the terminal.
New Features:
- Redesigned Docker Console.
- Terminal: Clear Screen in the right-click menu.
Fixes:
- Bug fixes and UI improvements.

* Sun Dec 13 2026 mFat <newmfat@gmail.com> - 6.5.9-1
SSH Pilot 6.5.9 stops typed commands from landing in the wrong terminal after Reconnect, makes Run Command on several servers actually run, and gives the Docker Console a proper shell.
New Features:
- Settings: Terminal has a Scrollback Lines option, and it applies to terminals that are already open.
- Known Hosts Editor: hashed entries show the saved server they belong to, and you can find them by the connection's name.
- Docker Console: container details show each network's address.
Fixes:
- Terminal: after Reconnect or Dismiss, typing goes to the terminal again. Before, it could open a new local terminal and run the command on your own computer.
- Run Command on several servers: the command now runs in every pane of the split view instead of never being sent.
- Docker Console: Open shell runs directly. The command no longer shows twice, and leaving the container closes the tab.
- Docker Console: a new server's host key or a password that is not saved is now asked for, instead of the console timing out.
- Terminal: the scrollback setting is respected; terminals used to keep a fixed number of lines.
- New Connection: a connection created in a group with a login profile now uses that group's login.
- Groups: Open in Split View, Open in Tabs and Run Command include the connections in nested groups.
- Open in Split View on several selected connections opens exactly the ones you selected.
- File manager: the separate file manager window no longer stays on top of the main window, and it has its own title in the taskbar.
- Docker Console: logs no longer show every line twice while following, and saved logs are no longer doubled.
- Docker Console: the update check says when images could not be checked instead of reporting everything up to date, and a failed download shows the real error.
- Menus: right-click menus in the file manager and sidebar, and the Run Command picker, no longer close without doing anything on X11.
- Restore: restoring a backup on the same computer no longer adds a second copy of your key passphrases.
- New key: cancelling the passphrase is no longer reported as an error.
- Text editor: Undo and Redo work, and the file list refreshes after you save.
- Smaller stability fixes.

* Sat Dec 12 2026 mFat <newmfat@gmail.com> - 6.5.8-1
SSH Pilot 6.5.8 lets the AppImage and the Windows version update themselves, and fixes a sidebar that opened and closed by itself.
New Features:
- The AppImage and the Windows installer version can now update from inside the app: download the new version from the update banner, then choose Restart to Update. This starts with the update after this one.
- Connection editor: the username stays empty until you set one, and a label beside it shows which account will be used.
Fixes:
- Fixed the sidebar opening and closing by itself at some window sizes, most often with the file manager open. It could move buttons away as you clicked them.
- New Connection: a half-typed alias no longer ends up in the hostname field.
- Connection editor: typing into a field that shows a suggested value now replaces it instead of adding to it.
- Fixed passwords being refused when saving a connection that has no username of its own.

* Sat Dec 12 2026 mFat <newmfat@gmail.com> - 6.5.7-1
SSH Pilot 6.5.7 keeps saved passwords from being offered to the wrong server, makes login profiles more reliable, and improves the file manager.
New Features:
- File manager: links to folders now open like folders, and links show a small badge on their icon.
- File manager: the local pane updates by itself when files change outside the app.
- Login profiles: a mistake in a profile is now caught when you save it, instead of stopping all your connections.
- Login profiles: you now see which connections a profile could not be applied to.
- Login profiles: a group's profile dialog also shows the connections in its nested groups.
Fixes:
- Saved passwords: servers on the same address but different ports now keep separate passwords. You may be asked for some of them once more.
- Saved passwords: changing a connection's address, username or port no longer loses its saved password.
- Jump hosts: a jump host can no longer be sent the password of the server behind it.
- Edit as root: fixed a case where your sudo password could end up inside the file you saved.
- Login profiles: settings you clear in a profile are now removed from its connections too.
- Login profiles: fixed "Don't use a profile" and unticking group members doing nothing.
- Login profiles: fixed blank names for profiles and groups that contain "&" or "<".
- Backups: importing a backup with "Merge" now leaves your existing connections as they are.
- Backups: connections keep their login profile when you restore on a computer with a different home folder.
- A slow or silent server no longer disturbs your other connections.
- Importing hundreds of connections is much faster and no longer disconnects the app.
- File manager: copies made on a server keep the original file permissions.
- Deleting a connection no longer leaves stray lines in your SSH config that could affect other connections.
- Vaults: a changed lock timeout now applies right away to a vault that is already open.
- Isolated Mode: jump hosts now use the separate list of known hosts too.
- Terminal: links sent by a server now only open web pages.
- Many other security and stability fixes.

* Thu Dec 10 2026 mFat <newmfat@gmail.com> - 6.5.6-1
- Docker Console: Podman containers now show up alongside Docker ones.
- Docker Console: Compose projects are grouped together, and containers that crashed are clearly marked.
- Docker Console: new tools to view a whole stack's logs, check for and pull image updates, edit Compose files, manage networks, and browse volumes.
- Docker Console: you can select several containers and act on them all at once.
- Docker Console: "Up" now has an "Up with options" choice in its dropdown.
- Docker Console: Compose projects that use several files now use all of them.
- Docker Console: containers that are slow to stop now finish stopping, and the buttons come back afterwards.
- Docker Console: saving a Compose file never writes your passwords into it and never cuts the file short.
- Sessions: restoring your previous session brings back every kind of tab, in the order you left them.
- Sessions: restoring now waits until your connections have loaded, so restored tabs no longer fail.
- SSH keys: adding a key from the "In agent" tab in the key chooser works again.
- Passwords: saved passphrases now fill in for keys stored in very long folder paths.
- Advanced Configuration: it now reads your SSH config the way OpenSSH does in more cases, including older option names, options given more than once, and settings that come from included files.
- Advanced Configuration: line endings are kept as they were, and the editor fits better in narrow windows and with long file paths.
- Terminal (Windows): links are underlined when you point at them.
- AppImage: it can now update itself with AppImage update tools.
- RDP: the RDP tab now loads on RHEL 10.
- RPM: packages now list the system packages they really need, so installs no longer end up missing parts.
- Sidebar: a very long SSH error message no longer collapses the sidebar.
- Icons: the check mark icon is no longer blank with the Adwaita icon theme.

* Mon Nov 30 2026 mFat <newmfat@gmail.com> - 6.5.5-1
- Security (Windows): a server's login prompt could make sshPilot run commands on your computer. Prompts now reach the password helper without passing through the command interpreter.
- Windows: connecting to a new host shows the host verification dialog with the key fingerprint again, instead of a text box.
- The view rail now hides together with the sidebar by default.
- Save Output is hidden when the terminal cannot save output, reports failures, and keeps the file when saving fails.

* Sun Nov 29 2026 mFat <newmfat@gmail.com> - 6.5.4-1
- Hide sidebar rail - Choose Always Shown, Hidden With the Sidebar, or Never Shown under Settings > Sidebar > Behavior.
- File manager: copying between server panes asks Skip Existing or Replace All, and a failed Replace no longer loses the file that was already there
- Transfers: a stalled SFTP link is detected and closed, with the progress row showing Stalled instead of hanging until keepalive gives up
- Flatpak: Mosh is bundled, so Mosh connections work in the sandbox
- Port forwards: disabled rules are kept and can be toggled in the editor; Share connection defaults Keep open to no so forwards stop when the last tab closes
- Saving a connection keeps every untouched SSH config line as you wrote it, including omitted forward binds and socket forwards
- Advanced Configuration can switch a block between Host and Match, and opens in its own window from the main menu
- Embedded RDP tabs ask before closing, show their status, and appear under Recent
- Bug fixes and improvements
- --
- Windows installer: [Code signing policy](https://sshpilot.app/code-signing.html) · [Privacy](https://sshpilot.app/privacy.html)
- Fedora/RHEL: install the .rpm with `sudo dnf install ./sshpilot-*.rpm` (plain `rpm -U` rejects it on Fedora 45+ as unsigned), or use the [COPR repository](https://copr.fedorainfracloud.org/coprs/mahdif62/sshpilot/).

* Fri Nov 27 2026 mFat <newmfat@gmail.com> - 6.5.3-1
- Connection sharing (multiplexing) per connection - Turn ControlMaster on or off for each host in the connection editor, with Socket path and Keep open options. Settings > SSH Options still take priority
- Clearer multiplexing errors - Problems OpenSSH would fail on, like a missing socket directory or a socket path that's too long, are caught before connecting and explained, so sessions no longer open and then die with "exited with status 255"
- Docker Console now finds rootless Docker daemons, and each host can set its own socket path
- File manager: Download to This Computer… is available on every server pane, and double-clicking a file with a server in each pane copies it to the other pane
- Connection editor search now finds options by their OpenSSH keyword name
- Start page: you can now clear Recent connections
- Bug fixes and improvements

* Fri Nov 27 2026 mFat <newmfat@gmail.com> - 6.5.2-1
- Advanced Configuration - A new way to see and edit your SSH configuration - Add and modify host blocks, and see how they work in action
- Redesigned connection editor - better layout, grouping and visual maps for port forwards and jump hosts
- Redesigned authentication options - you can now decide which login methods are tried and set the order
- File manager can now work in single-pane or dual-pane mode
- Remote-to-remote file transfers are now supported
- Background file transfers - Transfers now run in the background, with a progress indicator on the toolbar and on the tab
- New style for groups - Colored Grips is a new way to show group colors
- Windows portable build - A portable build (zip) is available next to the installer
- Many bug fixes and improvements

* Thu Nov 26 2026 mFat <newmfat@gmail.com> - 6.5.1-1
- Added Advanced Configuration Manager, a complete sshconfig management and diagnostic suite
- Redesigned connection dialogs, with better layout and visual maps for jump hosts and port forwards
- Added background transfer to file manager - transfers will no longer lock the UI
- Added options to use the file manager in single-pane or dual-pane mode
- Added remote-to-remote transfer support to file manager

* Thu Nov 26 2026 mFat <newmfat@gmail.com> - 6.5.0-1
- Added Advanced Configuration Manager, a complete sshconfig management and diagnostic suite
- Redesigned connection dialog, with better layout and visual maps for jump hosts and port forwards
- Added background transfer to file manager - transfers no longer lock the UI
- Added options to use the file manager in single-pane or dual-pane mode
- Added remote-to-remote transfer support to file manager

* Thu Nov 19 2026 mFat <newmfat@gmail.com> - 6.4.4-1
- Fixes Windows config conflict scan crashing on missing os.geteuid

* Wed Nov 18 2026 mFat <newmfat@gmail.com> - 6.4.3-1
- Added experimental terminal backend powered by libghostty
- Non-UTF8 encoding support thanks to libghostty (experimental)
- Added ProxyCommand support to Login Profiles
- Fixed NixOS connection issues in Flatpak
- Added official AUR PKGBUILD updates with every new release
- Fixed "SessionType" toggle not working correctly

* Sat Nov 14 2026 mFat <newmfat@gmail.com> - 6.4.2-1
- Fixes error in loading connection dialog on older libadwaita versions

* Sat Nov 14 2026 mFat <newmfat@gmail.com> - 6.4.1-1
- Closing a connected tab asks once instead of twice; cancelling no longer leaves a session running with no tab
- Quitting can be confirmed with the same "Don't ask me again" option
- If the app crashes or is killed, its SSH sessions, forwards and transfers now stop with it instead of running on unreachable
- Detach and restore-sessions-on-startup are retired: detached sessions could never be reopened, and restore never covered a crash
- Settings: Interface is now General and holds Ask before closing a tab and Ask before quitting; Background Service moves to Advanced and shows the real idle shutdown time
- The About dialog shows the bundled app icon, not an outdated system copy
- Spanish: "Close" now reads "Cerrar"

* Fri Nov 13 2026 mFat <newmfat@gmail.com> - 6.4.0-1
- Saved hosts now connect exactly as `ssh <alias>` does in a terminal: earlier Host * and Match blocks, /etc/ssh/ssh_config and the main config of hosts in included files all apply as OpenSSH applies them
- If a setting you typed is no longer the one used, a banner in the main window says so and the connection editor marks the field with the value that wins and where it comes from; open Effective Config for details
- Saved passwords are looked up by the user and host OpenSSH resolves, so a Host * that changes User or HostName may ask for the password once more
- The app keepalive is now only a fallback; a ServerAliveInterval in your SSH config wins
- Host key checking is left to your SSH config unless you set it in Settings
- Settings > SSH Options is now a page of overrides that win over the SSH config, with Not set by default, keyword suggestions, an address family option, a legacy device compatibility switch and free-form extra options
- Clear messages when the SSH config cannot be read, is read-only, is a link the app cannot see, or is rejected by OpenSSH; no more .bak copy beside it
- A linked ~/.ssh/config is followed the way OpenSSH does
- File manager: Windows servers keep nested folders on upload and show their paths as the server gives them; Flatpak users get Request Access for folders the sandbox cannot reach
- Dashboard keeps its data and tab while refreshing
- New Colored Text style for sidebar group colours
- RDP: gtk4-frdp 0.2.4, OpenSSL legacy provider bundled on Windows, FreeRDP diagnostics in the app log
- Fixed a crash in the shortcuts overview, an X11 ibus crash when closing the SSH config editor, and a corrupt process registry after a power cut on Windows

* Thu Nov 05 2026 mFat <newmfat@gmail.com> - 6.3.9-1
- more rdp fixes

* Thu Nov 05 2026 mFat <newmfat@gmail.com> - 6.3.8-1
- Added terminal output highlighter - network addresses and important debug messages are now highlighted with profiles for several network devices
- RDP tab ships gtk4-frdp 0.2.1 everywhere
- Recent and Pinned titles stay in sync when a connection is renamed

* Wed Nov 04 2026 mFat <newmfat@gmail.com> - 6.3.7-1
- Propose SSH Pilot-specific agent workflows for runtime MCP
- Add a 'Backspace key sends' option to serial connections (#1366)
- Recover the sidebar when finishing deferred rows fails (#1363)
- Keep secrets out of the printed form of credential records (#1362)
- Ask for trusted X11 forwarding in Windows terminal sessions (#1365)
- Make X11 forwarding work on Windows (#1365)
- Wake sleeping hosts before connecting; run pre-connect steps for RDP tabs
- Ship gtk4-frdp 0.2.0 everywhere, updated in one step
- Move an RDP tab to its own window and back without reconnecting
- Update the bundled gtk4-frdp to 86f975c
- RDP tab when running from a checkout
- Deb content check: accept the gtk4-frdp soname symlink
- Bundle gtk4-frdp in the deb, rpm and Arch packages for RDP tabs
- Fix three Windows-only test failures
- Keep the RDP "Open in" choice in backups
- Pin gtk4-frdp at the 0.1.0 release
- Bundle gtk4-frdp 0.1.0 in the Windows installer for RDP tabs
- Pin gtk4-frdp at 2f4d96d
- Ship gtk4-frdp for RDP tabs in the packages
- Open RDP connections in an embedded tab (gtk4-frdp)
- Cover restoring a Bitwarden attachment backup through the daemon.
- Store oversized Bitwarden backups as a note attachment.
- Stop ssh-add retrying a rejected saved passphrase.
- Offer remember options on the key passphrase prompt.
- Deliver large pastes whole instead of failing the terminal.
- Send held terminal input in frame-sized pieces
- Keep the main window forward when a dialog closes on Windows
- ControlMaster checks: retry transient failures, never fall through to a real connection
- Fix quit blocked by "multiplexed SSH connection could not be checked" (#1361)
- GSSAPI Flatpak fix
- Automatic backups are now disabled for files edited through Manage Files, including “Edit as root
- Fix lost macOS clicks and terminal input flood on wheel scroll
- Retry user plugins that read settings during activate
- Add a View menu toggle for the tab overview button.
- Revert "Show the tab bar new-tab button once a terminal is open."
- Show the tab bar new-tab button once a terminal is open.
- Update Arch PKGBUILD for v6.3.6

* Mon Oct 19 2026 mFat <newmfat@gmail.com> - 6.3.6-1
- New app icon on every platform
- Sidebar: actions moved into a single title row, and they come along in the hover/search popup
- Sidebar view menu: new Filter by Tag and Privacy sections
- Omnisearch centred over the tab area; Start tab shows only while no other tab is open
- Terminal theme and command snippets buttons hidden by default (theme button kept in the header bar)
- Dragging a connection shows its name on an accent chip
- A newly added split pane scrolls into view
- Docker Console: filter field on the Images, Volumes, Networks and Compose tabs (#1335)
- Tag picker shows existing tags and an empty state when there are none (#1336)
- Server Metrics: "Show more" now expands the established connection lists, and Top processes lists up to 50 (#1337)
- Windows installer: asks about the startup update check, new artwork, prepared for SignPath code signing
- Fixed a crash when a drag left the sidebar over the drop gap (#1334)

* Sun Oct 18 2026 mFat <newmfat@gmail.com> - 6.3.5-1
- A session saved while Settings is open now appears in Settings' startup session list without restarting
- Starting the app with a saved session now opens the session shown in Settings

* Sun Oct 18 2026 mFat <newmfat@gmail.com> - 6.3.4-1
- Using a right-click menu action on several selected connections (such as Delete) keeps all of them selected
- Clicking a terminal's own tab pill keeps that terminal active
- The window controls stay visible in a narrow window
- Restoring a backup puts keys kept outside ~/.ssh into the key directory
- Restoring a backup made on Windows also restores its Include files
- After a merge restore, the app tells you what was left as it was on this machine
- The connection-sort message is worded more clearly
- The Windows installer is now named SSHPilot-<version>-windows-<arch>-setup.exe

* Fri Oct 16 2026 mFat <newmfat@gmail.com> - 6.3.3-1
- Initial release of Windows port
- Option to remember a password for the current session (until SSH Pilot quits)
- Security hardening: refuse shell text in HostName/ProxyJump, control characters typed into terminals, and unsafe paths in SCP downloads and backup restores
- Old config.json files are upgraded instead of reset to defaults
- Various fixes and improvements

* Fri Oct 16 2026 mFat <newmfat@gmail.com> - 6.3.2-1
- Experimental Windows port: run from source or install with the new NSIS installer
- Local shell tabs on the built-in terminal backend, with ConPTY and libvterm on Windows
- Faster startup: the daemon starts while the GUI loads and the sidebar shows in the first frame
- Faster full-screen redraws and synchronized output support in the built-in terminal
- Option to remember a password until SSH Pilot quits
- Save search-box connections with options inherited from Host *
- Security hardening: refuse shell text in HostName/ProxyJump, control characters typed into terminals, and unsafe paths in SCP downloads and backup restores
- Old config.json files are upgraded instead of reset to defaults
- Various fixes and improvements

* Tue Oct 13 2026 mFat <newmfat@gmail.com> - 6.3.1-1
- New Settings dialog with built-in search and dedicated pages for Appearance and Sidebar
- Improved look and feel for split view terminals
- New layout chooser in settings - choose between default look with sidebar and plain terminal look
- Reveal a hidden sidebar by hovering over the sidebar toggle
- Improved Broadcast command experience, disable autohide
- Various UI fixes and improvements

* Fri Oct 09 2026 mFat <newmfat@gmail.com> - 6.3.0-1
- Connections are now automatically tagged by protocol
- Improved sorting behavior in connection list
- Create your own custom terminal themes

* Mon Oct 05 2026 mFat <newmfat@gmail.com> - 6.2.9-1
- Bug fixes
- New logo

* Thu Oct 01 2026 mFat <newmfat@gmail.com> - 6.2.8-1
- New "Open in Terminal" option in file manager
- Open local and remote terminal panes in file manager with optional synchronized browsing

* Wed Sep 30 2026 mFat <newmfat@gmail.com> - 6.2.7-1
- SFTP file manager improvements

* Sun Sep 27 2026 mFat <newmfat@gmail.com> - 6.2.6-1
- Added RDP support (requries freerdp3)
- Improved UX for non-SSH protocol plugins

* Sun Sep 27 2026 mFat <newmfat@gmail.com> - 6.2.5-1
- Added RDP support (requries freerdp3)
- Improved UX for non-SSH protocol plugins

* Sun Sep 27 2026 mFat <newmfat@gmail.com> - 6.2.4-1
- Introducing "Login Profiles", reusable, saved idenities you can assign to any connection or group
- New "Dashboard" button in connection rows
- UI improvements
- Updated translations

* Fri Sep 25 2026 mFat <newmfat@gmail.com> - 6.2.3-1
- More SFTP improvemnets
- Added support for OSC 52

* Fri Sep 25 2026 mFat <newmfat@gmail.com> - 6.2.2-1
- Various improvemnets to SFTP file manager
- Minor bug fixes

* Tue Sep 22 2026 mFat <newmfat@gmail.com> - 6.2.1-1
- Fixed KeePass database creation failing with a false "pykeepass is not installed" error
- Fixed auto-unlock after creating a KeePass database
- Fixed Bitwarden US cloud setup leaving a previous EU or self-hosted server URL in place
- Secret vault sessions now lock when the database or account target changes
- Bitwarden idle timeout is now enforced on credential lookups
- New preference to set how many lines the mouse wheel scrolls in the terminal
- Localized File Manager, text editor, session failure, and Ásbrú import messages

* Tue Sep 22 2026 mFat <newmfat@gmail.com> - 6.2.0-1
- Local shell now follows the window size, so full-screen programs use the whole terminal
- Fixed scrolling being far too fast with a touchpad on macOS
- Fixed the scroll wheel not working while terminal shortcut pass-through is on
- Fixed a local terminal tab staying open with an SSH error after pressing Ctrl+C and typing exit

* Mon Sep 21 2026 mFat <newmfat@gmail.com> - 6.1.9-1
- New port-knocking/pre-connect command configuration dialog

* Sun Sep 20 2026 mFat <newmfat@gmail.com> - 6.1.8-1
- Fixed arrow keys not working on macOS after recent GTK update
- Fixed macOS Intel builds

* Sat Sep 19 2026 mFat <newmfat@gmail.com> - 6.1.7-1
- Bug fixes

* Fri Sep 18 2026 mFat <newmfat@gmail.com> - 6.1.5-1
- New "Compact" style for sidebar
- Fixed mosh connection failure
- New option to add a pinned local shell to connection list

* Thu Sep 17 2026 mFat <newmfat@gmail.com> - 6.1.4-1
- Improvements to SplitView mode
- Added ProxyCommand entry to connection dialog

* Tue Sep 15 2026 mFat <newmfat@gmail.com> - 6.1.3-1
- Bug fixes

* Mon Sep 14 2026 mFat <newmfat@gmail.com> - 6.1.2-1
- Added support for importing authorized keys from GitHub, GitLab, Launchpad or a URL
- Fixed overlapping scrollbars in splitview

* Sat Sep 12 2026 mFat <newmfat@gmail.com> - 6.1.1-1
- Bug fixes

* Fri Sep 11 2026 mFat <newmfat@gmail.com> - 6.1.0-1
- Host Info renamed to Dashboard, opens in a new tab now
- Open common web UIs from Dashboard - you can open web UIs for remote services right from the dashboard
- Port-forwarding sessions now show forwarding status instead of empty terminal
- Added option to exit on port forwarding failure
- Improved responsive design for dashboard

* Thu Sep 10 2026 mFat <newmfat@gmail.com> - 6.0.9-1
- Fixed keyboard shortcuts not working under non-Latin layouts
- Added terminal cursor customization
- Added experimental Ásbrú importer
- Minor UI tweaks

* Wed Sep 09 2026 mFat <newmfat@gmail.com> - 6.0.8-1
- Sidebar is now resizable
- Added option to use monospace font for the user interface

* Tue Sep 08 2026 mFat <newmfat@gmail.com> - 6.0.7-1
- Redesigned backup dialog
- Improved Host Info dialog
- Added option to paste public key to ssh-copy-id dialog
- Fixed bug that prevented deleting multiple groups at once
- Added option to reveal scp-downloaded files in file manager
- Fixed backup decryption bug during restore

* Sun Sep 06 2026 mFat <newmfat@gmail.com> - 6.0.6-1
- Bug fixes

* Sun Sep 06 2026 mFat <newmfat@gmail.com> - 6.0.5-1
- Introducing "Host Info" - detailed info about any host, available from the context menu
- New languages: Spanish, Portuguese, Brazilian Portuguese, Chinese, Russian and Persian

* Sat Sep 05 2026 mFat <newmfat@gmail.com> - 6.0.4-1
- Bug fixes

* Wed Sep 02 2026 mFat <newmfat@gmail.com> - 6.0.3-1
- Bug fixes

* Mon Aug 31 2026 mFat <newmfat@gmail.com> - 6.0.2-1
- Improvements to isolated workspace mode
- Middle-click a group to open all connections in splitview

* Mon Aug 31 2026 mFat <newmfat@gmail.com> - 6.0.1-1
- Improvements to isolated workspace mode
- Middle-click a group to open all connections in splitview

* Sun Aug 30 2026 mFat <newmfat@gmail.com> - 6.0.0-1
- Improvements to non-SSH protocol plugins
- Fixes text selection when using remote apps such as tmux and htop
- Fixes SFTP File Manager retry/reconnect flow

* Sat Aug 29 2026 mFat <newmfat@gmail.com> - 5.9.9-1
- New "Copy SSH Command" context-menu action
- Fixes rbw secret backend
- Other bug fixes and improvements

* Fri Aug 28 2026 mFat <newmfat@gmail.com> - 5.9.8-1
- Fixed Bitwarden login issue

* Thu Aug 27 2026 mFat <newmfat@gmail.com> - 5.9.7-1
- Faster startup
- Vault unlock prompt now displayed on startup
- Privacy toggle hides hostnames and IP addresses in start page too

* Thu Aug 27 2026 mFat <newmfat@gmail.com> - 5.9.6-1
- Fixed subgroups not inheriting parent group color
- Added option to remember passwords to password prompts
- Minor fixes to DnD in sidebar

* Tue Aug 25 2026 mFat <newmfat@gmail.com> - 5.9.5-1
- Added new terminal theme selector, added option to access it from tab bar
- Fixed vault unlock issue
- Fixed backup encryption issue
- Minor UI fixes

* Mon Aug 24 2026 mFat <newmfat@gmail.com> - 5.9.4-1
- Improved drag & drop for connections across groups
- Improved connection status reporting
- Minor bug fixes

* Mon Aug 24 2026 mFat <newmfat@gmail.com> - 5.9.3-1
- Bug fixes and UI improvements

* Sat Aug 22 2026 mFat <newmfat@gmail.com> - 5.9.2-1
- Fixes drag and drop reordering not working
- Adds manual sorting option

* Sat Aug 22 2026 mFat <newmfat@gmail.com> - 5.9.1-1
- Added French translation
- Minor UI improvements

* Fri Aug 21 2026 mFat <newmfat@gmail.com> - 5.9.0-1
- Integrated tab bar into header for a cleaner, more minimal user interface
- Revamped Command Snippets panel - the snippets are now displayed in a floating panel
- Added keyboard support to Snippets - you can assign your desired shortcut for the popup
- Added theme selector to main menu, inspired by Ptyxis
- Minor UI improvements

* Fri Aug 21 2026 mFat <newmfat@gmail.com> - 5.8.9-1
- Bug fixes and improvements

* Thu Aug 20 2026 mFat <newmfat@gmail.com> - 5.8.8-1
- Improved full-screen experience (activated with F11 on linux, Cmd+Ctrl+F on macOS)
- Improved app menu on macOS
- Added animated effect to omnisearch
- Added workaround for French keyboard layout on macOS
- Bug fixes and improvements

* Tue Aug 18 2026 mFat <newmfat@gmail.com> - 5.8.7-1
- Bug fixes

* Mon Aug 17 2026 mFat <newmfat@gmail.com> - 5.8.6-1
- Bug fixes and improvements

* Mon Aug 17 2026 mFat <newmfat@gmail.com> - 5.8.5-1
- Improved effective config diff tool
- Improved experience when switching operation mode
- Bug fixes

* Mon Aug 17 2026 mFat <newmfat@gmail.com> - 5.8.4-1
- Bug fixes and improvements

* Sun Aug 16 2026 mFat <newmfat@gmail.com> - 5.8.3-1
- Bug fixes and improvements

* Sun Aug 16 2026 mFat <newmfat@gmail.com> - 5.8.2-1
- Bug fixes and improvements

* Sat Aug 15 2026 mFat <newmfat@gmail.com> - 5.8.1-1
- Bug fixes and improvements

* Thu Aug 13 2026 mFat <newmfat@gmail.com> - 5.8.0-1
- Migrated the code base to a new daemon-based system
- Introducing SSH Pilot API

* Sat Jul 25 2026 mFat <newmfat@gmail.com> - 5.7.2-1
- Introducing Omnisearch—a powerful, versatile pop-up search box accessible from anywhere by double-pressing the Shift key
- Added a minimal sidebar mode that uses a narrow, icon-only strip to free up horizontal screen space
- Added an option to open the file manager in SSH terminal panes from the tab context menu
- Added an option to open a terminal in file manager tabs
- Improved the appearance and overall experience of the SFTP file manager
- Fixed an issue that delayed application shutdown when local terminal tabs were open
- Various bug fixes and UI improvements

* Sat Jul 25 2026 mFat <newmfat@gmail.com> - 5.7.1-1
- Introducing Omnisearch—a powerful, versatile pop-up search box accessible from anywhere by double-pressing the Shift key
- Added a minimal sidebar mode that uses a narrow, icon-only strip to free up horizontal screen space
- Added an option to open the file manager in SSH terminal panes from the tab context menu
- Added an option to open a terminal in file manager tabs
- Improved the appearance and overall experience of the SFTP file manager
- Fixed an issue that delayed application shutdown when local terminal tabs were open
- Various bug fixes and UI improvements

* Fri Jul 24 2026 mFat <newmfat@gmail.com> - 5.7.0-1
- Introducing Omnisearch - a powerful, versatile pop-up search box you can activate from anywhere by double-pressing the Shift key
- Introducing a minimal mode for the sidebar - use a narrow, icon-only strip instead of the default full sidebar to reclaim more horizontal screen space
- Various bug fixes and improvements

* Wed Jul 22 2026 mFat <newmfat@gmail.com> - 5.6.6-1
- Enhanced CLI interface - start sshpilot from commandline like "sshpilot user@host", use --sftp to open the file manager
- Bug fixes and UI improvements

* Tue Jul 21 2026 mFat <newmfat@gmail.com> - 5.6.5-1
- Bug fixes and UI improvements

* Tue Jul 21 2026 mFat <newmfat@gmail.com> - 5.6.4-1
- Bug fixes

* Tue Jul 21 2026 mFat <newmfat@gmail.com> - 5.6.3-1
- Bug fixes

* Tue Jul 21 2026 mFat <newmfat@gmail.com> - 5.6.2-1
- Bug fixes

* Tue Jul 21 2026 mFat <newmfat@gmail.com> - 5.6.1-1
- Bug fixes

* Tue Jul 21 2026 mFat <newmfat@gmail.com> - 5.6.0-1
- German translation
- Various bug fixes and improvements

* Mon Jul 20 2026 mFat <newmfat@gmail.com> - 5.5.9-1
- Meson build system
- Migrated to GNOME rcommended project structure

* Mon Jul 20 2026 mFat <newmfat@gmail.com> - 5.5.8
- Migrated to meson build system

* Sun Jul 19 2026 mFat <newmfat@gmail.com> - 5.5.7
- Enhanced support for multi-step authentication challenges
- Better support for FIDO hardware keys
- More robust password autofill flow
- Redesigned SCP dialog

* Sun Jul 19 2026 mFat <newmfat@gmail.com> - 5.5.6
- Enhanced suppot for multi-sttep authentication challenges
- Better support for FIDO hardware keys
- More robust password autofill flow
- Revamped SCP dialogs

* Sat Jul 18 2026 mFat <newmfat@gmail.com> - 5.5.5
- Bug fixes and minor UI improvements

* Fri Jul 17 2026 mFat <newmfat@gmail.com> - 5.5.4
- Bug fixes

* Fri Jul 17 2026 mFat <newmfat@gmail.com> - 5.5.3
- Improvements for Xterm.js terminal backend
- Bug fixes

* Wed Jul 15 2026 mFat <newmfat@gmail.com> - 5.5.2
- Bug fixes

* Tue Jul 14 2026 mFat <newmfat@gmail.com> - 5.5.1
- Docker Console UI improvements
- File manager UI improvements
- Reorganized main menu
- Bug fixes

* Mon Jul 13 2026 mFat <newmfat@gmail.com> - 5.5.0
- Backup settings and credentials to Bitwarden/Vaultwarden right from SSH Pilot and restore on other devices
- More credential storage backends including Keepass, Bitwarden and rbw
- Improvements to Pyxtermjs terminal backend
- Various bug fixes and performance improvements

* Sat Jun 27 2026 mFat <newmfat@gmail.com> - 5.4.6
- Fixes SCP bug in Flatpak
- Adds "Edit as Root" button to text editor. Edit eny remote files with sudo
- Better logging and diagnostics suite

* Fri Jun 26 2026 mFat <newmfat@gmail.com> - 5.4.5
- Improved drag and drop and group nesting experience

* Fri Jun 26 2026 mFat <newmfat@gmail.com> - 5.4.4
- Added support for nested groups
- Improvements to Drag & Drop experience in connection list
- Fixed scp failing to download directories
- Bug fixes

* Wed Jun 24 2026 mFat <newmfat@gmail.com> - 5.4.3
- Bug fixes
- Performance improvements for SFTP file manager
- Added option to copy text on select

* Wed Jun 24 2026 mFat <newmfat@gmail.com> - 5.4.2
- Bug fixes

* Wed Jun 24 2026 mFat <newmfat@gmail.com> - 5.4.1
- New Docker/Podman management console
- New plugin feature + plugin SDk with a bunch of experimental plugins
- Support for additional protocols (mosh, serial, etc.)
- UI fixes and improvements

* Wed Jun 24 2026 mFat <newmfat@gmail.com> - 5.4.0
- Docker/Podman container management console
- New plugin framework and SDK
- New plugin settings to install and manage plugins
- Improved SSH config editor
- UI fixes and improvements
- Additional protocols

* Fri Jun 12 2026 mFat <newmfat@gmail.com> - 5.3.0
- New "Tags" feature: add tags to connections
- Search now supports tags
- New tags view for the connection list
- Drag and drop a connection on a tag group to apply tag
- Added inline autocompletion for tags
- Added inline autocompletion for jump hosts
- Added support for selecting connections with space key

* Thu Jun 11 2026 mFat <newmfat@gmail.com> - 5.2.9
- Bug fixes

* Wed Jun 10 2026 mFat <newmfat@gmail.com> - 5.2.8
- Updated ssh-copy-id dialog
- Fixes macOS keychain prompting repeatedly
- Minor UI improvements and bug fixes

* Wed Jun 10 2026 mFat <newmfat@gmail.com> - 5.2.7
- Bug fixes

* Wed Jun 10 2026 mFat <newmfat@gmail.com> - 5.2.6
- Improved connection editor
- Bug fixes

* Tue Jun 09 2026 mFat <newmfat@gmail.com> - 5.2.5
- Bug fixes

* Tue Jun 09 2026 mFat <newmfat@gmail.com> - 5.2.4
- Bug fixes and UI improvements

* Sun Jun 07 2026 mFat <newmfat@gmail.com> - 5.2.3
- Added fallback for older libadwaita versions failing to load connection editor

* Sun Jun 07 2026 mFat <newmfat@gmail.com> - 5.2.2
- Bug fixes

* Sun Jun 07 2026 mFat <newmfat@gmail.com> - 5.2.1
- Bug fixes

* Sat Jun 06 2026 mFat <newmfat@gmail.com> - 5.2.0
- Drag and drop a connection on an existing terminal to create a split view

* Wed Jun 03 2026 mFat <newmfat@gmail.com> - 5.1.7
- Bug fixes and improvements

* Tue Jun 02 2026 mFat <newmfat@gmail.com> - 5.1.5
- Added type-ahead search - open the app, start typing and press enter. The first matching host will be connected
- Made it easier to switch between the terminal and connection list with Ctrl+Shift+L
- Bug fixes

* Tue Jun 02 2026 mFat <newmfat@gmail.com> - 5.1.4
- Better look and feel for built-in file manager
- Zoom control for file manager
- New option to always show Commands sidebar
- More reliable SFTP file transfers
- Changed default connection list shortcut to Ctrl+Shift+L
- Various bug fixes and UI improvements

* Tue Jun 02 2026 mFat <newmfat@gmail.com> - 5.1.3
- Better look and feel for built-in file manager

* Mon Jun 01 2026 mFat <newmfat@gmail.com> - 5.1.1
- Bug fixes

* Mon Jun 01 2026 mFat <newmfat@gmail.com> - 5.1.0
- Introducing Command Blocks - Organize your favorite commands in folders, insert them into terminal with a simple double-click
- Choose a command from your command snippet intventory to run on a single host or a group of machines
- More improvements to Split View

* Sat May 30 2026 mFat <newmfat@gmail.com> - 5.0.0
- New "Sessions" feature — Save, open, rename, and delete snapshots of your open tabs and restore them automatically
- Pin saved sessions to the start page for one-click restore
- Copy to group — Add a connection to another group without removing it from its current group(s). Same connection can appear in multiple groups.
- Jump host picker — Pick jump hosts from your saved connections when editing a connection.
- Better Split View - Resize terminal panes freely, drag and drop an entire group onto a Split View
- Minor UI fixes and improvements

* Fri May 29 2026 mFat <newmfat@gmail.com> - 4.9.2
- - Bug fixes

* Fri May 29 2026 mFat <newmfat@gmail.com> - 4.9.0
- - New "Splt View" feature - view terminals side by side inside any terminal tab
- - New context menu item to copy host address

* Mon May 25 2026 mFat <newmfat@gmail.com> - 4.8.3
- - Updated flatpak to GNOME Platform 50

* Mon May 25 2026 mFat <newmfat@gmail.com> - 4.8.2
- - Added URL support to terminal
- - Bug fixes

* Sun May 24 2026 mFat <newmfat@gmail.com> - 4.8.1
- - Bug fixes

* Sat May 23 2026 mFat <newmfat@gmail.com> - 4.8.0
- - Fixes for Quick Connect function
- - Add option to save Quick Connect host
- - Added option to rename a tab - Double-click any terminal tab to rename
- - Added support for Wake on Lan
- - Added pre-connection command support

* Sat Dec 27 2025 mFat <newmfat@gmail.com> - 4.7.9
- - Minor bug fixes

* Fri Dec 12 2025 mFat <newmfat@gmail.com> - 4.7.8
- - Bug fixes

* Fri Dec 12 2025 mFat <newmfat@gmail.com> - 4.7.7
- - Fixed saved secrets not used for login

* Thu Dec 11 2025 mFat <newmfat@gmail.com> - 4.7.6
- - Support for sidebar resizing
- - Toggles for info labels in sidebar
- - Updated color badges
- - Various bug fixes and UI improvements

* Thu Dec 11 2025 mFat <newmfat@gmail.com> - 4.7.5
- - Bug fixes

* Wed Dec 10 2025 mFat <newmfat@gmail.com> - 4.7.4
- - Added option to resize sidebar
- - Fixed long host values making sidebar too wide
- - Bug fixes and UI improvements

* Wed Dec 10 2025 mFat <newmfat@gmail.com> - 4.7.3
- - Drag and drop files and folders on terminal to upload via SCP

* Wed Dec 10 2025 mFat <newmfat@gmail.com> - 4.7.2
- - Bug fixes

