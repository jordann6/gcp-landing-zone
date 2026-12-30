#!/usr/bin/env bash
# Prove the whole path on a bad release of orders-api.
#
#   Baseline  a good release under steady load, no alert open
#   Ship      a new release that fails half its requests
#   Detect    lz-ops-orders-api-errors opens one incident, and incident-triage
#             lists that release as the top suspect
#   Ask       the handler asks to go back to the good release
#   Approve   given here as you, the way make approve does it
#   Recover   the good release serves everything, errors stop, the alert closes
#   Restore   a good release is deployed and traffic follows the latest again
#
# Prints alerts against incidents, time to suspect and time to recovery.
#
# Needs slo/ with -var enable_rollback=true; incident/ with -var dry_run=false,
# -var enable_triage=true and you in approvers; observability/ with
# -var enable_incident_channel=true, enable_triage_routing=true and
# enable_orders_alert=true. About 15 to 25 minutes, mostly waiting on metrics.

# shellcheck source=scripts/lib.sh
source "$(dirname "$0")/lib.sh"

BASELINE="${BASELINE:-300}"
POLL="${POLL_SECONDS:-1200}"
POLICY="lz-ops-orders-api-errors"
S="$(tfjson slo service)"
H="$(tfjson incident handler)"
T="$(tfjson incident triage)"
need() { [ -n "$1" ] && [ "$1" != "null" ] || { echo "$2" >&2; exit 1; }; }
need "$S" "slo/ has no deployed service; make build-orders, then make deploy-slo"
need "$H" "incident/ has no deployed handler"
need "$T" "incident-triage is not deployed; apply incident/ with -var enable_triage=true"
[ "$(jq -r .rollback <<<"$S")" = "true" ] || { echo "apply slo/ with -var enable_rollback=true first" >&2; exit 1; }
[ "$(jq -r .dry_run <<<"$H")" = "false" ] || { echo "the handler is in dry run; apply incident/ with -var dry_run=false first" >&2; exit 1; }
tfjson observability alert_policies | jq -e --arg p "$POLICY" '[.[]] | index($p) != null' >/dev/null ||
	{ echo "$POLICY is not deployed; apply observability/ with -var enable_orders_alert=true" >&2; exit 1; }

PROJECT="$(jq -r .project <<<"$S")"
REGION="$(jq -r .region <<<"$S")"
URL="$(jq -r .uri <<<"$S")"
LOGGING="$(jq -r .project <<<"$H")"
SEED="$(tfout bootstrap seed_project_id)"
WORK="$(mktemp -d)"
RUN=(--region="$REGION" --project="$PROJECT" "$IMP")

utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }
fault() { gcloud run services update orders-api "${RUN[@]}" --update-env-vars="FAULT_PERCENT=$1" --quiet >/dev/null 2>&1; }
latest() { gcloud run services describe orders-api "${RUN[@]}" --format='value(status.latestReadyRevisionName)' 2>/dev/null; }
serving() { gcloud run services describe orders-api "${RUN[@]}" --format=json 2>/dev/null | jq -r '[.status.traffic[]? | select((.percent // 0) > 0) | .revisionName] | join(",")'; }
alerts() { # project since: every alert opened there, as JSON
	curl -s -m 20 -G -H "Authorization: Bearer $(gcloud auth print-access-token "$IMP" 2>/dev/null)" -H "x-goog-user-project: $SEED" \
		"https://monitoring.googleapis.com/v3/projects/$1/alerts" --data-urlencode "filter=open_time>=\"$2\"" |
		jq -c '[.alerts[]? | {policy: .policy.displayName, state: (.state | ascii_downcase)}]'
}
wait_log() { # service filter since seconds: the first matching entry's payload
	local out end=$(($(date +%s) + $4))
	while [ "$(date +%s)" -lt "$end" ]; do
		out="$(gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"$1\" AND timestamp>=\"$3\" AND $2" \
			--project="$LOGGING" --limit=1 --order=asc --format=json "$IMP" 2>/dev/null | jq -c '.[0].jsonPayload // empty')"
		[ -n "$out" ] && { echo "$out"; return 0; }
		sleep 10
	done
	return 1
}

# About 5 requests a second until the stop file appears, one status code per line.
load() {
	local tok t=0
	while [ ! -f "$WORK/stop" ]; do
		# Identity tokens last an hour; refresh well before.
		[ $((t % 1800)) = 0 ] && tok="$(gcloud auth print-identity-token "$IMP" --audiences="$URL" --include-email 2>/dev/null)"
		for _ in 1 2 3 4 5; do curl -s -o /dev/null -m 5 -w '%{http_code}\n' -H "Authorization: Bearer $tok" "$URL/api/orders" >>"$WORK/codes" & done
		sleep 1
		t=$((t + 1))
	done
	wait
}
tally() { sort "$WORK/codes" | uniq -c | awk '{printf "%s x%s ", $2, $1}'; : >"$WORK/codes"; }

SHIPPED=""
cleanup() {
	touch "$WORK/stop"
	wait 2>/dev/null
	if [ -n "$SHIPPED" ]; then
		section "Restore"
		fault 0 && YES=1 "$ROOT/scripts/resume-orders.sh" >/dev/null && ok "a good release serves, and traffic follows the latest" ||
			bad "orders-api was not restored: deploy a good release, then make resume-orders"
	fi
	rm -rf "$WORK"
}
trap cleanup EXIT

section "Baseline"
fault 0 && YES=1 "$ROOT/scripts/resume-orders.sh" >/dev/null && GOOD="$(latest)" && [ -n "$GOOD" ] && ok "$GOOD serves at 0% fault" || { bad "no good release to start from"; exit 1; }
load &
sleep "$BASELINE"
echo "        baseline ${BASELINE}s: $(tally)"

section "Ship a bad release"
START="$(utc)"
SHIPPED=1
fault 50 || { bad "could not deploy it"; exit 1; }
BAD="$(latest)"
T0=$(date +%s)
[ -n "$BAD" ] && [ "$BAD" != "$GOOD" ] && ok "$BAD serves and fails half its requests" || { bad "no new release"; exit 1; }

section "One incident, with the release as top suspect"
if N="$(wait_log incident-triage "jsonPayload.alerts.policy=\"$POLICY\"" "$START" "$POLL")"; then
	SUSPECT=$(($(date +%s) - T0))
	ok "incident $(jq -r .incident <<<"$N") opened, first service $(jq -r .likely_first_service <<<"$N")"
	TOP="$(jq -c '.changes.suspects[0] // {}' <<<"$N")"
	jq -e '(.resource | endswith("/services/orders-api")) and .kind == "release"' <<<"$TOP" >/dev/null 2>&1 &&
		ok "top suspect: $(jq -r '"\(.method) on \(.resource), \(.minutes_before_next_alert) min before the alert"' <<<"$TOP")" ||
		bad "the release is not the top suspect" "$(jq -c .changes <<<"$N")"
else
	bad "no incident within ${POLL}s (load: $(tally))"
fi

section "Ask, approve"
if A="$(wait_log incident-handler 'jsonPayload.event="approval_needed" AND jsonPayload.action="release_rollback"' "$START" 300)"; then
	RID="$(jq -r .request <<<"$A")"
	[ "$(jq -r .what <<<"$A")" = "send orders-api traffic from $BAD back to $GOOD" ] && ok "asks to: $(jq -r .what <<<"$A")" || bad "asks for the wrong thing: $(jq -r .what <<<"$A")"
	[ "$(serving)" = "$BAD" ] && ok "nothing moved before the approval" || bad "traffic moved without an approval"
	if OUT="$(YES=1 "$ROOT/scripts/approve.sh" "$RID" 2>&1)"; then ok "approved $RID as you: $(tail -1 <<<"$OUT")"; else bad "the approval did not run" "$OUT"; fi
else
	bad "the handler asked for nothing" "$(wait_log incident-handler 'jsonPayload.event="action_blocked"' "$START" 20)"
fi

section "Recover"
UP=""
for _ in $(seq 1 30); do
	if [ "$(serving)" = "$GOOD" ]; then
		: >"$WORK/codes"
		sleep 20
		# Twenty seconds of answers, all of them good.
		[ -s "$WORK/codes" ] && ! grep -qv '^200$' "$WORK/codes" && { UP=$(($(date +%s) - T0)); break; }
	fi
	sleep 5
done
[ -n "$UP" ] && ok "$GOOD serves everything and no request fails" || bad "orders-api did not recover (serving $(serving), load: $(tally))"
CLOSED=""
END=$(($(date +%s) + 900))
while [ -n "$UP" ] && [ "$(date +%s)" -lt "$END" ]; do
	alerts "$LOGGING" "$START" | jq -e --arg p "$POLICY" 'any(.[]; .policy == $p) and all(.[] | select(.policy == $p); .state == "closed")' >/dev/null 2>&1 && { CLOSED=$(($(date +%s) - T0)); break; }
	sleep 20
done
[ -n "$CLOSED" ] && ok "$POLICY closed" || bad "$POLICY is still open"

section "Numbers"
ALL="$( (alerts "$LOGGING" "$START"; alerts "$PROJECT" "$START") | jq -sc 'add // [] | map(select(.policy | startswith("lz-ops-incident-") | not))')"
INCIDENTS="$(gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"incident-triage\" AND timestamp>=\"$START\" AND jsonPayload.event=\"incident_opened\"" \
	--project="$LOGGING" --format=json "$IMP" 2>/dev/null | jq '[.[].jsonPayload.incident] | unique | length')"
echo "        alerts opened: $(jq length <<<"$ALL") ($(jq -r '[.[].policy] | unique | join(", ")' <<<"$ALL")); incidents: ${INCIDENTS:-unknown}"
EMAILS="$(gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"incident-triage\" AND timestamp>=\"$START\" AND jsonPayload.event=(\"incident_opened\" OR \"incident_escalated\" OR \"incident_spread\")" \
	--project="$LOGGING" --format=json "$IMP" 2>/dev/null | jq length)"
if tfjson observability alert_policies | jq -e '[.[]] | index("lz-ops-incident-critical") != null' >/dev/null; then
	OPENED="$(alerts "$LOGGING" "$START" | jq '[.[] | select(.policy == "lz-ops-incident-critical")] | length')"
	[ "${OPENED:-0}" -ge 1 ] && ok "lz-ops-incident-critical opened, which is what sends the email" || bad "lz-ops-incident-critical did not open, so no email was sent"
fi
echo "        incident emails due with one_email_per_incident: ${EMAILS:-unknown} (check the inbox by hand)"
echo "        from the bad release serving: suspect named ${SUSPECT:-never}s, recovered ${UP:-never}s, alert closed ${CLOSED:-never}s"

cleanup
trap - EXIT
summary
