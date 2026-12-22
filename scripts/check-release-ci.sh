#!/usr/bin/env bash
# Only the latest branch push for this exact revision counts. A tag run
# (including the current run) must never certify its own source.
set -euo pipefail
sha=${1:?source SHA}
branch=${2:?source branch}
runs=$(gh api --method GET "repos/$GITHUB_REPOSITORY/actions/runs" \
    -f head_sha="$sha" -f branch="$branch" -f event=push -F per_page=100)
echo "### CI for $sha" >> "$GITHUB_STEP_SUMMARY"
blocked=0
for workflow in tests test-environment gui-contracts gui-tests windows flatpak-tests; do
    state=$(jq -r --arg path ".github/workflows/$workflow.yml" '
        first(.workflow_runs[] | select(.path == $path)) // {} |
        if .status == null then "missing"
        elif .status != "completed" then "running"
        else .conclusion end' <<< "$runs")
    echo "- $workflow: $state" | tee -a "$GITHUB_STEP_SUMMARY"
    # The tag always builds and tests its own Flatpak.
    if [[ "$workflow" != flatpak-tests && "$state" != success ]]; then
        blocked=1
    fi
done
exit "$blocked"
