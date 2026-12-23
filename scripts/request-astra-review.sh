#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF' >&2
Usage:
  scripts/request-astra-review.sh --scope "<range>" --tests "<summary>" [--pr <number|branch>] [--repo <owner/repo>] [--target <agent>] [--dry-run]
  scripts/request-astra-review.sh <pr_or_branch> "<scope>" "<tests>"

Requests Astra review via herdr to product-main. Never calls Astra directly and
never treats a missing herdr binary or send failure as a passing review.
EOF
}

REPO="StatPan/datapan-registry"
TARGET="product-main"
PR_REF=""
SCOPE=""
TESTS=""
DRY_RUN=0

if [[ $# -eq 3 && "$1" != --* ]]; then
  PR_REF="$1"
  SCOPE="$2"
  TESTS="$3"
else
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --pr)
        [[ $# -ge 2 ]] || { echo "ERROR: --pr requires a value" >&2; usage; exit 2; }
        PR_REF="$2"
        shift 2
        ;;
      --scope)
        [[ $# -ge 2 ]] || { echo "ERROR: --scope requires a value" >&2; usage; exit 2; }
        SCOPE="$2"
        shift 2
        ;;
      --tests)
        [[ $# -ge 2 ]] || { echo "ERROR: --tests requires a value" >&2; usage; exit 2; }
        TESTS="$2"
        shift 2
        ;;
      --repo)
        [[ $# -ge 2 ]] || { echo "ERROR: --repo requires a value" >&2; usage; exit 2; }
        REPO="$2"
        shift 2
        ;;
      --target)
        [[ $# -ge 2 ]] || { echo "ERROR: --target requires a value" >&2; usage; exit 2; }
        TARGET="$2"
        shift 2
        ;;
      --dry-run)
        DRY_RUN=1
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        echo "ERROR: unknown argument: $1" >&2
        usage
        exit 2
        ;;
    esac
  done
fi

if [[ -z "${PR_REF}" ]]; then
  PR_REF="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
fi

if [[ -z "${PR_REF}" || -z "${SCOPE}" || -z "${TESTS}" ]]; then
  echo "ERROR: pr/branch, --scope, and --tests are all required." >&2
  usage
  exit 2
fi

PROMPT="[ASTRA-REVIEW] repo=${REPO} pr=${PR_REF} 범위=${SCOPE} 수용시험=${TESTS} 판정어휘=확인됨|확인 안 됨|관측 불가"

if [[ "${DRY_RUN}" -eq 1 ]]; then
  printf 'DRY-RUN: herdr agent prompt %q %q\n' "${TARGET}" "${PROMPT}"
  exit 0
fi

if ! command -v herdr >/dev/null 2>&1; then
  echo "ERROR: herdr CLI not found on PATH; review request was NOT sent." >&2
  exit 127
fi

set +e
herdr agent prompt "${TARGET}" "${PROMPT}"
status=$?
set -e
if [[ "${status}" -ne 0 ]]; then
  echo "ERROR: failed to deliver Astra review request to ${TARGET} (exit ${status})." >&2
  exit "${status}"
fi

echo "OK: Astra review request sent to ${TARGET} for ${REPO} pr=${PR_REF}."
