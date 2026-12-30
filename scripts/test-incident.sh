#!/usr/bin/env bash
# Prove the incident wiring on live resources (needs make deploy-incident with
# the image built, make deploy-compute and deploy-network). The GKE and Cloud SQL
# checks also need make deploy-workload, and are skipped without it.
#
#   Private     ingress is internal-only, no public invoker, a direct call from
#               this workstation is refused
#   Firewall    binding the quarantine secure tag to the probe VM cuts its egress
#               (the same rule the handler relies on), and unbinding restores it
#   SCC path    a sample finding published to the scc-findings topic reaches the
#               handler, which decides on the management VM; an ineligible
#               finding is skipped
#   Ops path    sample Monitoring incidents reach the handler: GKE node-not-ready
#               and Cloud SQL down, plus a closed incident that must do nothing
#   Live mode   only when the handler runs with dry_run=false (terraform apply
#               -var dry_run=false in incident/): the VM is really quarantined
#               (tag, service account disabled, suspended, label, snapshot), a
#               token copied off it beforehand is shown to stop working, then
#               everything is restored. The GKE
#               resize waits for an approval, given here as you (you must be in
#               incident/'s approvers), then is scaled back. Cloud SQL failover
#               stays dry unless the handler is also applied with
#               -var sql_failover_live=true, and then it only asks.
#
# SCC itself is not activated (console-only), so the finding is published to the
# topic the SCC notification config would publish to. Everything downstream of
# the topic is the real path. Runs through sa-terraform: the operator holds no
# role in the logging project, by design.

# shellcheck source=scripts/lib.sh
source "$(dirname "$0")/lib.sh"
# shellcheck source=scripts/lib-quarantine.sh
source "$(dirname "$0")/lib-quarantine.sh"

section "Private by construction"
SVC_JSON="$(gcloud run services describe "$SVC" --region="$REGION" --project="$LOGGING" --format=json "$IMP" 2>/dev/null)"
INGRESS="$(jq -r '.metadata.annotations["run.googleapis.com/ingress"] // empty' <<<"$SVC_JSON")"
[ "$INGRESS" = "internal" ] && ok "ingress is internal-only" || bad "ingress is '$INGRESS', want internal" "${SVC_JSON:0:200}"
POLICY="$(gcloud run services get-iam-policy "$SVC" --region="$REGION" --project="$LOGGING" --format=json "$IMP" 2>/dev/null)"
if jq -e '[.bindings[]?.members[]?] | any(. == "allUsers" or . == "allAuthenticatedUsers")' <<<"$POLICY" >/dev/null 2>&1; then
	bad "service grants a public principal" "$POLICY"
else
	ok "no allUsers / allAuthenticatedUsers on the service"
fi
INVOKERS="$(jq -r '[.bindings[]? | select(.role == "roles/run.invoker") | .members[]] | join(",")' <<<"$POLICY")"
[ "$INVOKERS" = "serviceAccount:sa-incident-invoker@${LOGGING}.iam.gserviceaccount.com" ] && ok "only the push identity can invoke" || bad "invokers: $INVOKERS"
CODE="$(curl -s -m 15 -o /dev/null -w '%{http_code}' -X POST "$URI/scc" -d '{}')"
case "$CODE" in 403 | 404) ok "direct call from the workstation refused (HTTP $CODE)" ;; *) bad "direct call returned HTTP $CODE, want 403/404" ;; esac

section "Quarantine firewall rule (secure tag on the probe VM)"
PROBE="$(tfjson network probe 2>/dev/null)"
if [ -z "$PROBE" ] || [ "$PROBE" = "null" ]; then
	skip "no probe VM (make deploy-network)"
else
	P_NAME="$(jq -r .name <<<"$PROBE")"
	P_ZONE="$(jq -r .zone <<<"$PROBE")"
	P_PROJ="$(jq -r .project <<<"$PROBE")"
	P_NUM="$(gcloud projects describe "$P_PROJ" --format='value(projectNumber)' "$IMP")"
	P_ID="$(gcloud compute instances describe "$P_NAME" --zone="$P_ZONE" --project="$P_PROJ" --format='value(id)' "$IMP")"
	P_PARENT="//compute.googleapis.com/projects/${P_NUM}/zones/${P_ZONE}/instances/${P_ID}"
	reach() {
		gcloud compute ssh "$P_NAME" --zone="$P_ZONE" --project="$P_PROJ" --tunnel-through-iap --quiet \
			--command="curl -s -m 8 -o /dev/null -w '%{http_code}' https://storage.googleapis.com/ || true" 2>/dev/null | tail -1
	}
	unbind() { gcloud resource-manager tags bindings delete --tag-value="$TAGNS" --parent="$P_PARENT" --location="$P_ZONE" "$IMP" >/dev/null 2>&1; }
	trap unbind EXIT
	# One TLS connection opened before the tag and used again after it. Google
	# documents that open connections survive a firewall change; this records what
	# happens here. It is an observation, not a pass or a fail.
	held() {
		gcloud compute ssh "$P_NAME" --zone="$P_ZONE" --project="$P_PROJ" --tunnel-through-iap --quiet --command="python3 -c '
import http.client, time
c = http.client.HTTPSConnection(\"storage.googleapis.com\", timeout=10)
c.request(\"GET\", \"/\"); c.getresponse().read(); s = c.sock
time.sleep(60)
try:
    c.request(\"GET\", \"/\"); c.getresponse().read()
    print(\"survived\" if c.sock is s else \"reconnected\")
except Exception as e:
    print(\"cut\", type(e).__name__)
'" 2>/dev/null | tail -1
	}
	HELD="$(mktemp)"
	held >"$HELD" &
	HELD_PID=$!
	BEFORE="$(reach)"
	[ -n "$BEFORE" ] && [ "$BEFORE" != "000" ] && ok "before the tag: Google APIs reachable from the probe (HTTP $BEFORE)" || bad "before the tag: probe cannot reach the PSC endpoint (HTTP '$BEFORE'); the control would prove nothing"
	if BIND_ERR="$(gcloud resource-manager tags bindings create --tag-value="$TAGNS" --parent="$P_PARENT" --location="$P_ZONE" "$IMP" 2>&1)"; then
		ok "secure tag bound to the probe VM"
		sleep 20
		AFTER="$(reach)"
		[ "$AFTER" = "000" ] && ok "with the tag: egress cut (SSH over IAP still works, the org allow is final)" || bad "with the tag: probe still reached the endpoint (HTTP '$AFTER')"
		wait "$HELD_PID"
		echo "  observed: a connection opened before the tag: $(cat "$HELD")"
		unbind
		sleep 20
		RESTORED="$(reach)"
		[ -n "$RESTORED" ] && [ "$RESTORED" != "000" ] && ok "tag removed: egress restored" || bad "tag removed but egress still cut (HTTP '$RESTORED')"
	else
		bad "could not bind the secure tag" "$BIND_ERR"
	fi
	trap - EXIT
	rm -f "$HELD"
fi

section "SCC path: sample finding to $SCC_TOPIC"
T0="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
FID="lz-test-finding-$(date +%s)"
# Live mode: copy the VM's own access token first, the way an attacker on it
# would, and prove it works. Held in a variable, never printed.
TOKEN=""
QOUT=""
token_code() {
	curl -s -m 15 -o /dev/null -w '%{http_code}' -X POST https://logging.googleapis.com/v2/entries:write \
		-H "Content-Type: application/json" -H @<(printf 'Authorization: Bearer %s' "$TOKEN") \
		-d "{\"dryRun\":true,\"entries\":[{\"logName\":\"projects/${V_PROJ}/logs/lz-token-test\",\"resource\":{\"type\":\"global\"},\"textPayload\":\"x\"}]}"
}
if [ "$DRY" = "false" ]; then
	TJSON="$(gcloud compute ssh "$V_NAME" --zone="$V_ZONE" --project="$V_PROJ" --tunnel-through-iap --quiet \
		--command="curl -s -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token" 2>/dev/null)"
	TOKEN="$(jq -r '.access_token // empty' <<<"$TJSON" 2>/dev/null)"
	# The metadata server hands out cached tokens with as little as 5 minutes
	# left. A refusal after this time proves nothing, the token just ran out.
	T_EXP=$(($(date +%s) + $(jq -r '.expires_in // 0' <<<"$TJSON" 2>/dev/null || echo 0) - 15))
	TJSON=""
	CODE="$(token_code)"
	[ -n "$TOKEN" ] && [ "$CODE" = "200" ] && ok "a token copied off the VM works before quarantine" || bad "copied token returned HTTP $CODE before quarantine; the check after it would prove nothing"
fi
[ "$DRY" = "false" ] && arm_restore "$T0"
publish_finding "$FID" || bad "publish to $SCC_TOPIC failed"
if OUT="$(wait_log "jsonPayload.event=\"handled\" AND jsonPayload.finding=\"$FID\"" "$T0")"; then
	QOUT="$OUT"
	ok "handler quarantine decision: $(jq -c '{outcome, steps, dry_run}' <<<"$OUT")"
	if [ "$DRY" = "true" ]; then
		[ "$(jq -r '.dry_run' <<<"$OUT")" = "true" ] && ok "dry-run: the VM was left alone" || bad "dry_run flag disagrees with the deployed setting"
		STATUS="$(gcloud compute instances describe "$V_NAME" --zone="$V_ZONE" --project="$V_PROJ" --format='value(status)' "$IMP")"
		[ "$STATUS" = "RUNNING" ] && ok "management VM still RUNNING" || bad "management VM is $STATUS after a dry run"
	fi
else
	bad "no handler decision for $FID within ${POLL_SECONDS}s" "gcloud logging read on service $SVC in $LOGGING; check the push subscription incident-scc"
fi

T1="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
publish "$SCC_TOPIC" "{\"finding\":{\"name\":\"lz-test-other\",\"state\":\"ACTIVE\",\"resourceName\":\"//compute.googleapis.com/projects/${V_NUM}/zones/${V_ZONE}/instances/not-a-real-vm\"}}"
if OUT="$(wait_log "jsonPayload.event=\"skipped\" AND jsonPayload.route=\"/scc\"" "$T1")"; then
	ok "finding for another VM was not acted on: $(jq -r .reason <<<"$OUT" | cut -c1-90)"
else
	bad "no skip recorded for the ineligible finding"
fi

if [ "$DRY" = "false" ]; then
	section "Live quarantine result on $V_NAME"
	INST="$(gcloud compute instances describe "$V_NAME" --zone="$V_ZONE" --project="$V_PROJ" --format=json "$IMP")"
	[ "$(jq -r '.labels.quarantine // empty' <<<"$INST")" = "true" ] && ok "labeled quarantine=true" || bad "label missing"
	[ "$(jq -r .outcome <<<"${QOUT:-null}")" = "CONTAINED" ] && ok "handler reports CONTAINED: $(jq -c .evidence <<<"$QOUT")" || bad "handler outcome is not CONTAINED" "${QOUT:0:400}"
	VSTATUS="$(jq -r .status <<<"$INST")"
	case "$VSTATUS" in
	SUSPENDED) ok "instance suspended, memory kept" ;;
	TERMINATED) bad "instance stopped, not suspended: contained, but memory was lost" ;;
	*) bad "instance is $VSTATUS" ;;
	esac
	SA_OFF="$(gcloud iam service-accounts describe "$V_SA" --project="$V_PROJ" --format='value(disabled)' "$IMP")"
	[ "$SA_OFF" = "True" ] && ok "service account disabled" || bad "service account is not disabled ($SA_OFF)"
	if [ -n "$TOKEN" ]; then
		# Disabling takes a while to reach every service, so poll and time it.
		T_TOK="$(date +%s)"
		for _ in $(seq 1 60); do
			CODE="$(token_code)"
			case "$CODE" in 401 | 403) break ;; esac
			[ "$(date +%s)" -ge "$T_EXP" ] && break
			sleep 10
		done
		if [ "$(date +%s)" -ge "$T_EXP" ]; then
			skip "the copied token reached its own expiry first, so its refusal would prove nothing; run again"
		else
			case "$CODE" in 401 | 403) ok "the copied token is refused before it expires (HTTP $CODE, $(($(date +%s) - T_TOK))s after this check began)" ;; *) bad "the copied token still works 10 minutes later (HTTP $CODE)" ;; esac
		fi
	fi
	# Only this run's: older ones may be evidence from a real incident.
	SNAPS="$(run_snapshots)"
	[ -n "$SNAPS" ] && ok "disk snapshot taken: $SNAPS" || bad "no snapshot labeled source-instance=$V_NAME"
	BOUND="$(gcloud resource-manager tags bindings list --parent="$V_PARENT" --location="$V_ZONE" --format='value(tagValue)' "$IMP")"
	grep -q "$TAGVAL" <<<"$BOUND" && ok "quarantine secure tag bound" || bad "tag not bound ($BOUND)"

	restore_vm
fi

section "Ops path: sample Monitoring incidents to $OPS_TOPIC"
inc() { # policy state id resource-labels-json
	printf '{"version":"1.2","incident":{"incident_id":"%s","policy_name":"%s","state":"%s","resource":{"type":"x","labels":%s}}}' "$3" "$1" "$2" "$4"
}
GKE_CLUSTER="$(tfjson workload cluster | jq -r '.name // empty')"
SQL_NAME="$(tfjson workload sql | jq -r '.primary // empty')"

if [ -z "$GKE_CLUSTER" ] || [ -z "$SQL_NAME" ]; then
	skip "GKE and Cloud SQL runbooks: workload/ is not deployed"
else
	T2="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
	IID="lz-test-gke-$(date +%s)"
	publish "$OPS_TOPIC" "$(inc lz-ops-gke-node-not-ready open "$IID" "{\"cluster_name\":\"$GKE_CLUSTER\"}")"
	if OUT="$(wait_log "jsonPayload.incident_id=\"$IID\" AND (jsonPayload.event=\"handled\" OR jsonPayload.event=\"skipped\")" "$T2")"; then
		if [ "$(jq -r '.reason // empty' <<<"$OUT" | grep -c 'too recently')" = 1 ]; then
			skip "GKE resize: $(jq -r .reason <<<"$OUT") (it ran less than 30 minutes ago)"
		elif [ "$(jq -r .event <<<"$OUT")" = "skipped" ]; then
			bad "GKE alert was skipped: $(jq -r .reason <<<"$OUT")"
		else
			ok "GKE node-not-ready alert -> $(jq -c '{action, decision, from, to, dry_run}' <<<"$OUT")"
			TA="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
			RID="$(jq -r '.request // empty' <<<"$OUT")"
			if [ "$DRY" = "false" ] && [ -z "$RID" ]; then
				bad "a live resize did not ask for approval"
			elif [ "$DRY" = "false" ] && ! APPROVAL="$(YES=1 "$ROOT/scripts/approve.sh" "$RID" 2>&1)"; then
				bad "approving $RID did not run the resize" "$APPROVAL"
			elif [ "$DRY" = "false" ]; then
				ok "approved $RID as you: $(tail -1 <<<"$APPROVAL")"
				WHO="$(gcloud config get-value account 2>/dev/null)"
				AUDIT="protoPayload.serviceName=\"firestore.googleapis.com\" AND protoPayload.authenticationInfo.principalEmail=\"$WHO\" AND protoPayload.methodName:\"CreateDocument\" AND timestamp>=\"$TA\""
				LOGGED=""
				for _ in $(seq 1 12); do
					LOGGED="$(gcloud logging read "$AUDIT" --project="$LOGGING" --limit=1 --format='value(protoPayload.methodName)' "$IMP" 2>/dev/null)"
					[ -n "$LOGGED" ] && break
					sleep 10
				done
				[ -n "$LOGGED" ] && ok "the audit log names you as the approver" || bad "no audit log entry names the approver"
				# The handler's resize is still an operation on the cluster; retry until it clears.
				BACK=""
				for _ in $(seq 1 20); do
					gcloud container clusters resize "$GKE_CLUSTER" --node-pool=pool-default --num-nodes="$(jq -r .from <<<"$OUT")" \
						--zone="$V_ZONE" --project="$V_PROJ" --quiet "$IMP" >/dev/null 2>&1 && { BACK=1; break; }
					sleep 15
				done
				[ -n "$BACK" ] && ok "node pool scaled back to $(jq -r .from <<<"$OUT")" || bad "scale-back failed; resize pool-default by hand"
			fi
		fi
	else
		bad "GKE alert produced no decision within ${POLL_SECONDS}s"
	fi

	T3="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
	IID="lz-test-sql-$(date +%s)"
	publish "$OPS_TOPIC" "$(inc lz-ops-sql-instance-down open "$IID" "{\"database_id\":\"${V_PROJ}:${SQL_NAME}\"}")"
	if OUT="$(wait_log "jsonPayload.incident_id=\"$IID\" AND (jsonPayload.event=\"handled\" OR jsonPayload.event=\"skipped\")" "$T3")"; then
		ok "Cloud SQL down alert -> $(jq -c . <<<"$OUT" | cut -c1-160)"
		# A live handler asked for a failover. Closing the alert cancels it.
		[ -z "$(jq -r '.request // empty' <<<"$OUT")" ] || publish "$OPS_TOPIC" "$(inc lz-ops-sql-instance-down closed "$IID" "{}")"
	else
		bad "Cloud SQL alert produced no decision within ${POLL_SECONDS}s"
	fi
fi

T4="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
publish "$OPS_TOPIC" "$(inc lz-ops-gke-node-not-ready closed "lz-test-closed" "{}")"
if OUT="$(wait_log "jsonPayload.event=\"skipped\" AND jsonPayload.route=\"/ops\"" "$T4")"; then
	ok "closed incident did nothing: $(jq -r .reason <<<"$OUT")"
else
	bad "closed incident was not skipped"
fi

summary
