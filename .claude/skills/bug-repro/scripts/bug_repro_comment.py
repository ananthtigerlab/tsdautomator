#!/usr/bin/env python3
"""Post a dev-facing bug-reproduction result to a Jira Cloud ticket.

This is the /bug-repro companion to /jira-test's jira_test_comment.py. Same
attachment/UUID machinery, same ADF shape, but the reporting is oriented around
"did the bug still happen when we walked the steps to reproduce" rather than
"did each acceptance criterion pass".

Written for a dev audience: the top of the comment is the exact test case that
was walked (the numbered steps + the concrete data used), followed by per-step
observation with screenshots, then the verdict — plus an alternative I2go board
layout auto-selected when --issue starts with I2G-.

Two-phase post for the same reason as jira_test_comment.py: upload each
screenshot as a real attachment, let Jira's v2 wiki markup mint the media UUIDs,
then PUT the real ADF over the seed. Discards the seed if anything goes wrong so
a failed run does not leave `!file.png!` litter on the ticket.

Usage:
    bug_repro_comment.py --issue TS-78 --report report.json [--dry-run]

Report JSON shape:

    {
      "verdict": "REPRODUCED",                # REPRODUCED | NOT_REPRODUCED | BLOCKED
      "env_label": "UAT",                     # optional; default-format headline only
      "environment": "https://uat.example.com",   # kept for audit; not rendered
      "login": "qa@example.com",              # kept for audit; not rendered
      "journey": "Vehicle -> Step 2 (Your Cover)",   # kept for audit; not rendered
      "steps_to_reproduce": [                 # numbered "Test Steps" in the comment
        "Open the quotation with product 'European Extended'",
        "Change trip type to 'Standard EU'",
        "Observe the National Recovery checkbox"
      ],
      "test_data": [                          # bullets under "TEST DATA"
        "Quotation UQE-2026-000431 - https://.../quotations/UQE-2026-000431",
        "Product: European Extended"
      ],
      "remarks": "Bug also reproduces on Extended EU.",   # I2go format only; rendered
                                                          # as `Remarks : ...` when set
      "board_format": "i2g",                  # optional override: "i2g" | "default"
      "sections": [                           # per-step evidence
        {
          "heading": "Step 1: Open the quotation",
          "status": "INFO",
          "paragraphs": ["Landed on the Your Cover page directly via deep link."],
          "screenshots": [
            {"path": "/abs/step1-landing.png", "title": "Your Cover initial state"}
          ]
        },
        {
          "heading": "Step 3: Observed",
          "status": "REPRODUCED",
          "paragraphs": ["Bug reproduces exactly as described."],
          "details": [
            {"status": "REPRODUCED",
             "text": "opacity=0.5 and cursor=not-allowed on the label"},
            {"status": "INFO", "text": "input.checked=true, input.disabled=false"}
          ],
          "screenshots": [
            {"path": "/abs/step3-greyed.png", "title": "Ticked but greyed out"}
          ]
        }
      ],
      "notes": ["Also reproduces on Extended EU (regression sibling)."]
    }

Only `verdict`, `environment` and `sections` are required. `steps_to_reproduce`
and `test_data` are the load-bearing dev-facing fields - always fill the steps,
and fill `test_data` whenever anything concrete was used during the walk.
`expected_behaviour` / `observed_behaviour` remain valid input keys for the
audit trail; they are no longer rendered in the posted comment.

Format selection: --issue starting with I2G- renders the I2go testing report
layout; anything else renders the default layout. Set `board_format` in the
report JSON to force one either way.

Auth: see jira_auth.resolve() — same as jira_test_comment.py. JIRA_API_TOKEN or
the OS keyring for the token, plus login/server from ~/.config/.jira/.config.yml
(override with JIRA_LOGIN / JIRA_SERVER).
"""

import argparse
import base64
import hashlib
import json
import mimetypes
import shutil
import struct
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jira_auth  # noqa: E402  (sibling module, resolved from this file's dir)
import postman_run  # noqa: E402  (for call_failed - one definition, not two)


# --- Verdict / status vocabulary -------------------------------------------

# The three verdicts a bug-repro run can end on. REPRODUCED is the "bug is still
# there" outcome — the finding the dev needs to know about. NOT_REPRODUCED means
# the walk finished cleanly and the bug did not appear, which is a real result
# even though it can also mean the repro steps were wrong; the dev reads the
# comment and pushes back if needed. BLOCKED means the walk could not be
# completed at all (env down, login broken, step references a screen that no
# longer exists).
VERDICTS = ("REPRODUCED", "NOT_REPRODUCED", "BLOCKED")

# Section-level statuses. REPRODUCED / NOT_REPRODUCED are the load-bearing two;
# the rest are the same annotation vocabulary jira_test uses so mixed sections
# stay legible (INFO for a measurement, NA for a step deliberately skipped).
SECTION_STATUSES = ("REPRODUCED", "NOT_REPRODUCED", "BLOCKED", "WARN", "INFO", "NA")

# Status glyphs. The whole point is a reader scanning the comment on a phone can
# see whether the bug still reproduces without opening a single expand, so these
# lead every section title and every detail bullet.
EMOJI = {
    "REPRODUCED": "🔴",       # large red circle — the bug is still there
    "NOT_REPRODUCED": "✅",   # white heavy check mark — cannot reproduce
    "BLOCKED": "⚠️",           # warning sign — walk could not finish
    "WARN": "⚠️",
    "INFO": "ℹ️",              # information source — a measurement, not a verdict
    "NA": "➖",                 # heavy minus sign — deliberately not tested
}


def status_emoji(status):
    """Glyph for a status token. Unknown or missing status renders no glyph."""
    if not status:
        return ""
    return EMOJI.get(str(status).strip().upper(), "")


def label(status, text):
    """Prefix text with its status glyph, when there is one."""
    glyph = status_emoji(status)
    return f"{glyph} {text}" if glyph else text


# --- Jira REST plumbing -----------------------------------------------------

def load_auth():
    """Resolve credentials the same way the preflight gate does.

    Sharing jira_auth matters: if the gate passed on a keyring token and this
    script only looked at the environment, the post would fail after the walk
    had already been done — exactly the late failure the gate exists to prevent.
    """
    creds = jira_auth.resolve()

    if creds.installation and creds.installation.lower() != "cloud":
        sys.exit(
            f"{creds.cfg} reports installation: {creds.installation}. This script "
            "supports Jira Cloud only (it needs /rest/api/3 and ADF).\n"
            "On Server/Data Center, post with /rest/api/2 wiki markup instead — "
            "`!screenshot.png!` renders inline there natively, no ADF needed."
        )
    if creds.auth_type and creds.auth_type.lower() not in ("basic", ""):
        sys.exit(
            f"{creds.cfg} reports auth_type: {creds.auth_type}. This script "
            "authenticates with HTTP Basic (email + API token), which is the Jira "
            "Cloud scheme.\n"
            "Bearer/PAT auth implies Server/Data Center — see the note above."
        )

    if not creds.complete:
        setup = Path(__file__).resolve().parent / "jira_test_preflight.py"
        sys.exit(
            f"Missing Jira REST credentials: {', '.join(creds.missing)}.\n"
            "Run the guided setup — it resolves the server/login pair, validates the "
            "token and stores it in the OS keyring:\n"
            f"    python3 {setup} --setup-jira-rest"
        )
    return creds.server, creds.login, creds.token


def headers(login, token, extra=None):
    auth = base64.b64encode(f"{login}:{token}".encode()).decode()
    h = {"Authorization": f"Basic {auth}", "Accept": "application/json"}
    if extra:
        h.update(extra)
    return h


def request(url, hdrs, method="GET", data=None):
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        sys.exit(f"{method} {url} -> HTTP {e.code}: {e.read().decode()[:500]}")


def request_json(url, hdrs, method="GET", data=None) -> Any:
    """request() for endpoints that must return a body."""
    res = request(url, hdrs, method, data)
    if res is None:
        sys.exit(f"{method} {url} returned an empty body; expected JSON.")
    return res


def png_size(path):
    """Read PNG/JPEG dimensions so the ADF media node renders at true aspect ratio."""
    with open(path, "rb") as f:
        head = f.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", head[16:24])
        f.seek(0)
        if head[:2] == b"\xff\xd8":
            f.seek(2)
            while True:
                b = f.read(1)
                while b and b != b"\xff":
                    b = f.read(1)
                marker = f.read(1)
                if not marker:
                    break
                if 0xC0 <= marker[0] <= 0xCF and marker[0] not in (0xC4, 0xC8, 0xCC):
                    f.read(3)
                    h, w = struct.unpack(">HH", f.read(4))
                    return w, h
                seglen = struct.unpack(">H", f.read(2))[0]
                f.seek(seglen - 2, 1)
    return None, None


def discard_comment(server, hdrs, issue, comment_id):
    """Best-effort delete of the phase-1 seed comment."""
    req = urllib.request.Request(
        f"{server}/rest/api/3/issue/{issue}/comment/{comment_id}",
        headers=hdrs, method="DELETE")
    try:
        urllib.request.urlopen(req, timeout=30)
        print(f"Cleaned up the unfinished seed comment {comment_id} on {issue}.",
              file=sys.stderr)
    except Exception as exc:
        print(f"WARNING: could not delete the unfinished seed comment {comment_id} "
              f"on {issue} ({exc}). It holds raw wiki markup — delete it by hand.",
              file=sys.stderr)


def existing_attachments(server, hdrs, issue):
    res = request_json(f"{server}/rest/api/3/issue/{issue}?fields=attachment", hdrs)
    return {a["filename"] for a in (res.get("fields", {}).get("attachment") or [])}


def stored_name(path):
    """Content-addressed attachment name for a local screenshot."""
    path = Path(path)
    if not path.is_file():
        sys.exit(f"Screenshot not found: {path}")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:8]
    return f"{path.stem}-{digest}{path.suffix}"


def upload(server, hdrs, issue, path, already):
    """Upload one attachment (screenshot or video) under its content-addressed name.

    Screenshot and video use the same endpoint and the same content-addressed
    naming; mimetypes.guess_type() handles the MIME per extension (image/png,
    video/webm, ...). The only wrinkle is Jira's default 10 MB attachment cap,
    which prepare_video() handles before we ever get here.
    """
    path = Path(path)
    stored = stored_name(path)
    if stored in already:
        return stored
    blob = path.read_bytes()

    boundary = uuid.uuid4().hex
    ctype = mimetypes.guess_type(stored)[0] or "application/octet-stream"
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{stored}"\r\n'.encode(),
        f"Content-Type: {ctype}\r\n\r\n".encode(),
        blob,
        f"\r\n--{boundary}--\r\n".encode(),
    ])
    h = dict(hdrs)
    h["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    h["X-Atlassian-Token"] = "no-check"
    res = request_json(f"{server}/rest/api/3/issue/{issue}/attachments", h, "POST", body)
    already.add(res[0]["filename"])
    return res[0]["filename"]


# --- Video preparation -----------------------------------------------------

def _mb(n_bytes):
    return n_bytes / (1024 * 1024)


def prepare_video(path, limit_mb):
    """Return an uploadable video path, compressing with ffmpeg if oversize.

    Returns a dict:
        {"path": <path_to_upload>,   # original or compressed sibling
         "note": <str or None>,      # message to append to notes if dropped
         "dropped": <bool>,          # True → skip upload, warn instead
         "compressed": <bool>}       # True → we re-encoded

    Strategy:
      - Under limit: pass through.
      - Over limit + ffmpeg missing: drop, warn (user has no way to shrink).
      - Over limit + ffmpeg present: transcode to VP9 ~1 Mbps, 1280 wide, no
        audio. If compressed file also over limit, drop. If under, use it.

    We refuse to send a file we KNOW will 400 at Jira's edge — the upload
    endpoint 500s instead of 413ing cleanly on some Cloud sites, so silently
    trying and failing wastes an attempt on every video.
    """
    src = Path(path)
    if not src.is_file():
        return {"path": str(src), "note": f"Video missing on disk: {src}",
                "dropped": True, "compressed": False}

    limit_bytes = int(limit_mb * 1024 * 1024)
    size = src.stat().st_size
    if size <= limit_bytes:
        return {"path": str(src), "note": None, "dropped": False, "compressed": False}

    if not shutil.which("ffmpeg"):
        return {"path": str(src),
                "note": (f"Video walkthrough {_mb(size):.1f} MB exceeded the "
                         f"{limit_mb} MB attachment cap and ffmpeg is not "
                         f"installed to re-encode it. Saved locally at {src}."),
                "dropped": True, "compressed": False}

    # VP9 with a moderate CRF + max bitrate cap. Scale to 1280 wide keeping
    # aspect ratio (agent-browser records at whatever the viewport is; 1280
    # matches the default we set in Step 2). Drop audio: agent-browser's
    # recorder is silent anyway, but explicit is safer than assumed.
    compressed = src.with_suffix(".compressed.webm")
    try:
        subprocess.run([
            "ffmpeg", "-y",
            "-loglevel", "error",
            "-i", str(src),
            "-c:v", "libvpx-vp9",
            "-b:v", "1000k",
            "-maxrate", "1200k",
            "-bufsize", "2000k",
            "-crf", "35",
            "-vf", "scale='min(1280,iw)':-2",
            "-an",
            "-deadline", "good",
            "-cpu-used", "4",
            str(compressed),
        ], check=True, capture_output=True)
    except subprocess.CalledProcessError as exc:
        return {"path": str(src),
                "note": (f"Video walkthrough {_mb(size):.1f} MB exceeded the "
                         f"{limit_mb} MB cap and ffmpeg re-encode failed "
                         f"({exc.stderr.decode(errors='replace')[:200].strip()}). "
                         f"Saved locally at {src}."),
                "dropped": True, "compressed": False}

    csize = compressed.stat().st_size
    if csize > limit_bytes:
        return {"path": str(compressed),
                "note": (f"Video walkthrough {_mb(size):.1f} MB compressed to "
                         f"{_mb(csize):.1f} MB, still over the {limit_mb} MB "
                         f"attachment cap. Saved locally at {compressed}."),
                "dropped": True, "compressed": True}

    return {"path": str(compressed),
            "note": (f"Video walkthrough compressed from {_mb(size):.1f} MB to "
                     f"{_mb(csize):.1f} MB to fit the {limit_mb} MB attachment "
                     f"cap."),
            "dropped": False, "compressed": True}


def report_videos(report):
    """report['videos'] normalised to a list of {'path': ..., 'title': ...}."""
    raw = report.get("videos")
    if not raw:
        return []
    if isinstance(raw, dict):
        raw = [raw]
    out = []
    for v in raw:
        if isinstance(v, str):
            out.append({"path": v})
        elif isinstance(v, dict) and v.get("path"):
            out.append(dict(v))
    return out


# --- ADF builders -----------------------------------------------------------

def txt(s, marks=None):
    n = {"type": "text", "text": s}
    if marks:
        n["marks"] = marks
    return n


def para(*nodes):
    return {"type": "paragraph", "content": list(nodes)}


def strong(s):
    return para(txt(s, [{"type": "strong"}]))


def numbered(items):
    """Ordered list — used for the 'Test case used' step block."""
    return {"type": "orderedList",
            "content": [{"type": "listItem", "content": [para(txt(str(i)))]}
                        for i in items or []]}


def normalise_items(items, inherit=None):
    """Accept either plain strings or {"status": ..., "text": ...} objects."""
    out = []
    for item in items or []:
        if isinstance(item, dict):
            out.append((item.get("status", inherit), item.get("text", "")))
        else:
            out.append((inherit, str(item)))
    return out


def bullets(items, inherit=None):
    listed = normalise_items(items, inherit)
    return {"type": "bulletList",
            "content": [{"type": "listItem", "content": [para(txt(label(st, tx)))]}
                        for st, tx in listed]}


def media_single(media_id, w, h):
    media_attrs = {"type": "file", "id": media_id, "collection": ""}
    if w and h:
        media_attrs["width"] = w
        media_attrs["height"] = h
    return {"type": "mediaSingle", "attrs": {"layout": "center", "width": 100},
            "content": [{"type": "media", "attrs": media_attrs}]}


def media_video(media_id):
    """Media node for a video attachment.

    Jira Cloud renders any media node with a video/* MIME as an inline player.
    We deliberately omit width/height so the player picks its own aspect ratio
    from the file — video dimensions from a WebM header are non-trivial to
    read from stdlib and get overridden by Jira anyway.
    """
    return {"type": "mediaSingle", "attrs": {"layout": "center", "width": 100},
            "content": [{"type": "media",
                         "attrs": {"type": "file", "id": media_id,
                                   "collection": ""}}]}


def video_nodes(videos, uuid_for):
    """ADF nodes for the video walkthrough block.

    Returns an ordered list. Empty when no video was attached (dropped
    entries fall through to a Notes warning instead — see main()).
    """
    nodes = []
    for vid in videos or []:
        name = vid.get("_stored_name")
        mid = uuid_for.get(name) if name else None
        if not mid:
            continue
        if vid.get("title"):
            nodes.append(para(txt(vid["title"], [{"type": "em"}])))
        nodes.append(media_video(mid))
    return nodes


def expand(title, content):
    return {"type": "expand", "attrs": {"title": title}, "content": content}


def code_block(text, language="json"):
    return {"type": "codeBlock", "attrs": {"language": language},
            "content": [txt(str(text))]}


BODY_EXCERPT_LIMIT = 900


def call_nodes(calls):
    """Render request/response evidence for one section."""
    nodes = []
    for call in calls or []:
        assertions = call.get("assertions") or []
        status = call.get("status")
        failed = postman_run.call_failed(call)
        shown_status = f"{status} {call.get('status_text') or ''}".strip() if status else "no response"
        timing = f", {call['time_ms']}ms" if call.get("time_ms") else ""
        line = (f"{call.get('method', 'GET')} {call.get('url', '')} "
                f"-> {shown_status}{timing}")
        # A failed call in a bug-repro comment is worth calling out as REPRODUCED
        # (the API misbehaves — the bug appears on the wire) so the section
        # glyph and this line agree. A passing call is INFO, not "everything is
        # fine": the reader draws the conclusion from the whole section, not one
        # HTTP call.
        nodes.append(para(txt(label("REPRODUCED" if failed else "INFO", line))))

        if call.get("error"):
            nodes.append(para(txt(f"transport error: {call['error']}", [{"type": "em"}])))

        if assertions:
            nodes.append(bullets(
                [{"status": "REPRODUCED" if a.get("failed") else "INFO",
                  "text": a.get("name") or ""} for a in assertions]))

        excerpt = call.get("body_excerpt") or ""
        if excerpt:
            trimmed = excerpt[:BODY_EXCERPT_LIMIT]
            if len(excerpt) > BODY_EXCERPT_LIMIT:
                trimmed += "\n... truncated"
            nodes.append(code_block(trimmed))
    return nodes


def node_text(node):
    """Concatenated text of a node's subtree."""
    if isinstance(node, dict):
        if node.get("type") == "text":
            return node.get("text", "")
        return "".join(node_text(v) for v in node.values() if isinstance(v, (dict, list)))
    if isinstance(node, list):
        return "".join(node_text(v) for v in node)
    return ""


def walk_media(node, out):
    if isinstance(node, dict):
        if node.get("type") == "media":
            out.append(node.get("attrs", {}).get("id"))
        for v in node.values():
            walk_media(v, out)
    elif isinstance(node, list):
        for v in node:
            walk_media(v, out)


def map_uuids(adf_body, expected_names):
    """Pair each stored filename with its media UUID, verified by an adjacent marker."""
    pairs, pending = [], None
    for node in adf_body.get("content", []):
        ids = []
        walk_media(node, ids)
        if ids:
            for mid in ids:
                pairs.append((pending, mid))
            pending = None
        else:
            text = node_text(node).strip()
            if text:
                pending = text

    if len(pairs) != len(expected_names):
        sys.exit(f"Expected {len(expected_names)} screenshots in the seed comment, "
                 f"found {len(pairs)}. Aborting rather than guess the mapping.")

    uuid_for = {}
    for (marker, mid), name in zip(pairs, expected_names):
        if marker != name:
            sys.exit(f"Screenshot mapping check failed: expected marker {name!r} "
                     f"before its image, found {marker!r}. Aborting rather than "
                     "attach a screenshot to the wrong section.")
        uuid_for[name] = mid
    return uuid_for


def section_shots(sec):
    """A section's screenshots, in render order."""
    listed = sec.get("screenshots")
    if listed:
        if isinstance(listed, dict):
            return [listed]
        return [s for s in listed if s]
    single = sec.get("screenshot")
    return [single] if single else []


def section_status(sec):
    """A section's own verdict. Explicit `status` wins; else sniff the heading."""
    if sec.get("status"):
        return str(sec["status"]).strip().upper()
    heading = (sec.get("heading") or "").upper()
    # Match longest tokens first so "NOT_REPRODUCED" wins over "REPRODUCED".
    for token in ("NOT_REPRODUCED", "REPRODUCED", "BLOCKED"):
        if token in heading:
            return token
    return ""


def test_data_bullets(entries):
    """Render a `test_data` list as a bulleted list. Auto-linkifies URLs.

    Each entry is either a plain string, a `"Label — URL"` string (the dash
    can be `-`, `—`, `:`, or `|`), or a `{"label": ..., "url": ...}` dict.
    URLs are rendered as clickable links; everything else stays as text.
    """
    items = []
    for entry in entries or []:
        if isinstance(entry, dict):
            label_txt = entry.get("label") or ""
            url = entry.get("url") or ""
            if url and label_txt:
                nodes = [txt(f"{label_txt} — "),
                         txt(url, [{"type": "link", "attrs": {"href": url}}])]
            elif url:
                nodes = [txt(url, [{"type": "link", "attrs": {"href": url}}])]
            else:
                nodes = [txt(label_txt)]
        else:
            s = str(entry).strip()
            if not s:
                continue
            # Split "Label — URL" / "Label - URL" / "Label: URL" / "Label | URL"
            # only when the URL half is a plausible URL. Keeps plain strings
            # like "Product: European Extended" whole.
            split = None
            for sep in (" — ", " - ", ": ", " | "):
                if sep in s:
                    lhs, rhs = s.split(sep, 1)
                    if rhs.strip().startswith(("http://", "https://")):
                        split = (lhs.strip(), rhs.strip())
                        break
            if split:
                lhs, url = split
                nodes = [txt(f"{lhs} — "),
                         txt(url, [{"type": "link", "attrs": {"href": url}}])]
            elif s.startswith(("http://", "https://")):
                nodes = [txt(s, [{"type": "link", "attrs": {"href": s}}])]
            else:
                nodes = [txt(s)]
        items.append({"type": "listItem", "content": [{"type": "paragraph",
                                                        "content": nodes}]})
    if not items:
        return None
    return {"type": "bulletList", "content": items}


def step_evidence_nodes(sec, uuid_for):
    """Inner-expand content for one section: details, calls, screenshots.

    Shared between the default and I2go renderers so both formats present
    step evidence identically.
    """
    status = section_status(sec)
    inner = []
    detail = sec.get("details") or sec.get("bullets")
    if detail:
        inner.append(bullets(detail, inherit=status))

    inner.extend(call_nodes(sec.get("calls")))

    for shot in section_shots(sec):
        name = shot["_stored_name"]
        mid = uuid_for.get(name)
        if mid:
            if shot.get("title"):
                inner.append(para(txt(shot["title"], [{"type": "em"}])))
            inner.append(media_single(mid, *shot.get("_size", (None, None))))
        elif shot.get("_unattached"):
            inner.append(para(
                txt(f"{shot.get('title', name)} — not attached (no Jira REST "
                    f"credentials); saved locally at {shot['path']}",
                    [{"type": "em"}])))
    return inner


def build_doc(report, uuid_for):
    """Render the report as ADF in the default (APS / other) format.

    Layout, top to bottom:
      1. Verdict headline (with glyph)
      2. "Test Steps" — the numbered steps we walked
      3. "TEST DATA" — bullets of what was actually used (optional)
      4. Per-step sections with details and screenshots
      5. Any out-of-scope observations under "Notes"

    Environment/login/journey, Expected, and Observed used to render here
    and no longer do — kept as valid input fields but stripped from output.
    """
    verdict = report["verdict"].upper()
    env_label = str(report.get("env_label") or "").strip()
    # Wording is picked so a dev skimming the ticket feed sees the outcome
    # immediately: "UAT reproduction: REPRODUCED" reads as "yes, still broken".
    head = (f"{env_label} reproduction: {verdict}" if env_label
            else f"Reproduction check: {verdict}")
    content = [
        strong(label(verdict, head)),
    ]

    # --- Test Steps ------------------------------------------------------
    # The dev-facing bit: exactly what we did, so they can retrace it.
    if report.get("steps_to_reproduce"):
        content.append(strong("Test Steps"))
        content.append(numbered(report["steps_to_reproduce"]))

    # --- Test data -------------------------------------------------------
    td = test_data_bullets(report.get("test_data"))
    if td is not None:
        content.append(strong("TEST DATA"))
        content.append(td)

    # --- Video walkthrough ----------------------------------------------
    # Placed after Test Steps + TEST DATA so a dev reading top-down gets the
    # context (what we walked, what we used) before the visual — the video
    # is what those steps look like in motion.
    video_block = video_nodes(report.get("_videos"), uuid_for)
    if video_block:
        content.append(strong("Video walkthrough"))
        content.extend(video_block)

    # --- Per-step evidence ----------------------------------------------
    for sec in report["sections"]:
        status = section_status(sec)

        if sec.get("heading"):
            content.append(strong(label(status, sec["heading"])))

        for p in sec.get("paragraphs", []):
            content.append(para(txt(p)))

        inner = step_evidence_nodes(sec, uuid_for)
        if inner:
            content.append(expand(sec.get("expand_title", "Step evidence"), inner))

    notes = list(report.get("notes") or [])
    notes.extend(report.get("_video_warnings") or [])
    if notes:
        content.append(strong("Notes (out of scope for this bug)"))
        for n in notes:
            content.append(para(txt(n)))
    return {"type": "doc", "version": 1, "content": content}


# --- I2go testing report format --------------------------------------------

# Verdict → I2go headline. NOT_REPRODUCED means the bug did not happen when we
# walked the ticket's steps, so from a QA perspective the test *passed*.
# REPRODUCED means the bug is still there, so the test *failed*. BLOCKED is
# preserved as its own label because a walk that could not finish has no
# evidence for either PASS or FAIL — the mockup only listed PASS/FAIL but a
# silent fallback to either of those would misrepresent an inconclusive run.
I2GO_HEAD = {
    "NOT_REPRODUCED": "PASS ✅",
    "REPRODUCED": "FAIL ❌",
    "BLOCKED": "BLOCKED ⚠️",
}


def underlined_heading(text_):
    """Render 'I2GO-TESTING-REPORT' as a bold + underlined H2.

    ADF doesn't support marks on `heading` node text in every Jira Cloud
    renderer, so we use a heading level 2 that carries the underline+strong
    marks directly on its text run — the combination Jira renders reliably.
    """
    return {"type": "heading", "attrs": {"level": 2},
            "content": [txt(text_, [{"type": "underline"}, {"type": "strong"}])]}


def build_i2go_doc(report, uuid_for):
    """Render the report as ADF in the I2go testing report format.

    Layout matches the mockup:

        I2GO-TESTING-REPORT        (H2, underlined + bold)

        TEST RESULT : PASS ✅ | FAIL ❌ | BLOCKED ⚠️
        CC :                        (always blank; user fills in Jira)
        Remarks : <one line>        (only rendered when report.remarks present)

        ▼ TEST STEPS & CASES        (outer expand)
            TEST DATA
              • ...

            TEST STEPS
              1. ...

            TEST RESULTS
              ▼ Detailed steps walkthrough   (inner expand)
                  <per-step evidence>
    """
    verdict = report["verdict"].upper()
    result = I2GO_HEAD.get(verdict, verdict)

    content = [
        underlined_heading("I2GO-TESTING-REPORT"),
        para(txt("TEST RESULT : ", [{"type": "strong"}]), txt(result)),
        para(txt("CC :", [{"type": "strong"}])),
    ]

    remarks = str(report.get("remarks") or "").strip()
    if remarks:
        content.append(para(txt("Remarks : ", [{"type": "strong"}]), txt(remarks)))

    # --- Outer expand: TEST STEPS & CASES --------------------------------
    outer = []

    td = test_data_bullets(report.get("test_data"))
    if td is not None:
        outer.append(strong("TEST DATA"))
        outer.append(td)

    if report.get("steps_to_reproduce"):
        outer.append(strong("TEST STEPS"))
        outer.append(numbered(report["steps_to_reproduce"]))

    # --- Inner expand: Detailed steps walkthrough ------------------------
    # Video (whole-walk WebM) sits at the top of the inner expand so a dev
    # opening "Detailed steps walkthrough" sees the motion first and the
    # frozen per-step frames second. All per-step evidence (screenshots,
    # DOM assertions, API call bullets) nests inside the "TEST RESULTS"
    # heading, one heading level down.
    walkthrough = []
    walkthrough.extend(video_nodes(report.get("_videos"), uuid_for))
    for sec in report["sections"]:
        status = section_status(sec)
        if sec.get("heading"):
            walkthrough.append(strong(label(status, sec["heading"])))
        for p in sec.get("paragraphs", []):
            walkthrough.append(para(txt(p)))
        walkthrough.extend(step_evidence_nodes(sec, uuid_for))

    if walkthrough:
        outer.append(strong("TEST RESULTS"))
        outer.append(expand("Detailed steps walkthrough", walkthrough))

    content.append(expand("TEST STEPS & CASES", outer))

    notes = list(report.get("notes") or [])
    notes.extend(report.get("_video_warnings") or [])
    if notes:
        content.append(strong("Notes (out of scope for this bug)"))
        for n in notes:
            content.append(para(txt(n)))
    return {"type": "doc", "version": 1, "content": content}


def pick_renderer(report, issue):
    """Choose default vs I2go format.

    `report.board_format` wins when set ("i2g" | "default"). Otherwise auto-
    detect from the Jira issue key's prefix: `I2G-` → i2go, everything else
    → default. Matching is case-insensitive to survive lowercased ticket IDs.
    """
    override = str(report.get("board_format") or "").strip().lower()
    if override == "i2g":
        return build_i2go_doc
    if override == "default":
        return build_doc

    key = (issue or "").upper()
    if key.startswith("I2G-"):
        return build_i2go_doc
    return build_doc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--issue", required=True)
    ap.add_argument("--report", required=True, help="Path to report JSON")
    ap.add_argument("--dry-run", action="store_true",
                    help="Upload nothing, print the ADF that would be posted")
    ap.add_argument("--no-attachments", action="store_true",
                    help="Render the ADF with each screenshot replaced by a line naming "
                         "its local path, and print it without uploading anything. For "
                         "PREVIEWING a report, not for posting one - a comment whose "
                         "screenshots are paths on your own machine is not evidence. "
                         "Requires --preview so it cannot be reached for by accident.")
    ap.add_argument("--preview", action="store_true",
                    help="Acknowledge that this run is a preview, not a post. Required "
                         "alongside --no-attachments.")
    ap.add_argument("--confirm-blocked", action="store_true",
                    help="Required to post a BLOCKED verdict. A BLOCKED post asks the "
                         "dev to unstick something (env down, login broken, missing "
                         "screen), so a human should read it first.")
    ap.add_argument("--max-video-mb", type=float, default=10.0,
                    help="Max size (MB) for video attachments before ffmpeg re-encodes. "
                         "Matches Jira Cloud's default 10 MB attachment cap. Raise this "
                         "if your Jira admin has bumped the site-wide limit "
                         "(e.g. --max-video-mb 100 for a 100 MB ceiling).")
    args = ap.parse_args()

    report = json.loads(Path(args.report).read_text())
    for key in ("verdict", "environment", "sections"):
        if key not in report:
            sys.exit(f"report is missing required key: {key}")

    verdict = str(report["verdict"]).strip().upper()
    if verdict not in VERDICTS:
        sys.exit(f"REFUSED: verdict is {verdict!r}. Expected one of {VERDICTS}. "
                 "REPRODUCED = bug still happens, NOT_REPRODUCED = walk finished "
                 "cleanly and bug did not appear, BLOCKED = could not complete the "
                 "walk.")

    # The verdict is authored by hand while section statuses come from evidence,
    # so the headline can contradict the body. Guard: a NOT_REPRODUCED verdict
    # cannot sit over a section that observed the bug — that reads to a
    # ticket-feed skimmer as "the fix works" while the details say otherwise.
    reproduced_sections = [sec.get("heading") or "(untitled)"
                           for sec in report["sections"]
                           if section_status(sec) == "REPRODUCED"]
    if verdict == "NOT_REPRODUCED" and reproduced_sections:
        sys.exit("REFUSED: the verdict is NOT_REPRODUCED but these sections observed "
                 "the bug: " + "; ".join(reproduced_sections) +
                 ".\nA 'cannot reproduce' headline over a section that recorded the "
                 "bug reads as a pass to everyone who does not expand it. Either "
                 "flip the verdict to REPRODUCED, or correct the section statuses.")

    if args.no_attachments and not args.preview:
        sys.exit("REFUSED: --no-attachments renders screenshots as local file paths, "
                 "which is a preview and not evidence. Add --preview if that is what "
                 "you want. It is not a way around missing Jira REST credentials - "
                 "run jira_test_preflight.py --setup-jira-rest instead.")

    # Post policy per the user's choice at fork time: REPRODUCED and
    # NOT_REPRODUCED both auto-post — the dev wants to see a "cannot reproduce"
    # comment too. BLOCKED still needs a human eyeball because it is an ask,
    # not a report.
    posting = not (args.dry_run or args.no_attachments)
    if posting and verdict == "BLOCKED" and not args.confirm_blocked:
        sys.exit("REFUSED: verdict is BLOCKED. A BLOCKED comment asks the dev to "
                 "unstick something (env down, login broken, a step referencing a "
                 "screen that no longer exists), so a human should read the draft "
                 "first. Show it with --dry-run, get the user's go-ahead, then re-run "
                 "with --confirm-blocked.")

    shots = [shot for sec in report["sections"] for shot in section_shots(sec)]
    videos = report_videos(report)

    # Pick the format once; every downstream branch (preview, dry-run, real
    # post) has to render through the same builder so the JSON dumps and the
    # posted ADF are guaranteed to match.
    renderer = pick_renderer(report, args.issue)

    # Videos are attached to the report via two private keys the renderers
    # read: report["_videos"] holds the entries that actually got uploaded
    # (each carries a `_stored_name` matching an attachment filename), and
    # report["_video_warnings"] holds one-line notes for entries that were
    # dropped (too large after compression, ffmpeg missing, ...). The keys
    # are underscore-prefixed to signal they are wire-format, not part of
    # the user-facing report.json schema.

    if args.no_attachments:
        for shot in shots:
            shot["_stored_name"] = Path(shot["path"]).name
            shot["_unattached"] = True
        for vid in videos:
            vid["_stored_name"] = Path(vid["path"]).name
        report["_videos"] = videos
        report["_video_warnings"] = ["Videos not attached (preview mode); "
                                     f"saved locally at {v['path']}" for v in videos]
        print(json.dumps(renderer(report, {}), indent=2))
        return

    server, login, token = load_auth()
    hdrs = headers(login, token)
    json_hdrs = headers(login, token, {"Content-Type": "application/json"})

    for shot in shots:
        shot["_size"] = png_size(shot["path"])

    # Video preparation runs before dry-run so the printed ADF reflects the
    # true post-compression state — otherwise a dry-run would falsely show a
    # video that would in fact be dropped at post time.
    prepared_videos, video_warnings = [], []
    for vid in videos:
        info = prepare_video(vid["path"], args.max_video_mb)
        if info["note"] and (info["dropped"] or info["compressed"]):
            video_warnings.append(info["note"])
        if info["dropped"]:
            continue
        vid = dict(vid)
        vid["path"] = info["path"]
        prepared_videos.append(vid)
    report["_video_warnings"] = video_warnings

    if args.dry_run:
        for shot in shots:
            shot["_stored_name"] = stored_name(shot["path"])
        for vid in prepared_videos:
            vid["_stored_name"] = stored_name(vid["path"])
        report["_videos"] = prepared_videos
        fake_shots = {s["_stored_name"]: "dry-run-uuid" for s in shots}
        fake_videos = {v["_stored_name"]: "dry-run-uuid" for v in prepared_videos}
        print(json.dumps(renderer(report, {**fake_shots, **fake_videos}), indent=2))
        return

    already = existing_attachments(server, hdrs, args.issue)
    for shot in shots:
        shot["_stored_name"] = upload(server, hdrs, args.issue, shot["path"], already)
    for vid in prepared_videos:
        vid["_stored_name"] = upload(server, hdrs, args.issue, vid["path"], already)
    report["_videos"] = prepared_videos

    # Seed body markers: one text marker per attachment followed by its wiki
    # media directive. Screenshots first, then videos. Jira's v2 wiki
    # renderer mints a media UUID for each `!filename!` line — image or
    # video — and map_uuids() pairs them by preceding text.
    seed_names = ([s["_stored_name"] for s in shots]
                  + [v["_stored_name"] for v in prepared_videos])
    names = list(dict.fromkeys(seed_names))
    if names:
        body = "\n\n".join(f"{n}\n!{n}!" for n in names)
    else:
        body = "posting reproduction result..."

    seed = request_json(f"{server}/rest/api/2/issue/{args.issue}/comment", json_hdrs,
                        "POST", json.dumps({"body": body}).encode())
    comment_id = seed["id"]

    try:
        if names:
            adf = request_json(
                f"{server}/rest/api/3/issue/{args.issue}/comment/{comment_id}", hdrs)
            uuid_for = map_uuids(adf["body"], names)
        else:
            uuid_for = {}

        doc = renderer(report, uuid_for)
        request(f"{server}/rest/api/3/issue/{args.issue}/comment/{comment_id}", json_hdrs,
                "PUT", json.dumps({"body": doc}).encode())
    except BaseException:
        discard_comment(server, hdrs, args.issue, comment_id)
        raise

    browse = f"{server}/browse/{args.issue}"
    video_note = ""
    if prepared_videos:
        video_note = f", {len(prepared_videos)} video(s)"
    if video_warnings:
        video_note += f", {len(video_warnings)} video warning(s)"
    print(f"Posted {verdict} to {args.issue} "
          f"({len(shots)} collapsible screenshot(s){video_note}) -> "
          f"{browse}?focusedCommentId={comment_id}")


if __name__ == "__main__":
    main()
