**SSH Pilot** is a user-friendly SSH and SFTP client for Linux, macOS and Windows.

[![Latest release](https://img.shields.io/github/v/release/mfat/sshpilot)](https://github.com/mfat/sshpilot/releases/latest)
[![License: GPL v3](https://img.shields.io/github/license/mfat/sshpilot)](LICENSE)

<p align="center">
<img src="screenshots/main.png" alt="Connection sidebar and terminal" width="90%" /><br/>
<sub>Connections sidebar with a terminal session</sub>
</p>

<p align="center">
<img src="screenshots/dashboard.webp" alt="Server dashboard with CPU, memory, and disk usage" width="90%" /><br/>
<sub>Server dashboard with live resource usage and system details</sub>
</p>

<p align="center">
<img src="screenshots/file-manager.webp" alt="Dual-pane SFTP file manager" width="90%" /><br/>
<sub>Dual-pane SFTP file manager</sub>
</p>

<p align="center">
<img src="screenshots/split.png" alt="Split view with multiple terminals" width="90%" /><br/>
<sub>Split view with multiple terminals</sub>
</p>

<p align="center">
<img src="screenshots/ssh-copy-id.webp" alt="Copy key to server dialog" width="90%" /><br/>
<sub>Key transfer to a server (ssh-copy-id)</sub>
</p>

## Features

- Works with your existing ~/.ssh/config
- Integrated terminal with tabbed interface and split view support (works with your favorite terminal apps too)
- Intuitive, minimal UI with keyboard navigation and customizable shortcuts
- Built-in SFTP dual-pane file manager
- SCP download/upload support
- Key transfer to server (ssh-copy-id)
- Known hosts and Authorized keys management (local & remote)
- Graphical Docker container manager
- Support for various secure storage backends (libsecret, Keepass, Bitwarden/Vaultwarden, pass)
- Backup and restore to/from Bitwarden/Vaultwarden, or your own servers (supports app settings, secrets and keys)
- Snippets for quick execution of scripts/commands
- Extensible via plugins

## Download

The Windows installer on the Releases page is covered by our [code signing policy](#code-signing-policy).

You can download directly from the [Releases](https://github.com/mfat/sshpilot/releases/) section, but we recommend adding one of the repositories below for automatic updates:

### <img src="https://img.icons8.com/color/48/000000/ubuntu.png" width="24"/> Ubuntu PPA

```bash
sudo add-apt-repository ppa:mfat/sshpilot
sudo apt update
sudo apt install sshpilot
```

### <img src="https://img.icons8.com/color/48/000000/debian.png" width="24"/> Debian APT Repository

1. Add the GPG key:
```bash
curl -fsSL https://mfat.github.io/sshpilot-ppa/pubkey.gpg | sudo gpg --dearmor -o /usr/share/keyrings/sshpilot-ppa.gpg
```

2. Add the repository:
```bash
echo "deb [signed-by=/usr/share/keyrings/sshpilot-ppa.gpg] https://mfat.github.io/sshpilot-ppa any main" | sudo tee /etc/apt/sources.list.d/sshpilot-ppa.list
```

3. Update and install:
```bash
sudo apt update
sudo apt install sshpilot
```

For more information, visit: https://mfat.github.io/sshpilot-ppa/


### <img src="https://upload.wikimedia.org/wikipedia/commons/3/3f/Fedora_logo.svg" width="24" height="24"/> Fedora/RHEL COPR Repository

This repository provides automatic updates for SSH Pilot on Fedora 43 and
later and on RHEL / CentOS Stream / AlmaLinux / Rocky Linux 10, for x86-64
and aarch64.

```bash
dnf copr enable mahdif62/sshpilot
dnf install sshpilot
```

On RHEL and its rebuilds, enable [EPEL](https://docs.fedoraproject.org/en-US/epel/)
first: WebKitGTK 6 and python3-keyring come from there.

[![Copr build status](https://copr.fedorainfracloud.org/coprs/mahdif62/sshpilot/package/sshpilot/status_image/last_build.png)](https://copr.fedorainfracloud.org/coprs/mahdif62/sshpilot/package/sshpilot/)

The `.rpm` files attached to GitHub releases are built on the newest Fedora,
hence the `fc45`-style tag in the file name, but they install on every
version in the [minimum requirements](#operating-system): Fedora 43 and
later, and RHEL 10 and its rebuilds with EPEL enabled. They are not signed.
Install a downloaded one with dnf, which also pulls in its dependencies:

```bash
sudo dnf install ./sshpilot-*.rpm
```

Plain `rpm -i`/`rpm -U` refuses it on Fedora 45 and later ("does not verify:
no signature"), because RPM 6.1 requires a signature by default.


### <img src="https://flathub.org/favicon.svg" width="24" height="24"/> Flatpak
Available on [Flathub](https://flathub.org/en/apps/io.github.mfat.sshpilot)

<p align="left">
<a href='https://flathub.org/apps/io.github.mfat.sshpilot'>
    <img width='160' alt='Get it on Flathub' src='https://flathub.org/api/badge?locale=en'/>
  </a>
</p>

OR in a terminal type: 

```bash
flatpak install flathub io.github.mfat.sshpilot
```

### <img src="https://img.icons8.com/color/48/000000/arch-linux.png" width="24"/> Arch Linux
Arch Linux package via AUR: https://aur.archlinux.org/packages/sshpilot

```bash
# replace yay with your AUR helper of choice, e.g. paru
yay -S sshpilot
```

OR

Nightly Arch Linux package via AUR (community maintained): https://aur.archlinux.org/packages/sshpilot-git

```bash
# replace yay with your AUR helper of choice, e.g. paru
yay -S sshpilot-git
```

### AppImage (x86-64)

A single self-contained file for any distribution that meets the
[minimum requirements](#operating-system). It bundles GTK 4, libadwaita, VTE,
GtkSourceView, WebKitGTK and Python — so the xterm.js terminal backend and
the Host Info tab work the same as in the other packages — and uses the host's
`ssh`. Download
`sshpilot-<version>-linux-x86_64.AppImage` from the
[Releases](https://github.com/mfat/sshpilot/releases/) page — there are no
automatic updates, so grab a new one when a release lands.

```bash
chmod +x sshpilot-*-linux-x86_64.AppImage
./sshpilot-*-linux-x86_64.AppImage
```

The AppImage mounts itself with FUSE 3, which every supported distribution
ships; on a system without it, run the file with `--appimage-extract-and-run`.

### <img src="https://brew.sh/assets/img/homebrew-256x256.png" width="24" height="24"/> Homebrew (macOS + Linux)

```bash
brew tap mfat/sshpilot
brew install sshpilot
```

More info here: https://github.com/mfat/homebrew-sshpilot

Works on macOS Homebrew (Apple Silicon) and Linuxbrew. On an Intel Mac, use the DMG below instead: Homebrew no longer builds packages for Intel Macs, so the formula would compile its whole dependency tree for hours, and it refuses to install there. The formula is build-from-source; first install pulls the GTK4 stack and compiles a Python virtualenv with the runtime deps. After install, launch sshPilot from a terminal inside an active desktop session (Wayland/X11 + dbus on Linux; native on macOS).

### <img src="https://upload.wikimedia.org/wikipedia/commons/7/74/Apple_logo_dark_grey.svg" height="24"/> macOS (aarch64 and x86-64)
Download the dmg file from the releases section https://github.com/mfat/sshpilot/releases/

### For development on macOS:
```bash
brew install gtk4 libadwaita pygobject3 py3cairo vte3 gobject-introspection adwaita-icon-theme pkg-config glib graphene icu4c sshpass gtksourceview5
```

**Note:** `webkitgtk` is Linux-only and not available on macOS via Homebrew. The xterm.js backend is not available on macOS; the application will use the VTE backend instead.



---

## Minimum Requirements

### Operating system

| Platform | Minimum version |
|----------|-----------------|
| Debian | 13 (trixie) |
| Ubuntu | 24.04 (noble) |
| Linux Mint | 22 |
| Fedora | 43 |
| RHEL / CentOS Stream / AlmaLinux / Rocky Linux | 10 (with EPEL) |
| Arch Linux | rolling |
| macOS | 14 (Sonoma) |

On any other Linux distribution, install the [Flatpak](#-flatpak) — it runs
everywhere Flatpak does.

### Libraries

| Component    | Minimum Version |
|---------------|----------------|
| Python        | 3.12           |
| GTK 4         | 4.14           |
| libadwaita    | 1.5            |
| VTE (GTK4)    | 0.70           |
| PyGObject     | 3.42           |
| pycairo       | 1.20.0         |
| cryptography  | 42.0           |
| keyring       | 24.3           |
| psutil        | 5.9.0          |
| pykeepass     | 4.0            |
| certifi       | 2023.7.22      |
| GtkSourceView | 5.0            |

---

### Run from Source

[docs/running-from-source.md](docs/running-from-source.md).


## Documentation
- User guide and FAQ: https://github.com/mfat/sshpilot/wiki
- Architecture reference: [docs/architecture.md](docs/architecture.md)
- Diagnostics & logging: [docs/diagnostics.md](docs/diagnostics.md)
- In-repo developer and platform docs: [docs/](docs/)
- Coding-agent setup: [SSH Pilot MCP quickstart](docs/mcp/README.md)
- Writing plugins (protocols & UI pages): [docs/plugins/](docs/plugins/writing-plugins.md)

## Telegram Channel
https://t.me/sshpilot

## Third-Party Libraries

SSH Pilot uses the following third-party libraries:

- **[xterm.js](https://github.com/xtermjs/xterm.js)** - The terminal emulator behind the xterm.js terminal backend, with its fit, search and web-links add-ons (MIT License)

## Code signing policy

Free code signing provided by [SignPath.io](https://about.signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).

The Windows installer attached to each release is built by GitHub Actions from this repository and signed through SignPath after an approver approves the release.

- Committers and reviewers: [Mehdi (@mfat)](https://github.com/mfat)
- Approvers: [Mehdi (@mfat)](https://github.com/mfat)

Privacy: SSH Pilot checks GitHub for new versions when it starts; GitHub sees your IP address. You can turn this off in the Windows installer or in Preferences. Nothing else is sent unless you ask for it. See the [privacy policy](https://sshpilot.app/privacy.html) and the full [code signing policy](https://sshpilot.app/code-signing.html).

## License

SSH Pilot is licensed under the [GNU General Public License v3.0](LICENSE).

## Special Thanks

- [Elibugy](https://www.linkedin.com/in/elham-hesaraki), [Mo Efazati](https://github.com/efazati) and [Sadeq](https://github.com/sadeq-n-yazdi) for supporting development
- Behnam Tavakkoli, Chalist and Kalpase, Ramin Najjarbashi, Farid and Narbeh for testing
- Icon designed by [Blisterexe](https://github.com/Blisterexe)

## Support Development

Ko-fi: https://ko-fi.com/newmfat


Bitcoin:

```
bc1qqtsyf0ft85zshsnw25jgsxnqy45rfa867zqk4t
```

Doge:
```
DRzNb8DycFD65H6oHNLuzyTzY1S5avPHHx
```
USDT (TRC20)
```
TAvQWVD83DB3QuDspnMh4uiJ7hi4Jzcr6X
```
