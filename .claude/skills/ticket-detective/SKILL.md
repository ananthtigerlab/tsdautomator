---
name: ticket-detective
description: Read a TigerLab support desk ticket, re-explain it in plain ADHD-friendly language, investigate the related code, and post the full diagnosis as an internal note on the source tigerlane card. Use this skill whenever the user mentions a support ticket, a ticket number, asks "what's this ticket about", "explain this bug", "what's happening with ticket X", "break down this issue for me", "help me understand this ticket", or anything involving reading and understanding a TigerLab / tigerlane support desk ticket. Also trigger when the user pastes a bug report, error log, or support description and wants it decoded or investigated. Even short requests like "check ticket 42" or "what's TL-15 about" should trigger this skill.
---

# Ticket Detective

Turn confusing support tickets into something a human brain can actually process, dig into the code, and post the full diagnosis as an internal note on the source tigerlane card.

This skill has three phases. All three run automatically, back to back — no pausing for input. Read the ticket → explain it → investigate the code → post the internal note. One shot, done.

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

**Source-agnostic from here on.** Phase 2 (code investigation) runs the same way regardless of where the input came from. Phase 3 posts the investigation back to the source tigerlane card as an internal note. When the input was a JSON bundle (CI pipeline), the card ID is in the bundle; when invoked interactively with a tigerlane key, the card ID comes from `find_cards`/`get_card`.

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

## Phase 3 — Post Investigation as Internal Note on the Source Card (runs automatically)

After Phase 1 and Phase 2 are done, automatically post the full investigation as an **internal note** (staff-only) on the same tigerlane card. No Jira ticket is created — the diagnosis lives on the card where the customer reported it. No need to ask the user — just do it, then show them what you posted.

### Getting the card ID

The card ID is needed to post the internal note. Where it comes from depends on how the skill was invoked:

- **Invoked with a tigerlane key** (interactive): the `card_id` was already resolved by `find_cards`/`get_card` in Phase 1.
- **Invoked from the CI workflow** (JSON bundle): the card ID is in the JSON bundle at `card.id`. Also available as the `CARD_ID` env var set by the workflow.
- **Invoked with pasted text, a PDF, or an uploaded file**: there is no source card. Skip Phase 3 and tell the user: "No source tigerlane card to post to. Investigation output is above."

### Note heading format

Use a short, descriptive heading at the top of the internal note:

**`AI Investigation: CLIENT WHAT IS AFFECTED WHAT IS WRONG`**

Rules:
1. **Client name in ALL CAPS** — always start with the client name. Example: `VANBREDA`, `PURBECK`, `DUTOPIA`, `NACORA`
2. **Short and direct** — ideally 5-10 words. Remove filler like "Issue with", "There is a problem where". Describe the failure directly.
3. **Use clear failure terminology** — prefer: `NOT CREATED`, `NOT GENERATED`, `NOT REFLECTED`, `NOT UPDATED`, `NOT MATCHING`, `NOT DISPLAYED`, `MISSING`, `FAILED`, `EMPTY`, `IGNORES`

### Internal note template

Format the note in **markdown** (`body_format: "markdown"`). Use this exact structure:

```
# AI Investigation: [short heading]

---

## Ticket Breakdown

[Paste the entire Phase 1 output here: the one-paragraph re-explanation]

---

## Code Investigation

**Module:** [name of the module/feature that is affected — one or two words]

**Verdict:** [Code bug / Config/data issue / Works as designed / Feature request / Uncertain]

### What I Found
[Plain-language summary of what the code does in the area the ticket is about. 2-3 sentences.]

### Most Likely Cause
[Best guess at what's going wrong and why. Be honest about confidence level.]

### Where to Look
[List the specific files and line ranges that are relevant, most-likely-cause first.]

### Suggested Next Steps
[What should a developer do next? 2-4 concrete actions.]

### Questions That Would Help
[Specific questions whose answers would crack it open. Omit if fully diagnosed.]
```

### Posting the internal note

Do NOT wait for user confirmation. Just post it immediately.

**Interactive (tigerlane MCP available):**

Use `tigerlane:manage_comment` with:
- `action`: `"post"`
- `card_id`: the source card's numeric ID
- `body`: the markdown note above
- `body_format`: `"markdown"`
- `internal`: `true`

**CI / REST fallback (GitHub Actions, no MCP):**

Write the note content to `/tmp/investigation_note.md`, then post via REST:

```bash
curl -s -X POST "${TIGERLANE_API_URL}/cards/${CARD_ID}/comments/" \
  -H "Authorization: Bearer ${TIGERLANE_SERVICE_TOKEN}" \
  -H "Content-Type: application/json" \
  --data "$(jq -n --rawfile body /tmp/investigation_note.md \
    '{ body: $body, body_format: "markdown", internal: true }')"
```

After posting, tell the user: "Posted investigation as internal note on [CARD-KEY] — [short heading]."

---

## General principles

- If the ticket references other tickets, don't go down a rabbit hole chasing them unless the user asks. Mention they exist and move on.
- If comments on the ticket contain the resolution or more context, weave that into your explanation.
- If you genuinely can't figure out what the ticket is about, say so. "I've read this three times and I think they mean X, but honestly it could also be Y" is a perfectly good answer.
- Respect the user's ADHD: front-load the important stuff, use visual markers (emoji headers), keep paragraphs short, and never bury the point at the end of a long paragraph.
