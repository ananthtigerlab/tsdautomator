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
