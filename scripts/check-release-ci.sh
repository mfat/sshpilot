#!/usr/bin/env bash
# Only the latest branch push for this exact revision counts. A tag run
# (including the current run) must never certify its own source.
#
# A push that changes only files a workflow ignores starts no run of it. Such
# a workflow is judged by the commit before, as often as needed. Any other
# missing run blocks: it may not have started yet.
set -euo pipefail
sha=${1:?source SHA}
branch=${2:?source branch}

declare -A runs
fetch() {
    [[ -n "${runs[$1]:-}" ]] || runs[$1]=$(gh api --method GET \
        "repos/$GITHUB_REPOSITORY/actions/runs" \
        -f head_sha="$1" -f branch="$branch" -f event=push -F per_page=100)
}

# True when commit $1 changes only paths that its push of workflow $2 ignores.
ignored() {
    local pattern exclude=()
    git rev-parse --verify --quiet "$1^" >/dev/null || return 1
    while IFS= read -r pattern; do
        exclude+=(":(exclude,glob)$pattern")
    done < <(git show "$1:.github/workflows/$2.yml" 2>/dev/null | awk '
        /^    paths-ignore:/ { on = 1; next }
        on && /^      - / { gsub(/^      - ["\047]?|["\047]? *$/, ""); print; next }
        on && !/^ *#/ { exit }')
    [[ ${#exclude[@]} -gt 0 ]] && git diff --quiet "$1^" "$1" -- . "${exclude[@]}"
}

echo "### CI for $sha" >> "$GITHUB_STEP_SUMMARY"
blocked=0
for workflow in tests test-environment gui-contracts gui-tests windows flatpak-tests; do
    at=$sha
    while true; do
        fetch "$at"
        state=$(jq -r --arg path ".github/workflows/$workflow.yml" '
            first(.workflow_runs[] | select(.path == $path)) // {} |
            if .status == null then "missing"
            elif .status != "completed" then "running"
            else .conclusion end' <<< "${runs[$at]}")
        if [[ "$state" != missing ]] || ! ignored "$at" "$workflow"; then
            break
        fi
        at=$(git rev-parse "$at^")
    done
    note=""
    [[ "$at" == "$sha" ]] || note=" (on ${at:0:9}; nothing it tests changed since)"
    echo "- $workflow: $state$note" | tee -a "$GITHUB_STEP_SUMMARY"
    # The tag always builds and tests its own Flatpak.
    if [[ "$workflow" != flatpak-tests && "$state" != success ]]; then
        blocked=1
    fi
done
exit "$blocked"
