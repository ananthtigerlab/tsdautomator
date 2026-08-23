#!/usr/bin/env bash
# Downloads the newest PDF attachment on a Jira issue (the form-to-PDF
# export that the Jira Automation rule generates) into tmp/tickets/<ISSUE_KEY>.pdf
#
# Required env vars: JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN, ISSUE_KEY
set -uo pipefail

: "${JIRA_BASE_URL:?missing}"
: "${JIRA_EMAIL:?missing}"
: "${JIRA_API_TOKEN:?missing}"
: "${ISSUE_KEY:?missing}"

mkdir -p tmp/tickets

fetch_attachments() {
  local response http_code body
  response=$(curl -s -w '\n%{http_code}' \
    -u "${JIRA_EMAIL}:${JIRA_API_TOKEN}" \
    -H "Accept: application/json" \
    "${JIRA_BASE_URL%/}/rest/api/3/issue/${ISSUE_KEY}?fields=attachment")
  http_code=$(printf '%s' "$response" | tail -n1)
  body=$(printf '%s' "$response" | sed '$d')

  if [ "$http_code" != "200" ]; then
    echo "ERROR: Jira returned HTTP ${http_code} when fetching ${ISSUE_KEY}" >&2
    echo "Response body: ${body}" >&2
    return 1
  fi

  printf '%s' "$body"
}

CONTENT_URL=""
FILENAME=""

for attempt in 1 2 3 4 5 6; do
  if ! ATTACH_JSON="$(fetch_attachments)"; then
    if [ "$attempt" -eq 6 ]; then
      echo "ERROR: giving up after ${attempt} attempts to reach Jira for ${ISSUE_KEY}." >&2
      exit 1
    fi
    echo "Retrying in 10s (attempt ${attempt}/6)..."
    sleep 10
    continue
  fi

  CONTENT_URL="$(echo "$ATTACH_JSON" | jq -r '[.fields.attachment[] | select(.filename | test("\\.pdf$"; "i"))] | sort_by(.created) | last | .content // empty')"
  FILENAME="$(echo "$ATTACH_JSON" | jq -r '[.fields.attachment[] | select(.filename | test("\\.pdf$"; "i"))] | sort_by(.created) | last | .filename // empty')"

  if [ -n "$CONTENT_URL" ]; then
    break
  fi

  echo "No PDF attachment on ${ISSUE_KEY} yet (attempt ${attempt}/6), waiting 10s..."
  sleep 10
done

if [ -z "$CONTENT_URL" ]; then
  echo "ERROR: no PDF attachment found on ${ISSUE_KEY} after retries." >&2
  echo "Check that the Jira Automation rule's 'Create PDF from form' action ran before the webhook fired." >&2
  exit 1
fi

echo "Downloading ${FILENAME} from ${ISSUE_KEY}..."
curl -sf -u "${JIRA_EMAIL}:${JIRA_API_TOKEN}" -L "$CONTENT_URL" -o "tmp/tickets/${ISSUE_KEY}.pdf"
echo "Saved to tmp/tickets/${ISSUE_KEY}.pdf"
