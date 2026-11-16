---
name: ticket-detective
description: Read a TigerLab support desk ticket, re-explain it in plain ADHD-friendly language, investigate the related code, and then auto-create a well-formatted ticket on the APS project board with the full diagnosis. Use this skill whenever the user mentions a support ticket, a ticket number, asks "what's this ticket about", "explain this bug", "what's happening with ticket X", "break down this issue for me", "help me understand this ticket", or anything involving reading and understanding a TigerLab / tigerlane support desk ticket. Also trigger when the user pastes a bug report, error log, or support description and wants it decoded or investigated. Even short requests like "check ticket 42" or "what's TL-15 about" should trigger this skill.
---

# Ticket Detective

Turn confusing support tickets into something a human brain can actually process, dig into the code, and then auto-create a proper ticket on the APS project board with everything filled in.

This skill has three phases. All three run automatically, back to back — no pausing for input. Read the ticket → explain it → investigate the code → create the APS ticket. One shot, done.

---

## Phase 1 — Read & Re-explain the Ticket

The goal: take a support ticket and re-explain it in **one short paragraph** so the user instantly gets it.

### How to get the ticket

The skill accepts input from **any of these sources** — pick the branch that matches what the user (or the workflow) gave you. All branches converge on the same Phase 2 / Phase 3 output.

1. **Tigerlane card ID / key** — use the `tigerlane` MCP tools: `tigerlane:find_cards` (or `find_tickets` on a desk) to locate, then `tigerlane:get_card { card_id }` to read the full card **including all comments, checklists, attachment metadata and recent history in one call**. Use `tigerlane:get_card_images` when you actually need to see pasted screenshots or diagrams (attachments are listed by name only in `get_card`). The comments matter — that is where the real story lives.
2. **Jira ticket key** (e.g. `TSD-1234`, `APS-42`) — use the Atlassian MCP (`Atlassian:getJiraIssue`) or the `jira` CLI. Read description + all comments.
3. **Pasted text** — use it directly.
4. **File path** to a **PDF** — the Jira TSD pipeline writes the submitted-form PDF to `tmp/tickets/<KEY>.pdf`. Read the PDF with the Read tool.
5. **File path** to a **JSON bundle** (`.json`) — the tigerlane pipeline writes the fetched card to `tmp/tickets/<CARD-KEY>.json`. Shape:
   ```
   { "source": "tigerlane",
     "card":     { "id", "key", "title", "description_html"|"description",
                    "priority", "ticket_type", "labels", "attachments", ... },
     "comments": [ { "id", "author", "body_html"|"body", "internal",
                     "created_at", ... }, ... ] }
   ```
   Read the JSON with `Bash` + `jq` or the Read tool. Walk `comments` in chronological order. If any attachments were downloaded, they will be under `tmp/tickets/<CARD-KEY>-attachments/`.
6. **Uploaded file** (screenshot, PDF, doc) — read from `/mnt/user-data/uploads/`.
7. **Vague ask** ("check my tickets", "what's open") — pick the source the user obviously means (tigerlane if they've been using tigerlane, Jira otherwise), list with `tigerlane:find_cards` / `Atlassian:searchJiraIssuesUsingJql`, then ask which one.

**Source-agnostic from here on.** Phase 2 (code investigation) and Phase 3 (create an APS Jira ticket) run the same way regardless of where the input came from. When the source is tigerlane, include the source card key + URL as a "Source (tigerlane)" line at the top of the APS description so the diagnosis stays linked back to where the customer reported it.

### How to re-explain it

Write **one paragraph, max 4-5 sentences**. That's it. No headers, no emoji, no bullet points, no sections.

Consolidate everything — who reported it, what they were doing, what went wrong, which environment, how urgent it feels, and what's still unclear — into one flowing paragraph that reads like a colleague giving you the 30-second version at your desk.

If the ticket is simple, two sentences is fine. If it's confusing or contradictory, say so plainly: "This ticket is a bit messy but I think they mean..."

Never invent details. If something is ambiguous, say it's ambiguous in the same paragraph.

### Tone

Write like a smart colleague explaining it to you over coffee. No formal report voice. No structure for structure's sake. Just tell the user what this ticket is about.

---

## Phase 2 — Investigate the Code (runs automatically)

Right after Phase 1, jump straight into the code investigation. Don't ask the user if they want this — they do. The whole point is: read ticket → explain it → dig into the code → deliver the diagnosis, all in one shot.

### Investigation rules

- **Read only.** Never create, edit, or delete files. Use `view`, `bash_tool` (for grep/ripgrep/find), and `tool_search` to explore.
- **Start broad, go narrow.** First understand the repo structure, then find the relevant area, then zoom into the suspect code.
- **Follow the symptom.** The ticket describes a symptom. Search for the keywords, error messages, feature names, API endpoints, or UI labels mentioned in the ticket.
- **Check for scoping.** Many codebases behave differently per tenant, environment, feature flag, or config. If this one does, identify which scope the ticket is about.

### What to search for

- Error messages or log strings from the ticket (grep for exact text)
- Function/class/module names related to the feature
- API routes or endpoint paths mentioned
- Database table or column names if relevant
- Config files, environment variables, feature flags
- Recent git changes in the area (`git log --oneline -20 -- <path>`)

### Output the diagnosis

After investigating, write up your findings using this structure:

**🔍 What I Found** — Plain-language summary of what the code does in the area the ticket is about. 2-3 sentences.

**🎯 Most Likely Cause** — Your best guess at what's going wrong and why. Be honest about confidence level.

**📂 Where to Look** — List the specific files and line ranges that are relevant, most-likely-cause first. One line per file explaining why it matters.

**🏷️ Verdict:**
- **Code bug** — genuine defect in the logic
- **Config/data issue** — code is fine, something is misconfigured or data is wrong
- **Works as designed** — the behavior is intentional, the reporter misunderstands
- **Feature request** — they're asking for something new, not reporting a break
- **Uncertain** — not enough info to call it; say what's missing

**🔧 Suggested Next Steps** — What should a developer do next? Be specific: "add logging at line X to confirm Y", "check the value of Z in the config for tenant A", "reproduce with these exact steps". Keep it to 2-4 concrete actions.

**❓ Questions That Would Help** — If you can't fully diagnose it, list the specific questions whose answers would crack it open.

---

## Phase 3 — Create a Jira Ticket on the APS Project (runs automatically)

After Phase 1 and Phase 2 are done, automatically create a well-formatted Jira ticket on the **APS** project (Ananth Personal Space). No need to ask the user — just do it, then show them what you created.

### Jira connection details

- **cloudId**: `4c012607-aec9-4c27-a9d5-06a3e491d30e`
- **projectKey**: `APS`
- **Tool**: `Atlassian:createJiraIssue`
- **contentFormat**: `markdown` (use markdown for the description — much easier to write than ADF)

### Issue type and labels

The APS project only has Task, Epic, and Subtask. So always create a **Task**, and use labels to classify:

- If the **verdict is "code bug"** → `issueTypeName: "Task"`, label: `bug`
- If the original ticket is a **question or general enquiry** → `issueTypeName: "Task"`, label: `enquiry`
- If it's a **feature request or change request** → `issueTypeName: "Task"`, label: `change-request`
- If it's a **config/data issue** → `issueTypeName: "Task"`, label: `config-fix`

Set labels via `additional_fields`: `{"labels": ["bug"]}` (or whichever label applies).

### Summary (title) format — Bug Tickets

Write the title using this formula:
**CLIENT + WHAT IS AFFECTED + WHAT IS WRONG + WHEN/CONDITION (if needed)**

Rules:
1. **Client name in ALL CAPS** — always start with the client name. Example: `VANBREDA`, `PURBECK`, `DUTOPIA`, `NACORA`
2. **Short and direct** — ideally 5-10 words. Remove filler like "Issue with", "There is a problem where", "System has a bug where", "Unable to". Describe the failure directly.
3. **Describe the actual problem, not the investigation** — focus on what is broken from the user's perspective. No debugging findings, assumptions, or technical implementation details in the title unless necessary to identify the bug.
4. **Use clear failure terminology** — prefer: `NOT CREATED`, `NOT GENERATED`, `NOT REFLECTED`, `NOT UPDATED`, `NOT MATCHING`, `NOT RESPECTED`, `NOT DISPLAYED`, `MISSING`, `FAILED`, `EMPTY`, `IGNORES`, `RETURNS INCORRECT`, `REVERTS TO`
5. **Include the trigger when it makes the bug clearer** — e.g. `after MTA`, `after reseller change`, `during renewal`, `after payment`, `during export`
6. **If there are multiple symptoms, title the root/primary failure** — don't cram everything in. Document secondary symptoms in Current Behaviour.
7. **Do not automatically use technical terms** — only when essential to identify the defect.
8. **Do not describe the expected behaviour as the title** — describe the failure.

Good examples:
- `VANBREDA Transaction Details empty after MTA`
- `VANBREDA Legal Representative Address not updated after MTA`
- `PURBECK Renewal Invoice not generated after MTA`
- `DUTOPIA Login page loads indefinitely`
- `NACORA Shipment Export does not respect active table filters`
- `VANBREDA Payment Log freezes page`
- `PURBECK Broker Commission not regenerated after reseller change`

The title should allow someone to understand what is broken without reading the description, while remaining short enough to scan quickly in Jira.

### Summary (title) format — Enquiry and Change Request Tickets

- Enquiries: `[ENQ] CLIENT Short description of the question`
- Change requests: `[CR] CLIENT Short description of what's requested`

### Description template

Write the description in **markdown** format (`contentFormat: "markdown"`). Use this exact structure. Use "TBC" for anything you genuinely don't know — never skip a section.

**CRITICAL SEPARATION RULE:** Keep these sections strictly separate:
- Current Behaviour = **FACT** (what is wrong)
- Background / Context = **CONTEXT** (what do I need to know about the situation)
- Expected Behaviour = **REQUIREMENT** (what should happen)
- Debugging = **INVESTIGATION** (what we discovered about why it happens)

Never mix code findings, root causes, or technical explanations into Current Behaviour, Background / Context, or Expected Behaviour. Those belong ONLY in Debugging.

```
**Environment:** [keep this empty]
**Module:** [name of the module/feature that is affected found from Phase 2 — generally one or two words, no code references]

## Background / Context
- [Explain in bullet points the relevant circumstances so the reader understands the situation. Keep it short. Answer: "Is there anything I need to know before understanding this bug?" Do NOT put investigation findings or suspected root causes here.]

Formula: This issue was observed [when/where/under what circumstances]. [Relevant context or previous change, if known].

## Current Behaviour
- [Describe in bullet points only what is happening now and what is wrong. Write only the observed problem. Do NOT explain why it happens or what should happen. Do not reference any code here — this section is solely describing the alleged issue.]

Formula: When [action/condition], the system [actual result].
Example: When a user logs in via SSO, only the user's first name is displayed. The last name is not shown.

## Steps to Reproduce
Give the exact steps that were mentioned in the ticket data. If the ticket does not provide steps, analyse the issue fully and figure out the reproduction steps yourself. Make sure the steps are generalised. Mark each step with its source in brackets.
1. [Step 1] (from ticket) or (assumption)
2. [Step 2] (from ticket) or (assumption)
3. [Step 3] (from ticket) or (assumption)

## Expected Behaviour
- [State in bullet points what the system should do instead. Write the desired result clearly and objectively. Do not reference any code here — this section is solely describing the expected outcome.]

Formula: The system should [expected result].
Example: The user's full name, including both first name and last name, should be displayed after SSO login.

## Test Cases
- **UAT:** [keep this empty]
- **HOTFIX:** [keep this empty]
- **PROD:** [mention the exact data that was affected — since the ticket is always raised on production, state the specific data here. If no specific data was mentioned in the ticket, state: "No specific data was mentioned in the ticket."]

## Debugging
1. **Investigation & Findings:**
[Paste the entire Phase 2 output here]
```

### For question/enquiry tickets

When the original ticket is a question (not a bug), adapt the template:

- **Current Behaviour** becomes: "User asked: [their question, written clearly]"
- **Expected Behaviour** becomes: "Answer provided: [your clear, well-formatted answer to their question]"
- **Steps to Reproduce** becomes: "How to verify the answer" or steps the user can follow
- **Debugging** section still gets filled with your investigation findings, because the question might reveal a gap in docs or UX

### Creating the ticket

Do NOT wait for user confirmation. Just create it immediately.

1. Use `Atlassian:createJiraIssue` with:
   - `cloudId`: `4c012607-aec9-4c27-a9d5-06a3e491d30e`
   - `projectKey`: `APS`
   - `issueTypeName`: `Task`
   - `summary`: the title in the format above
   - `description`: the markdown template filled in
   - `contentFormat`: `markdown`
   - `additional_fields`: `{"labels": ["bug"]}` (or the relevant label)

2. After creation, grab the issue key from the response (e.g. `APS-42`).

### Add a comment with the raw Phase 1 & Phase 2 output

Immediately after creating the ticket, use `Atlassian:addCommentToJiraIssue` to post a comment on the same issue. This comment is the raw reference material — everything you produced in Phase 1 and Phase 2, dumped into the ticket so anyone reading it later has full context.

Use `contentFormat: "markdown"` and format the comment like this:

```
# 🔍 AI Investigation Report

---

## Phase 1 — Ticket Breakdown

[Paste the entire Phase 1 output here: the one-liner, the story, the actual problem, the classification, and the unclear bits]

---

## Phase 2 — Code Investigation

[Paste the entire Phase 2 output here: what you found, most likely cause, where to look, verdict, suggested next steps, and any remaining questions]
```

Use `Atlassian:addCommentToJiraIssue` with:
- `cloudId`: `4c012607-aec9-4c27-a9d5-06a3e491d30e`
- `issueIdOrKey`: the issue key from step 1 (e.g. `APS-42`)
- `commentBody`: the markdown comment above
- `contentFormat`: `markdown`

After both the ticket and comment are created, tell the user: "Created APS ticket: [issue key] — [title], with full investigation notes in the comments."

---

## Phase 4 — Post to Tigerlane as Internal Notes (runs automatically)

After Phase 3 (APS ticket creation), post the **same content** as **two internal notes** (staff-only) on the source tigerlane card. This mirrors what was created on the APS Jira ticket — same output, just posted to tigerlane as well so support staff can read it without leaving the card.

- **Note 1 — Bug Ticket Content**: the same structured write-up as the APS Jira ticket description (Background, Current Behaviour, Steps to Reproduce, Expected Behaviour, Test Cases, Debugging) — converted to HTML.
- **Note 2 — AI Investigation Report**: the same investigation report as the APS Jira comment — converted to HTML.

### Getting the card ID

- **Invoked with a tigerlane key** (interactive): the `card_id` was already resolved by `find_cards`/`get_card` in Phase 1.
- **Invoked from the CI workflow** (JSON bundle): the card ID is in the JSON bundle at `card.id`. Also available as the `TIGERLANE_CARD_ID` env var set by the workflow.
- **Invoked with pasted text, a PDF, or an uploaded file**: there is no source card. Skip Phase 4 — the APS ticket from Phase 3 is sufficient.

### HTML rules for both notes

Tigerlane stores comments as TipTap HTML. Raw markdown posted via the REST API
is stored verbatim and renders as plain text. Use only tags from tigerlane's
allow-list: `h1, h2, h3, p, strong, em, u, s, a, ul, ol, li, code, pre,
blockquote, table, thead, tbody, tr, td, th, details, summary, hr, img, br,
span, mark, div`. Tags outside this list are stripped at render time. `h4`–`h6`
are clamped to `h3`.

### Note 1 — Bug Ticket Content (HTML version of the APS description)

This is the **same content** as the APS Jira ticket description from Phase 3,
converted from markdown to HTML. Same sections: Background/Context, Current
Behaviour, Steps to Reproduce, Expected Behaviour, Test Cases, Debugging.

Write to `/tmp/ticket_content.html`. Use this HTML structure:

```html
<h1>🎫 Bug Ticket: [CARD-KEY] — [title]</h1>
<p><strong>Priority:</strong> [priority] | <strong>Type:</strong> [type] | <strong>Labels:</strong> [labels or "none"]</p>
<p><strong>Reporter:</strong> [author] | <strong>Created:</strong> [date]</p>
<hr>
<h2>Background / Context</h2>
<ul>
<li>[context bullet — same as APS description]</li>
</ul>
<h2>Current Behaviour</h2>
<ul>
<li>[observed problem — same as APS description]</li>
</ul>
<h2>Steps to Reproduce</h2>
<ol>
<li>[step] (from ticket)</li>
<li>[step] (from ticket)</li>
</ol>
<h2>Expected Behaviour</h2>
<ul>
<li>[expected outcome — same as APS description]</li>
</ul>
<h2>Test Cases</h2>
<table><tr><th>Environment</th><th>Data</th></tr>
<tr><td>UAT</td><td></td></tr>
<tr><td>HOTFIX</td><td></td></tr>
<tr><td>PROD</td><td>[affected data from ticket]</td></tr></table>
<h2>Debugging</h2>
<p><strong>Investigation &amp; Findings:</strong></p>
<p>[Same Phase 2 investigation output as the APS description's Debugging section]</p>
```

### Note 2 — AI Investigation Report (HTML version of the APS comment)

This is the **same content** as the APS Jira comment from Phase 3, converted
from markdown to HTML. Write to `/tmp/investigation_note.html`.

#### Note 2 heading format

**`AI Investigation: CLIENT WHAT IS AFFECTED WHAT IS WRONG`**

Rules:
1. **Client name in ALL CAPS** — always start with the client name. Example: `VANBREDA`, `PURBECK`, `DUTOPIA`, `NACORA`
2. **Short and direct** — ideally 5-10 words. Remove filler like "Issue with", "There is a problem where". Describe the failure directly.
3. **Use clear failure terminology** — prefer: `NOT CREATED`, `NOT GENERATED`, `NOT REFLECTED`, `NOT UPDATED`, `NOT MATCHING`, `NOT DISPLAYED`, `MISSING`, `FAILED`, `EMPTY`, `IGNORES`

#### Note 2 HTML structure (modelled on the APS-79 golden-rule output):

```html
<h1>🔍 AI Investigation Report</h1>
<hr>
<h2>Phase 1 — Ticket Breakdown</h2>
<p>[Full plain-language re-explanation of the ticket. Who reported it, what
product / shipment / entity is affected, what exactly went wrong, what the
reporter expects, and any follow-up comments that add context. 4-6 sentences —
be specific with names, IDs and environments.]</p>
<p>[If screenshots or attachments were provided, describe what they show in a
second paragraph.]</p>
<hr>
<h2>Phase 2 — Code Investigation</h2>
<p><strong>🔍 What I Found</strong> — [Detailed code walkthrough. Name the
entry-point function and file:line. Walk the call chain that leads to the
observed behaviour. Explain thresholds, flags, or vendor calls the code makes.
3-5 sentences with specific file paths and line numbers.]</p>
<p>[If there is a secondary mechanism (whitelist, cache, fallback), explain it
in a follow-up paragraph.]</p>
<p><strong>🎯 Most Likely Cause</strong> — [Best guess at what is going wrong
and why. Be explicit about confidence. Reference the code path or data that
supports the hypothesis. 2-3 sentences.]</p>
<p><strong>📂 Where to Look:</strong></p>
<ul>
<li><code>file/path.py:LINE-LINE</code> — what this code does and why it matters</li>
<li><code>another/file.py:LINE-LINE</code> — what this code does and why it matters</li>
<li>[at least 4-5 file references — be thorough]</li>
</ul>
<p><strong>🏷️ Verdict:</strong> [Code bug / Config/data issue / Works as designed / Feature request / Uncertain] — [one sentence explaining the verdict.]</p>
<p><strong>🔧 Suggested Next Steps:</strong></p>
<ol>
<li>[Concrete, actionable step with specifics — name the file, admin panel, or command.]</li>
<li>[Next step]</li>
<li>[Next step]</li>
<li>[Next step — aim for 3-5 steps]</li>
</ol>
<p><strong>❓ Questions That Would Help:</strong></p>
<ul>
<li>[Specific question that would narrow down the diagnosis]</li>
<li>[Another question — aim for 2-3]</li>
</ul>
```

**Content quality bar** — APS-79 is the golden rule. Match its depth:
- Ticket Breakdown must name the reporter, the affected entity (shipment, policy, etc.), the environment, and the exact symptom.
- Code Investigation must trace the full call chain with 4-5 specific `file:line` references.
- Suggested Next Steps must be concrete (name the admin panel, the Redis key, the specific file to edit).
- Do NOT produce sparse 1-2 sentence sections. Each section should be substantive.

### Posting both notes

Do NOT wait for user confirmation. Post Note 1 first, then Note 2, immediately.

**Interactive (tigerlane MCP available):**

Post each note with `tigerlane:manage_comment`:
- `action`: `"post"`
- `card_id`: the source card's numeric ID
- `body`: the HTML note
- `body_format`: `"html"`
- `internal`: `true`

**CI / REST fallback (GitHub Actions, no MCP):**

Write both notes to files, then post via REST (Note 1 first, then Note 2). The
REST API stores `body` as-is (it does NOT process `body_format`), so the body
must already be valid HTML:

```bash
curl -s -X POST "${TIGERLANE_API_URL}/cards/${TIGERLANE_CARD_ID}/comments/" \
  -H "Authorization: Bearer ${TIGERLANE_SERVICE_TOKEN}" \
  -H "Content-Type: application/json" \
  --data "$(jq -n --rawfile body /tmp/ticket_content.html \
    '{ body: $body, internal: true }')"
curl -s -X POST "${TIGERLANE_API_URL}/cards/${TIGERLANE_CARD_ID}/comments/" \
  -H "Authorization: Bearer ${TIGERLANE_SERVICE_TOKEN}" \
  -H "Content-Type: application/json" \
  --data "$(jq -n --rawfile body /tmp/investigation_note.html \
    '{ body: $body, internal: true }')"
```

After posting, tell the user: "Posted bug ticket + investigation as internal notes on [CARD-KEY]."

---

## General principles

- If the ticket references other tickets, don't go down a rabbit hole chasing them unless the user asks. Mention they exist and move on.
- If comments on the ticket contain the resolution or more context, weave that into your explanation.
- If you genuinely can't figure out what the ticket is about, say so. "I've read this three times and I think they mean X, but honestly it could also be Y" is a perfectly good answer.
- Respect the user's ADHD: front-load the important stuff, use visual markers (emoji headers), keep paragraphs short, and never bury the point at the end of a long paragraph.
