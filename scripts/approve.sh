#!/usr/bin/env bash
# Approve one action the incident handler asked for: make approve ID=<id>
#
# Runs as you, never as sa-terraform. The decision is written to Firestore with
# your own login, so its audit log names you. Shows the request first and asks
# you to type the ID (YES=1 skips that, for the test scripts).

# shellcheck source=scripts/lib.sh
source "$(dirname "$0")/lib.sh"
unset CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT
if [ -n "$(gcloud config get-value auth/impersonate_service_account 2>/dev/null)" ]; then
	echo "gcloud is set to impersonate a service account, so the approval would not be yours." >&2
	echo "Run: gcloud config unset auth/impersonate_service_account" >&2
	exit 1
fi

ID="${1:-}"
[[ "$ID" =~ ^[a-z]{2,20}-[0-9a-f]{8}$ ]] || { echo "usage: make approve ID=<request id from the email>" >&2; exit 2; }

A="$(tfjson incident actions)"
PROJECT="$(jq -r '.project // empty' <<<"$A" 2>/dev/null)"
[ -n "$PROJECT" ] || { echo "incident/ is not deployed, or you cannot read its Terraform state" >&2; exit 1; }
TOPIC="$(jq -r .topic <<<"$A")"
DOCS="${FIRESTORE_URL:-https://firestore.googleapis.com}/v1/projects/$PROJECT/databases/$(jq -r .database <<<"$A")/documents"
TOKEN="$(gcloud auth print-access-token 2>/dev/null)" || { echo "not logged in: gcloud auth login" >&2; exit 1; }

# api METHOD PATH [BODY]: the response, then the HTTP status on its own line.
api() {
	curl -s -m 20 -w '\n%{http_code}' -X "$1" "$DOCS/$2" -H @- -H "content-type: application/json" ${3:+-d "$3"} \
		<<<"Authorization: Bearer $TOKEN
x-goog-user-project: $PROJECT"
}
# Database text is untrusted: no control characters reach the terminal, and only
# digits reach shell arithmetic, which would otherwise run a command inside it.
field() { jq -r --arg k "$1" '.fields[$k].stringValue // "" | gsub("[[:cntrl:]]"; " ")' <<<"$REQ"; }
number() { jq -r --arg k "$1" '.fields[$k].integerValue // "" | tostring | select(test("^[0-9]{1,12}$"))' <<<"$REQ"; }
again() { # tell the handler to look at the request
	gcloud pubsub topics publish "$TOPIC" --project="$PROJECT" --message="{\"id\":\"$ID\"}" >/dev/null
}
fetch() {
	OUT="$(api GET "requests/$ID")"
	CODE="${OUT##*$'\n'}"
	REQ="${OUT%$'\n'*}"
}

fetch
case "$CODE" in
200) ;;
404) echo "no request $ID" >&2; exit 1 ;;
403) echo "you are not in incident/'s approvers list" >&2; exit 1 ;;
*) echo "could not read the request (HTTP $CODE)" >&2; exit 1 ;;
esac

EXPIRES="$(number expires)"
[ -n "$EXPIRES" ] || { echo "request $ID is malformed" >&2; exit 1; }
LEFT=$((10#$EXPIRES - $(date +%s)))
echo "Request  $ID"
echo "Action   $(field what)"
echo "Why      $(field reason)"
STATE="$(field state)"
case "$STATE:$(field result)" in
pending:* | "expired:not approved in time") ;;
*) echo "This request is already $STATE: $(field result)" >&2; exit 1 ;;
esac
if [ "$LEFT" -le 0 ]; then
	echo "This request has expired. Asking the handler for a fresh one; nothing is approved." >&2
	again || { echo "could not reach the handler" >&2; exit 1; }
	END=$(($(date +%s) + ${POLL_SECONDS:-120}))
	while [ "$(date +%s)" -lt "$END" ]; do
		sleep 3
		fetch
		case "$(field result)" in "" | "not approved in time") ;; *) echo "$(field state): $(field result)" >&2; exit 1 ;; esac
	done
	echo "No answer yet. Read the incident-handler log." >&2
	exit 1
fi
echo "Expires  in $((LEFT / 60)) min"

if [ "${YES:-}" != "1" ]; then
	printf 'Type the ID to approve: '
	read -r TYPED
	[ "$TYPED" = "$ID" ] || { echo "Not approved." >&2; exit 1; }
fi

# What was shown goes into the decision, so the handler can tell the two match.
BODY="$(jq -nc --arg what "$(field what)" '{fields:{answer:{stringValue:"approve"},what:{stringValue:$what}}}')"
OUT="$(api POST "decisions?documentId=$ID" "$BODY")"
case "${OUT##*$'\n'}" in
200) ;;
409) echo "Already approved; telling the handler again." ;;
*) echo "could not record the approval (HTTP ${OUT##*$'\n'})" >&2; exit 1 ;;
esac
again || { echo "approval recorded, but the handler was not told. Run this again." >&2; exit 1; }

echo "Approved. Waiting for the handler..."
END=$(($(date +%s) + ${POLL_SECONDS:-120}))
while [ "$(date +%s)" -lt "$END" ]; do
	fetch
	STATE="$(field state)"
	case "$STATE" in
	started) echo "Started: $(field result). Check that the problem clears."; exit 0 ;;
	pending | running | "") sleep 3 ;;
	*) echo "Did not run, $STATE: $(field result)" >&2; exit 1 ;;
	esac
done
echo "No result yet. In dry run, or too soon after the last run, the request stays pending. Read the incident-handler log." >&2
exit 1
