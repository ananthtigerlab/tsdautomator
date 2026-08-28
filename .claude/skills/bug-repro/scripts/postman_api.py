"""Read-only Postman API access for /jira-test's API mode.

Why this exists rather than shelling out to a Postman CLI: whatever the author of
a run happens to have installed, everyone who installs this plugin has Python and
`urllib`. A compiled helper would mean per-platform builds, PATH problems and
version drift across a team; two GET requests do not justify any of that.

**Read-only on purpose.** There is no POST, PUT or PATCH in this module and that
absence is a safety property, not an omission. Testing a ticket must not be able
to create or mutate anything in a shared workspace — a test run that leaves debris
behind, or edits a collection someone else depends on, is a worse failure than not
running at all.

Credential resolution: POSTMAN_API_KEY, then the OS keyring. Deliberately *not*
`~/.postman/postmanrc`, even though a key often sits there. That file is a prefill
source for the setup form (see `discover_key`) so a colleague confirms a key they
already have rather than generating a second one — but using it without being asked
would route around the opt-in toggle, which is the one thing the toggle exists to
prevent.
"""

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import keyring_store  # noqa: E402  (sibling module, resolved from this file's dir)

BASE = "https://api.getpostman.com"
KEYRING_SERVICE = "jira-test-postman-api-key"
KEYRING_ACCOUNT = "default"

KEY_PAGE = "https://go.postman.co/settings/me/api-keys"
DOCS_PAGE = "https://learning.postman.com/docs/developer/postman-api/authentication/"

POSTMANRC = Path.home() / ".postman" / "postmanrc"

# Setup state is user-level, not per-repo: the API key lives in the keyring for
# the whole machine, so a marker inside a repo's config would re-ask once per
# repo. SCHEMA bumps when a new setup section is added, which is what makes an
# existing user see the page exactly once after updating.
STATE_FILE = Path.home() / ".claude" / "jira-test" / "setup.json"
SCHEMA = 2

# Methods that change server state. Surfaced in the host-confirmation prompt
# because "14 requests" and "14 requests including 3 POSTs and a DELETE" are
# different questions, and only the second one is answerable.
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# Substrings that mark a host or environment as clearly not production. Absence
# is treated as *unproven*, never as safe — an unmarked host is exactly the case
# that needs a human, and real data showed environments named "UAT" pointing at
# hosts with no marker at all.
SAFE_MARKERS = ("uat", "staging", "stage", "demo", "dev", "test", "sandbox",
                "qa", "local", "hotfix")
PROD_MARKERS = ("prod", "production", "live")

# Matched on word boundaries, never as bare substrings. A substring check reads
# "local" inside `localization.acmecorp.com`, "test" inside
# `contest-results.acme.com` and "dev" inside `devicemanagement-api.acme.com`,
# marking three plausible production hosts as safe — the precise failure this
# classification exists to prevent. Hostname separators (dots, dashes) are
# non-word characters, so \b lands where the eye does.
SAFE_RE = re.compile(r"\b(" + "|".join(SAFE_MARKERS) + r")\b", re.I)
PROD_RE = re.compile(r"\b(" + "|".join(PROD_MARKERS) + r")\b", re.I)


# --- credential -------------------------------------------------------------

def read_key():
    """The key to use, or None. Env var wins so CI can override."""
    return os.environ.get("POSTMAN_API_KEY") or keyring_store.get(
        KEYRING_SERVICE, KEYRING_ACCOUNT)


def store_key(key):
    return keyring_store.store(KEYRING_SERVICE, KEYRING_ACCOUNT, key,
                               "Postman API key (/jira-test)")


def key_source():
    if os.environ.get("POSTMAN_API_KEY"):
        return "POSTMAN_API_KEY"
    if keyring_store.get(KEYRING_SERVICE, KEYRING_ACCOUNT):
        return f"keyring ({keyring_store.backend()})"
    return None


def discover_key():
    """A key already on this machine, for prefilling the form. Never used on its
    own — the user still has to opt in, which is the whole point of the toggle."""
    try:
        data = json.loads(POSTMANRC.read_text())
    except Exception:
        return None
    key = (data or {}).get("apiKey")
    return key if isinstance(key, str) and key.startswith("PMAK") else None


def looks_like_key(key):
    return bool(key) and key.startswith("PMAK-") and len(key) > 20


# --- setup state ------------------------------------------------------------

def setup_state():
    try:
        return json.loads(STATE_FILE.read_text()) or {}
    except Exception:
        return {}


def postman_choice():
    """"enabled" / "declined" / "deferred", or None if never offered."""
    entry = setup_state().get("postman") or {}
    return entry.get("choice")


def offered_current_schema():
    entry = setup_state().get("postman") or {}
    try:
        return int(entry.get("offered_schema") or 0) >= SCHEMA
    except (TypeError, ValueError):
        return False


def record_choice(choice):
    """Remember that the user was offered API testing, and what they said.

    `deferred` still counts as offered: the prose notice fires once, and after
    that the standing gate row is the only reminder. Nagging a colleague who only
    tests browser journeys is how prompts get dismissed unread.
    """
    state = setup_state()
    state["postman"] = {"offered_schema": SCHEMA, "choice": choice}
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state, indent=2) + "\n")
    except Exception as exc:
        return f"could not record setup state: {exc}"
    return f"recorded in {STATE_FILE}"


# --- requests ---------------------------------------------------------------

def get(path, key=None, timeout=30):
    """GET a Postman API path. Returns (data, error)."""
    key = key or read_key()
    if not key:
        return None, "no Postman API key"
    req = urllib.request.Request(
        f"{BASE}{path}",
        headers={"X-Api-Key": key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read() or b"{}"), None
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return None, f"HTTP {exc.code} - the Postman API key is invalid or revoked"
        if exc.code == 404:
            return None, f"HTTP 404 - not found, or not visible to this key ({path})"
        return None, f"HTTP {exc.code} from the Postman API"
    except Exception as exc:
        return None, f"could not reach the Postman API: {exc}"


def validate(key=None):
    """Confirm the key works. Returns (ok, detail)."""
    data, err = get("/me", key=key)
    if err:
        return False, err
    me = (data or {}).get("user") or {}
    who = me.get("email") or me.get("username") or "authenticated"
    return True, who


def workspaces(key=None):
    data, err = get("/workspaces", key=key)
    if err:
        return None, err
    return (data or {}).get("workspaces") or [], None


def workspace(workspace_id, key=None):
    """One workspace, including its collections and environments."""
    data, err = get(f"/workspaces/{workspace_id}", key=key)
    if err:
        return None, err
    return (data or {}).get("workspace") or {}, None


def _norm(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def match_workspaces(client, all_workspaces):
    """Workspaces plausibly belonging to `client`, best first.

    Returns [(workspace, confidence)] with confidence "exact", "token" or
    "prefix". Deliberately no bare-substring matching: "cove" is a substring of
    "Sportscover", so a substring match confidently proposes the Sportscover
    workspace and hides the real Cove one. A wrong shortlist is worse than no
    shortlist, because the right answer is no longer on screen.

    Never returns a single answer to act on — the caller still presents these and
    keeps an escape hatch to the full list.
    """
    want = _norm(client)
    if not want:
        return []
    ranked = []
    for ws in all_workspaces or []:
        name = ws.get("name") or ""
        norm = _norm(name)
        tokens = {_norm(t) for t in re.split(r"[\s\-_/]+", name) if t}
        if norm == want:
            ranked.append((ws, "exact"))
        elif want in tokens:
            ranked.append((ws, "token"))
        elif norm.startswith(want) and len(want) >= 4:
            ranked.append((ws, "prefix"))
    order = {"exact": 0, "token": 1, "prefix": 2}
    ranked.sort(key=lambda pair: (order[pair[1]], pair[0].get("name") or ""))
    return ranked


def workspace_collections(detail):
    """Named accessors because the list keys are plural while the envelope key is
    singular (`{"workspace": {"collections": [...]}}`), which is easy to get wrong
    and fails silently as an empty list rather than an error."""
    return (detail or {}).get("collections") or []


def workspace_environments(detail):
    return (detail or {}).get("environments") or []


def collection(uid, key=None):
    data, err = get(f"/collections/{uid}", key=key)
    if err:
        return None, err
    return (data or {}).get("collection") or {}, None


def environment(uid, key=None):
    data, err = get(f"/environments/{uid}", key=key)
    if err:
        return None, err
    return (data or {}).get("environment") or {}, None


# --- inspection -------------------------------------------------------------

# Braces are NOT excluded here. They used to be, which meant `https://{{host}}/x`
# matched nothing at all and `https://api-{{env}}.example.com` matched the garbage
# host "api-". Both are ordinary ways to write a Postman base URL, and both made
# the real target invisible to the host check.
URL_RE = re.compile(r"https?://[^\s\"'<>|\\^`\[\]]+", re.I)

# Hosts that appear in collection metadata but are never request targets. Every
# v2.1 collection carries `info.schema: https://schema.getpostman.com/...`, and
# surfacing that as a host needing confirmation is noise — a guard that asks about
# things that were never going to be contacted is one people learn to click past.
IGNORED_HOSTS = {"schema.getpostman.com", "schema.postman.com"}


def hosts_in(obj):
    """Every *absolute* hostname appearing anywhere in a collection or environment.

    Walks the whole structure rather than reading known keys, because a host turns
    up in environment values, collection variables, pre-request scripts and inline
    request URLs, and missing one would mean confirming some hosts and silently
    contacting others.

    A host still carrying `{{...}}` is skipped here rather than reported as a
    literal: it is not an absolute host, and `request_hosts` resolves and classifies
    those properly. Skipping is safe only because `request_hosts` covers them - on
    its own this function must never be the whole host check.
    """
    found = set()

    def walk(node):
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            for match in URL_RE.findall(node):
                host = urllib.parse.urlsplit(match).netloc.lower()
                if not host or host in IGNORED_HOSTS:
                    continue
                if "{{" in host or "}}" in host:
                    continue  # templated; request_hosts resolves it
                found.add(host)

    walk(obj)
    return sorted(found)


def _url_head(url):
    """The authority portion of a URL: everything after the scheme, before the path.

    Written as an explicit scheme strip rather than a split on the first single
    slash. The clever version used a lookbehind that only excluded ':', so it
    matched the second slash of '://' and returned "https:/" as the host for
    every literal-scheme URL - which meant a templated host was never seen.
    """
    text = str(url or "")
    match = re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", text)
    rest = text[match.end():] if match else text
    return re.split(r"[/?#]", rest, maxsplit=1)[0]


def variable_map(collection_obj=None, environment_obj=None):
    """Resolvable variables, environment winning over collection (newman's order)."""
    values = {}
    for entry in (collection_obj or {}).get("variable") or []:
        if str(entry.get("value") or "").strip():
            values[entry.get("key")] = str(entry["value"])
    for entry in (environment_obj or {}).get("values") or []:
        if entry.get("enabled", True) and str(entry.get("value") or "").strip():
            values[entry.get("key")] = str(entry["value"])
    return values


def substitute(text, values, rounds=4):
    """Expand {{vars}}, repeatedly, since a base URL is often itself templated."""
    out = str(text or "")
    for _ in range(rounds):
        expanded = VAR_RE.sub(lambda m: values.get(m.group(1), m.group(0)), out)
        if expanded == out:
            break
        out = expanded
    return out


def request_hosts(collection_obj, environment_obj=None):
    """(hosts, unresolved_vars) for the URLs the requests actually target.

    This is the authoritative host set for a safety check: it resolves variables
    against the environment first, so `{{url}}/api/x` and `https://{{host}}/api/x`
    both yield the host that will really be contacted, and a variable the
    environment cannot fill is reported instead of quietly dropped.
    """
    values = variable_map(collection_obj, environment_obj)
    hosts, unresolved = set(), set()
    for url in request_urls(collection_obj):
        head = _url_head(substitute(url, values))
        remaining = VAR_RE.findall(head)
        if remaining:
            unresolved.update(remaining)
            continue
        host = head.lower()
        if host and host not in IGNORED_HOSTS:
            hosts.add(host)
    return sorted(hosts), sorted(unresolved)


VAR_RE = re.compile(r"\{\{([^}\s]+)\}\}")


def request_urls(collection_obj):  # noqa: E302  (used by request_hosts above)
    """Every request URL in a collection, as raw strings, at any depth."""
    urls = []

    def walk(items):
        for item in items or []:
            if isinstance(item, dict) and "request" in item:
                req = item["request"]
                url = req.get("url") if isinstance(req, dict) else None
                if isinstance(url, dict):
                    url = url.get("raw") or ""
                urls.append(str(url or ""))
            if isinstance(item, dict) and item.get("item"):
                walk(item["item"])

    walk((collection_obj or {}).get("item"))
    return urls


def name_says_prod(name):
    """True when a collection or environment NAME declares itself production.

    Hosts are not the whole story. A real environment named `[PROD] : Purbeck`
    points at `admin.purbeckinsurance.co.uk`, which carries no marker at all and
    so classifies merely as "unproven" — one click away from being treated as a
    test environment. The person who typed "[PROD]" was telling us something and
    it should not be ignored.

    Only the positive markers are matched, not the "lacks a safe marker" rule used
    for vault items: most collection names carry no environment word at all, so
    that half would flag nearly everything and train people to click through.
    """
    return bool(PROD_RE.search(str(name or "")))


def classify_host(host):
    """"safe" / "prod" / "unproven".

    Unmarked hosts are "unproven", not safe. Real data: environments named
    "PNC NL - Hiscox (UAT)" and "Landlord - Local" pointing at hosts carrying no
    environment marker whatsoever, which a name-only check waves straight through.
    """
    low = (host or "").lower()
    if not low:
        return "unproven"
    if low.startswith(("localhost", "127.0.0.1", "0.0.0.0", "[::1]")):
        return "safe"
    if PROD_RE.search(low):
        return "prod"
    if SAFE_RE.search(low):
        return "safe"
    return "unproven"


def request_summary(collection_obj):
    """(total, {method: count}) over every request in a collection, at any depth.

    The write-method counts lead the host-confirmation prompt: a GET against the
    wrong host is bad, a DELETE is unrecoverable, and the difference belongs in
    the question rather than in the aftermath.
    """
    total = 0
    methods = {}

    def walk(items):
        nonlocal total
        for item in items or []:
            if isinstance(item, dict) and "request" in item:
                total += 1
                req = item["request"]
                method = (req.get("method") if isinstance(req, dict) else "GET") or "GET"
                methods[method.upper()] = methods.get(method.upper(), 0) + 1
            if isinstance(item, dict) and item.get("item"):
                walk(item["item"])

    walk((collection_obj or {}).get("item"))
    return total, methods


def write_count(methods):
    return sum(count for method, count in (methods or {}).items()
               if method in WRITE_METHODS)
