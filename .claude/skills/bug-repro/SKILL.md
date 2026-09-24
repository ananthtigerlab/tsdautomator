---
name: bug-repro
description: Reproduce a Jira bug on a deployed environment and post a dev-facing test-case comment back to the ticket. Reads the ticket end-to-end (description + all comments + linked PR + attachments) to extract or synthesise Steps to Reproduce, walks them in a browser (or against an API), records a video walkthrough, and posts a REPRODUCED/NOT_REPRODUCED/BLOCKED verdict with screenshots and evidence. For I2G tickets, uses a dedicated I2go testing report format. Use this skill whenever the user invokes /bug-repro with a Jira key, mentions reproducing or verifying a bug, or the workflow chains it after ticket-detective creates an APS ticket. Runs both locally and in GitHub Actions (headless).
---

# /bug-repro — Bug Reproduction Verification

## Overview

Given a bug ticket, this skill answers **one question**: does the bug still
happen when someone walks the reproduction steps on a deployed environment? It
leaves a dev-facing comment on the ticket with the exact test case walked,
expected vs observed behaviour, and screenshots at each step.

This is a fork of `/jira-test`. The preflight, browser, capture, Jira REST and
Postman machinery are all identical — only the reporting orientation changes.
Where `/jira-test` asks *"did each acceptance criterion pass?"*, this asks
*"does the bug reproduce?"*.

**Input:** One or more ticket / card IDs, space-separated. Either shape works:
- **Jira keys** (default): `TS-78` or `TS-78 TS-80 TS-82` — read via Atlassian MCP / `jira` CLI, posted back to Jira.
- **Tigerlane keys**: pass `--source tigerlane` and a tigerlane card key like `TSD-1234` — read via the `tigerlane` MCP (`get_card`, `get_comments`) or via REST with `TIGERLANE_API_URL` + `TIGERLANE_SERVICE_TOKEN`, and post the verdict back to the same card as an internal note. If a key's prefix belongs to both boards, `--source` is the tiebreaker.

The Steps 1–4 flow (extract → walk → capture → report) is source-agnostic. Only the *read the ticket* and *post the comment* endpoints differ by source; the poster picks the right one from `--source`.

**Output:** Per ticket — a Jira comment with a REPRODUCED / NOT_REPRODUCED /
BLOCKED verdict, the numbered test case that was walked, expected vs observed
behaviour, and one per-step section with details and screenshots inside
collapsible `expand` blocks. Plus local artifacts under
`{ARTIFACT_ROOT}/{TICKET_ID}/repro/`.

`{ARTIFACT_ROOT}` is `{MAIN_REPO}/tasks` when `/bug-repro` runs inside a git
clone, and `~/.claude/jira-test` when it does not — reuses the `/jira-test`
directory on purpose so both skills share one machine-local layout. The gate
prints which, as its `artifact dirs` row — read it rather than assuming.

**Requires — what is non-negotiable depends on the mode** (see Step 0a):

1. **A way to read Jira** — the Atlassian MCP connector or the `jira` CLI.
   Always required: without the ticket there is nothing to reproduce.
2. **A driveable browser** for `browser` and `both` modes, `agent-browser` for
   preference. Fetching HTML does not execute the app, so there is no
   substitute. Not needed in `api` mode.
3. **A Postman API key** for `api` and `both` modes. Opt-in per machine; the
   gate blocks only when the ticket actually needs it.
4. **Working Jira REST credentials** whenever a screenshot has to be attached.
   The MCP connector has no attachment-upload tool, so a browser run without
   them yields a report stripped of its evidence. An api-only report has no
   attachments — its evidence is text — so there the gate only warns and you may
   post through the MCP instead.

Jira **Cloud** only; the comment format uses ADF, which Server/Data Center does
not have.

**Flags:**
- `--env <name>` — environment to reproduce against. Default is prefix-driven:
  `I2G-*` → `uat`, `APS-*` → `hotfix`, anything else → `uat`. Pass `--env`
  explicitly to override.
- `--url <base-url>` — explicit base URL, bypassing environment resolution.
  Does not get persisted to the config file.
- `--parallel` — reproduce tickets concurrently, one `opus` subagent and one
  isolated `agent-browser` session per ticket. Off by default; see below.
- `--draft` — never auto-post. Print every report for review first, including
  REPRODUCED and NOT_REPRODUCED verdicts that would otherwise post.
- `--api` / `--browser` — force the mode instead of inferring it from the
  ticket. Use when Step 0a is ambiguous and the user has told you which.
- `--no-video` — skip the video walkthrough. Recording is ON by default for
  both boards; use this when the ticket is trivial, the environment is
  bandwidth-constrained, or you already know the ticket only wants the
  screenshots.

Strip all flags before parsing ticket IDs — they are not tickets.

### GitHub Actions mode (non-interactive)

The skill detects CI via the `CI` or `GITHUB_ACTIONS` env var. In that mode:

- The scripts skip every interactive credential setup path (`--install-agent-browser`,
  `--setup-jira-rest`, `--setup-env-auth`, `--setup-postman`, Bitwarden lookups)
  and exit with a clear error naming the env var to set instead.
- `local_form.serve()` refuses to open a browser form; a missing credential
  is a hard failure, not a prompt.
- Credentials come from the workflow's `env` block, NOT from the OS keyring:

    | Purpose | Env var |
    |---|---|
    | Jira REST | `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN` |
    | Nacora UAT login | `NACORA_UAT_USER`, `NACORA_UAT_PASS` |
    | Nacora HOTFIX login | `NACORA_HOTFIX_USER`, `NACORA_HOTFIX_PASS` |
    | Postman (if API mode) | `POSTMAN_API_KEY` |

- `agent-browser` is installed by the workflow (`npm install -g agent-browser`)
  before the skill runs; the gate skips the install prompt in CI.
- The artifact root is `${GITHUB_WORKSPACE}/tasks/{TICKET_ID}/repro/`. The
  workflow's upload-artifact step must include this path so screenshots +
  videos come off the runner.
- The advisory `PreToolUse` hook does not fire in CI (the runner does not
  invoke it); the workflow guarantees the gate runs by wiring it as the
  first step of the Claude prompt.

Everything else (walking, capturing, posting) works identically to a local
run — the env vars replace the keyring, that's the whole diff.

### Environment default from ticket prefix

Before running the Preflight gate, resolve `--env` from the ticket prefix
when the user did not pass one explicitly:

| Prefix | Default env |
|---|---|
| `I2G-*` | `uat` (i2go product board — most work lands there first) |
| `APS-*` | `hotfix` (Ananth's board — reproductions typically happen on hotfix) |
| anything else | `uat` (safe default) |

Pass the resolved value as `--env` to the gate. Explicit `--env <name>` or
`--url <base-url>` on the invocation always wins. In a multi-ticket batch
with mixed prefixes, resolve per ticket and run the gate once per unique env
(the gate is per-env, not per-ticket).

Credentials for each env are keyed in the OS Keychain as `{env}@{host}`, so
each env only needs to be authed against once ever. If the gate reports a
missing login for the resolved env, it will offer `--setup-env-login` in the
same run.

## Multi-ticket mode

**Default is sequential**, one ticket at a time in the main thread. Browser
reproductions against a shared deployed environment fail in ways that need a
human-in-the-loop read: the app auto-advances a step on its own, a product
switch silently resets the walk, an element ref goes stale mid-sequence. Each
of those looks exactly like "the bug reproduces" or "the bug does not
reproduce" to an agent that cannot see the drift, so a parallel run tends to
produce confident wrong verdicts on precisely the tickets that needed care.

With `--parallel`, spawn one `model="opus"` subagent per ticket. Each MUST use
its own browser session so cookies and storage do not collide:

```bash
agent-browser --session {TICKET_ID_LOWER} open "{BASE_URL}"
```

Run the Preflight gate **once, in the main thread**, before spawning anything —
its checks are per-repo and per-environment, not per-ticket, and a `BLOCK`
should stop the batch rather than be discovered by five subagents at once. Pass
`--tickets` with every ticket in the batch so each artifact directory is
created up front.

Brief each subagent with: the ticket's Steps to Reproduce (extracted per Step
1), the resolved base URL, its session name, the Browser discipline rules
below, the Step 3 guidance on capturing evidence at each step, and an
instruction to return a `report.json` (shape in Step 4) rather than posting to
Jira itself. The main thread does all Jira posting so verdicts are reviewed in
one place.

A ticket that cannot be reproduced from (no steps in the ticket, journey
blocked) stops on its own; the others continue.

### Standalone by design

**This skill has no dependency on any other skill.** It never requires
`/setup-repo`, `/jira-ticket`, or `/jira-test` to have run first, and it never
chains into one. It shares the `/jira-test` machine-local config file
(`.claude/jira-test.yml`) so both skills read the same browser tool and
environment URLs — a machine that has walked one ticket through `/jira-test`
does not answer the same questions again for `/bug-repro`. That is the extent
of the relationship.

**Config is `.claude/jira-test.yml`, and nothing else.** Same file the
`/jira-test` skill writes.

**Never run `/setup-repo` for the user.** The gate scaffolds everything this
skill needs.

**Self-scaffolding.** The gate creates `tasks/{TICKET_ID}/repro/`, creates the
config file if missing, and adds both `tasks/` and `.claude/jira-test.yml` to
`.git/info/exclude`.

## Step 0a: Read the ticket, then pick the mode

Before the gate, because the gate needs to know what this ticket requires — the
checks differ per mode.

Fetch the ticket first (readers: Atlassian MCP `getJiraIssue` or `jira issue
view {TICKET_ID} --raw --comments 20`), then classify it and run the gate with
`--mode`.

| Mode | When | What it does |
|---|---|---|
| `browser` | The steps describe something a user sees or does: click, fill, navigate | Walk the steps in the browser (Steps 2–3) |
| `api` | The steps describe an API interaction: an endpoint, a payload, a header | Run a Postman collection (Step 2b) |
| `both` | The bug is visible in the UI but reaching it needs an API call (create a policy, seed data) | API to set state, then browser to observe |

**`both` is commoner than it looks for bug reproductions.** A bug on the policy
list page can be reached by walking a twenty-step journey to create the policy,
or by seeding one through the API and deep-linking to the list. The second is
faster and less fragile — use it when the ticket does not specifically demand
the full walk.

Signals: a `Steps to reproduce` block that names click/fill actions means
browser; one that names endpoints, verbs, or JSON payloads means api; attached
screenshots or videos suggest browser or both.

**When it is genuinely ambiguous, ask** — one AskUserQuestion naming what you'd
do in each case. Do not guess: a browser run against an API bug is the loop
this mode detection exists to end, and an api run against a UI bug produces a
verdict with no evidence a reviewer can check.

`--api` / `--browser` override this entirely.

## Preflight — run the gate first

**Your first action after classifying is to run the gate script. Not a summary
of it, not a selection of its checks by hand — the script.** Everything
downstream assumes the tooling that mode needs; discovering otherwise mid-walk
throws away the whole reproduction, and discovering it at post time throws
away the evidence too.

```bash
python3 "${GITHUB_WORKSPACE:-.}/.claude/skills/bug-repro/scripts/jira_test_preflight.py" \
  --repo {MAIN_REPO} --env {ENV} --mode {browser|api|both} \
  --tickets {TICKET_ID[,TICKET_ID...]}
```

The preflight script is shared with `/jira-test` — same environment, same
browser, same Jira REST credentials, same Postman key. No fork was necessary
because none of those checks depend on whether you are testing an acceptance
criterion or reproducing a bug.

`--mode` defaults to `browser`. Pass it explicitly whenever the ticket is not
a plain browser walk, or the gate will check the wrong things.

It prints a table, fixes what is fixable, and its **exit code is binding**:

| Exit | Verdict | What you do |
|---|---|---|
| 0 | `PASS` | Proceed. Handle any `ASK` rows at the point the skill reaches them. |
| 1 | `UNRESOLVED` | One or more checks cannot be settled from a shell. Settle each against your own tool list, then proceed — or stop if you cannot. |
| 2 | `BLOCK` | **Stop.** Do not open a browser, do not walk anything. Fix the cause and re-run the gate. |

A `PreToolUse` hook (`hooks/bug_repro_preflight.sh`) fires when this skill is
invoked and reminds you to run the gate. It is advisory. The gate is not, and
the skill does not depend on the hook being installed.

For the full set of gate rows (browser install, Jira REST setup, Postman key,
host confirmation, environment login), see the equivalent section of
`/jira-test`'s command doc — the behaviour is identical. Reproduced here would
be two implementations drifting apart.

## Step 1: Ingest the ticket and extract the steps to reproduce

This is the central difference from `/jira-test`. Read the **whole** ticket —
description, every comment, and every attachment — because a bug ticket's real
repro instructions are often scattered across all three.

### Source: tigerlane

When `--source tigerlane` is set (or the batch is entirely tigerlane keys), read the card via one of:

- **Tigerlane MCP** (interactive sessions): `tigerlane:find_cards { query: "TSD-1234" }` (or `key`-filtered) to resolve the card id, then `tigerlane:get_card { card_id }` — that single call returns fields, **all comments**, checklists, attachments (metadata) and recent history. Use `tigerlane:get_card_images { card_id }` to actually read image content (pasted screenshots, diagrams). Prefer this in normal Claude Code / Claude.ai runs.
- **REST fallback** (CI or when the MCP is not connected): `GET {TIGERLANE_API_URL}/cards/?key=TSD-1234` to resolve the id, then `GET /cards/<id>/` (comments are embedded). Auth is `Authorization: Bearer $TIGERLANE_SERVICE_TOKEN`.

Everything downstream (synthesis, plan.md, walking, capturing) is identical to a Jira ticket. Only the source of the description + comments changes.

**Posting the verdict.** In Step 4 the verdict is posted **back to the same tigerlane card as an internal note** (staff-only), not to Jira. Use `tigerlane:manage_comment { action: "post", card_id, body, body_format: "markdown", internal: true }` when the MCP is connected, or `POST {TIGERLANE_API_URL}/cards/<id>/comments/` with `{ "body": "...", "internal": true }` in CI. Screenshots and inline images upload via `tigerlane:attach_file` (MCP) or `POST /attachments/` (REST) and are then referenced by their download URL in the comment body. The renderer produces the same headline + per-step expands + evidence; tigerlane accepts markdown directly (`body_format: "markdown"`), so no ADF conversion is needed.

The safety refusals still apply: `NOT_REPRODUCED` over a `REPRODUCED` section is refused, `BLOCKED` needs `--confirm-blocked`.

### Source: jira (default)

### Pick the extraction mode from the ticket prefix

The ticket key's prefix decides how aggressively you synthesise. Detect it
from `{TICKET_ID}` before you start reading, and use the matching flow below.

| Prefix | Board | Mode |
|---|---|---|
| `I2G-` | i2go product board | **Deep synthesis** — dev has likely already worked on it. Reason across everything and rebuild the real repro. |
| `APS-` | Ananth's personal space | **Lightweight extraction** — trust the description; use comments as supplements. |
| anything else | unknown | Same as `APS-` — safe default. |

### I2G-* tickets — deep synthesis mode

An I2G ticket has usually been touched by a developer already. That means the
description's `Steps to reproduce` block is often *stale*: the dev debugged,
found a different trigger or a different root cause, fixed it (or is fixing
it) on a branch, and never went back to update the ticket body. Treating the
description as authoritative here reproduces the wrong bug — or fails to
reproduce anything.

**Read everything, and treat code as the strongest source of truth when a PR
is linked:**

1. **Every linked PR (and its diff).** Look at the ticket's `Development`
   panel and any comment that links a PR. Read the PR title, description, and
   diff. The diff shows the *actual mechanism*: which file, which condition,
   which value changed. Work backwards from there to a repro that would hit
   the modified code path. If the PR touches a page, product, or endpoint
   that the description does not mention, the description is stale — believe
   the code.
2. **All comments in chronological order.** Dev / QA / PM will have posted
   clarifications, corrections, and updated steps. A later contradiction
   supersedes an earlier one. Watch for phrases like "to reproduce, do X",
   "actual repro is", "I can repro by", "correction:", or any numbered list
   posted after the ticket was filed.
3. **Description.** Read it for framing, but do not privilege it. If the
   description's steps conflict with what the PR diff or the latest comment
   says, prefer the PR / latest comment.
4. **Attachments.** As per the table below.

Then **synthesise** the final `Steps to reproduce`. This is not a copy of any
one source — it is the reconstruction that (a) exercises the mechanism the PR
touched, (b) respects the latest comment updates, and (c) starts from state
you can actually reach in the environment the gate resolved.

**Never ask the user to confirm the synthesis, and never do the "no repro
steps → skip?" stop.** For I2G tickets, if you cannot find explicit steps
anywhere but you *can* infer them from the PR diff plus the ticket framing,
just proceed with your best inference. Record how you got there (see below)
so the walk is auditable.

**Do record how you synthesised the steps** in `report.json → notes`, as a
one-liner readers can trace: e.g. `Steps reconstructed from PR #4211 diff
(TripTypeGuard.tsx) + comment on 2026-08-15; description steps were stale`.

Only stop if the ticket has *no* description, *no* comments with substance,
*no* PR, *no* attachments — i.e. genuinely nothing to reason from. That is
different from "the description doesn't have a numbered list".

### APS-* and other tickets — lightweight extraction

Follow the historical flow. Description is authoritative, comments are
supplements, attachments are context.

1. **Description first.** Look for an explicit `Steps to reproduce`,
   `Reproduction`, `Repro`, or `How to reproduce` block. If it names numbered
   steps, treat those as authoritative.

2. **All comments in chronological order.** Devs, PMs and QA routinely paste
   updated or corrected repro steps into comments after the ticket was
   originally filed — "actually the trigger is X, not Y". A later, clarifying
   comment supersedes the description. Watch for phrases like:
   - "to reproduce, do X"
   - "I can repro by..."
   - "steps to reproduce (updated)"
   - "correction:"
   - "the actual repro is..."
   - Any numbered list posted in a comment

   When comments contradict the description, **prefer the most recent
   contradiction**, and say in chat that you did so and why. Do not silently
   re-order without acknowledging the conflict.

3. **Attachments.** As per the table below.

**If nothing across description, comments, and attachments constitutes usable
repro steps** on an APS-style ticket, stop and ask:

> "{TICKET_ID} has no reproduction steps I can extract from the description,
> comments, or attachments. Tell me what steps to walk, or I'll skip it."

Do not invent steps on an APS ticket. On an I2G ticket, do not stop and ask —
synthesise from whatever you have.

### Attachment handling (both modes)

Downloading attachments needs Jira REST credentials — without them you get
the filename list but not the files, so say so rather than assuming there
were none.

| Attachment | Use it for |
|---|---|
| Screenshot | Read it. It shows the reporter's *observed* state — you assert on the same element they framed. |
| Video (.mp4, .mov, .webm) | Do **not** try to play it — this skill has no video decoder. Read the filename, read any surrounding comment for context, and treat the video as an *indicator of the journey shape*, not as source. Say in the report that a video was attached and not decoded. |
| Log / HAR / trace | Read the filename; if the ticket references specific timestamps or requests, you may skim the file for those, but do not treat it as ground truth for the current environment. |
| Anything else | List it, do not open it. |

### Write the plan file

Extract into `{ARTIFACT_ROOT}/{TICKET_ID}/repro/plan.md`:

- **Steps to reproduce** — the ordered list you will actually walk. For I2G
  tickets, this is your synthesised version. For APS, verbatim where
  possible. If any step required a judgement call, record what you decided
  and why.
- **Journey hints** — deep-link routes, product configuration, seed data
  needed to reach the starting state.
- **Environment / login** — which environment the reporter used, and which
  role. If the ticket does not say, note that and pick the closest match from
  what the gate resolved.
- **The changed files (I2G only, required if a PR is linked)** — from the
  linked PR. The diff tells you the *mechanism* to assert on. Note the
  files/lines you'll observe.
- **Synthesis note (I2G only)** — one line naming the sources you leaned on
  (PR diff, specific comment, attachment). Copy this into `report.json →
  notes` so it lands in the ticket too.

Expected/observed behaviour used to live here; they are no longer rendered
in the posted comment (see Step 4). You may still record them locally in
plan.md if it helps you frame the walk, but they do not go on the ticket.

## Step 2: Walk the reproduction

Use the tool confirmed in Preflight (`agent-browser` below; translate the
commands if the repo is set to another driver). Drive actions off the
accessibility snapshot; screenshots are for the visual record, not for
deciding what to click.

```bash
agent-browser set viewport 1280 1200          # BEFORE any capture
agent-browser open "{BASE_URL}{ROUTE}"
agent-browser snapshot -i
agent-browser click @e10
```

### Record the walk (default ON)

Unless the user passed `--no-video`, record the entire walk as a WebM. One
video per ticket that captures the full journey, from the first `open` to
the final observation. Devs prefer this over "N videos, one per step" — the
scrub bar is the point.

Start recording **before** the first `agent-browser open`, and stop it
**after** the final observation capture. Use a try/finally-shaped structure
so a walk that errors out still stops and saves the video rather than
leaving it dangling.

```bash
VIDEO={ARTIFACT_ROOT}/{TICKET_ID}/repro/walk.webm
agent-browser record start "$VIDEO"
# --- walk happens here: set viewport, open, snapshot, click, capture ---
agent-browser record stop
```

If anything fails between `record start` and `record stop`, call
`record stop` in the error handler before you re-raise. A half-written
WebM is fine; a never-stopped recording is not — the file will be zero-byte
or unreadable.

After stopping, add the video to `report.json → videos` as an entry:

```json
"videos": [
  {"path": "/abs/{TICKET_ID}/repro/walk.webm",
   "title": "UAT walk-through"}
]
```

The poster:
- Uploads each video the same way it uploads screenshots (Jira Cloud media).
- If a file exceeds `--max-video-mb` (default 10 MB, matches Jira Cloud's
  default attachment cap), tries to re-encode with `ffmpeg` (VP9, ~1 Mbps,
  scaled to 1280 wide, audio dropped — agent-browser doesn't record audio
  anyway). If the compressed file is still too large, the video is dropped
  and a warning is appended to the comment's Notes section with the local
  path so a human can hand-upload if they want to.
- Renders the video at the top of the walkthrough section:
  - **Default format**: a `Video walkthrough` heading + media node placed
    after `TEST DATA`, before the per-step evidence expands.
  - **I2go format**: at the top of the `Detailed steps walkthrough` inner
    expand, before the per-step sections.

Pass `--no-video` on the invocation to skip recording entirely — the walk
still captures per-step screenshots (that policy is unchanged).

Recording is opt-out, not opt-in, because the small default cost (a few MB
of WebM per ticket) is worth the huge win to a dev picking up the ticket:
they can watch the exact sequence you walked before scrutinising the DOM
assertions.

### Browser discipline

Same rules as `/jira-test`. Each one corresponds to a way a real run has
produced a wrong verdict or a wrong screenshot.

1. **Re-snapshot after every DOM-changing action.** Refs are positional and
   reshuffle on re-render: `@e16` can be a button before a click and a text
   input after it.
2. **Capture through `capture.py`, never `agent-browser screenshot` directly.**

   ```bash
   python3 "${GITHUB_WORKSPACE:-.}/.claude/skills/bug-repro/scripts/capture.py" \
     --out {ARTIFACT_ROOT}/{TICKET_ID}/repro/step2-your-cover.png \
     --viewport 1280x1200 --expect-contains "Your Cover"
   ```

   It reads page identity either side of the shot and **deletes the file if
   the page moved**, because a correct assertion paired with a screenshot of
   a different screen is the worst artifact this skill can produce. It also
   refuses a relative path.

3. **Use one async `eval` IIFE for multi-step sequences on a page that mutates
   itself.** Some environments run demo-autofill or auto-advance logic that
   races your round-trips.
4. **Set the viewport explicitly, and re-set it after any browser restart.**
5. **Native date inputs ignore `fill`.** Use the native setter plus events.
6. **Always pass absolute screenshot paths.** `capture.py` refuses a relative
   path outright.
7. **When the walk resets, say so; don't quietly restart forever.** If the
   same step resets twice, that is a finding — record it as an observation.
8. **A disabled Continue almost always means an unfilled field you cannot
   see.** Check native date inputs (three innocuous-looking spinbuttons
   reading `0`) and collapsed sub-forms before concluding the page is broken.

**Check where the first `open` actually landed** before walking anything. A
JS-redirect to a login page is the case the HTTP probe cannot see — set the
credential up now, then restart the walk. Log in with the stored credential
rather than asking again.

### The one added rule for bug reproductions

**Take a screenshot at each step, not just at the observation point.** When
`/jira-test` walks a journey to check an acceptance criterion, it captures at
the outcome. A bug reproduction is different: if it fails to reproduce, the
dev needs to see whether you actually followed the steps — a step you skipped
is the commonest reason a repro walks clean when the bug is real.

So: one `capture.py` call per step, filenames prefixed by step number
(`step1-open.png`, `step2-config.png`, `step3-observed.png`). The final step
gets the DOM assertion in addition (see Step 3 below).

## Step 2b: Run the API reproduction

For `api` and `both` modes. Same helper modules as `/jira-test`, imported not
shelled out to: `postman_api` (read-only Postman client), `postman_run`
(newman execution), `openapi_synth` (schema-derived requests).

The workflow is identical: narrow candidates by client → workspace →
collection/environment; then Branch A (collection exists) or Branch B
(synthesise from live schema).

The one difference in framing: **the "expected values" for a bug reproduction
come from the ticket, not the schema.** If the ticket says the endpoint
returns 500 on a specific payload, you assert that behaviour. If it returns
200 instead, the bug did not reproduce (or reproduced differently — write
what you actually got).

`operation_request` deliberately returns no `tests` — you fill them from the
ticket's Observed behaviour. If the ticket does not say what the endpoint
does under the buggy scenario, that is the same "no reproduction steps" stop
as above, not licence to guess.

## Step 2c: Confirm the hosts before sending anything

Same as `/jira-test`. Never ship live credentials to an unrecognised host.
Run:

```bash
python3 "${GITHUB_WORKSPACE:-.}/.claude/skills/bug-repro/scripts/jira_test_preflight.py" \
  --repo {MAIN_REPO} --check-hosts \
  --collection {COLLECTION_UID} --environment {ENVIRONMENT_UID}
```

Exit 0 proceed, exit 1 ask per host, exit 2 stop. Never pass `--confirm-prod`
on your own initiative — a production reproduction requires explicit
confirmation every time.

## Step 3: Capture evidence

The evidence a dev needs is:

- **Whether the bug reproduced** — the single most important field.
- **What you actually did** — every step, so they can see whether you followed
  the ticket exactly.
- **What you saw at the observation point** — a screenshot plus, where the
  bug is a DOM state, an `eval` reading the specific property that would tell
  the fix apart from the bug.

For a browser reproduction:

- **A DOM assertion at the observation step**, via `agent-browser eval` — the
  mechanism, not the impression. Read the specific property the bug is about:
  `disabled`, `checked`, a class list, `getComputedStyle(...)`, the rendered
  badge text.

  ```javascript
  (()=>{const lb=[...document.querySelectorAll('label')]
      .find(x=>x.textContent.includes('National Recovery'));
    const inp=lb.querySelector('input');
    return JSON.stringify({checked:inp.checked, disabled:inp.disabled,
      opacity:getComputedStyle(lb).opacity, cursor:getComputedStyle(lb).cursor,
      greyClass:lb.outerHTML.includes('opacity-50')},null,2)})()
  ```

- **A screenshot per step**, each framed on the relevant region and captured
  under rule 2 above.

Also Read each screenshot yourself before attaching it. Confirm it shows the
state you are claiming.

For an API reproduction, evidence is the request line, the status, the
assertions, and the specific response field the bug is about — read fields
off `postman_run.json_body(call)` rather than substring-matching the body.

### Record the test data as you go

Every time you use a concrete deep link, quotation ID, policy number, seed
record, uploaded file, or product config to reach the state the walk needs,
add it to `report.json → test_data`. That list becomes the `TEST DATA`
section of the posted comment — a bulleted list of exactly what a reader
would need to retrace your walk.

Preferred formats:

- Link: `"Quotation UQE-2026-000431 — https://.../quotations/UQE-2026-000431"`
- Bare ID: `"Policy PVL-2026-000112"`
- Config: `"Product: European Extended"`

If nothing worth linking was used (e.g. the walk was entirely against a
landing page), leave `test_data` empty or omit it — the section drops from
the comment rather than rendering with an empty bullet.

Build the section with `postman_run.to_section(result, "Step N")`, but
override the section status to `REPRODUCED` or `NOT_REPRODUCED` based on what
the ticket said should be wrong. The default `postman_run` predicate maps
"failed call" to a section failure — for a bug reproduction, a "failed" call
that reproduces the reported bug is a REPRODUCED section, not a NOT_REPRODUCED
one. Set the status explicitly.

### Screenshot policy

For bug reproductions, capture **at every step** — not just at the outcome
— because a walk that ended in NOT_REPRODUCED must let the dev see whether
each step actually happened. `screenshots` on each section takes a list.

At the observation step, capture whichever is more informative:

- **Just the outcome** if the bug is a single stable state on one screen.
- **Before + after + regression sibling** if the bug is a change of state or
  branches on a condition. Every screenshot must show something the others do
  not; near-identical captures dilute the evidence and cost the reader
  attention.

Give each screenshot a `title` saying what it shows. Titles are what a reader
scrolls by inside the collapsed expand.

## Step 4: Report and post

Build `{ARTIFACT_ROOT}/{TICKET_ID}/repro/report.json`:

```json
{
  "verdict": "REPRODUCED",
  "env_label": "UAT",
  "environment": "https://dmbp.demo.tigersuite.io",
  "login": "qa@tigerlab.com",
  "journey": "Vehicle journey, Step 2 (Your Cover)",
  "steps_to_reproduce": [
    "Open the quotation with product 'European Extended'",
    "Change trip type to 'Standard EU'",
    "Observe the National Recovery checkbox on the Your Cover page"
  ],
  "test_data": [
    "Quotation UQE-2026-000431 — https://dmbp.demo.tigersuite.io/quotations/UQE-2026-000431",
    "Seed product config: European Extended"
  ],
  "videos": [
    {"path": "/abs/.../walk.webm",
     "title": "UAT walk-through — Standard EU trip type"}
  ],
  "remarks": "Bug also reproduces on Extended EU — regression sibling worth flagging.",
  "sections": [
    {
      "heading": "Step 1: Open the quotation",
      "status": "INFO",
      "paragraphs": ["Landed on the Your Cover page directly via deep link."],
      "screenshots": [
        {"path": "/abs/.../step1-your-cover.png",
         "title": "Your Cover initial state"}
      ]
    },
    {
      "heading": "Step 2: Change trip type to Standard EU",
      "status": "INFO",
      "screenshots": [
        {"path": "/abs/.../step2-standard-eu.png",
         "title": "Trip type dropdown set to Standard EU"}
      ]
    },
    {
      "heading": "Step 3: Observed — bug reproduces",
      "status": "REPRODUCED",
      "paragraphs": ["Bug reproduces exactly as reported."],
      "details": [
        {"status": "REPRODUCED",
         "text": "Label keeps opacity-50; computed opacity is 0.5 and cursor is not-allowed"},
        {"status": "INFO",
         "text": "Checkbox itself is checked = true and disabled = false"},
        {"status": "INFO",
         "text": "Also reproduces on Extended EU (regression sibling)"}
      ],
      "screenshots": [
        {"path": "/abs/.../step3-standard-eu-greyed.png",
         "title": "Standard EU — ticked but greyed out"},
        {"path": "/abs/.../step3-extended-eu-greyed.png",
         "title": "Extended EU — same defect"}
      ]
    }
  ],
  "notes": [
    "Steps reconstructed from PR #4211 diff (TripTypeGuard.tsx) + comment on 2026-08-15; description steps were stale.",
    "Also observed a console warning about a duplicate key — out of scope."
  ]
}
```

`verdict` is `REPRODUCED`, `NOT_REPRODUCED`, or `BLOCKED`. Only `verdict`,
`environment` and `sections` are required. `steps_to_reproduce` and
`test_data` **are the test case the dev is going to read** — always fill
`steps_to_reproduce`, and fill `test_data` whenever there is anything
worth linking.

Section-level `status` uses the same vocabulary — `REPRODUCED`,
`NOT_REPRODUCED`, `BLOCKED`, plus `WARN`, `INFO`, `NA` for annotations.
Most step sections are `INFO` (just showing you walked the step); the
observation step is `REPRODUCED` or `NOT_REPRODUCED`.

**Always set `env_label`** to the environment you reproduced against. In the
default format the headline reads `UAT reproduction: REPRODUCED`, which is
legible in a ticket feed. Omit it and it falls back to `Reproduction check:
REPRODUCED`. The I2G format renders its own headline and does not use
`env_label`.

### New / repurposed fields

- **`test_data`** *(list of strings, optional)* — what you actually used
  during the walk: deep-link URLs, quotation / policy IDs, seed data
  references, uploaded test files. Each entry is one bullet in the posted
  comment's `TEST DATA` section. Omit or leave empty and the section is
  dropped. Preferred entry shape: `"Label — URL"` for links, plain string
  for IDs / values.
- **`remarks`** *(string, optional, I2G format only)* — a single-line flag
  for anything worth calling out: unexpected behaviour, deviation from the
  ticket's stated repro, regression sibling observed, video attachment
  couldn't be decoded. **Only render `Remarks :` when you have something to
  say** — a clean walk that matches the ticket exactly should not render
  the line at all. Kept out of the default format entirely.
- **`board_format`** *(string, optional, override)* — force a specific
  format regardless of ticket prefix. Values: `"i2g"` or `"default"`.
  Almost never needed; the poster auto-detects from `--issue`. Useful when
  a copy of an I2G ticket lives on a different board and you want the same
  layout.
- **`videos`** *(list of objects, optional)* — WebM recordings of the walk.
  Each entry: `{"path": "<absolute-path>", "title": "<optional caption>"}`.
  The poster uploads each one, compresses via `ffmpeg` if it exceeds
  `--max-video-mb` (default 10), and renders inline as a media node.
  Oversized files that can't be compressed enough are dropped with a Notes
  warning naming the local path. Typically just one entry per ticket (the
  whole-walk video); more if you had to restart mid-walk.

### Removed from the posted comment

The renderer no longer emits these, even when present in `report.json`:

- `environment` / `login` / `journey` line — was the "Environment: https://…
  (as x@y) — Journey" line under the headline. Gone.
- `expected_behaviour` — was the `Expected` section. Gone.
- `observed_behaviour` — was the `Observed` section. Gone.

They remain **valid keys** in `report.json` so agents can still record them
locally for the audit trail; the poster just doesn't render them. You can
omit them altogether without losing anything on the ticket.

### Two output formats — auto-selected from the ticket prefix

The poster picks the format from `--issue`:

- **`I2G-*`** → I2go testing report format (see below).
- **anything else** → default report format.

Override with `board_format` in `report.json` if you need to force one.

#### Default format (APS-* and anything not I2G)

```
{ENV_LABEL} reproduction: {VERDICT}      ← headline with glyph

Test Steps                                ← the numbered steps you walked
  1. …
  2. …

TEST DATA                                 ← optional, bullets
  • …

▼ Step evidence expands, one per section  ← screenshots + DOM assertions

Notes (out of scope for this bug)         ← optional
```

Headline glyphs are unchanged: 🔴 REPRODUCED, ✅ NOT_REPRODUCED, ⚠️ BLOCKED.

#### I2go format (`I2G-*`)

```
I2GO-TESTING-REPORT                       ← H2, bold + underlined

TEST RESULT : PASS ✅ | FAIL ❌ | BLOCKED ⚠️
CC :                                       ← always blank; you fill in Jira
Remarks : <one line>                       ← rendered only if agent flagged something

▼ TEST STEPS & CASES                      ← outer collapsible
    TEST DATA
      • …                                 ← omitted if empty

    TEST STEPS
      1. …

    TEST RESULTS
      ▼ Detailed steps walkthrough        ← inner collapsible
          <per-step sections: screenshots + DOM assertions>
```

**Verdict mapping (I2G only):**

| `verdict` in report.json | Rendered as |
|---|---|
| `NOT_REPRODUCED` | `PASS ✅` (bug not there → test passes) |
| `REPRODUCED` | `FAIL ❌` (bug still there → test fails) |
| `BLOCKED` | `BLOCKED ⚠️` (safety net — walk had no evidence for pass or fail) |

The `NOT_REPRODUCED`-with-`REPRODUCED`-section safety refusal still applies
in both formats — a "cannot reproduce" headline over a section that observed
the bug is refused, so a `PASS ✅` on an I2G ticket is only ever posted when
no section recorded the bug.

`--confirm-blocked` is still required to post a `BLOCKED` verdict in either
format.

### Do not post a root cause

**A reproduction comment reports what was observed, not why the bug happens.**
State the symptom, the evidence, and how it was checked. Leave out the
diagnosis: the file or line at fault, the offending value, the mechanism, and
the suggested fix.

Two reasons. A tester's diagnosis is a guess made from outside the code, and
posting it anchors whoever picks up the fix on that guess — expensive when it
is wrong. Even when correct, it converts a reproduction into a code review,
which is a different conversation with different reviewers.

Good: "Selecting *Standard EU* leaves National Recovery ticked but greyed
out. Computed opacity 0.5, cursor not-allowed."

Bad: "The `opacity-50` class is applied by `TripTypeGuard.tsx:88` on
`autoSelected && !isEditable` — should be `!autoSelected && !isEditable`."

If the mechanism is worth keeping, put it in a `root_cause` field on the
section — the script reads that for nobody, it stays in `report.json` only.
Say in chat that you have a diagnosis and offer it there, where it costs
nothing.

**Post the report.** The gate has already validated Jira REST credentials, so:

```bash
python3 "${GITHUB_WORKSPACE:-.}/.claude/skills/bug-repro/scripts/bug_repro_comment.py" \
  --issue {TICKET_ID} \
  --report {ARTIFACT_ROOT}/{TICKET_ID}/repro/report.json
```

The comment renderer is a fork of `jira_test_comment.py` — same attachment /
UUID machinery, same ADF shape, but oriented around bug reproduction. It:

- Uploads each screenshot under a content-addressed name.
- Renders the top of the comment as: verdict headline → environment/login →
  "Test case used" (numbered) → Expected → Observed → per-step sections.
- Refuses `NOT_REPRODUCED` if any section is marked `REPRODUCED` — a
  "cannot reproduce" headline over an observed-bug section reads as a pass
  to anyone who does not expand it.
- Refuses `BLOCKED` without `--confirm-blocked` — a BLOCKED comment asks the
  dev to unstick something (env down, login broken, screen no longer
  exists), so a human should read the draft first.

Add `--dry-run` to print the ADF without uploading anything — worth doing
once when a report has many screenshots.

**The api-only exception:** an api-only report with no screenshots needs no
attachment upload, so if the gate warned that Jira REST credentials are
missing you may post the ADF through the Atlassian MCP `addCommentToJiraIssue`
instead. Build the same shape the script would.

If the poster exits complaining about credentials, the token has been revoked
since the gate ran — re-run `--setup-jira-rest`. The report and screenshots
are on disk, so nothing needs re-walking.

**Posting policy:**

- **REPRODUCED → auto-post.** The dev needs to know the bug is still there.
- **NOT_REPRODUCED → auto-post.** The dev needs to see the steps that walked
  clean, so they can push back if the steps were wrong or the environment was
  stale. Better to post the "cannot reproduce" comment with the exact steps
  used than to keep it in chat where it does not survive the session.
- **BLOCKED → show the draft first** (`--dry-run`) and get a go-ahead, then
  post with `--confirm-blocked`. A BLOCKED verdict is an ask for someone else
  to unstick things.
- **`--draft` → never auto-post**, including REPRODUCED and NOT_REPRODUCED.

**Do not transition the ticket's status.** This skill leaves a comment and
nothing else. If the user wants a status change, they will ask.

**Writing the report:** state the verdict plainly and lead with it. Give the
evidence, not adjectives — `disabled = false` beats "looks fine now". Keep
out-of-scope observations in `notes`, clearly marked as unrelated, so they
don't read as part of the verdict. Report the observed behaviour, not its
cause — see "Do not post a root cause" above. Never add AI or tooling
attribution to the comment.

## Artifacts

```
{ARTIFACT_ROOT}/{TICKET_ID}/repro/
├── plan.md            # extracted steps, expected/observed, journey (Step 1)
├── report.json        # structured result fed to the posting script
└── step*.png          # screenshots attached to the ticket (browser modes only)
```

`{ARTIFACT_ROOT}` is `{MAIN_REPO}/tasks` inside a git clone and
`~/.claude/jira-test` outside one — same directory `/jira-test` uses. The
gate's `artifact dirs` row prints the resolved path; read it rather than
assuming, and record it in the report.

Config file: `.claude/jira-test.yml` inside a repo, `~/.claude/jira-test/config.yml`
outside one — same file `/jira-test` uses. Keys: `browser_tool`,
`environments.<env>.url`, `auth: none` for public entry points, and
`confirmed_hosts`. Never edit by hand; the gate writes through
`--set-browser-tool` / `--set-env-url`.

No secret is among these artifacts. The Jira token, the Postman API key and
any environment login live in the OS keyring, not in any file this skill
writes. Environment credentials are keyed by `{env}@{host}`.

## Error Handling

A lookup, not a second set of instructions. Where a row disagrees with a Step
above, the Step wins.

| Situation | What you do |
|---|---|
| Gate exits 2 (`BLOCK`) | Stop. Fix the cause, re-run. |
| Gate exits 1 (`UNRESOLVED`) | Settle each row against your own tool list. Never treat it as a pass. |
| No browser tooling | Offer to install `agent-browser`, run `--install-agent-browser` on approval. Never substitute `curl`/WebFetch. |
| Install declined | Use a browser MCP if one is connected, else stop. Say which. |
| No Jira REST credentials | Blocking whenever a screenshot is involved; run `--setup-jira-rest`. |
| No way to read the ticket | Stop. Everything depends on the ticket content. |
| No repro steps in description, comments, or attachments | Stop and ask. Do not invent steps. |
| Comments contradict the description | Prefer the most recent contradiction; say so in chat and in the report's `notes`. |
| Video attachment | Read the filename, use as journey-shape context, do not try to decode. Note in the report that a video was attached and not read. |
| Not a git repository (`WARN`) | Not a failure — artifacts fall back to `~/.claude/jira-test`. Pass `--repo <path>` if the code lives elsewhere. |
| No Postman key, api/both mode | Blocking. Offer `--setup-postman` and continue the same run once stored. |
| npm missing, api mode | Blocking. Do not hand-roll HTTP. |
| Unproven or production host | Resolve before sending. Ask per host, never pass `--confirm-prod` on your own initiative. |
| Login required, no credentials | Resolve in Preflight via the local form. Never ask for a password in chat. |
| Login discovered mid-walk | Set up the credential, then restart the walk from the beginning rather than resuming into a half-filled form. |
| Walk blocked partway | `BLOCKED`, not `NOT_REPRODUCED`. Name the step and what was missing. |
| Screenshot/assertion mismatch | Redo the step. Never attach a screenshot you could not confirm. |
| Bug reproduces but differently from the ticket | `REPRODUCED`, but say plainly in `observed_behaviour` how it differed. A "reproduces with a variation" is far more useful than a false NOT_REPRODUCED. |
| Reproduction depends on data the environment does not have | `BLOCKED` with that reason. Do not fabricate data unless the ticket says how to seed it. |

Two cases need more than a row:

**Capture tooling fails mid-walk** — the screenshot command stops producing
output while `eval` still works. Report the DOM and network assertions you
have, and put the missing captures in `notes`, naming which step has no
image and why. A verdict backed by DOM facts and no screenshot is honest;
one that quietly omits both is not.

**Jira post fails** — `report.json` and the screenshots are still on disk,
so report the error and the paths and it can be retried without re-walking
anything. The poster deletes its own half-finished seed comment. If it
prints `WARNING: could not delete the unfinished seed comment`, that one is
still on the ticket holding raw `!file.png!` markup and needs deleting by
hand.

## What Comes Next

Nothing automatic. This skill is a terminal step — it reports and stops. If a
bug reproduces, the user decides whether that becomes a fix on the existing
branch, a comment for the dev, or a new ticket. If it does not reproduce, the
user decides whether to close the ticket, re-open the investigation, or push
back on the reported steps. Do not chain into `/jira-ticket` or any other
pipeline skill on your own.
