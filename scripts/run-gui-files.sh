#!/usr/bin/env bash
# Run many GUI test files, each in its own scripts/run-gui-tests.sh.
#
#   scripts/run-gui-files.sh [-j N] [-o DIR] [--no-skips] [--display=wayland] FILE...
#
# One process, display and keyring per file: a crash ends one file, not the
# run, and N files (default 4) run side by side. DIR gets each file's log and
# JUnit report, and screenshots of failed tests. Fails if a file fails, runs
# nothing or takes over 10 minutes, and with --no-skips if a test
# skips for a reason not in tests/gui_ci_skips.txt.
# Skipped tests are always listed. Nothing is retried.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

JOBS=4
OUT=""
export NO_SKIPS=0
OPTIONS=()
FILES=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        -j) JOBS="$2"; shift 2 ;;
        -o) OUT="$2"; shift 2 ;;
        --no-skips) NO_SKIPS=1; shift ;;
        --*) OPTIONS+=("$1"); shift ;;
        *) FILES+=("$1"); shift ;;
    esac
done
[[ ${#FILES[@]} -gt 0 ]] || { echo "usage: $0 [-j N] [-o DIR] FILE..." >&2; exit 2; }
[[ -n "$OUT" ]] || OUT="$(mktemp -d /tmp/sshpilot-gui-files.XXXXXX)"
mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"
export OUT

one() {
    local file="$1"; shift
    local name start rc=0
    name="$(tr '/:' '__' <<<"${file%.py}")"
    start=$SECONDS
    SSHPILOT_GUI_ARTIFACTS="$OUT/$name" timeout --kill-after=30 600 \
        scripts/run-gui-tests.sh "$@" -- "$file" --junitxml="$OUT/$name.xml" \
        >"$OUT/$name.log" 2>&1 || rc=$?
    if [[ $rc -eq 0 && $NO_SKIPS -eq 1 ]] && grep "^SKIPPED" "$OUT/$name.log" |
        grep -qvFf <(grep -Ev '^(#|$)' tests/gui_ci_skips.txt); then
        rc=skipped
    fi
    # In one write each, so parallel files do not mix their lines.
    if [[ $rc == 0 ]]; then
        echo "ok    $((SECONDS - start))s $file"
    else
        echo "FAIL  $((SECONDS - start))s $file (exit $rc)"
        touch "$OUT/$name.failed"
    fi
}
export -f one

rm -f "$OUT"/*.failed
printf '%s\0' "${FILES[@]}" |
    xargs -0 -P "$JOBS" -I{} bash -c 'one "$@"' _ {} ${OPTIONS[@]+"${OPTIONS[@]}"}

echo "Skipped:"
grep -h '^SKIPPED' "$OUT"/*.log | sort | uniq -c || echo "  none"
failed=("$OUT"/*.failed)
if [[ -e "${failed[0]}" ]]; then
    echo "Failed (logs in $OUT):"
    for mark in "${failed[@]}"; do
        log="${mark%.failed}.log"
        echo "== $log"
        grep -E '^((FAILED|ERROR) tests/|SKIPPED)' "$log" || tail -n 15 "$log"
    done
    exit 1
fi
