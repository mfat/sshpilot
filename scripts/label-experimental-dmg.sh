#!/usr/bin/env bash
# label-experimental-dmg.sh TAG: show the Vulkan DMG as experimental on the
# release page. Only the label changes; the file's name and link stay.
set -euo pipefail

tag=${1:?usage: $0 TAG}
# "release view" finds drafts too.
gh release view "$tag" --json assets \
    --jq '.assets[] | select(.name | endswith("-vulkan.dmg")) | [.apiUrl, .name] | @tsv' |
while IFS=$'\t' read -r url name; do
    gh api --method PATCH "$url" -f label="$name (experimental)" --jq .label
done
