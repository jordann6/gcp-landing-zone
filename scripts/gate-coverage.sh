#!/usr/bin/env bash
# The ruleset on main can require only the `gate` check, so a job missing from the
# gate's `needs` could fail without blocking a merge. Fail when any job is missing.
# Usage: scripts/gate-coverage.sh [workflow file]
set -euo pipefail

wf="${1:-.github/workflows/guardrails.yml}"

jobs=$(awk '/^jobs:/{j=1;next} /^[^ #]/{j=0} j&&/^  [A-Za-z_][A-Za-z0-9_-]*:/{sub(/:.*/,"");print $1}' "$wf" |
  grep -vx gate | sort)
needed=$(awk '
  /^  [A-Za-z_]/{g=($1=="gate:");n=0}
  g&&/^    [A-Za-z_]/{n=($1=="needs:")}
  g&&n&&/^      - /{print $2}' "$wf" | sort)

if [ -z "$jobs" ] || [ -z "$needed" ]; then
  echo "::error::Could not read the jobs or the gate's needs list from $wf."
  exit 1
fi
if [ "$jobs" != "$needed" ]; then
  echo "::error::The gate in $wf does not need exactly the other jobs (< in the workflow, > in needs)."
  diff <(echo "$jobs") <(echo "$needed") || true
  exit 1
fi
echo "The gate needs all $(wc -l <<<"$jobs" | tr -d ' ') other jobs in $wf."
