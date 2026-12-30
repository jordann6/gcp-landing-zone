#!/usr/bin/env bash
# After a rollback, send orders-api traffic to its latest release again. Until
# then Cloud Run keeps every new release at no traffic.
#
# Shows the two releases first and asks (YES=1 skips that, for the test script).

# shellcheck source=scripts/lib.sh
source "$(dirname "$0")/lib.sh"

S="$(tfjson slo service)"
[ -n "$S" ] && [ "$S" != "null" ] || { echo "slo/ has no deployed service" >&2; exit 1; }
RUN=(--region="$(jq -r .region <<<"$S")" --project="$(jq -r .project <<<"$S")" "$IMP")
NOW="$(gcloud run services describe orders-api "${RUN[@]}" --format=json 2>/dev/null)"
LATEST="$(jq -r '.status.latestReadyRevisionName // empty' <<<"$NOW")"
[ -n "$LATEST" ] || { echo "could not read orders-api" >&2; exit 1; }

echo "Serving  $(jq -r '[.status.traffic[]? | select((.percent // 0) > 0) | "\(.revisionName) \(.percent)%"] | join(", ")' <<<"$NOW")"
echo "Latest   $LATEST"
if jq -e 'any(.status.traffic[]?; .latestRevision == true and .percent == 100)' <<<"$NOW" >/dev/null; then
	echo "Traffic already follows the latest release."
	exit 0
fi
if [ "${YES:-}" != "1" ]; then
	echo "If nothing was deployed since the rollback, the latest release is the bad one."
	printf 'Type its name to send all traffic there: '
	read -r TYPED
	[ "$TYPED" = "$LATEST" ] || { echo "Nothing changed." >&2; exit 1; }
fi
# A release that landed while you were reading is not the one you confirmed.
if [ "$(gcloud run services describe orders-api "${RUN[@]}" --format='value(status.latestReadyRevisionName)' 2>/dev/null)" != "$LATEST" ]; then
	echo "A newer release arrived meanwhile. Nothing changed; run this again." >&2
	exit 1
fi
gcloud run services update-traffic orders-api --to-latest "${RUN[@]}" --quiet >/dev/null || exit 1
echo "orders-api follows its latest release again."
