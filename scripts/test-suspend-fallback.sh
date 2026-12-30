#!/usr/bin/env bash
# Prove that a VM which ignores a suspend is stopped instead.
# Needs the handler live (dry_run=false) and make deploy-compute.
#
#   Break     tell the VM's own system to ignore suspend requests
#   Halt      a finding still ends CONTAINED, with the VM stopped, not suspended
#   Restore   the VM is started again and suspend works again, however this ends
#
# The setting lives in /run, so the VM forgets it when it boots. Google waits up
# to three minutes for the VM to suspend, so allow about 15 minutes.

# shellcheck source=scripts/lib.sh
source "$(dirname "$0")/lib.sh"
POLL_SECONDS="${POLL_SECONDS:-1200}"
# shellcheck source=scripts/lib-quarantine.sh
source "$(dirname "$0")/lib-quarantine.sh"

[ "$DRY" = "false" ] || { echo "the handler is in dry run; apply incident/ with -var dry_run=false first" >&2; exit 1; }
if [ "$(jq -r '.status + (.labels.quarantine // "")' <<<"$(vm_json)")" != "RUNNING" ] || [ "$(sa_disabled)" = "True" ]; then
	echo "$V_NAME is not in its normal state; restore it first" >&2
	exit 1
fi

on_vm() { gcloud compute ssh "$V_NAME" --zone="$V_ZONE" --project="$V_PROJ" --tunnel-through-iap --quiet --command="$1" 2>/dev/null; }
TARGETS="sleep.target suspend.target"
# is-enabled exits non-zero for a masked unit, so read what it prints.
masked() { on_vm "systemctl is-enabled suspend.target; true" | tr -d '\r' | tail -1; }

unbreak() {
	local now="" i
	trap - EXIT
	[ -n "$RUN_START" ] && restore_vm
	section "Suspend works again on $V_NAME"
	# After a start, SSH takes a while to answer.
	for i in $(seq 1 "${SSH_TRIES:-12}"); do
		on_vm "sudo systemctl unmask --runtime $TARGETS" >/dev/null && now="$(masked)"
		[ -n "$now" ] && break
		[ "$i" = "${SSH_TRIES:-12}" ] || sleep 10
	done
	case "$now" in
	"") bad "could not reach the VM to check; stopping and starting it clears the setting" ;;
	masked*) bad "suspend is still turned off; stop and start the VM to clear it" ;;
	*) ok "the setting is gone" ;;
	esac
}

section "Break: $V_NAME ignores suspend"
trap unbreak EXIT
on_vm "sudo systemctl mask --runtime $TARGETS" >/dev/null
[ "$(masked)" = "masked-runtime" ] && ok "suspend turned off inside the VM, until it boots" || { bad "could not turn suspend off, so nothing would be proven"; exit 1; }

section "Quarantine"
T0="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
FID="lz-test-nosuspend-$(date +%s)"
arm_restore "$T0"
trap unbreak EXIT # it calls restore_vm
publish_finding "$FID" || bad "publish to $SCC_TOPIC failed"
if OUT="$(wait_log "jsonPayload.event=\"handled\" AND jsonPayload.finding=\"$FID\"" "$T0")"; then
	[ "$(jq -r .outcome <<<"$OUT")" = "CONTAINED" ] && ok "handler reports CONTAINED" || bad "outcome is $(jq -r .outcome <<<"$OUT"), want CONTAINED"
	STATUS="$(jq -r .status <<<"$(vm_json)")"
	case "$STATUS" in
	TERMINATED) ok "it did not suspend, so the handler stopped it" ;;
	SUSPENDED) bad "it suspended anyway, so the fallback was not tested" ;;
	*) bad "the VM is $STATUS, neither stopped nor suspended" ;;
	esac
	[ "$(jq -r .evidence.memory <<<"$OUT")" = "lost" ] && ok "the record says memory was lost: $(jq -c .evidence <<<"$OUT")" || bad "the record does not say memory was lost" "$(jq -c .evidence <<<"$OUT")"
	[ -n "$(run_snapshots)" ] && ok "disk snapshot taken: $(run_snapshots | tr '\n' ' ')" || bad "no disk snapshot"
else
	bad "the quarantine did not finish within ${POLL_SECONDS}s"
fi

unbreak
summary
