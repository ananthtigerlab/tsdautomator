"""Environment login credentials for /jira-test.

Some deployed environments put the journey behind a login. This module gets a
username and password for one, stores it in the OS keyring, and hands it back on
later runs so the question is asked once per environment rather than once per run.

Three ways in, in the order the skill should try them:

1. **Already stored.** A keyring entry for this env+host. Nothing to ask.
2. **Bitwarden CLI**, if the user happens to have `bw` installed and unlocked.
   Entirely optional — its absence is never a blocker and never worth a
   recommendation. Candidates are listed for the user to pick from; passwords are
   only read once they have chosen.
3. **A local single-use form.** The fallback, and the reason this module exists
   in this shape: a terminal prompt cannot be autofilled, so the form is served
   on 127.0.0.1 and opened in the user's *own* browser, where their password
   manager extension is available. They autofill, submit, and a one-shot handler
   stores the result in the keyring.

The form is deliberately plain and self-identifying. It never imitates the target
site's branding: a page that looks like someone's real login screen is a phishing
page regardless of who wrote it, and this one only needs to be recognisable to a
password manager, which reads `autocomplete` attributes rather than styling.

Nothing here writes a secret to disk. The keyring is the only store, and the
local server logs nothing.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jira_auth  # noqa: E402  (sibling module, resolved from this file's dir)
import keyring_store  # noqa: E402
import local_form  # noqa: E402

CRED_SERVICE = "jira-test-env-credential"

# Nacora backoffice logins for GitHub Actions. Each env has its own account
# because UAT and HOTFIX are provisioned independently. Read from the
# workflow's env block: the workflow file exports NACORA_UAT_USER, etc.
# from the four repo secrets. Absence is fine locally — falls through to the
# OS keyring path via keyring_store.get().
NACORA_ENV_VARS = {
    "uat": ("NACORA_UAT_USER", "NACORA_UAT_PASS"),
    "hotfix": ("NACORA_HOTFIX_USER", "NACORA_HOTFIX_PASS"),
    "nuat": ("NACORA_NUAT_USER", "NACORA_NUAT_PASS"),
}

# Paths a deployed app redirects to when it wants a human to authenticate.
LOGIN_PATH = re.compile(r"/(login|signin|sign-in|auth|account/login|users/sign_in)\b", re.I)

# Tokens that mark an environment as NOT production. A host carrying one of these
# is treated as safe; anything else is a production candidate.
NONPROD = re.compile(r"\b(demo|uat|staging|stage|test|testing|dev|develop|sandbox|qa|preprod|pre-prod|local)\b", re.I)
PROD_WORD = re.compile(r"\b(prod|production|live)\b", re.I)


# --- storage ----------------------------------------------------------------

def account(env, host):
    """Keyring account key. env+host so one machine can hold several."""
    return f"{env}@{host}"


def host_of(url):
    try:
        return urllib.parse.urlsplit(url).netloc or url
    except Exception:
        return url


def _nacora_env_creds(env):
    """Read Nacora backoffice credentials from the workflow's env vars.

    Returns {"username": ..., "password": ...} when both parts are set for the
    env, or None. Only Nacora envs are wired up — every other env falls
    through to the keyring lookup. See NACORA_ENV_VARS for the mapping.
    """
    key = (env or "").strip().lower()
    pair = NACORA_ENV_VARS.get(key)
    if not pair:
        return None
    user_var, pass_var = pair
    user = os.environ.get(user_var)
    pw = os.environ.get(pass_var)
    if user and pw:
        return {"username": user, "password": pw}
    return None


def load(env, host):
    # Nacora envs get credentials from workflow env vars first so a fresh CI
    # runner (no keyring) can still walk. Local behaviour unchanged: without
    # the env vars set, this returns None and we fall through to the keyring.
    nacora = _nacora_env_creds(env)
    if nacora:
        return nacora

    raw = keyring_store.get(CRED_SERVICE, account(env, host))
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    return data if data.get("username") else None


def save(env, host, username, password, extra=None):
    payload = {"username": username, "password": password}
    if extra:
        payload.update(extra)
    return keyring_store.store(CRED_SERVICE, account(env, host),
                               json.dumps(payload),
                               f"/jira-test credential for {env}@{host}")


# --- login-wall detection ---------------------------------------------------

def detect_login_wall(url, timeout=20):
    """Does this environment gate its journey behind a login?

    Returns (state, detail) where state is "wall", "open" or "unknown". Probing
    here rather than mid-journey is the point: a credential prompt that arrives
    after ten steps of a walk has already wasted the walk.

    Known limitation: this is an HTTP probe, so it cannot see a single-page app
    that decides to bounce to /login in JavaScript after the shell has loaded —
    that returns 200 with no password field and reads as "open". The skill
    therefore re-checks once in the browser on the first `open`, which is still
    before any journey step. Treat "open" as "no HTTP-level wall", not as proof
    that no login exists.
    """
    req = urllib.request.Request(
        url, headers={"User-Agent": "jira-test-preflight"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            final = res.geturl()
            body = res.read(200000).decode("utf-8", "replace")
            status = res.status
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return "wall", f"HTTP {exc.code} on the base URL"
        return "unknown", f"HTTP {exc.code} on the base URL"
    except Exception as exc:
        return "unknown", f"could not reach it: {exc}"

    if LOGIN_PATH.search(urllib.parse.urlsplit(final).path or ""):
        return "wall", f"redirected to {final}"
    if re.search(r"<input[^>]+type=[\"']?password", body, re.I):
        return "wall", f"a password field is present at {final}"
    return "open", f"HTTP {status}, no login redirect or password field at {final}"


# --- Bitwarden CLI (entirely optional) --------------------------------------

def bw_available():
    return bool(shutil.which("bw"))


def bw_version():
    try:
        out = subprocess.run(["bw", "--version"], capture_output=True,
                             text=True, timeout=20)
        return ((out.stdout or "") + (out.stderr or "")).strip().splitlines()[0]
    except Exception:
        return ""


def bw_state():
    """unauthenticated | locked | unlocked | unavailable."""
    if not bw_available():
        return "unavailable"
    try:
        out = subprocess.run(["bw", "status", "--raw"], capture_output=True,
                             text=True, timeout=30)
        blob = (out.stdout or "").strip()
        start = blob.find("{")
        if start >= 0:
            return json.loads(blob[start:]).get("status", "unknown")
    except Exception:
        pass
    return "unknown"


def looks_prod(name, uris):
    """Heuristic: production unless something marks it as not.

    Deliberately biased toward flagging. A false positive costs one extra
    confirmation; a false negative points a test run at production credentials.
    """
    blob = " ".join([name or ""] + list(uris or []))
    if PROD_WORD.search(blob):
        return True
    return not NONPROD.search(blob)


def bw_candidates(search):
    """Items matching `search`. Never includes passwords.

    Requires an unlocked vault: BW_SESSION must be in this process's environment.
    Returns (items, error).
    """
    if not bw_available():
        return [], "bw is not installed"
    try:
        out = subprocess.run(["bw", "list", "items", "--search", search],
                             capture_output=True, text=True, timeout=60)
    except Exception as exc:
        return [], str(exc)
    if out.returncode != 0:
        return [], (out.stderr or out.stdout or "bw failed").strip()[:300]
    try:
        raw = json.loads(out.stdout or "[]")
    except Exception as exc:
        return [], f"could not parse bw output: {exc}"

    items = []
    for it in raw:
        login = it.get("login") or {}
        if not login.get("username"):
            continue
        uris = [u.get("uri", "") for u in (login.get("uris") or [])]
        items.append({
            "id": it.get("id"),
            "name": it.get("name", ""),
            "username": login.get("username"),
            "uris": uris,
            "prod": looks_prod(it.get("name", ""), uris),
        })
    # Non-prod first; the caller shows prod-looking entries last and marked.
    items.sort(key=lambda i: (i["prod"], i["name"].lower()))
    return items, None


def bw_password(item_id):
    """Read one item's password. Returns (password, error)."""
    try:
        out = subprocess.run(["bw", "get", "password", item_id],
                             capture_output=True, text=True, timeout=60)
    except Exception as exc:
        return None, str(exc)
    if out.returncode != 0:
        return None, (out.stderr or "bw failed").strip()[:300]
    pw = (out.stdout or "").strip()
    return (pw, None) if pw else (None, "bw returned an empty password")


# --- local single-use form --------------------------------------------------

def serve_form(env, host, timeout=180, no_open=False):
    """Capture a username and password for one environment. Returns True if stored.

    The heavy lifting is in local_form; this only declares the fields and decides
    what an acceptable submission means. There is nothing to validate against here
    — an environment login can only really be checked by using it — so any
    complete pair is accepted and stored.
    """
    fields = [
        local_form.field("username", "Username", "text", "username"),
        local_form.field("password", "Password", "password", "current-password"),
    ]
    # host and env reach the page as HTML, and host can come from --url or from
    # repo discovery, so neither is trusted markup. Escape both: this page asks
    # for a password, which is the last place to render an unvetted string raw.
    safe_host = local_form.esc(host)
    safe_env = local_form.esc(env)
    target = (f'<p class="tgt">{safe_host}<br><span style="color:#666">'
              f'environment: {safe_env}</span></p>')
    hint = (f"Your password manager can fill this: open its extension, search "
            f"<strong>{safe_host}</strong>, and choose autofill. In Bitwarden "
            f"<code>Ctrl/Cmd+Shift+L</code> fills the last matched item. Because this page "
            f"is on 127.0.0.1 rather than {safe_host}, the shortcut may not match — use the "
            f"popup and pick the item. Values go to your OS keyring only.")

    def submit(values):
        return True, save(env, host, values["username"], values["password"])

    return local_form.serve(
        "/jira-test credential helper", target, fields, submit,
        button="Save to keyring", hint=hint, timeout=timeout, no_open=no_open,
        opener=jira_auth.open_url)
