#!/usr/bin/env bash
# Shared by the scripts that quarantine the management VM: what is deployed, how
# to send a finding, and how to put the VM back. Source after lib.sh.
# shellcheck disable=SC2034

# Longer than one handler run, which ends at 580 seconds.
POLL_SECONDS="${POLL_SECONDS:-660}"
H="$(tfjson incident handler)"
if [ -z "$H" ] || [ "$H" = "null" ]; then
	echo "incident/ has no handler output; run make build-incident then make deploy-incident" >&2
	exit 1
fi
LOGGING="$(jq -r .project <<<"$H")"
REGION="$(jq -r .region <<<"$H")"
SVC="$(jq -r .name <<<"$H")"
URI="$(jq -r .uri <<<"$H")"
SCC_TOPIC="$(jq -r .scc_topic <<<"$H" | sed 's|.*/||')"
OPS_TOPIC="$(tfout incident ops_topic | sed 's|.*/||')"
DRY="$(jq -r .dry_run <<<"$H")"

VM="$(tfjson compute management_vm)"
V_NAME="$(jq -r .name <<<"$VM")"
V_ZONE="$(jq -r .zone <<<"$VM")"
V_PROJ="$(jq -r .project <<<"$VM")"
V_SA="$(jq -r .service_account <<<"$VM")"
V_NUM="$(gcloud projects describe "$V_PROJ" --format='value(projectNumber)' "$IMP")"

echo "handler $SVC dry_run=$DRY"

publish() { gcloud pubsub topics publish "$1" --project="$LOGGING" --message="$2" "$IMP" >/dev/null 2>&1; }

# wait_log <jq-selector over jsonPayload> : prints the first matching entry
wait_log() {
	local filter="$1" since="$2" out
	for _ in $(seq 1 $((POLL_SECONDS / 10))); do
		out="$(gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"$SVC\" AND timestamp>=\"$since\" AND $filter" \
			--project="$LOGGING" --limit=1 --format=json "$IMP" 2>/dev/null | jq -c '.[0].jsonPayload // empty')"
		[ -n "$out" ] && { echo "$out"; return 0; }
		sleep 10
	done
	return 1
}

V_ID="$(gcloud compute instances describe "$V_NAME" --zone="$V_ZONE" --project="$V_PROJ" --format='value(id)' "$IMP")"
V_PARENT="//compute.googleapis.com/projects/${V_NUM}/zones/${V_ZONE}/instances/${V_ID}"
TAGVAL="$(tfout incident quarantine_tag_value)"
# gcloud takes the namespaced name (host project/key/value); the API takes tagValues/ID.
TAGNS="$(tfjson network vpcs | jq -r '[.[] | select(.restricted)][0].project')/lz-quarantine/isolated"

publish_finding() { # finding name
	publish "$SCC_TOPIC" "{\"notificationConfigName\":\"test\",\"finding\":{\"name\":\"$1\",\"category\":\"LZ_TEST\",\"severity\":\"HIGH\",\"state\":\"ACTIVE\",\"resourceName\":\"//compute.googleapis.com/projects/${V_NUM}/zones/${V_ZONE}/instances/${V_NAME}\"}}"
}

vm_json() { gcloud compute instances describe "$V_NAME" --zone="$V_ZONE" --project="$V_PROJ" --format=json "$IMP"; }
sa_disabled() { gcloud iam service-accounts describe "$V_SA" --project="$V_PROJ" --format='value(disabled)' "$IMP"; }

# Only this run's: older ones may be evidence from a real incident.
RUN_START=""
run_snapshots() {
	gcloud compute snapshots list --project="$V_PROJ" --filter="labels.source-instance=$V_NAME AND creationTimestamp>=$RUN_START" --format='value(name)' "$IMP"
}

# Call before sending a finding that will really act. However the script ends,
# Ctrl-C included, the VM is put back.
arm_restore() { # start time
	RUN_START="$1"
	trap restore_vm EXIT
}

restore_vm() {
	local status up now s
	trap - EXIT
	section "Restore $V_NAME"
	# An unfinished quarantine is redelivered for up to a day and would undo this.
	gcloud pubsub subscriptions seek "$(jq -r .scc_sub <<<"$H")" --project="$LOGGING" --time="$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$IMP" >/dev/null 2>&1 && ok "pending quarantine messages dropped" || bad "could not drop pending messages; the VM may be quarantined again"
	for _ in $(seq 1 30); do
		status="$(jq -r .status <<<"$(vm_json)")"
		case "$status" in SUSPENDING | STOPPING) sleep 10 ;; *) break ;; esac
	done
	gcloud resource-manager tags bindings delete --tag-value="$TAGNS" --parent="$V_PARENT" --location="$V_ZONE" "$IMP" >/dev/null 2>&1 && ok "tag unbound" || bad "tag unbind failed"
	gcloud compute instances remove-labels "$V_NAME" --labels=quarantine --zone="$V_ZONE" --project="$V_PROJ" "$IMP" >/dev/null 2>&1 && ok "label removed" || bad "label removal failed"
	# After a real incident, wait at least 60 minutes before enabling the account:
	# a stolen token works again until it expires. This token is the test's own.
	gcloud iam service-accounts enable "$V_SA" --project="$V_PROJ" "$IMP" >/dev/null 2>&1 && ok "service account enabled" || bad "service account enable failed"
	case "$status" in SUSPENDED) up=resume ;; TERMINATED) up=start ;; *) up="" ;; esac
	if [ -n "$up" ]; then
		gcloud compute instances "$up" "$V_NAME" --zone="$V_ZONE" --project="$V_PROJ" "$IMP" >/dev/null 2>&1 && ok "instance back up ($up)" || bad "instance $up failed"
	fi
	now="$(vm_json)"
	if [ "$(jq -r .status <<<"$now")" = "RUNNING" ] && [ "$(jq -r '.labels.quarantine // empty' <<<"$now")" = "" ] && [ "$(sa_disabled)" != "True" ]; then
		ok "restored: running, label gone, account enabled"
	else
		bad "restore is incomplete; check $V_NAME and $V_SA by hand"
	fi
	for s in $(run_snapshots); do
		gcloud compute snapshots delete "$s" --project="$V_PROJ" --quiet "$IMP" >/dev/null 2>&1 && ok "snapshot $s deleted" || bad "snapshot $s not deleted (verify-teardown will flag it)"
	done
}
