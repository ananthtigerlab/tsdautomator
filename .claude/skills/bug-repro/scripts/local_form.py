"""A one-shot credential form served on 127.0.0.1 and opened in the user's browser.

Two flows need this: the Jira REST setup and an environment login. Both have the
same awkward requirement — a secret has to reach the tooling without passing
through the transcript, and ideally without being retyped from a password manager
by hand. A terminal prompt cannot be autofilled; a page in the user's own browser
can, because that is where the extension lives.

So the shape is: bind loopback, random single-use path, render fields carrying the
`autocomplete` attributes a password manager recognises, and hand whatever comes
back to a callback that decides whether it is acceptable.

Design points that are deliberate rather than incidental:

* **Single *successful* use.** A rejected submit re-renders the form with the
  error and keeps waiting, so a mistyped token costs one retry rather than a
  restart. Only an accepted submit ends the server.
* **Validated before stored.** The callback can reject; nothing is persisted until
  it returns ok. A credential that fails at first use is the failure mode this
  whole gate exists to move earlier.
* **Never logged, never written to disk.** `log_message` is silenced because the
  POST body holds a secret, and storage is the caller's business (the keyring).
* **Plain, and self-identifying.** It says it is a local helper and names the
  target rather than dressing itself up as that target's real login screen. A page
  imitating someone's login is a phishing page whoever wrote it, and password
  managers match on `autocomplete`, not on styling, so there is nothing to gain.
"""

import http.server
import os
import secrets
import sys
import threading
import urllib.parse


def is_ci():
    """True when running in a CI environment (no interactive stdin, no browser).

    Reads the standard `CI` env var most CI systems set, plus `GITHUB_ACTIONS`
    as a belt-and-braces check. Never write "yes" here to force CI mode
    locally — the whole point of CI mode is to refuse the interactive prompt,
    which is exactly what you need locally to actually enter a credential.
    """
    return bool(os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"))

PAGE = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
 body{{font:15px/1.5 system-ui,sans-serif;background:#f6f7f9;margin:0;
      display:flex;min-height:100vh;align-items:center;justify-content:center;color:#1a1a1a}}
 .card{{background:#fff;border:1px solid #e3e5e8;border-radius:10px;padding:24px;
        max-width:460px;width:100%;box-shadow:0 1px 3px rgba(0,0,0,.06)}}
 h1{{font-size:15px;margin:0 0 4px;letter-spacing:.01em}}
 .sub{{color:#666;font-size:13px;margin:0 0 18px}}
 .tgt{{background:#f0f2f5;border-radius:6px;padding:9px 11px;font:13px ui-monospace,monospace;
       margin:0 0 4px;word-break:break-all}}
 label{{display:block;font-size:13px;font-weight:600;margin:14px 0 5px}}
 input{{width:100%;box-sizing:border-box;padding:9px 10px;font-size:14px;
        border:1px solid #ccd0d5;border-radius:6px}}
 input:focus{{outline:2px solid #4c7ef3;outline-offset:-1px;border-color:#4c7ef3}}
 .note{{color:#666;font-size:12px;margin:4px 0 0}}
 /* Notes are authored HTML and may contain lists, so .note is a div rather than a
    p — an ol inside a p is invalid and browsers close the p early, which silently
    drops this styling from everything after it. */
 .note ol{{margin:6px 0 0;padding-left:20px;font-size:12.5px;line-height:1.7;color:#4a4a4a}}
 .note li{{margin:2px 0}}
 .note b{{color:#333}}
 button{{margin-top:20px;width:100%;padding:10px;font-size:14px;font-weight:600;
         background:#1f2937;color:#fff;border:0;border-radius:6px;cursor:pointer}}
 .err{{background:#fdeceb;border:1px solid #f5c2be;color:#8c1d16;border-radius:6px;
       padding:9px 11px;font-size:13px;margin:0 0 14px}}
 .hint{{color:#666;font-size:12px;margin-top:16px;border-top:1px solid #eceef1;padding-top:14px}}
 code{{background:#f0f2f5;padding:1px 4px;border-radius:3px;font-size:11px}}
 a{{color:#2b5fd9}}
 h2.sec{{font-size:13px;margin:26px 0 0;padding-top:16px;border-top:1px solid #eceef1;
         color:#444;letter-spacing:.02em}}
 h2.sec:first-of-type{{margin-top:18px}}
 label.cb{{display:flex;align-items:flex-start;gap:8px;font-size:13px;font-weight:600;
           margin:12px 0 0;cursor:pointer}}
 label.cb input{{width:auto;margin:2px 0 0;flex:none}}
</style>
<div class="card">
  <h1>{title}</h1>
  <p class="sub">Local page, served by your own machine. Not the site below.</p>
  {target}
  {error}
  <form method="POST" action="{path}">
    {inputs}
    <button type="submit">{button}</button>
  </form>
  <div class="hint">{hint}</div>
</div>
{script}
"""

# Progressive disclosure for fields gated behind a checkbox. Kept out of the
# format string so its braces need no escaping.
#
# Two deliberate properties. Hidden inputs are also *disabled*, and a disabled
# input is not submitted at all — so an unticked section cannot send a stale
# prefilled secret, and the server needs no rule for "value present but section
# off". And the initial state is applied on load rather than baked into the HTML,
# so with JavaScript off every field is simply visible and the form still works.
REVEAL_JS = """<script>
(function () {
  var groups = document.querySelectorAll('[data-reveal-when]');
  groups.forEach(function (group) {
    var box = document.querySelector('input[type=checkbox][name="' + group.dataset.revealWhen + '"]');
    if (!box) return;
    function sync() {
      group.hidden = !box.checked;
      group.querySelectorAll('input').forEach(function (input) {
        input.disabled = !box.checked;
      });
    }
    box.addEventListener('change', sync);
    sync();
  });
})();
</script>"""

DONE = """<!doctype html><meta charset="utf-8"><title>Done</title>
<style>body{{font:15px/1.6 system-ui,sans-serif;padding:48px;color:#1a1a1a;max-width:620px}}
 .ok{{color:#136c34;font-weight:600}} code{{background:#f0f2f5;padding:1px 4px;border-radius:3px}}</style>
<p class="ok">Done.</p>
<p>{detail}</p>
<p style="color:#666">You can close this tab and go back to the terminal.</p>
"""


def field(name, label, type="text", autocomplete="off", value="", note="",
          required=True, section="", reveal_when=""):
    """One input. `required=False` leaves enforcement to the on_submit callback,
    which is what a conditionally-required field needs (a key that only matters
    when its section's checkbox is ticked). `section` groups fields under a
    heading; fields sharing a section string stay together in order.
    `reveal_when` names a checkbox field: this input is hidden and disabled until
    that box is ticked, so an unticked section submits nothing at all."""
    return {"name": name, "label": label, "type": type,
            "autocomplete": autocomplete, "value": value, "note": note,
            "required": required, "section": section, "reveal_when": reveal_when}


def _render(title, target, fields, path, button, hint, error=""):
    inputs = []
    section = None
    for f in fields:
        if f.get("section") and f["section"] != section:
            section = f["section"]
            inputs.append(f'<h2 class="sec">{section}</h2>')
        if f["type"] == "checkbox":
            # An unticked checkbox POSTs nothing at all, so "" means off and the
            # value round-trips as the checked attribute rather than as a value.
            checked = " checked" if f["value"] else ""
            inputs.append(
                f'<label class="cb" for="{f["name"]}">'
                f'<input id="{f["name"]}" name="{f["name"]}" type="checkbox"{checked}>'
                f'<span>{f["label"]}</span></label>'
                + (f'<div class="note">{f["note"]}</div>' if f["note"] else ""))
            continue
        block = (
            f'<label for="{f["name"]}">{f["label"]}</label>'
            f'<input id="{f["name"]}" name="{f["name"]}" type="{f["type"]}" '
            f'autocomplete="{f["autocomplete"]}" value="{esc(f["value"])}">'
            + (f'<div class="note">{f["note"]}</div>' if f["note"] else ""))
        if f.get("reveal_when"):
            block = (f'<div class="rv" data-reveal-when="{f["reveal_when"]}">'
                     f'{block}</div>')
        inputs.append(block)
    gated = any(f.get("reveal_when") for f in fields)
    return PAGE.format(
        title=title, target=target, path=path, button=button, hint=hint,
        inputs="\n    ".join(inputs),
        script=REVEAL_JS if gated else "",
        error=f'<p class="err">{esc(error)}</p>' if error else "")


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def serve(title, target, fields, on_submit, button="Save", hint="",
          timeout=180, no_open=False, opener=None):
    """Serve the form until on_submit accepts a submission, or timeout.

    on_submit(values: dict) -> (ok: bool, detail: str)
    Returns True when a submission was accepted, False on timeout.

    In CI (see is_ci()) this refuses to run entirely: there is no browser to
    open, no keyboard to type into, and hanging on stdin would deadlock the
    workflow until the runner timed out. Prints the exact missing credential
    to stderr and exits non-zero so the run fails loudly with a debuggable
    message rather than silently waiting.
    """
    if is_ci():
        field_names = ", ".join(f["name"] for f in fields)
        sys.stderr.write(
            f"\nERROR: {title} needs interactive input ({field_names}), "
            f"but this is a CI environment (CI or GITHUB_ACTIONS is set).\n"
            f"Target: {target}\n"
            "Set the corresponding secret in the workflow's env block.\n"
            "For Nacora env logins: NACORA_UAT_USER/PASS, NACORA_HOTFIX_USER/PASS.\n"
            "For Jira REST: JIRA_API_TOKEN + JIRA_EMAIL + JIRA_BASE_URL "
            "(or JIRA_LOGIN + JIRA_SERVER).\n"
            "See .claude/skills/bug-repro/SKILL.md 'GitHub Actions mode' for the full list.\n"
        )
        sys.exit(2)

    token = secrets.token_hex(8)
    path = f"/{token}"
    state = {"ok": False}
    done = threading.Event()
    required = [f["name"] for f in fields]

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass  # the POST body holds a secret; never write it to a log

        def _send(self, body, code=200):
            blob = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(blob)

        def do_GET(self):
            if self.path != path:
                self._send("<h1>404</h1>", 404)
                return
            self._send(_render(title, target, fields, path, button, hint))

        def do_POST(self):
            if self.path != path:
                self._send("<h1>404</h1>", 404)
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            values = {k: (raw.get(k) or [""])[0].strip() for k in required}

            missing = [f["label"] for f in fields
                       if f.get("required", True) and not values[f["name"]]]
            if missing:
                self._send(_render(title, target, fields, path, button, hint,
                                   error=f"Required: {', '.join(missing)}"))
                return

            ok, detail = on_submit(values)
            if not ok:
                # Keep serving: a mistyped secret should cost a retry, not a restart.
                keep = [dict(f, value=values[f["name"]] if f["type"] != "password" else "")
                        for f in fields]
                self._send(_render(title, target, keep, path, button, hint, error=detail))
                return

            self._send(DONE.format(detail=esc(detail)))
            state["ok"] = True
            done.set()

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    url = f"http://127.0.0.1:{server.server_port}{path}"

    def loop():
        # The main thread closes the socket when the form is done or times out, so
        # a handle_request() already in flight raises on a closed fd. Swallowing it
        # here keeps a shutdown from printing a thread traceback over the result
        # the caller is trying to read.
        while not done.is_set():
            try:
                server.handle_request()
            except Exception:
                return

    threading.Thread(target=loop, daemon=True).start()

    print(f"  form:    {url}")
    print(f"  single use, expires in {timeout}s")
    opened = False if no_open else (opener(url) if opener else False)
    print("  " + ("opened in your browser."
                  if opened else
                  "open that URL in your browser (where your password manager runs)."))
    print("\n  Waiting for the form...")

    done.wait(timeout)
    try:
        server.server_close()
    except Exception:
        pass
    return state["ok"]
