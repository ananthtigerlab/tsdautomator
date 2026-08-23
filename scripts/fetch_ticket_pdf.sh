#!/usr/bin/env bash
# Downloads the newest PDF attachment on a Jira issue (the form-to-PDF
# export that the Jira Automation rule generates) into tmp/tickets/<ISSUE_KEY>.pdf
#
# Required env vars: JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN, ISSUE_KEY
set -euo pipefail

: "${JIRA_BASE_URL:?missing}"
: "${JIRA_EMAIL:?missing}"
: "${JIRA_API_TOKEN:?missing}"
: "${ISSUE_KEY:?missing}"

mkdir -p tmp/tickets

fetch_attachments() {
  curl -sf \
    -u "${JIRA_EMAIL}:${JIRA_API_TOKEN}" \
    -H "Accept: application/json" \
    "${JIRA_BASE_URL%/}/rest/api/3/issue/${ISSUE_KEY}?fields=attachment"
}

CONTENT_URL=""
FILENAME=""

# The "Create PDF from form" automation action can take a few seconds to
# finish attaching the file, so retry a handful of times before giving up.
for attempt in 1 2 3 4 5 6; do
  ATTACH_JSON="$(fetch_attachments)"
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
