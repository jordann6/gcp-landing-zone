#!/usr/bin/env bash
# Prove grouping and the incident email with a made-up outage: edge, then web,
# then the node pool under both, sent to the topic the way Monitoring sends them.
#
#   Group     three alerts, one incident, first service gke-nodes
#   Email     two are due: the incident, then the critical alert on the nodes
#   Resolve   the three closes resolve it
#   Reopen    the edge alert opens again under its old id: due an email again
#
# The handler gets the same messages and would scale web and ask to resize the
# node pool, so this runs only while it is in dry run. Needs incident/ with
# -var enable_triage=true. The alerts are samples: this does not prove that
# Monitoring sends them.

# shellcheck source=scripts/lib.sh
source "$(dirname "$0")/lib.sh"

POLL="${POLL_SECONDS:-240}"
H="$(tfjson incident handler)"
T="$(tfjson incident triage)"
[ -n "$T" ] && [ "$T" != "null" ] || { echo "incident-triage is not deployed; apply incident/ with -var enable_triage=true" >&2; exit 1; }
[ "$(jq -r .dry_run <<<"$H")" = "true" ] || { echo "the handler is live and would act on these samples; apply incident/ in dry run first" >&2; exit 1; }
LOGGING="$(jq -r .project <<<"$T")"
TOPIC="$(tfout incident ops_topic | sed 's|.*/||')"
SEED="$(tfout bootstrap seed_project_id)"
RUN="lz-sample-$(date +%s)"
START="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
FIX="$ROOT/tests/fixtures/edge_outage.json"
AT="$(date +%s)"

send() { # index state
	local msg
	msg="$(jq -c --argjson i "$1" --arg run "$RUN" --arg state "$2" --argjson at "$AT" \
		'{incident: (.alerts[$i] | .incident_id = "\($run)-\($i)" | .state = $state | .started_at = $at + $i | .summary = "SAMPLE from test-outage.sh: \(.summary)")}' "$FIX")"
	gcloud pubsub topics publish "$TOPIC" --project="$LOGGING" --message="$msg" "$IMP" >/dev/null 2>&1 || { bad "publish to $TOPIC failed"; return 1; }
}
# The triage log names an alert by the start of the hash of its id.
key() { printf '%s' "$RUN-$1" | shasum -a 256 | cut -c1-10; }
wait_log() { # filter since: the first matching entry's payload
	local out end=$(($(date +%s) + POLL))
	while [ "$(date +%s)" -lt "$end" ]; do
		out="$(gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"incident-triage\" AND timestamp>=\"$2\" AND $1" \
			--project="$LOGGING" --limit=1 --order=asc --format=json "$IMP" 2>/dev/null | jq -c '.[0].jsonPayload // empty')"
		[ -n "$out" ] && { echo "$out"; return 0; }
		sleep 5
	done
	return 1
}
notice() { wait_log "jsonPayload.notice_id:\"/$(key "$1")\"" "$2"; }

# Whatever happens, leave no sample alert open in the incident records.
CLOSED=""
close_all() {
	for i in 0 1 2; do send "$i" closed; done
	CLOSED=1
}
trap '[ -n "$CLOSED" ] || close_all' EXIT

section "One incident from three alerts"
INC=""
LAST=""
i=0
for want in incident_opened incident_updated incident_spread; do
	NAME="$(jq -r --argjson i "$i" '.alerts[$i].policy_name' "$FIX")"
	send "$i" open || exit 1
	if N="$(notice "$i" "$START")"; then
		GOT="$(jq -r .event <<<"$N")"
		[ "$GOT" = "$want" ] && ok "$NAME: $GOT" || bad "$NAME: $GOT, want $want"
		[ -z "$INC" ] && INC="$(jq -r .incident <<<"$N")"
		[ "$(jq -r .incident <<<"$N")" = "$INC" ] || bad "$NAME opened its own incident"
		LAST="$N"
	else
		bad "no triage result for $NAME within ${POLL}s"
		exit 1
	fi
	i=$((i + 1))
done
[ "$(jq -r .alert_count <<<"$LAST")" = "3" ] && [ "$(jq -r .likely_first_service <<<"$LAST")" = "gke-nodes" ] &&
	ok "incident $INC holds 3 alerts and names gke-nodes first" || bad "wrong incident" "$(jq -c '{alert_count, likely_first_service}' <<<"$LAST")"
[ "$(jq -r .changes.status <<<"$LAST")" = "ok" ] && ok "change lookup worked: $(jq -r .email.searched <<<"$LAST")" || bad "change lookup failed" "$(jq -r .changes.error <<<"$LAST")"
jq -r '.changes.suspects[:3][] | "        \(.at) \(.method) by \(.who)"' <<<"$LAST"

section "Email"
if tfjson observability alert_policies | jq -e '[.[]] | index("lz-ops-incident-critical") != null' >/dev/null; then
	OPENED=0
	END=$(($(date +%s) + 300))
	while [ "$(date +%s)" -lt "$END" ]; do
		OPENED="$(curl -s -m 20 -G -H @<(printf 'Authorization: Bearer %s' "$(gcloud auth print-access-token "$IMP" 2>/dev/null)") -H "x-goog-user-project: $SEED" \
			"https://monitoring.googleapis.com/v3/projects/$LOGGING/alerts" \
			--data-urlencode "filter=policy.display_name=\"lz-ops-incident-critical\" AND open_time>=\"$START\"" | jq '.alerts // [] | length')"
		[ "${OPENED:-0}" -ge 2 ] && break
		sleep 15
	done
	[ "${OPENED:-0}" = "2" ] && ok "2 emails triggered for 3 alerts; now check the ops inbox" || bad "${OPENED:-0} incident emails triggered, want 2"
else
	skip "one_email_per_incident is off, so no incident email was tested"
fi

section "Resolve, then reopen"
T1="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
close_all
wait_log "jsonPayload.event=\"alert_closed\" AND jsonPayload.incident=\"$INC\" AND jsonPayload.status=\"resolved\"" "$T1" >/dev/null && ok "the incident resolved" || bad "the incident did not resolve within ${POLL}s"
T2="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
CLOSED=""
send 0 open
if N="$(notice 0 "$T2")"; then
	[ "$(jq -r .event <<<"$N")" = "incident_opened" ] && [ "$(jq -r .incident <<<"$N")" = "$INC" ] && ok "the reopened alert is told again, in the same incident" || bad "reopened alert: $(jq -r '.event + " in " + .incident' <<<"$N")"
else
	bad "the reopened alert was ignored"
fi
close_all
summary
