# TSD → GitHub Actions → /ticket-detective (org-filtered)

Real-time pipeline, no laptop required to stay on:

Ticket created in **TSD** with **Organizations = "NacoraHub Embedded Cargo"**
→ Jira generates a PDF of the submitted form → Jira calls GitHub's API to
fire a workflow → GitHub Actions downloads that PDF and runs
`/ticket-detective` against it, entirely in the cloud.

I confirmed the org filter is a real, working Jira field on your TSD project —
`project = TSD AND "Organizations" = "NacoraHub Embedded Cargo"` returned
live tickets (e.g. TSD-1688, TSD-1687, TSD-1686) when I tested it.

## 0. Move the skill into the repo

`/ticket-detective` currently only exists on your machine. For GitHub Actions
to use it, commit it into the repo this workflow lives in, at:

```
.claude/skills/ticket-detective/SKILL.md
```

(plus any supporting files the skill needs). This is the one manual step —
copy your local `.claude/skills/ticket-detective/` folder into the repo and
push it.

## 1. Add these files to the repo

From this delivery:

```
.github/workflows/ticket-detective.yml
scripts/fetch_ticket_pdf.sh
```

Make the script executable: `chmod +x scripts/fetch_ticket_pdf.sh`

## 2. Install the Claude GitHub App + add repo secrets

1. Install https://github.com/apps/claude on this repository (needed for the
   `anthropics/claude-code-action`).
2. In the repo's **Settings → Secrets and variables → Actions**, add:
   - `ANTHROPIC_API_KEY` — a key from https://platform.claude.com (or use
     `CLAUDE_CODE_OAUTH_TOKEN` instead if you'd rather bill this against your
     Claude subscription — run `claude setup-token` locally to generate one,
     and swap the input name in the workflow's last step accordingly)
   - `JIRA_BASE_URL` — `https://tigerlab.atlassian.net`
   - `JIRA_EMAIL` — your Atlassian account email
   - `JIRA_API_TOKEN` — create one at
     https://id.atlassian.com/manage-profile/security/api-tokens

## 3. Create a GitHub token for Jira to call

Jira needs a token to call GitHub's API and fire the workflow. This is
**not** a repo secret — it goes directly into the Jira Automation rule's
webhook header.

Create a fine-grained personal access token at
https://github.com/settings/personal-access-tokens/new:
- Repository access: only this repository
- Permissions: **Contents: Read and write**, **Actions: Read and write**
  (repository_dispatch requires the `contents: write` scope on classic PATs,
  or Contents + Actions on fine-grained tokens)

Copy the token — you'll paste it into the Jira Automation rule next.

## 4. Set up the Jira Automation rule

In Jira: **Project settings → Automation → Create rule**, on the TSD project.

1. **Trigger**: *Issue created*
2. **Condition**: *Organizations* — select this condition type from the
   list (JSM has a native "Organizations" condition block) and set it to
   `NacoraHub Embedded Cargo`.
   - If you don't see a dedicated Organizations condition in your rule
     builder version, use **Advanced compare condition** instead, with JQL:
     ```
     "Organizations" = "NacoraHub Embedded Cargo"
     ```
3. **Action**: *Create PDF from form* — attaches the submitted request form
   as a PDF on the issue.
4. **Action**: *Send web request*
   - URL: `https://api.github.com/repos/<owner>/<repo>/dispatches`
   - Method: `POST`
   - Headers:
     - `Authorization: Bearer <the GitHub token from step 3>`
     - `Accept: application/vnd.github+json`
     - `Content-Type: application/json`
   - Body (custom data):
     ```json
     {
       "event_type": "jira-ticket-created",
       "client_payload": { "issueKey": "{{issue.key}}" }
     }
     ```
5. If the PDF sometimes isn't ready the instant the webhook fires, add a
   short *Delay* action (10–20s) between steps 3 and 4 — the download
   script also retries for about a minute on its own as a safety net.
6. Turn the rule on.

## 5. Test it end to end

Without waiting for a real ticket, trigger the workflow directly:

```bash
curl -X POST \
  -H "Authorization: Bearer <your GitHub token>" \
  -H "Accept: application/vnd.github+json" \
  https://api.github.com/repos/<owner>/<repo>/dispatches \
  -d '{"event_type":"jira-ticket-created","client_payload":{"issueKey":"TSD-1688"}}'
```

Then check the **Actions** tab in GitHub for the "Ticket Detective" run —
its log shows the PDF download and the skill's output, and the run's
artifact (top of the run page) has the downloaded PDF attached for
inspection.

Then create a real test ticket in TSD with Organizations set to
"NacoraHub Embedded Cargo" and confirm the whole chain fires on its own.

## Notes

- Everything now runs in GitHub's cloud runners — no dependency on your
  Mac being on.
- Each run costs GitHub Actions minutes plus Claude API usage; both are
  usually small for a single-PDF skill run, but worth keeping an eye on if
  ticket volume is high.
- If you want Claude to also post a comment back on the Jira ticket with
  its findings (rather than just leaving output in the Actions log), say so
  — that needs the Atlassian MCP or Jira REST API wired into the skill's
  allowed tools, which I can add.

---

# Adding the `/bug-repro` chain (Phase B)

`/bug-repro` runs as the second half of the same workflow: once
`/ticket-detective` has finished analysing the TSD PDF and created an APS
ticket, the same Claude Code turn immediately walks the reproduction steps
against a live environment (HOTFIX for APS tickets by default), records a
video walkthrough, captures per-step screenshots, and posts a
REPRODUCED / NOT_REPRODUCED / BLOCKED verdict as a comment on the new APS
ticket.

The skill lives at `.claude/skills/bug-repro/` and is invoked automatically
by the extended `ticket-detective.yml` workflow — no separate workflow
file, no separate Jira Automation rule.

## New repo secrets

In addition to the ones for `/ticket-detective`, add these four to
**Settings → Secrets and variables → Actions**:

| Secret | Value |
|---|---|
| `NACORA_UAT_USER` | Nacora backoffice test-account email for UAT (e.g. `support-titans@tigerlab.com`) |
| `NACORA_UAT_PASS` | its password |
| `NACORA_HOTFIX_USER` | Nacora backoffice test-account email for HOTFIX (e.g. `support@tigerlab.com`) |
| `NACORA_HOTFIX_PASS` | its password |

`/bug-repro` reads these from the workflow's `env:` block — no OS keyring
is available on a fresh GitHub runner, so credentials must live in secrets.

If you also want to reproduce against NUAT one day, add
`NACORA_NUAT_USER` / `NACORA_NUAT_PASS` and reference them in the
workflow's env block.

## Runner deps installed automatically

The workflow adds three install steps before the Claude Code action:

1. `ffmpeg` — video compression fallback when a walk-through WebM exceeds
   Jira's 10 MB attachment cap.
2. `agent-browser@0.35.1` (via npm) — the CLI that drives the reproduction
   walk. Same tool used locally on Ananth's Mac; installed here on the
   runner because there is no shared `~/.claude/plugins/` folder.
3. Chromium via `npx playwright install --with-deps chromium` — the
   headless browser agent-browser drives under the hood.

Total added runtime: ~2–3 minutes on cold runs, 30–60 seconds when the
runner's tool cache has these installs from a previous run.

## What the chained prompt does

The Claude Code step's prompt now has two phases:

- **Phase A** — original `/ticket-detective` behaviour: analyse the PDF,
  investigate the InSurance codebase, create the APS ticket, write the key
  to `/tmp/aps_issue_key.txt`.
- **Phase B** — new: `/bug-repro $(cat /tmp/aps_issue_key.txt)` runs
  against the just-created APS key. The skill detects `CI=true`, picks
  HOTFIX for APS tickets, uses `NACORA_HOTFIX_USER/PASS` for login, and
  posts its verdict comment on the APS ticket.

Both phases run in one Claude Code invocation (one turn-block), so the
same session that authored the APS ticket immediately verifies it.

## Artifacts

The workflow now uploads `tasks/` (in addition to `tmp/tickets/`) as
artifacts, so `/bug-repro`'s screenshots + WebM walkthrough come off the
runner and are attached to the workflow run. The artifact name is
`run-<TSD_KEY>`; expand it in the Actions UI to browse per-step evidence.

## Timeout

Raised from 30 to 60 minutes to accommodate the browser walk + video
encoding + attachment upload chain. Most runs finish inside 20–30 minutes.

## Turning `/bug-repro` off for a single run

If you need `/ticket-detective` to run but skip `/bug-repro` (env down,
maintenance window, ...):

1. Comment out the "Install ffmpeg" / "Install agent-browser" / "Install
   Chromium" steps in the workflow, and
2. Delete the Phase B block from the prompt.

A cleaner approach is a `SKIP_BUG_REPRO` workflow input; add one if this
becomes a common need.

---

# Adding the tigerlane pipeline (Phase C)

The Jira-fired pipeline above still runs unchanged. This phase adds a **second
inbound path** so a card created on a tigerlane board — self-hosted at
`lane.tigerlab.com` — also fires `/ticket-detective` + `/bug-repro` in GitHub
Actions, with the exact same Phase A/B chain and the exact same APS destination.

Two moving parts:

1. `.github/workflows/tigerlane-ticket-detective.yml` — a sibling of the Jira
   workflow, listens for the `tigerlane-ticket-created` `repository_dispatch`
   event, fetches the card JSON from tigerlane REST (no PDF), and runs the same
   Claude Code Phase A → Phase B chain.
2. `scripts/tigerlane_relay/` — a Cloudflare Worker that bridges tigerlane's
   webhook (which can only send `X-Hub-Signature-256` + JSON) to GitHub's
   `POST /repos/.../dispatches` endpoint (which needs an `Authorization`
   header). This is the piece that has to be deployed — everything else in this
   phase lives in the repo.

## 1. Mint a tigerlane service token

Tigerlane's REST API takes an `Authorization: Bearer <token>` header. You mint
tokens from an internal (Google SSO / TigerLab-staff) account:

- **UI path**: log in to `https://lane.tigerlab.com`, open the **profile /
  account menu → Service tokens** (also reachable via **Help → Service tokens**
  which links out to the same page). Click **Create token**, name it
  `tsdautomator-ci`, scope it to the specific board you want to relay from
  (avoid "unscoped" — an unscoped token is admin on every board), copy the raw
  value **once** (tigerlane never shows it again), and store it.
- **API path (equivalent)**: `POST /api/v1/service-tokens/ { "name":
  "tsdautomator-ci", "board": <board-id> }` while authenticated in the browser
  session; response body contains the raw token in the `token` field on the
  create response.

The token is what the workflow uses to fetch card details in CI — see the
`TIGERLANE_SERVICE_TOKEN` secret below.

If you lose the value later, revoke it and mint a new one; there is no "show
again". A revoked token stops working immediately.

## 2. Add the new repo secrets

Add these to **Settings → Secrets and variables → Actions**:

| Secret | Value |
|---|---|
| `TIGERLANE_API_URL` | `https://lane.tigerlab.com/api/v1` |
| `TIGERLANE_SERVICE_TOKEN` | the token you just minted |

The existing `JIRA_*`, `NACORA_*`, `PRODUCT_REPO_PAT`, and `CLAUDE_CODE_OAUTH_TOKEN`
secrets are shared with the Jira workflow — no changes needed.

## 3. Deploy the Cloudflare Worker relay

From this repo:

```bash
cd scripts/tigerlane_relay
npm install -g wrangler         # once per machine
wrangler login                  # OAuth to your Cloudflare account
```

Set the Worker's secrets (values NEVER go into `wrangler.toml`):

```bash
wrangler secret put TIGERLANE_WEBHOOK_SECRET   # random string — paste into tigerlane in step 4 too
wrangler secret put GITHUB_TOKEN               # fine-grained PAT, Contents:RW + Actions:RW on this repo
```

Deploy:

```bash
wrangler deploy
```

Wrangler prints the Worker's public URL, something like
`https://tigerlane-github-relay.<your-subdomain>.workers.dev`. This URL is what
tigerlane will POST to.

The `GITHUB_TOKEN` here is a fine-grained personal access token (create at
[github.com/settings/personal-access-tokens/new](https://github.com/settings/personal-access-tokens/new)):

- Repository access: only `tigerlab/tsdautomator`
- Permissions: **Contents: Read and write**, **Actions: Read and write**

Same shape as the token you already used for the Jira Automation rule — you
can reuse it if you like, but a separate token per source lets you revoke
independently.

## 4. Add the webhook on tigerlane

On the tigerlane board you want to relay:

1. Log in as a **board admin**.
2. Open **Board settings → Automations → Webhooks**.
3. Click **Add webhook**.
4. Fill in:
   - **Name**: `GitHub Actions relay` (whatever helps you recognise it later)
   - **URL**: the Worker URL from step 3
   - **Events**: check `Card created`. Leave everything else unchecked —
     the relay ignores non-`card.created` events by default anyway
     (`ONLY_ON_CREATE=1` in the Worker), but scoping at source avoids the
     round-trip.
5. Save. Tigerlane shows a **signing secret** for the new webhook — click
   "Show signing secret" and copy it.
6. Paste that value into the Worker: re-run
   `wrangler secret put TIGERLANE_WEBHOOK_SECRET` with the value tigerlane
   generated. This must match — the Worker's first act on any inbound request
   is to recompute `sha256=HMAC(secret, body)` and reject on mismatch.

## 5. Test the whole chain end to end

Send a manual test through the Worker with a valid signature (mirrors what
tigerlane will send on a real `card.created`):

```bash
WORKER_URL="https://tigerlane-github-relay.<your-subdomain>.workers.dev"
SECRET="<the tigerlane webhook signing secret>"
BODY='{"event":"card.created","card":{"id":42,"key":"TSD-42","url":"https://lane.tigerlab.com/boards/tsd?card=42"},"board":{"short_code":"tsd","name":"TSD"}}'
SIG="sha256=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET" -hex | awk '{print $2}')"
curl -X POST "$WORKER_URL" \
  -H "Content-Type: application/json" \
  -H "X-Hub-Signature-256: $SIG" \
  --data "$BODY"
```

A `202` back means the Worker verified + forwarded. Check the tsdautomator
repo's **Actions** tab — the `Tigerlane Ticket Detective + Bug Repro` workflow
should be running. If the card id `42` does not exist on your tigerlane
instance, the run will fail at the "Fetch the tigerlane card" step, which is
fine — that step is what proves the token + URL are wired correctly. Use a
real card id for the next round.

Then create a real test ticket on the tigerlane board and confirm the chain
fires end to end: Worker log → GitHub Actions run → APS ticket created →
Phase B verdict comment.

## 6. What happens on the CI side

Once `tigerlane-ticket-created` fires:

- **Fetch step** runs `scripts/fetch_tigerlane_card.py` against
  `TIGERLANE_API_URL` with the service token. Writes
  `tmp/tickets/<CARD-KEY>.json` (bundle of card + comments), and downloads any
  attachments to `tmp/tickets/<CARD-KEY>-attachments/`.
- **Phase A** invokes `/ticket-detective` with that JSON path. The skill's
  Phase 1 reads the tigerlane bundle instead of a PDF (see the updated
  `.claude/skills/ticket-detective/SKILL.md` — the input section lists all
  supported source shapes). Phase 2 investigates in `./InSurance` unchanged;
  Phase 3 creates an APS Jira ticket with a `Source (tigerlane): TSD-1234`
  link back to the source card.
- **Phase B** invokes `/bug-repro` against the newly-created APS key.
  Reproductions happen on the same HOTFIX environment as the Jira pipeline;
  the verdict is posted on the APS ticket. If you also want the verdict
  mirrored back to the source tigerlane card, extend the Phase B prompt to
  call `tigerlane:add_comment` (or the REST equivalent) after the Jira post —
  the source key is available as the `SOURCE_TIGERLANE_KEY` env var.

## Notes

- **Two workflows, one destination.** Both the Jira TSD pipeline
  (`ticket-detective.yml`) and the tigerlane pipeline
  (`tigerlane-ticket-detective.yml`) create APS tickets. That's on purpose —
  the APS board is the single dev-facing queue, regardless of where the
  customer originally reported.
- **The Worker is stateless.** Redeploys and secret rotations do not lose
  events (tigerlane retries on failure only within a very short window, so a
  redeploy is generally safe). If a Worker outage overlaps with a
  `card.created`, the event is lost — the same tradeoff the Jira Automation
  rule already makes, and small enough given the volume.
- **Cost.** The Cloudflare Workers free tier covers 100k requests/day; a
  tigerlane board that fires a few new cards a day is nowhere near that. The
  GitHub Actions + Anthropic API costs are the same as the Jira pipeline (one
  Phase A + one Phase B per ticket).
- **Filtering by board / organization.** The Jira pipeline gates on the
  `Organizations = "NacoraHub Embedded Cargo"` JQL condition inside the Jira
  Automation rule, so only Nacora tickets fire. Tigerlane's equivalent is
  set on the **webhook**: only enable it on the specific tigerlane board(s)
  whose cards you want relayed. If a single board holds multiple client
  streams, add a filter in the Worker (check
  `payload.card.labels`/`payload.card.column`/etc. before dispatching).
- **Turning tigerlane off for a run.** Delete the Cloudflare Worker (or set
  `active: false` on the tigerlane webhook). The Jira pipeline stays up
  independently.
