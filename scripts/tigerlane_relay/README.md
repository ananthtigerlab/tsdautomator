# tigerlane -> GitHub Actions relay

A Cloudflare Worker that bridges a tigerlane per-board webhook to a GitHub
Actions `repository_dispatch`. See the top-level `README-setup.md` for the
end-to-end pipeline; this folder is just the Worker itself.

## Why a relay

tigerlane webhooks only send `Content-Type: application/json` +
`X-Hub-Signature-256`. They cannot add an `Authorization: Bearer <PAT>` header,
which is what GitHub's `POST /repos/{owner}/{repo}/dispatches` requires. So we
verify the tigerlane signature in the Worker and re-issue the event as a
GitHub dispatch call with the PAT attached server-side.

## Deploy

```bash
cd scripts/tigerlane_relay
npm install -g wrangler          # once, if you haven't
wrangler login                   # OAuth to your Cloudflare account

# Set secrets (values NEVER go in wrangler.toml):
wrangler secret put TIGERLANE_WEBHOOK_SECRET   # paste the secret from the tigerlane webhook
wrangler secret put GITHUB_TOKEN               # fine-grained PAT, Contents+Actions RW on tsdautomator

wrangler deploy
```

Wrangler prints the deployed URL, e.g.
`https://tigerlane-github-relay.<subdomain>.workers.dev`. That is what you
paste into tigerlane as the webhook URL.

## Test end to end

```bash
# From the Worker's URL — send a fake tigerlane payload with a valid signature.
BODY='{"event":"card.created","card":{"id":42,"key":"TSD-42","url":"https://lane.tigerlab.com/boards/tsd?card=42"},"board":{"short_code":"tsd","name":"TSD"}}'
SIG="sha256=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "<your webhook secret>" -hex | awk '{print $2}')"
curl -X POST "<worker-url>" \
  -H "Content-Type: application/json" \
  -H "X-Hub-Signature-256: $SIG" \
  --data "$BODY"
```

A 202 back means it fired a `repository_dispatch` — check the tsdautomator
repo's Actions tab for the run.
