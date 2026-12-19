<div align="center">

<img src="data/icons/hicolor/scalable/apps/io.github.mfat.sshpilot.svg" width="112" alt="SSH Pilot icon" />

# SSH Pilot

**SSH and SFTP client for Linux, macOS and Windows.**<br/>
Works with your existing `~/.ssh/config`. Free and open source.

<a href="https://github.com/mfat/sshpilot/releases/download/v6.6.3/SSHPilot-6.6.3-windows-x86_64-setup.exe"><img height="40" alt="Download for Windows" src="https://img.shields.io/badge/Download%20for%20Windows-3584e4?style=for-the-badge" /></a>
<a href="https://github.com/mfat/sshpilot/releases/download/v6.6.3/sshPilot-macOS-6.6.3-aarch64.dmg"><img height="40" alt="Download for macOS, Apple silicon" src="https://img.shields.io/badge/Download%20for%20macOS-3584e4?style=for-the-badge" /></a>
<a href="#linux"><img height="40" alt="Install on Linux" src="https://img.shields.io/badge/Install%20on%20Linux-3584e4?style=for-the-badge" /></a>

[Mac with Intel](https://github.com/mfat/sshpilot/releases/download/v6.6.3/sshPilot-macOS-6.6.3-x86_64.dmg) · [All downloads](#download) · [Website](https://sshpilot.app) · [User guide](https://github.com/mfat/sshpilot/wiki) · [Release notes](https://github.com/mfat/sshpilot/releases/latest)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/main-dark.webp" />
  <img src="screenshots/main-light.webp" alt="SSH Pilot with grouped connections and a terminal session" width="90%" />
</picture>

</div>

## Download

| System | Download | Requires |
|---|---|---|
| **Windows** | [Installer (x64)](https://github.com/mfat/sshpilot/releases/download/v6.6.3/SSHPilot-6.6.3-windows-x86_64-setup.exe) · [Portable (x64)](https://github.com/mfat/sshpilot/releases/download/v6.6.3/SSHPilot-6.6.3-windows-x86_64-portable.zip) | Windows 10 (1809) or 11 |
| **macOS** | [Apple silicon](https://github.com/mfat/sshpilot/releases/download/v6.6.3/sshPilot-macOS-6.6.3-aarch64.dmg) · [Intel](https://github.com/mfat/sshpilot/releases/download/v6.6.3/sshPilot-macOS-6.6.3-x86_64.dmg)<br/>[Apple silicon, Vulkan](https://github.com/mfat/sshpilot/releases/download/v6.6.3/sshPilot-macOS-6.6.3-aarch64-vulkan.dmg) (experimental) | macOS 14 |
| **Debian, Ubuntu, Mint** | [.deb x86-64](https://github.com/mfat/sshpilot/releases/download/v6.6.3/sshpilot_6.6.3-1_amd64.deb) · [.deb ARM64](https://github.com/mfat/sshpilot/releases/download/v6.6.3/sshpilot_6.6.3-1_arm64.deb) | Debian 13, Ubuntu 24.04, Mint 22 |
| **Fedora, RHEL** | [.rpm x86-64](https://github.com/mfat/sshpilot/releases/download/v6.6.3/sshpilot-6.6.3-1.fc45.x86_64.rpm) · [.rpm ARM64](https://github.com/mfat/sshpilot/releases/download/v6.6.3/sshpilot-6.6.3-1.fc45.aarch64.rpm) | Fedora 43, RHEL 10 with EPEL |
| **Any Linux** | [Flathub](https://flathub.org/apps/io.github.mfat.sshpilot) · [AppImage (x86-64)](https://github.com/mfat/sshpilot/releases/download/v6.6.3/sshpilot-6.6.3-linux-x86_64.AppImage) | Flatpak, or a distribution [listed below](#system-requirements) |

On Linux, installing from a repository gives you automatic updates.

### Linux

**Flatpak, any distribution**

```bash
flatpak install flathub io.github.mfat.sshpilot
```

**Ubuntu and Linux Mint**

```bash
sudo add-apt-repository ppa:mfat/sshpilot
sudo apt update
sudo apt install sshpilot
```

**Debian** ([repository details](https://mfat.github.io/sshpilot-ppa/))

```bash
curl -fsSL https://mfat.github.io/sshpilot-ppa/pubkey.gpg | sudo gpg --dearmor -o /usr/share/keyrings/sshpilot-ppa.gpg
echo "deb [signed-by=/usr/share/keyrings/sshpilot-ppa.gpg] https://mfat.github.io/sshpilot-ppa any main" | sudo tee /etc/apt/sources.list.d/sshpilot-ppa.list
sudo apt update
sudo apt install sshpilot
```

**Fedora and RHEL 10** (on RHEL, CentOS Stream, AlmaLinux and Rocky Linux, enable [EPEL](https://docs.fedoraproject.org/en-US/epel/) first)

```bash
sudo dnf copr enable mahdif62/sshpilot
sudo dnf install sshpilot
```

**Arch Linux** ([AUR](https://aur.archlinux.org/packages/sshpilot); a community-maintained nightly is at [sshpilot-git](https://aur.archlinux.org/packages/sshpilot-git))

```bash
yay -S sshpilot
```

<details>
<summary><b>Installing a downloaded .deb, .rpm or AppImage</b></summary>

<br/>

**.deb**

```bash
sudo apt install ./sshpilot_*.deb
```

**.rpm**

```bash
sudo dnf install ./sshpilot-*.rpm
```

Use `dnf`, not `rpm -i` or `rpm -U`. The release packages are not signed, and RPM 6.1 (Fedora 45 and later) refuses unsigned packages by default. The `fc` tag in the file name is the Fedora version it was built on; the package installs on every supported version.

**AppImage**

```bash
chmod +x sshpilot-*-linux-x86_64.AppImage
./sshpilot-*-linux-x86_64.AppImage
```

The AppImage bundles everything except `ssh`, which it takes from your system. It can update itself: when a new version is out, SSH Pilot offers to download and install it. On a system without FUSE 3, run it with `--appimage-extract-and-run`.

</details>

### macOS

Open the `.dmg` and drag SSH Pilot to Applications. The app is not notarized by Apple, so macOS blocks it the first time you open it. To allow it, go to **System Settings → Privacy & Security** and click **Open Anyway**.

The experimental Vulkan build is for Apple silicon only. Try it if the window does not redraw correctly in the standard build: it draws with Vulkan instead of OpenGL. You can switch back in **Settings → Advanced → Graphics → Renderer**.

<details>
<summary><b>Homebrew (Apple silicon and Linux)</b></summary>

<br/>

```bash
brew tap mfat/sshpilot
brew install sshpilot
```

The formula builds from source, so the first install takes a while. Start SSH Pilot from a terminal in your desktop session. On an Intel Mac, use the `.dmg`. More in [homebrew-sshpilot](https://github.com/mfat/homebrew-sshpilot).

</details>

### Windows

**Installer:** run it and follow the steps. It does not need administrator rights, and it is covered by our [code signing policy](#code-signing-policy). The installed app can update itself.

**Portable:** unzip it anywhere and run `sshPilot.exe`. To remove it, delete the folder. Settings are still stored in your Windows user profile. The portable build is not signed, so Windows may warn you the first time you run it.

## Features

- **Connections:** reads and writes your `~/.ssh/config`, with coloured groups, tags and search
- **Protocols:** SSH, plus RDP, Mosh, Telnet, serial consoles, Kubernetes and Docker shells built in
- **Terminal:** tabs and split view, Broadcast Command to type into every pane at once, or use your own terminal app
- **Sessions:** reopens your tabs and split views where you left off
- **Files:** dual-pane SFTP file manager, plus SCP upload and download
- **Server dashboard:** live CPU, memory, disk and system details
- **Docker:** graphical container manager
- **Keys:** copy keys to servers (ssh-copy-id), and manage known hosts and authorized keys, local and remote
- **Secrets:** libsecret, KeePass, Bitwarden/Vaultwarden or pass
- **Backup:** save and restore settings, secrets and keys with Bitwarden/Vaultwarden or your own server
- **Snippets:** run saved commands and scripts quickly
- **Keyboard:** full navigation and customizable shortcuts
- **Plugins:** add more protocols and pages with the [plugin SDK](docs/plugins/writing-plugins.md)

<table>
<tr>
<td width="50%">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/files-terminal-dark.webp" />
  <img src="screenshots/files-terminal-light.webp" alt="Terminal and SFTP file manager in one tab" />
</picture><br/><sub>Terminal and files in one tab</sub>

</td>
<td width="50%">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/split-dark.webp" />
  <img src="screenshots/split-light.webp" alt="Split view with four terminals" />
</picture><br/><sub>Split view</sub>

</td>
</tr>
<tr>
<td width="50%">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/dashboard-dark.webp" />
  <img src="screenshots/dashboard-light.webp" alt="Server dashboard with CPU, memory and disk usage" />
</picture><br/><sub>Server dashboard</sub>

</td>
<td width="50%">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/dashboard-resources-dark.webp" />
  <img src="screenshots/dashboard-resources-light.webp" alt="Dashboard resources page with per-core CPU and load" />
</picture><br/><sub>Live resources</sub>

</td>
</tr>
<tr>
<td width="50%">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/monitor-dark.webp" />
  <img src="screenshots/monitor-light.webp" alt="btop running on a server" />
</picture><br/><sub>Full-colour terminal</sub>

</td>
<td width="50%">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/vim-dark.webp" />
  <img src="screenshots/vim-light.webp" alt="Editing code in vim over SSH" />
</picture><br/><sub>Editing over SSH</sub>

</td>
</tr>
</table>

## System requirements

| Platform | Minimum version |
|----------|-----------------|
| Debian | 13 (trixie) |
| Ubuntu | 24.04 (noble) |
| Linux Mint | 22 |
| Fedora | 43 |
| RHEL / CentOS Stream / AlmaLinux / Rocky Linux | 10 (with EPEL) |
| Arch Linux | rolling |
| macOS | 14 (Sonoma) |
| Windows | 10 (1809) |

On any other Linux distribution, use the [Flatpak](#linux).

<details>
<summary><b>Library versions, for packagers and source builds</b></summary>

<br/>

| Component | Minimum version |
|---|---|
| Python | 3.12 |
| GTK 4 | 4.14 |
| libadwaita | 1.5 |
| VTE (GTK4) | 0.70 |
| PyGObject | 3.42 |
| pycairo | 1.20.0 |
| cryptography | 42.0 |
| keyring | 24.3 |
| psutil | 5.9.0 |
| pykeepass | 4.0 |
| certifi | 2023.7.22 |
| GtkSourceView | 5.0 |

</details>

## Documentation

- [User guide and FAQ](https://github.com/mfat/sshpilot/wiki)
- [Run from source](docs/running-from-source.md) · [on macOS](docs/INSTALL-macos.md) · [on Windows](docs/running-on-windows.md)
- [Write a plugin](docs/plugins/writing-plugins.md)
- [Architecture](docs/architecture.md) · [Diagnostics and logging](docs/diagnostics.md) · [All developer docs](docs/)
- [MCP quickstart for coding agents](docs/mcp/README.md)

## Community and support

Ask questions and follow news in the [Telegram channel](https://t.me/sshpilot). Report bugs in [Issues](https://github.com/mfat/sshpilot/issues). To contribute, see [CONTRIBUTING.md](CONTRIBUTING.md).

If SSH Pilot is useful to you, you can support it on [Ko-fi](https://ko-fi.com/newmfat).

<details>
<summary><b>Donate with cryptocurrency</b></summary>

<br/>

Bitcoin

```
bc1qqtsyf0ft85zshsnw25jgsxnqy45rfa867zqk4t
```

Dogecoin

```
DRzNb8DycFD65H6oHNLuzyTzY1S5avPHHx
```

USDT (TRC20)

```
TAvQWVD83DB3QuDspnMh4uiJ7hi4Jzcr6X
```

</details>

## Code signing policy

Free code signing provided by [SignPath.io](https://about.signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).

The Windows installer attached to each release is built by GitHub Actions from this repository and signed through SignPath after an approver approves the release.

- Committers and reviewers: [Mehdi (@mfat)](https://github.com/mfat)
- Approvers: [Mehdi (@mfat)](https://github.com/mfat)

Privacy: SSH Pilot checks GitHub for new versions when it starts; GitHub sees your IP address. You can turn this off in the Windows installer or in Preferences. Nothing else is sent unless you ask for it. See the [privacy policy](https://sshpilot.app/privacy.html) and the full [code signing policy](https://sshpilot.app/code-signing.html).

## Credits

- [Elibugy](https://www.linkedin.com/in/elham-hesaraki), [Mo Efazati](https://github.com/efazati) and [Sadeq](https://github.com/sadeq-n-yazdi) for supporting development
- Behnam Tavakkoli, Chalist and Kalpase, Ramin Najjarbashi, Farid and Narbeh for testing
- Icon designed by [Blisterexe](https://github.com/Blisterexe)
- Terminal backend: [xterm.js](https://github.com/xtermjs/xterm.js), with its fit, search and web-links add-ons (MIT License)

## License

[GNU General Public License v3.0](LICENSE)
