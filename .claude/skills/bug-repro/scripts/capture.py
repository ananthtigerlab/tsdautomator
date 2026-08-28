"""Take a screenshot that is provably of the page you just asserted on.

The skill's browser discipline says to read page identity immediately before *and*
after every capture, because a deployed app can auto-advance a step, reset a
journey on a product switch, or re-render under you. A correct assertion paired
with a screenshot of a different screen is the worst artifact this skill can
produce: it looks like evidence and it is not.

That rule was prose, so nothing enforced it. This does. The screenshot is deleted
if the page moved, and the exit code says so.

Four rules collapse into one step here:

* identity is read either side of the capture and compared
* the viewport is set first, since it silently reverts to a short default after a
  browser restart and crops what you meant to show
* the output path must be absolute, because the shell's cwd resets between calls
  and a relative path lands wherever it happens to be - including inside the repo
* the identity actually seen is printed, so the report quotes what was captured
  rather than what was hoped for

Written for `agent-browser`. With another driver the same three commands exist in
a different spelling; translate them and keep the discipline, which is a property
of flaky deployed apps rather than of any one tool.

**Known limit.** This catches drift that happens *between* the two reads, which is
the window the screenshot sits in. A page changing on a slower cadence than that
window can still pass - measured: a test page mutating every 400ms passed, the
same page at 30ms was caught. So a clean result means "it did not move across the
capture", not "this page is stable". Reading the screenshot yourself before
attaching it is still required, and this does not replace it.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

# A page signature rather than one element: a single h1 is often identical across
# steps of the same journey, while the path and title move with it.
DEFAULT_IDENTITY_JS = (
    "JSON.stringify({"
    "path: location.pathname + location.search,"
    "title: document.title,"
    "h1: (document.querySelector('h1')||{}).textContent,"
    "h2: (document.querySelector('h2')||{}).textContent"
    "})"
)


def agent_browser(args, session=None, timeout=90):
    cmd = ["agent-browser"]
    if session:
        cmd += ["--session", session]
    cmd += args
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return None, "agent-browser is not installed"
    except subprocess.TimeoutExpired:
        return None, f"agent-browser timed out after {timeout}s: {' '.join(args)}"
    if out.returncode != 0:
        detail = (out.stderr or out.stdout or "").strip()[-400:]
        return None, f"agent-browser failed: {detail}"
    return (out.stdout or "").strip(), None


def _values(identity):
    """The identity's leaf values, flattened. Keys are deliberately excluded."""
    if isinstance(identity, dict):
        out = []
        for value in identity.values():
            out.extend(_values(value))
        return out
    if isinstance(identity, list):
        out = []
        for value in identity:
            out.extend(_values(value))
        return out
    return [] if identity is None or identity == "" else [identity]


def read_identity(identity_js, session):
    raw, err = agent_browser(["eval", identity_js], session=session)
    if err:
        return None, err
    # `eval` returns the expression's value as a JSON string, so it arrives
    # double-encoded; unwrap once when it is, and fall back to the raw text.
    text = (raw or "").strip()
    try:
        loaded = json.loads(text)
        if isinstance(loaded, str):
            loaded = json.loads(loaded)
        return loaded, None
    except Exception:
        return {"raw": text}, None


def main():
    ap = argparse.ArgumentParser(
        description="Screenshot with page identity asserted either side of it.")
    ap.add_argument("--out", required=True,
                    help="Absolute path for the PNG. Relative paths are refused.")
    ap.add_argument("--viewport", default="1280x1200",
                    help="WxH, set before capturing (default 1280x1200). 'skip' leaves it.")
    ap.add_argument("--identity-js", default=DEFAULT_IDENTITY_JS,
                    help="Expression returning a page signature. Defaults to path, "
                         "title and the first h1/h2.")
    ap.add_argument("--expect-contains", default="",
                    help="Refuse the capture unless the signature contains this text. Use "
                         "it to state which screen you believe you are on.")
    ap.add_argument("--session", default="",
                    help="agent-browser session name, for parallel runs")
    args = ap.parse_args()

    out = Path(args.out)
    if not out.is_absolute():
        print(f"REFUSED: --out must be absolute, got {args.out}. The shell's cwd resets "
              "between calls, so a relative path lands somewhere unpredictable.",
              file=sys.stderr)
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)

    session = args.session or None

    if args.viewport != "skip":
        try:
            width, height = args.viewport.lower().split("x")
            if int(width) <= 0 or int(height) <= 0:
                raise ValueError("viewport dimensions must be positive")
        except Exception:
            print(f"REFUSED: --viewport must look like 1280x1200, got {args.viewport}",
                  file=sys.stderr)
            return 2
        _, err = agent_browser(["set", "viewport", width, height], session=session)
        if err:
            print(f"BLOCK: {err}", file=sys.stderr)
            return 2

    before, err = read_identity(args.identity_js, session)
    if err:
        print(f"BLOCK: could not read page identity before capture: {err}", file=sys.stderr)
        return 2

    signature = json.dumps(before, sort_keys=True)
    # Match against the values only, never the serialised dict. Searching the JSON
    # dump means the key names are in scope, so `--expect-contains title` matched
    # the literal word "title" in the signature and passed on every page ever -
    # an assertion that cannot fail, in the one tool whose job is to fail.
    haystack = " | ".join(str(v) for v in _values(before)).lower()
    if args.expect_contains and args.expect_contains.lower() not in haystack:
        print(f"REFUSED: the page does not look like the one you expected.\n"
              f"  wanted to see: {args.expect_contains}\n"
              f"  page says:     {haystack or '(nothing)'}\n"
              f"  full identity: {signature}\n"
              "Nothing was captured. Walk to the right screen, or correct "
              "--expect-contains if your expectation was wrong.", file=sys.stderr)
        return 1

    _, err = agent_browser(["screenshot", str(out)], session=session)
    if err:
        print(f"BLOCK: {err}", file=sys.stderr)
        return 2

    after, err = read_identity(args.identity_js, session)
    if err:
        # The file exists but could not be verified, and "a surviving PNG was
        # verified" has to hold unconditionally or it is not worth relying on.
        # An unverified image left on disk gets attached later by someone who has
        # forgotten this happened.
        out.unlink(missing_ok=True)
        print(f"BLOCK: could not read page identity after capture, so the screenshot "
              f"could not be verified and has been deleted: {err}", file=sys.stderr)
        return 2

    if before != after:
        # The page moved while the shot was being taken, so the file does not show
        # what was asserted. Deleting it is the point: a mismatched screenshot left
        # on disk gets attached later by someone who has forgotten this happened.
        out.unlink(missing_ok=True)
        print("DISCARDED: the page changed across the capture, so the screenshot did not "
              "show what you asserted. The file has been deleted.\n"
              f"  before: {json.dumps(before, sort_keys=True)}\n"
              f"  after:  {json.dumps(after, sort_keys=True)}\n"
              "Redo the step. If it moves every time, the app is auto-advancing - report "
              "that as an observation rather than grinding at it.", file=sys.stderr)
        return 1

    size = out.stat().st_size if out.exists() else 0
    if not size:
        print(f"BLOCK: agent-browser reported success but {out} is empty or missing.",
              file=sys.stderr)
        return 2

    print(json.dumps({"ok": True, "path": str(out), "bytes": size,
                      "identity": before}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
