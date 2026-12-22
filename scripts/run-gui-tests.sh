#!/usr/bin/env bash
# Run SSH Pilot's GUI tests headless, fully isolated from the desktop session.
#
#   scripts/run-gui-tests.sh [options] [--] [pytest args...]
#
#   scripts/run-gui-tests.sh tests/gui/test_protocol_tabs.py
#   scripts/run-gui-tests.sh --keyring=locked tests/gui/test_basic_app_functions.py
#   scripts/run-gui-tests.sh -- -k password tests/gui
#
# Options:
#   --keyring=mock    (default) libsecret's mock Secret Service: an empty,
#                     unlocked throwaway keyring (tests/secret_service).
#   --keyring=locked  the mock, with the default collection locked.
#   --keyring=none    no Secret Service at all.
#   --keyring=real    a real gnome-keyring-daemon. CI only: refused unless CI
#                     is set, because on a desktop it can find, prompt for and
#                     re-key the user's own login keyring.
#   --display=x11     (default) Xvfb with GDK_BACKEND=x11.
#   --display=wayland headless Mutter (GNOME's compositor) with a virtual
#                     1400x900 monitor and GDK_BACKEND=wayland. Needs mutter.
#                     Tests that drive real X input (xdotool) skip there.
#   --keep            keep the work directory (logs, sandbox) afterwards.
#
# Everything is set up *before* any bus or keyring starts: a throwaway HOME,
# XDG_* and XDG_RUNTIME_DIR, a private session bus with no service
# directories (nothing can be D-Bus-activated, so no desktop keyring or
# dconf-service can be reached), and a display of its own: Xvfb with no
# WAYLAND_DISPLAY and GDK_BACKEND=x11, or a headless Mutter whose socket
# lives in the throwaway XDG_RUNTIME_DIR, so no window appears on the desktop. A probe then stores and reads a
# password through the app's own libsecret backend before pytest starts.
#
# Default pytest flags: -ra -o addopts= -n0 -p no:hypothesispytest -p no:xvfb
# -m gui (pytest-xvfb, where installed, would start an 800x600 Xvfb of its own
# and point DISPLAY at it, under both displays).
# A later -m in your args replaces the marker. Interpreter: $PYTHON or python3.
# See docs/development/testing.md.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KEYRING=mock
KEEP=0
DISPLAY_KIND=x11
PYTEST_ARGS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --keyring=*) KEYRING="${1#--keyring=}" ;;
        --display=*) DISPLAY_KIND="${1#--display=}" ;;
        --keep) KEEP=1 ;;
        -h|--help) sed -n '2,36p' "$0"; exit 0 ;;
        --) shift; PYTEST_ARGS+=("$@"); break ;;
        *) PYTEST_ARGS+=("$1") ;;
    esac
    shift
done
case "$KEYRING" in
    mock|locked|none) ;;
    real)
        if [[ -z "${CI:-}" ]]; then
            echo "run-gui-tests: --keyring=real is for CI only (CI is not set)." >&2
            echo "On a desktop a real gnome-keyring-daemon can reach your login keyring." >&2
            exit 2
        fi ;;
    *) echo "run-gui-tests: unknown --keyring=$KEYRING" >&2; exit 2 ;;
esac
case "$DISPLAY_KIND" in
    x11) DISPLAY_TOOL=xvfb-run ;;
    wayland) DISPLAY_TOOL=mutter ;;
    *) echo "run-gui-tests: unknown --display=$DISPLAY_KIND" >&2; exit 2 ;;
esac
[[ ${#PYTEST_ARGS[@]} -gt 0 ]] || PYTEST_ARGS=(tests)

PY="${PYTHON:-python3}"
for tool in dbus-daemon "$DISPLAY_TOOL" gdbus "$PY"; do
    command -v "$tool" >/dev/null || { echo "run-gui-tests: $tool not found" >&2; exit 2; }
done

# Short path: the bus socket path must stay under the 108-byte sun_path limit.
WORK="$(mktemp -d /tmp/sshpilot-gui.XXXXXX)"
mkdir -p "$WORK"/{home,config,data,state,cache,log}
install -d -m 0700 "$WORK/run" "$WORK/home/.ssh"
cat >"$WORK/bus.conf" <<EOF
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:path=$WORK/run/bus</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
EOF

# The desktop keyring, if any, to prove afterwards it was not touched.
# The kernel keeps 15 characters of the name: "gnome-keyring-d".
desktop_keyring() { pgrep -u "$(id -u)" -x gnome-keyring-d | sort | tr '\n' ' '; }
KEYRING_BEFORE="$(desktop_keyring || true)"

BUS_PID=""
SECRETS_PID=""
MUTTER_PID=""
cleanup() {
    local rc=$?
    # Recorded PIDs only: never anything found by name or pattern.
    [[ -n "$MUTTER_PID" ]] && kill "$MUTTER_PID" 2>/dev/null || true
    [[ -n "$SECRETS_PID" ]] && kill "$SECRETS_PID" 2>/dev/null || true
    [[ -n "$BUS_PID" ]] && kill "$BUS_PID" 2>/dev/null || true
    wait 2>/dev/null || true
    if [[ "$KEYRING" != real ]]; then
        local after
        after="$(desktop_keyring || true)"
        if [[ "$after" != "$KEYRING_BEFORE" ]]; then
            echo "run-gui-tests: WARNING: desktop gnome-keyring-daemon changed" \
                 "(before: ${KEYRING_BEFORE:-none}, after: ${after:-none})" >&2
            rc=1
        fi
    fi
    if [[ $KEEP -eq 1 || $rc -ne 0 ]]; then
        echo "run-gui-tests: work directory kept: $WORK" >&2
    else
        rm -rf "$WORK"
    fi
    exit $rc
}
trap cleanup EXIT INT TERM

# A clean environment: nothing of the desktop session survives but PATH and
# the locale. In particular no DBUS_SESSION_BUS_ADDRESS, WAYLAND_DISPLAY,
# DISPLAY, GNOME_KEYRING_CONTROL or SSH_AUTH_SOCK.
ENV=(
    "PATH=$PATH"
    "LANG=${LANG:-C.UTF-8}"
    "TERM=${TERM:-xterm-256color}"
    "USER=${USER:-$(id -un)}"
    "LOGNAME=${LOGNAME:-$(id -un)}"
    "HOME=$WORK/home"
    "XDG_CONFIG_HOME=$WORK/config"
    "XDG_DATA_HOME=$WORK/data"
    "XDG_STATE_HOME=$WORK/state"
    "XDG_CACHE_HOME=$WORK/cache"
    "XDG_RUNTIME_DIR=$WORK/run"
    "SSHPILOT_SSH_DIR=$WORK/home/.ssh"
    "SSHPILOT_APP_ID=io.github.mfat.sshpilot.guitests"
    "DBUS_SESSION_BUS_ADDRESS=unix:path=$WORK/run/bus"
    "GSETTINGS_BACKEND=memory"
    "NO_AT_BRIDGE=1"
    "SSHPILOT_GUI_TESTS=1"
    # tests/conftest.py refuses GUI tests without it.
    "SSHPILOT_GUI_ISOLATED=1"
)
WAYLAND_NAME=sshpilot-gui
if [[ "$DISPLAY_KIND" == wayland ]]; then
    # An absolute path, not the bare name: a bare name is looked up in
    # XDG_RUNTIME_DIR, and tests that start a child app give it its own.
    ENV+=("GDK_BACKEND=wayland" "WAYLAND_DISPLAY=$WORK/run/$WAYLAND_NAME" "SSHPILOT_GUI_DISPLAY=wayland")
else
    ENV+=("GDK_BACKEND=x11" "SSHPILOT_GUI_DISPLAY=x11")
fi
[[ -n "${CI:-}" ]] && ENV+=("CI=$CI")
# Test settings the suites read (see docs/development/testing.md).
for name in SSHPILOT_EXPECT_BACKENDS SSHPILOT_TEST_INSTALLED_APP SSHPILOT_GUI_ARTIFACTS; do
    [[ -n "${!name:-}" ]] && ENV+=("$name=${!name}")
done
# Library search paths, to test against an uninstalled build of a widget
# (gtkghostty, gtk4-frdp), a libvterm build or a pyte installed with
# `pip install --target`. They name libraries, nothing of the session.
for name in GI_TYPELIB_PATH LD_LIBRARY_PATH SSHPILOT_LIBVTERM PYTHONPATH; do
    [[ -n "${!name:-}" ]] && ENV+=("$name=${!name}")
done
[[ -n "${VIRTUAL_ENV:-}" ]] && ENV+=("VIRTUAL_ENV=$VIRTUAL_ENV")
run() { env -i "${ENV[@]}" "$@"; }

# env execs the program, so $! is the daemon itself (a backgrounded shell
# function would record its subshell instead and leave the daemon running).
env -i "${ENV[@]}" dbus-daemon --config-file="$WORK/bus.conf" --nofork >"$WORK/log/bus.log" 2>&1 &
BUS_PID=$!
for _ in $(seq 50); do [[ -S "$WORK/run/bus" ]] && break; sleep 0.1; done
[[ -S "$WORK/run/bus" ]] || { echo "run-gui-tests: private bus did not start" >&2; exit 1; }

# The Wayland display: a headless Mutter on the private bus. Its socket is
# created in the throwaway XDG_RUNTIME_DIR, so only this run can reach it.
# No Xwayland: an X client here would be a bug in the test, not a fallback.
DISPLAY_WRAP=()
if [[ "$DISPLAY_KIND" == wayland ]]; then
    env -i "${ENV[@]}" mutter --headless --wayland --no-x11 \
        --wayland-display="$WAYLAND_NAME" --virtual-monitor 1400x900 \
        >"$WORK/log/mutter.log" 2>&1 </dev/null &
    MUTTER_PID=$!
    for _ in $(seq 100); do
        [[ -S "$WORK/run/$WAYLAND_NAME" ]] && break
        kill -0 "$MUTTER_PID" 2>/dev/null || break
        sleep 0.1
    done
    [[ -S "$WORK/run/$WAYLAND_NAME" ]] || {
        echo "run-gui-tests: headless mutter did not start:" >&2
        cat "$WORK/log/mutter.log" >&2; exit 1; }
else
    DISPLAY_WRAP=(xvfb-run -a -s "-screen 0 1400x900x24")
fi

case "$KEYRING" in
    mock|locked)
        state=normal; [[ "$KEYRING" == locked ]] && state=locked
        env -i "${ENV[@]}" "$PY" "$REPO/tests/secret_service/run_mock_service.py" --state "$state" \
            >"$WORK/log/secrets.out" 2>"$WORK/log/secrets.err" &
        SECRETS_PID=$!
        for _ in $(seq 100); do
            grep -q '^:' "$WORK/log/secrets.out" 2>/dev/null && break
            kill -0 "$SECRETS_PID" 2>/dev/null || break
            sleep 0.1
        done
        grep -q '^:' "$WORK/log/secrets.out" 2>/dev/null || {
            echo "run-gui-tests: mock Secret Service did not start:" >&2
            cat "$WORK/log/secrets.err" >&2; exit 1; }
        ;;
    real)
        # Fresh CI runner, private HOME and bus: no keyring of anyone's to find.
        printf ci | run gnome-keyring-daemon --unlock --components=secrets >/dev/null
        ;;
esac

# Probe: the app's own libsecret backend against this keyring, on the test
# display. It
# leaves the keyring as the tests should find it: empty, and still locked in
# --keyring=locked (a write there would complete the unlock prompt).
PROBE='
import os, subprocess, sys
if os.environ["SSHPILOT_GUI_DISPLAY"] == "wayland":
    assert os.environ["WAYLAND_DISPLAY"] == os.path.join(os.environ["XDG_RUNTIME_DIR"], "sshpilot-gui") and "DISPLAY" not in os.environ, "not on the test mutter"
else:
    assert "WAYLAND_DISPLAY" not in os.environ and os.environ.get("DISPLAY"), "not on Xvfb"
from sshpilot.secret_storage import LibSecretBackend, password_spec
spec, backend = password_spec("probe.invalid", "probe"), LibSecretBackend()
want = sys.argv[1]
def default_locked():
    out = subprocess.run(
        ["gdbus", "call", "--session", "--dest", "org.freedesktop.secrets",
         "--object-path", "/org/freedesktop/secrets/aliases/default",
         "--method", "org.freedesktop.DBus.Properties.Get",
         "org.freedesktop.Secret.Collection", "Locked"],
        capture_output=True, text=True, timeout=10).stdout
    return "true" in out
if want == "none":
    ok = not backend.store(spec, "x")
elif want == "locked":
    ok = default_locked() and backend.lookup(spec) is None and default_locked()
else:
    ok = (backend.store(spec, "x") and backend.lookup(spec) == "x"
          and backend.delete(spec) and backend.lookup(spec) is None)
sys.exit(0 if ok else 1)
'
if ! run PYTHONPATH="$REPO/src" "${DISPLAY_WRAP[@]}" "$PY" -c "$PROBE" "$KEYRING" \
        >"$WORK/log/probe.log" 2>&1; then
    echo "run-gui-tests: keyring probe failed (--keyring=$KEYRING):" >&2
    cat "$WORK/log/probe.log" >&2
    exit 1
fi

cd "$REPO"
run "${DISPLAY_WRAP[@]}" \
    "$PY" -m pytest -ra -o addopts= -n0 -p no:hypothesispytest -p no:xvfb -m gui "${PYTEST_ARGS[@]}"
