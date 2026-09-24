#!/usr/bin/env python3
"""Fetch a tigerlane card (with comments and attachments) via the REST API.

Mirrors ``scripts/fetch_ticket_pdf.sh`` for tigerlane sources. Writes:

    tmp/tickets/<CARD-KEY>.json          - card + comments as JSON
    tmp/tickets/<CARD-KEY>-attachments/  - attachment files (if any)

Env vars (all required):

    TIGERLANE_API_URL         e.g. https://lane.tigerlab.com/api/v1
    TIGERLANE_SERVICE_TOKEN   a service token from tigerlane (see README-setup)
    CARD_ID                   numeric card id (from the webhook client_payload.cardId)

Retries the initial /cards/{id}/ fetch a few times so a webhook that fires
before the card is fully committed doesn't 404 permanently.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request


def call(path: str, token: str, base: str, timeout: int = 30) -> dict | list:
    req = urllib.request.Request(
        f"{base.rstrip('/')}{path}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download(path: str, token: str, base: str, out: pathlib.Path) -> None:
    req = urllib.request.Request(
        f"{base.rstrip('/')}{path}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        out.write_bytes(resp.read())


def fetch_with_retry(path: str, token: str, base: str, attempts: int = 6) -> dict | list:
    last: Exception | None = None
    for i in range(attempts):
        try:
            return call(path, token, base)
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code != 404:
                raise
            time.sleep(2 ** i)
    raise RuntimeError(f"gave up fetching {path}: {last}")


def main() -> int:
    try:
        base = os.environ["TIGERLANE_API_URL"]
        token = os.environ["TIGERLANE_SERVICE_TOKEN"]
        card_id = os.environ["CARD_ID"]
    except KeyError as exc:
        print(f"error: missing env var {exc}", file=sys.stderr)
        return 2

    card = fetch_with_retry(f"/cards/{card_id}/", token, base)
    key = card.get("key") or f"tigerlane-{card_id}"

    out = pathlib.Path("tmp/tickets")
    out.mkdir(parents=True, exist_ok=True)

    # Comments may or may not be embedded — fetch the dedicated endpoint too and
    # merge, so the ticket-detective prompt has both shapes to read from.
    comments: list = []
    try:
        result = call(f"/cards/{card_id}/comments/", token, base)
        comments = result if isinstance(result, list) else result.get("results", [])
    except urllib.error.HTTPError as exc:
        print(f"warning: /comments endpoint returned {exc.code}, falling back to embedded", file=sys.stderr)
        comments = card.get("comments", []) or []

    bundle = {"card": card, "comments": comments, "source": "tigerlane"}
    (out / f"{key}.json").write_text(json.dumps(bundle, indent=2, default=str))
    print(f"OK: wrote tmp/tickets/{key}.json")

    for att in card.get("attachments", []) or []:
        att_id = att.get("id")
        if not att_id:
            continue
        att_dir = out / f"{key}-attachments"
        att_dir.mkdir(exist_ok=True)
        filename = att.get("filename") or f"attachment-{att_id}"
        try:
            download(f"/attachments/{att_id}/download/", token, base, att_dir / filename)
            print(f"  downloaded {filename}")
        except Exception as exc:
            print(f"  warning: attachment {att_id} failed: {exc}", file=sys.stderr)

    # Emit the key so the workflow can capture it into GITHUB_OUTPUT.
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a") as fh:
            fh.write(f"card_key={key}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
