# gtkghostty

A GTK 4 terminal widget on [libghostty-vt](https://lib.ghostty.org/vt/), Ghostty's terminal
core. Written in C, usable from any GObject language, on Linux, macOS and Windows.

- Ghostty's emulation, scrollback, selection and search
- Kitty and legacy keyboard protocols, input methods, mouse reporting
- Images (Kitty graphics)
- Readable by screen readers
- OSC 8 links, OSC 52 copy (programs can set the clipboard, never read it), OSC 7 directory,
  OSC 9;4 progress, OSC 22 pointer shapes, copy as HTML, themes, zoom
- Legacy encodings (Latin-1, Shift_JIS, GBK, ...) alongside UTF-8
- Box drawing, Powerline, braille and block glyphs drawn on the grid
- Feed it any byte stream; `GtkGhostty.Pty` optionally runs a local program (PTY or ConPTY)

## Use

```python
import gi
gi.require_version("GtkGhostty", "1")
from gi.repository import GtkGhostty

terminal = GtkGhostty.Terminal()
pty = GtkGhostty.Pty.spawn(["bash"], None, None, terminal.get_columns(), terminal.get_rows())
pty.attach(terminal)
```

For other streams (SSH, serial, sockets), pass output to `feed_data()` and write the `input`
and `reply` signals back. See [`examples/`](examples/); Python type stubs are in
[`stubs/`](stubs/gi-stubs/repository/GtkGhostty.pyi).

## Install

**Debian 13, Ubuntu 24.04 and newer** ([APT repository](https://github.com/mfat/sshpilot-ppa)):

```sh
curl -fsSL https://mfat.github.io/sshpilot-ppa/pubkey.gpg | sudo gpg --dearmor -o /usr/share/keyrings/sshpilot-ppa.gpg
echo "deb [signed-by=/usr/share/keyrings/sshpilot-ppa.gpg] https://mfat.github.io/sshpilot-ppa any main" | sudo tee /etc/apt/sources.list.d/sshpilot-ppa.list
sudo apt update
sudo apt install gir1.2-gtkghostty-1   # for Python
sudo apt install libgtkghostty-dev     # for C and Vala
```

**Fedora 43 and newer, EPEL 10** ([COPR](https://copr.fedorainfracloud.org/coprs/mahdif62/sshpilot/)):

```sh
sudo dnf copr enable mahdif62/sshpilot
sudo dnf install gtkghostty         # for Python
sudo dnf install gtkghostty-devel   # for C and Vala
```

**Arch Linux** ([AUR](https://aur.archlinux.org/packages/gtkghostty)), with an AUR helper such as yay:

```sh
yay -S gtkghostty
```

or without one:

```sh
git clone https://aur.archlinux.org/gtkghostty.git
cd gtkghostty
makepkg -si
```

**Windows:** unzip a [release](https://github.com/mfat/gtkghostty/releases) over its gvsbuild GTK.

**macOS and other Linux:** [build from source](docs/BUILDING.md).

An application can also [ship its own copy](docs/BUILDING.md#installing), as the ones below do.

## Used by

- [SSH Pilot](https://github.com/mfat/sshpilot), an SSH connection manager, in Python
- [Flickterm](https://github.com/mfat/flickterm), a terminal with tabs, splits and plugins, in C

## More

- [API reference](https://mfat.github.io/gtkghostty/)
- [Building](docs/BUILDING.md)
- [Moving from VTE](docs/FROM_VTE.md)
- [API stability](docs/API_STABILITY.md): what stays compatible, and how it is checked
- [Design](docs/DESIGN.md): how it works, platform notes, what is not done yet
- [Roadmap](docs/ROADMAP.md): what could come next
- [Changes](CHANGELOG.md), [Contributing](CONTRIBUTING.md), [Security](SECURITY.md)

LGPL-2.1-or-later ([`COPYING`](COPYING)); credits in [`NOTICE`](NOTICE).
