#!/usr/bin/env bash
# Prove that a quarantine which cannot finish is reported, pages, and recovers.
# Needs the handler live (dry_run=false), make deploy-compute, and
# make deploy-observability with enable_incident_channel=true.
#
#   Break     take away the handler's permission to disable the VM's account
#   Partial   a finding still gets the VM tagged and halted, and the handler says
#             PARTIAL, naming the account
#   Page      lz-ops-quarantine-incomplete opens
#   Recover   give the permission back; the Pub/Sub retry reaches CONTAINED with
#             no new finding
#   Restore   the permission and the VM are put back however the script ends
#
# Monitoring keeps no record of a sent email, so check the inbox by hand.

# shellcheck source=scripts/lib.sh
source "$(dirname "$0")/lib.sh"
# shellcheck source=scripts/lib-quarantine.sh
source "$(dirname "$0")/lib-quarantine.sh"

POLICY="lz-ops-quarantine-incomplete"
HANDLER_SA="$(tfout incident service_account)"
ROLE="projects/${V_PROJ}/roles/lzIncidentDisableVmSa"
SEED="$(tfout bootstrap seed_project_id)"

[ "$DRY" = "false" ] || { echo "the handler is in dry run; apply incident/ with -var dry_run=false first" >&2; exit 1; }
tfjson observability alert_policies | jq -e --arg p "$POLICY" '[.[]] | index($p) != null' >/dev/null ||
	{ echo "$POLICY is not deployed; apply observability/ with -var enable_incident_channel=true" >&2; exit 1; }
if [ "$(jq -r '.status + (.labels.quarantine // "")' <<<"$(vm_json)")" != "RUNNING" ] || [ "$(sa_disabled)" = "True" ]; then
	echo "$V_NAME is not in its normal state; restore it first" >&2
	exit 1
fi

binding() { # add | remove
	gcloud iam service-accounts "$1-iam-policy-binding" "$V_SA" --project="$V_PROJ" --role="$ROLE" \
		--member="serviceAccount:$HANDLER_SA" "$IMP" >/dev/null 2>&1
}

section "Break: the handler may not disable $V_SA"
T0="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
arm_restore "$T0"
trap 'binding add || bad "permission not given back; re-apply incident/"; restore_vm' EXIT
binding remove && ok "permission removed" || { bad "could not remove the permission"; exit 1; }
# IAM changes usually apply within 2 minutes, but can take longer.
sleep "${IAM_WAIT_SECONDS:-180}"

section "Partial"
FID="lz-test-partial-$(date +%s)"
publish_finding "$FID" || bad "publish to $SCC_TOPIC failed"
if OUT="$(wait_log "jsonPayload.finding=\"$FID\" AND (jsonPayload.event=\"quarantine_incomplete\" OR jsonPayload.event=\"handled\")" "$T0")"; then
	if [ "$(jq -r .outcome <<<"$OUT")" = "CONTAINED" ]; then
		bad "the handler reached CONTAINED; the permission change had not applied yet, run again with a higher IAM_WAIT_SECONDS"
		exit 1
	fi
	[ "$(jq -r .outcome <<<"$OUT")" = "PARTIAL" ] && ok "handler reports PARTIAL" || bad "outcome is $(jq -r .outcome <<<"$OUT"), want PARTIAL"
	jq -e '.containment | .network.ok and .halted.ok' <<<"$OUT" >/dev/null && ok "the VM was still tagged and halted" || bad "tag or halt is missing" "$(jq -c .containment <<<"$OUT")"
	jq -e '.containment.identity.ok == false' <<<"$OUT" >/dev/null && ok "it names the account: $(jq -r .containment.identity.reason <<<"$OUT" | tr -s '\n ' ' ' | grep -o "Permission [^ ]* denied" || jq -r .containment.identity.reason <<<"$OUT" | tr -s '\n ' ' ' | cut -c1-120)" || bad "identity is not reported as open"
else
	bad "no quarantine result for $FID within ${POLL_SECONDS}s"
fi
[ "$(sa_disabled)" != "True" ] && ok "the account really is still enabled" || bad "the account is disabled, so nothing was broken"

section "Page"
A=""
SECONDS=0
while [ "$SECONDS" -lt 900 ]; do
	A="$(curl -s -m 30 -G -H @<(printf 'Authorization: Bearer %s' "$(gcloud auth print-access-token "$IMP" 2>/dev/null)") -H "x-goog-user-project: $SEED" \
		"https://monitoring.googleapis.com/v3/projects/$LOGGING/alerts" \
		--data-urlencode "filter=policy.display_name=\"$POLICY\" AND open_time>=\"$T0\"" | jq -c '.alerts[0] // empty')"
	[ -n "$A" ] && break
	sleep 30
done
[ -n "$A" ] && ok "$POLICY opened at $(jq -r .openTime <<<"$A"); now check the ops inbox" || bad "$POLICY did not open within 900s"

section "Recover"
binding add && ok "permission given back" || bad "could not give the permission back; re-apply incident/"
POLL_SECONDS=1200
if OUT="$(wait_log "jsonPayload.event=\"handled\" AND jsonPayload.finding=\"$FID\"" "$T0")"; then
	[ "$(jq -r .outcome <<<"$OUT")" = "CONTAINED" ] && ok "the retry reached CONTAINED with no new finding: $(jq -c .evidence <<<"$OUT")" || bad "retry ended as $(jq -r .outcome <<<"$OUT")"
	[ "$(sa_disabled)" = "True" ] && ok "service account disabled" || bad "service account is not disabled"
else
	bad "the retry did not finish within ${POLL_SECONDS}s"
fi

restore_vm
summary
