#!/usr/bin/env bash
# A collector skip has a green run but no observation artifact.
set -euo pipefail
mode=$1
endpoint="repos/$GITHUB_REPOSITORY/actions/workflows/upstream-catalog-refresh.yml"
if [[ "$mode" == watchdog ]]; then
  cutoff=$(date -u -d '12 hours ago' +%FT%TZ)
else
  hour=$(date -u +%H)
  printf -v cutoff '%sT%02d:00:00Z' "$(date -u +%F)" "$(( (10#$hour / 12) * 12 ))"
fi
runs=$(gh api --paginate -X GET "$endpoint/runs" -f branch="$DEFAULT_BRANCH" \
  -f created=">=$(date -u -d '2 days ago' +%FT%TZ)" -F per_page=100 \
  --jq '.workflow_runs[] | select(.repository.full_name == .head_repository.full_name) | [.id,.status,.run_started_at,.conclusion] | @tsv')
fresh=false
active=false
while IFS=$'\t' read -r id status started conclusion; do
  [[ -n "$id" && "$id" != "$GITHUB_RUN_ID" ]] || continue
  if [[ "$status" != completed ]]; then
    active=true
  elif [[ "$conclusion" == success && ( "$started" > "$cutoff" || "$started" == "$cutoff" ) ]]; then
    artifact=$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$id/artifacts" \
      --jq ".artifacts[] | select(.name == \"upstream-catalog-refresh-$id\" and .expired == false) | .id")
    if [[ -n "$artifact" ]]; then
      fresh=true
      break
    fi
  fi
done <<< "$runs"
if [[ "$mode" == watchdog ]]; then
  if [[ "$fresh" == false && "$active" == false ]]; then
    gh workflow run upstream-catalog-refresh.yml --repo "$GITHUB_REPOSITORY" --ref "$DEFAULT_BRANCH"
  fi
else
  echo "fresh=$fresh" >> "$GITHUB_OUTPUT"
fi
