#!/usr/bin/env python3
"""
Create (or comment on) a Jira issue via the plain REST API, converting a
markdown description into Atlassian Document Format (ADF) along the way.

This exists because Atlassian's hosted remote MCP server, when authenticated
with a classic API token over Basic auth, only exposes a limited read-only
"Teamwork Graph" toolset in headless/CI contexts -- not full issue-creation
tools. Rather than depend on that, this script talks to the Jira REST API
directly, the same way the PDF-download script already does successfully.

Usage:
  Create an issue:
    python3 create_jira_ticket.py create \
      --project APS --issuetype Task --summary "..." \
      --description-file desc.md --labels bug,config-fix \
      --output issue_key.txt

  Add a comment to an existing issue:
    python3 create_jira_ticket.py comment \
      --issue APS-42 --body-file comment.md

Required env vars: JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN
"""
import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request


def env(name):
    val = os.environ.get(name)
    if not val:
        sys.exit(f"ERROR: missing required env var {name}")
    return val


def auth_header():
    email = env("JIRA_EMAIL")
    token = env("JIRA_API_TOKEN")
    raw = f"{email}:{token}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def api_request(method, path, payload=None):
    base = env("JIRA_BASE_URL").rstrip("/")
    url = f"{base}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", auth_header())
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            body = resp.read()
            return resp.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        sys.exit(f"ERROR: Jira API {method} {path} returned HTTP {e.code}\n{body}")


# --- Minimal markdown -> ADF converter -------------------------------------
# Supports: headings (#, ##, ###), paragraphs, bold (**x**), inline code (`x`),
# bullet lists (-, *), numbered lists (1.), fenced code blocks (```),
# and simple pipe tables (| a | b |).

def parse_inline(text):
    """Turn a line of text with **bold** and `code` into ADF text nodes."""
    nodes = []
    pos = 0
    pattern = re.compile(r"(\*\*(.+?)\*\*)|(`(.+?)`)")
    for m in pattern.finditer(text):
        if m.start() > pos:
            nodes.append({"type": "text", "text": text[pos:m.start()]})
        if m.group(1) is not None:
            nodes.append({"type": "text", "text": m.group(2), "marks": [{"type": "strong"}]})
        else:
            nodes.append({"type": "text", "text": m.group(4), "marks": [{"type": "code"}]})
        pos = m.end()
    if pos < len(text):
        nodes.append({"type": "text", "text": text[pos:]})
    if not nodes:
        nodes.append({"type": "text", "text": text})
    return nodes


def markdown_to_adf(md_text):
    lines = md_text.replace("\r\n", "\n").split("\n")
    content = []
    i = 0
    n = len(lines)

    def is_table_row(line):
        return line.strip().startswith("|") and line.strip().endswith("|")

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        if stripped.startswith("```"):
            i += 1
            code_lines = []
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1
            content.append({
                "type": "codeBlock",
                "content": [{"type": "text", "text": "\n".join(code_lines)}],
            })
            continue

        heading_match = re.match(r"^(#{1,4})\s+(.*)", stripped)
        if heading_match:
            level = min(len(heading_match.group(1)), 4)
            content.append({
                "type": "heading",
                "attrs": {"level": level},
                "content": parse_inline(heading_match.group(2)),
            })
            i += 1
            continue

        if is_table_row(stripped):
            table_lines = []
            while i < n and is_table_row(lines[i].strip()):
                table_lines.append(lines[i].strip())
                i += 1
            rows = [l for l in table_lines if not re.match(r"^\|[\s:|-]+\|$", l)]
            table_rows = []
            for r_idx, row in enumerate(rows):
                cells = [c.strip() for c in row.strip("|").split("|")]
                cell_type = "tableHeader" if r_idx == 0 else "tableCell"
                row_content = []
                for cell in cells:
                    row_content.append({
                        "type": cell_type,
                        "content": [{"type": "paragraph", "content": parse_inline(cell)}] if cell else [{"type": "paragraph", "content": []}],
                    })
                table_rows.append({"type": "tableRow", "content": row_content})
            content.append({"type": "table", "content": table_rows})
            continue

        if re.match(r"^[-*]\s+", stripped):
            items = []
            while i < n and re.match(r"^[-*]\s+", lines[i].strip()):
                item_text = re.sub(r"^[-*]\s+", "", lines[i].strip())
                items.append({
                    "type": "listItem",
                    "content": [{"type": "paragraph", "content": parse_inline(item_text)}],
                })
                i += 1
            content.append({"type": "bulletList", "content": items})
            continue

        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < n and re.match(r"^\d+\.\s+", lines[i].strip()):
                item_text = re.sub(r"^\d+\.\s+", "", lines[i].strip())
                items.append({
                    "type": "listItem",
                    "content": [{"type": "paragraph", "content": parse_inline(item_text)}],
                })
                i += 1
            content.append({"type": "orderedList", "content": items})
            continue

        para_lines = [stripped]
        i += 1
        while i < n and lines[i].strip() and not re.match(r"^(#{1,4}\s|[-*]\s|\d+\.\s|```|\|)", lines[i].strip()):
            para_lines.append(lines[i].strip())
            i += 1
        content.append({"type": "paragraph", "content": parse_inline(" ".join(para_lines))})

    if not content:
        content = [{"type": "paragraph", "content": []}]

    return {"type": "doc", "version": 1, "content": content}


def cmd_create(args):
    with open(args.description_file, encoding="utf-8") as f:
        description_md = f.read()

    fields = {
        "project": {"key": args.project},
        "issuetype": {"name": args.issuetype},
        "summary": args.summary,
        "description": markdown_to_adf(description_md),
    }
    if args.labels:
        fields["labels"] = [l.strip() for l in args.labels.split(",") if l.strip()]

    status, resp = api_request("POST", "/rest/api/3/issue", {"fields": fields})
    issue_key = resp.get("key")
    if not issue_key:
        sys.exit(f"ERROR: Jira did not return an issue key. Response: {resp}")

    print(f"Created {issue_key}")
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(issue_key)


def cmd_comment(args):
    with open(args.body_file, encoding="utf-8") as f:
        body_md = f.read()

    payload = {"body": markdown_to_adf(body_md)}
    status, resp = api_request("POST", f"/rest/api/3/issue/{args.issue}/comment", payload)
    print(f"Added comment to {args.issue}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create")
    p_create.add_argument("--project", required=True)
    p_create.add_argument("--issuetype", required=True)
    p_create.add_argument("--summary", required=True)
    p_create.add_argument("--description-file", required=True)
    p_create.add_argument("--labels", default="")
    p_create.add_argument("--output", default=None)
    p_create.set_defaults(func=cmd_create)

    p_comment = sub.add_parser("comment")
    p_comment.add_argument("--issue", required=True)
    p_comment.add_argument("--body-file", required=True)
    p_comment.set_defaults(func=cmd_comment)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
