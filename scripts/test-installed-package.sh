#!/bin/bash
# Install a built sshpilot .rpm or .deb on this system and check that it works
# the way a user would find it:
#
#   1. the package manager resolves every dependency from the distribution's
#      own repositories. Recommends are left out: what the package requires
#      alone must give a working app, the recommended extras only features
#      that degrade gracefully. The only ones added back are what the RDP tab
#      needs, so step 2 can check it;
#   2. the bundled gtk4-frdp (RDP tab) and gtkghostty (terminal widget) load,
#      through the app's own loaders, against this system's GTK and FreeRDP;
#   3. the app starts, logs in to a throwaway sshd in a tab, opens a local
#      shell and quits cleanly (scripts/verify_macos_gui_smoke.py, under Xvfb).
#
# CI runs it on the oldest release of each distribution the README's minimum
# requirements name (build-rpm.yml, build-deb.yml). It is meant for a
# disposable container running as root -- it installs packages and adds a
# user. From a checkout:
#
#   podman run --rm --init -v "$PWD:/src:ro,Z" fedora:43 \
#       /src/scripts/test-installed-package.sh /src/path/to/sshpilot-*.x86_64.rpm
#   podman run --rm --init -v "$PWD:/src:ro,Z" debian:13 \
#       /src/scripts/test-installed-package.sh /src/path/to/sshpilot_*_amd64.deb
#
# Optional second argument: a directory for diagnostics on failure.
set -euo pipefail

PACKAGE=$(readlink -f "${1:?usage: test-installed-package.sh <sshpilot.rpm|.deb> [artifacts-dir]}")
ARTIFACTS=${2:-}
SRC=$(cd "$(dirname "$0")/.." && pwd)

. /etc/os-release
echo "### $PRETTY_NAME"

# --- 1. install ------------------------------------------------------------
# The test tools: Xvfb, key events, the throwaway server, process listing.
case "$PACKAGE" in
*.rpm)
    # fedora-cisco-openh264: hosted by Cisco, unreachable from CI runners (see
    # build-rpm.yml); the GTK stack depsolves to Fedora's noopenh264 stub.
    DNF=(dnf install -y --setopt=install_weak_deps=False)
    if [[ "$ID" == fedora ]]; then
        DNF+=(--disablerepo=fedora-cisco-openh264)
    else
        # RHEL and rebuilds: WebKitGTK 6 and python3-keyring are in EPEL,
        # which needs CRB.
        dnf install -y epel-release dnf-plugins-core
        dnf config-manager --set-enabled crb
    fi
    "${DNF[@]}" "$PACKAGE"
    # Recommended: FreeRDP 3, which the bundled gtk4-frdp links against.
    "${DNF[@]}" freerdp-libs
    "${DNF[@]}" xorg-x11-xauth openssh-server openssh-clients dbus-daemon \
        procps-ng util-linux shadow-utils
    if [[ "$ID" == fedora ]]; then
        "${DNF[@]}" xorg-x11-server-Xvfb xdotool
    else
        # EL10 dropped the X.org server, so no Xvfb: xwfb-run's Xwayland in
        # a headless Weston instead. Nor is xdotool in EPEL 10; EPEL 9's
        # build is the newest there is (3.20211022, 2021), and it links only
        # against X libraries EL10 still ships. Test tooling only.
        "${DNF[@]}" xwayland-run weston \
            https://dl.fedoraproject.org/pub/epel/9/Everything/x86_64/Packages/l/libxdo-3.20211022.1-1.el9.x86_64.rpm \
            https://dl.fedoraproject.org/pub/epel/9/Everything/x86_64/Packages/x/xdotool-3.20211022.1-1.el9.x86_64.rpm
    fi
    rpm -q sshpilot gtk4 libadwaita vte291-gtk4 python3 freerdp-libs
    ;;
*.deb)
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    apt-get install -y -q --no-install-recommends "$PACKAGE"
    # Recommended: FreeRDP 3, which the bundled gtk4-frdp links against, and
    # (PyGObject before 3.52) the GIRepository typelib that adds its directory
    # to GI's search path.
    apt-get install -y -q --no-install-recommends libfreerdp3-3 \
        libfreerdp-client3-3 libwinpr3-3 gir1.2-girepository-2.0
    apt-get install -y -q --no-install-recommends xvfb xauth xdotool \
        openssh-server openssh-client dbus dbus-x11 procps util-linux passwd
    dpkg-query -W sshpilot libgtk-4-1 libadwaita-1-0 libvte-2.91-gtk4-0 python3 \
        'libfreerdp3-3*'
    ;;
*)
    echo "not an .rpm or .deb: $PACKAGE" >&2
    exit 2
    ;;
esac

# --- 2. bundled libraries --------------------------------------------------
# The launcher records where this package installed the Python code.
MODULEDIR=$(sed -n "s/^_moduledir = '\(.*\)'$/\1/p" /usr/bin/sshpilot)
/usr/bin/python3 - "$MODULEDIR" <<'PY'
import sys
sys.path.insert(1, sys.argv[1])
from sshpilot.rdp_tab import embedded_rdp_available
from sshpilot.terminal_backend_gtkghostty import gtkghostty_available

rdp = embedded_rdp_available()
ghostty, reason = gtkghostty_available()
print(f"embedded RDP: {rdp}; gtkghostty: {ghostty} {reason or ''}")
assert rdp, "the bundled gtk4-frdp does not load"
assert ghostty, f"the bundled gtkghostty does not load: {reason}"
PY

sshpilot --version

# --- 3. GUI smoke ----------------------------------------------------------
# A plain user: the smoke test's sshd runs unprivileged and logs in as whoever
# started it, and the app is not meant to run as root.
id smoke >/dev/null 2>&1 || useradd -m -s /bin/bash smoke
if [[ -n "$ARTIFACTS" ]]; then
    mkdir -p "$ARTIFACTS"
    chown smoke "$ARTIFACTS"
fi
# GDK_BACKEND=x11: the app and xdotool both talk X, to Xvfb or to Xwayland.
# XDG_RUNTIME_DIR: for Weston and Xwayland, which refuse to start without
# one; the smoke test gives the app a scratch one of its own.
RUNTIME_DIR=/tmp/smoke-runtime
install -d -m 700 -o smoke "$RUNTIME_DIR"
if command -v xvfb-run >/dev/null; then
    DISPLAY_RUN=(xvfb-run -a -s "-screen 0 1280x800x24")
else
    DISPLAY_RUN=(xwfb-run -c weston --)
fi
runuser -u smoke -- env -u WAYLAND_DISPLAY GDK_BACKEND=x11 \
    XDG_RUNTIME_DIR="$RUNTIME_DIR" \
    dbus-run-session -- "${DISPLAY_RUN[@]}" \
    /usr/bin/python3 "$SRC/scripts/verify_macos_gui_smoke.py" \
    --command sshpilot ${ARTIFACTS:+--artifacts "$ARTIFACTS"}
echo "### installed $(basename "$PACKAGE") works on $PRETTY_NAME"
