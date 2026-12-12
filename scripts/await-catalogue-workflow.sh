#!/usr/bin/env bash
# Explicit dispatch is sent after artifact upload but before finalization.
set -euo pipefail
run=$1
[[ "$run" =~ ^[1-9][0-9]*$ ]]
for (( poll=0; poll<36; poll++ )); do
  state=$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$run" --jq '[.status,.conclusion] | join(":")')
  case "$state" in
    completed:success) exit 0 ;;
    completed:*) echo "Workflow $run did not succeed: $state" >&2; exit 1 ;;
  esac
  sleep 5
done
echo "Workflow $run did not finalize within three minutes" >&2
exit 1
