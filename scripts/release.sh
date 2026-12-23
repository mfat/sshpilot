#!/usr/bin/env bash

set -euo pipefail

# Interactive front-end for the Release workflow (.github/workflows/release.yml).
# Collects the version/changelog and dispatches the workflow, which owns the
# whole release: bump (scripts/bump-version.sh), every package, and only then
# the tag, the GitHub release, Arch PKGBUILD, and the Launchpad PPA nudge.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

DEFAULT_BRANCH="main"
WORKFLOW="release.yml"

echo "sshPilot release helper"
echo

if ! command -v gh >/dev/null 2>&1; then
  echo "ERROR: gh (GitHub CLI) is required. Install: https://cli.github.com/" >&2
  exit 1
fi
if ! gh auth status >/dev/null 2>&1; then
  echo "ERROR: gh is not authenticated. Run: gh auth login" >&2
  exit 1
fi

read -rp "Branch to release from [$DEFAULT_BRANCH]: " BRANCH
BRANCH=${BRANCH:-$DEFAULT_BRANCH}

# The workflow releases origin/$BRANCH, not this checkout. Refuse when the
# two differ, or the release would quietly ship something other than what
# was tested here (unpushed commits left out, or commits never pulled).
if ! git fetch --quiet origin "$BRANCH"; then
  echo "ERROR: Could not fetch origin/$BRANCH." >&2
  exit 1
fi
if ! LOCAL=$(git rev-parse --verify --quiet "refs/heads/$BRANCH"); then
  echo "ERROR: No local branch $BRANCH." >&2
  exit 1
fi
REMOTE=$(git rev-parse "origin/$BRANCH")
if [[ "$LOCAL" != "$REMOTE" ]]; then
  AHEAD=$(git rev-list --count "origin/$BRANCH..$BRANCH")
  BEHIND=$(git rev-list --count "$BRANCH..origin/$BRANCH")
  echo "ERROR: Local $BRANCH and origin/$BRANCH differ ($AHEAD unpushed, $BEHIND not pulled)." >&2
  echo "The release is built from origin/$BRANCH. Push or pull first, then rerun." >&2
  exit 1
fi

read -rp "Publish as [R]elease or [P]re-release? [R]: " RELEASE_KIND
RELEASE_KIND=${RELEASE_KIND:-R}
case "$RELEASE_KIND" in
  [Rr]|[Rr]elease) PRERELEASE=false ;;
  [Pp]|[Pp]re|[Pp]re-release|[Pp]rerelease) PRERELEASE=true ;;
  *)
    echo "ERROR: Enter R (release) or P (pre-release)." >&2
    exit 1
    ;;
esac

read -rp "Wait for the macOS packages before publishing? [Y/n]: " WAIT_MACOS
WITHOUT_MACOS=false
[[ "$WAIT_MACOS" =~ ^[Nn] ]] && WITHOUT_MACOS=true

INIT_FILE="src/sshpilot/__init__.py"
CURRENT_VERSION=$(python3 - "$INIT_FILE" <<'PY'
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text(encoding="utf-8")
match = re.search(r"""__version__\s*=\s*['"]([^'"]+)['"]""", text)
print(match.group(1) if match else "0.0.0")
PY
)

echo "Current version: v$CURRENT_VERSION"
read -rp "New version (semver, e.g. 2.1.0): " VERSION
VERSION=${VERSION#v}
VERSION=${VERSION#V}
if [[ -z "$VERSION" ]]; then
  echo "ERROR: Version is required." >&2
  exit 1
fi

# Open an editor for the changelog. Plain `cat` / line-buffered stdin cannot
# backspace onto a previous line once Enter was pressed (arrow/backspace keys
# then print escape garbage). An editor is the only reliable multi-line edit.
CHANGELOG_FILE=$(mktemp)
cleanup_changelog() { rm -f "$CHANGELOG_FILE"; }
trap cleanup_changelog EXIT

cat >"$CHANGELOG_FILE" <<EOF
# Changelog for v$VERSION: one introduction line, then "New Features:" and
# "Fixes:" with a "- " before each note (see docs/development/releasing.md).
# Leave this file empty (aside from these comments) to derive from commits.
# Save and close the editor when done.
EOF

EDITOR_CMD="${VISUAL:-${EDITOR:-}}"
if [[ -z "$EDITOR_CMD" ]]; then
  for candidate in nano vim vi; do
    if command -v "$candidate" >/dev/null 2>&1; then
      EDITOR_CMD=$candidate
      break
    fi
  done
fi

echo
if [[ -n "$EDITOR_CMD" && -t 0 ]]; then
  echo "Opening $EDITOR_CMD for the changelog..."
  # shellcheck disable=SC2086
  $EDITOR_CMD "$CHANGELOG_FILE"
else
  echo "Enter changelog for v$VERSION ('- ' before each note; see docs/development/releasing.md)."
  echo "Leave empty to derive from commits. End with Ctrl-D:"
  # Drop the comment header so paste-only input is the whole file.
  : >"$CHANGELOG_FILE"
  cat >"$CHANGELOG_FILE"
fi

# Strip the instruction comments; blank leftover => derive from commits.
CHANGELOG=$(sed '/^#/d' "$CHANGELOG_FILE")

# Checked here, before anything is dispatched, as scripts/bump-version.sh
# checks it in the workflow: the text becomes the AppStream metainfo and
# debian/changelog, where a link fails validation and with it the tag's
# .deb/.rpm builds (v6.5.4: a release page's footer pasted in). The workflow
# adds the release page's code-signing and Fedora links itself.
BAD_LINES=$(grep -nE 'https?://|^[[:space:]]*-{2,}[[:space:]]*$' <<<"$CHANGELOG" || true)
if [[ -n "$BAD_LINES" ]]; then
  echo "ERROR: The changelog has lines that are not release notes:" >&2
  echo "$BAD_LINES" >&2
  echo "Remove links and '--' separators (the release page adds its own) and run again." >&2
  exit 1
fi

echo
echo "Ready to dispatch the Release workflow:"
echo "  Version:      v$VERSION"
echo "  Branch:       $BRANCH"
echo "  Pre-release:  $PRERELEASE"
echo "  Without macOS: $WITHOUT_MACOS"
if [[ -z "${CHANGELOG//[[:space:]]/}" ]]; then
  echo "  Changelog:    (derived from commits since the last release)"
else
  echo "  Changelog:"
  sed 's/^/    /' <<<"$CHANGELOG"
fi
echo
read -rp "Dispatch? [y/N]: " CONFIRM
CONFIRM=${CONFIRM:-N}
if [[ ! "$CONFIRM" =~ ^[Yy]$ ]]; then
  echo "Aborted; nothing was dispatched."
  exit 1
fi

# Dispatch the workflow as it exists on the release branch.
gh workflow run "$WORKFLOW" --ref "$BRANCH" \
  -f "version=$VERSION" \
  -f "changelog=$CHANGELOG" \
  -f "prerelease=$PRERELEASE" \
  -f "without_macos=$WITHOUT_MACOS" \
  -f "branch=$BRANCH"

# The dispatch API returns nothing; poll for the run it created.
echo "Waiting for the run to appear..."
RUN_ID=""
for _ in $(seq 1 10); do
  sleep 3
  RUN_ID=$(gh run list --workflow "$WORKFLOW" --branch "$BRANCH" \
    --limit 1 --json databaseId,status \
    --jq '.[0] | select(.status != "completed") | .databaseId' || true)
  [[ -n "$RUN_ID" ]] && break
done
if [[ -z "$RUN_ID" ]]; then
  echo "Could not find the dispatched run; check: gh run list --workflow $WORKFLOW" >&2
  exit 1
fi

echo "Watching run $RUN_ID (Ctrl-C detaches; the release keeps running)..."
gh run watch "$RUN_ID" --exit-status

echo
echo "Release v$VERSION is published with all its packages."
if [[ "$PRERELEASE" == "true" ]]; then
  echo "APT / Homebrew / Flathub updates are skipped for pre-releases."
else
  echo "A Flathub manifest-bump PR opens on flathub/io.github.mfat.sshpilot; merge it to publish."
fi
