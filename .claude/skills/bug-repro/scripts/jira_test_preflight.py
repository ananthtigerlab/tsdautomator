#!/usr/bin/env python3
"""Deterministic preflight gate for /jira-test.

The skill runs this as its first action. It replaces a prose checklist a model
can skim with a machine-checked table, fixes what is fixable, and returns an
exit code the skill is required to honour.

  exit 0  PASS        every check settled; proceed
  exit 1  UNRESOLVED  one or more checks cannot be settled from a shell (MCP
                      servers are session state and invisible here). The skill
                      must settle each listed item against its own tool list
                      before proceeding, and stop if it cannot.
  exit 2  BLOCKED     a hard failure; do not walk any journey

Two things are non-negotiable and therefore BLOCK rather than degrade:

  * **A driveable browser.** There is no way to test a deployed UI without one,
    and fetching HTML does not execute the app. When agent-browser is missing the
    skill offers to install it and calls `--install-agent-browser` on approval,
    rather than handing over commands and stopping.
  * **Working Jira REST credentials.** Screenshots cannot be embedded without
    them and the MCP connector has no attachment-upload tool, so a run without
    them produces a report stripped of its evidence. The gate does not just
    check that a token *exists* — it calls /rest/api/3/myself, because an
    expired token is indistinguishable from a good one until first use, and on
    the old flow that first use came after the journey had been walked.

`--setup-jira-rest` makes that setup as close to automatic as it honestly gets:
it opens the token page, then serves one form on 127.0.0.1 in the user's own
browser asking for site, login and token together. A password manager can fill
it. The token is validated against /rest/api/3/myself before anything is kept —
site and login to the jira-cli config, token to the OS keyring so it survives
across shells. A token piped on stdin is still honoured for scripts and CI.

States in the table:

  OK          checked and satisfied
  FIXED       was missing, created by this script
  WARN        satisfied but with a caveat worth surfacing
  ASK         needs a question to the user later in the skill (not a blocker)
  UNRESOLVED  a shell cannot determine this; the skill must
  BLOCK       hard failure

Scaffolding is on by default (`--no-fix` for a pure diagnostic). It creates the
artifact directories, git-excludes them, and creates the config file.

Config is `.claude/jira-test.yml` and nothing else. `orchestrator.md` is never
read or written — it belongs to /setup-repo and the coding pipeline, and sharing
it meant writing into another skill's schema. The one exception is a one-time
migration: when jira-test.yml is first created in a repo whose orchestrator.md
already carries this skill's `browser_tool` / `environments` keys, they are copied
across so a populated multi-environment config is not silently lost. After that,
orchestrator.md is never consulted again.

Because the config is machine-local, both it and `tasks/` are added to
`.git/info/exclude` — the narrow `.claude/jira-test.yml` path, not all of
`.claude/`, so nothing else in that directory is hidden from git.

Persistence modes keep the model out of YAML editing:

  --set-browser-tool agent-browser
  --set-env-url https://uat.example.com

Both edit an existing `environments:` block in place rather than adding a second
one.

Usage:
    jira_test_preflight.py --repo /path/to/main/clone [--env uat]
                           [--tickets TS-78,TS-80] [--url https://...]
                           [--no-fix] [--set-browser-tool NAME]
                           [--set-env-url URL]
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_auth  # noqa: E402  (sibling module, resolved from this file's dir)
import jira_auth  # noqa: E402
import local_form  # noqa: E402
import postman_api  # noqa: E402
import postman_run  # noqa: E402

DEFAULT_JIRA_CONFIG = Path.home() / ".config" / ".jira" / ".config.yml"

BROWSERS = [
    ("agent-browser", "agent-browser"),
    ("playwright", "playwright-cli"),
    ("chromedriver", "chromedriver"),
]

CONFIG_REL = ".claude/jira-test.yml"

# Where artifacts and config go when the invocation is not inside a git repo.
# Deliberately outside any clone: there is no .git/info/exclude to hide it, so
# writing screenshots into an arbitrary directory would risk them being committed
# by whatever else lives there.
USER_ROOT = Path.home() / ".claude" / "jira-test"
USER_CONFIG_NAME = "config.yml"

HEADER = ("# Written by /jira-test. Safe to edit or delete.\n"
          "# Machine-local and git-excluded. Keys: browser_tool, environments.<env>.url\n")

# Local scratch that must never reach a commit: screenshots are binary blobs, and
# the config is machine-local (it names environments and a browser binary).
EXCLUDE_PATTERNS = ("tasks/", CONFIG_REL)


# --- config file resolution -------------------------------------------------

def jira_config_path():
    override = os.environ.get("JIRA_CONFIG_FILE")
    return Path(override) if override else DEFAULT_JIRA_CONFIG


def yaml_scalar(text, key):
    m = re.search(rf"^[ \t]*{re.escape(key)}:[ \t]*(\S+)", text or "", re.M)
    return m.group(1).strip("\"'") if m else None


def repo_root(repo):
    """(toplevel, ok) under the single rule every caller must share.

    `git rev-parse` walks upward, so a directory whose *ancestor* is a repo
    resolves to that ancestor. A dotfiles-managed home is the common case, and
    adopting it would write test artifacts and exclude rules into someone's
    dotfiles. Home is never the clone a ticket's code lives in.
    """
    rc, top = git(repo, "rev-parse", "--show-toplevel")
    if rc != 0 or not top:
        return None, False
    if os.path.realpath(top) == os.path.realpath(str(Path.home())):
        return None, False
    return top, True


def resolve_config(repo):
    """The one file /jira-test reads and persists to.

    Deliberately not orchestrator.md, even when it exists. That file belongs to
    /setup-repo and the coding pipeline; sharing it meant this skill writing into
    someone else's schema and inheriting whatever else lived there. One file with
    one owner is easier to reason about, and it can be git-excluded outright
    without hiding anything else in .claude/.

    Resolution has to live *here* rather than in the gate, because the persistence
    and credential modes call this directly. When they disagreed with the gate,
    `--set-env-url` reported success while writing to a file the gate never read,
    so the env url row stayed ASK for ever.
    """
    top, ok = repo_root(repo)
    return (Path(top) / CONFIG_REL) if (ok and top) else (USER_ROOT / USER_CONFIG_NAME)


CONFIRMED_KEY = "confirmed_hosts"


def read_confirmed_hosts(path):
    """Hosts a human has confirmed are not production, for this repo/machine.

    Only ever grows in the *safe* direction. A "yes this is production, go ahead"
    answer is deliberately never recorded: standing permission to fire requests at
    production is not something a config file should be able to grant.
    """
    if not path.exists():
        return []
    text = path.read_text()
    m = re.search(rf"^{CONFIRMED_KEY}:[ \t]*$", text, re.M)
    if not m:
        return []
    hosts = []
    # m.end() sits at the end of the "confirmed_hosts:" line, so the first entry
    # of splitlines() is the empty remainder of that line.
    for line in text[m.end():].splitlines():
        if not line.strip():
            continue
        item = re.match(r"^[ \t]+-[ \t]*(\S+)[ \t]*$", line)
        if not item:
            break  # a sibling top-level key: the list has ended
        hosts.append(item.group(1).strip("\"'").lower())
    return hosts


def add_confirmed_host(path, host):
    host = (host or "").strip().lower()
    if not host:
        return "REFUSED: empty host"
    # A prod-looking host must never be recordable. The allowlist is consulted
    # before classification, so accepting one here would turn a single answer into
    # permanent permission to fire requests at production - the exact thing the
    # never-cache-a-prod-confirmation rule exists to prevent.
    if postman_api.classify_host(host) == "prod":
        return (f"REFUSED: {host} looks like production, and production is never recorded "
                "as safe. Reaching it requires an explicit confirmation every single time.")
    existing = read_confirmed_hosts(path)
    if host in existing:
        return f"{host} was already confirmed in {path}"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text() if path.exists() else HEADER
    m = re.search(rf"^{CONFIRMED_KEY}:[ \t]*$", text, re.M)
    if m:
        insert = m.end()
        text = text[:insert] + f"\n  - {host}" + text[insert:]
    else:
        text = text.rstrip("\n") + f"\n{CONFIRMED_KEY}:\n  - {host}\n"
    path.write_text(text)
    return f"recorded {host} as a confirmed non-production host in {path}"


def check_hosts(repo, collection_uid, environment_uid, confirm_prod):
    """Classify every host a run would reach, before a single request is sent.

    The environment carries live credentials, so an unrecognised host means
    shipping those credentials somewhere nobody has vouched for. Exit codes:
    0 every host safe or already confirmed, 1 at least one unproven (ask the
    user), 2 production without --confirm-prod, or a fetch failed.
    """
    if not collection_uid:
        print("REFUSED: --check-hosts needs --collection <uid>")
        return 2

    col, err = postman_api.collection(collection_uid)
    if err:
        print(f"BLOCK: could not fetch the collection: {err}")
        return 2
    env = None
    if environment_uid:
        env, err = postman_api.environment(environment_uid)
        if err:
            print(f"BLOCK: could not fetch the environment: {err}")
            return 2

    # request_hosts is authoritative: it resolves {{vars}} so a templated base URL
    # yields the host actually contacted. hosts_in adds anything absolute found
    # elsewhere - a pre-request script, a hardcoded URL in a body - because the
    # safe direction is to over-report and confirm one host too many.
    targets, unresolved_vars = postman_api.request_hosts(col, env)
    hosts = sorted(set(targets)
                   | set(postman_api.hosts_in(col))
                   | set(postman_api.hosts_in(env or {})))
    total, methods = postman_api.request_summary(col)
    writes = postman_api.write_count(methods)
    allowed = read_confirmed_hosts(resolve_config(repo))

    print("HOST CHECK - before any request is sent\n")
    print(f"  collection:  {(col.get('info') or {}).get('name', collection_uid)}")
    if env:
        print(f"  environment: {env.get('name', environment_uid)}")
    shape = ", ".join(f"{count} {method}" for method, count in sorted(methods.items()))
    print(f"  requests:    {total} ({shape or 'none'})")
    # The write count leads because it is the number that changes the answer: a
    # GET against the wrong host is bad, a DELETE is unrecoverable.
    print(f"  state-changing: {writes} "
          + ("- these create, modify or delete data" if writes else "- read-only"))
    print()

    verdicts = {}
    for host in hosts:
        classified = postman_api.classify_host(host)
        # The allowlist can promote "unproven" to "safe" but never overrides "prod".
        # The config is a plain file a human can edit, so the refusal cannot live
        # only in --allow-host.
        if classified == "prod":
            verdict = "prod"
        elif host in allowed:
            verdict = "safe"
        else:
            verdict = classified
        verdicts[host] = verdict
        note = " (confirmed earlier)" if host in allowed else ""
        print(f"  [{verdict:8}] {host}{note}")

    # A templated host the environment cannot fill is an unknown target, not an
    # absent one. Checking only what resolves would pass a collection whose every
    # request is {{url}}/... while saying nothing about where it actually goes.
    if unresolved_vars:
        print(f"\nASK: the request URLs use {', '.join('{{' + v + '}}' for v in unresolved_vars)}"
              + (" and no environment was supplied" if not env else
                 f", which {env.get('name', 'the environment')} does not define")
              + ". Those hosts cannot be classified, so this check says nothing about where "
                "the run would go. Supply the right environment (or set the variable) and "
                "re-check. Do not run blind.")
        return 1

    if not hosts:
        print("\n  No absolute host resolved and no templated one either - nothing to check. "
              "Confirm the collection actually contains requests.")
        return 1

    prod = [h for h, v in verdicts.items() if v == "prod"]
    unproven = [h for h, v in verdicts.items() if v == "unproven"]

    # The name is evidence too, and it outranks an unmarked host. Whoever typed
    # "[PROD]" into an environment name was telling us something; an unproven host
    # inside a declared-production environment must not read as merely unproven.
    declared = [label for label, value in (
        ("environment " + str((env or {}).get("name", "")), (env or {}).get("name")),
        ("collection " + str((col.get("info") or {}).get("name", "")),
         (col.get("info") or {}).get("name")),
    ) if postman_api.name_says_prod(value)]

    if declared and not confirm_prod:
        print(f"\nSTOP: {' and '.join(declared)} names itself production. Every host here "
              "is treated as production regardless of how its hostname reads - "
              f"{', '.join(hosts)}. Do NOT pass --confirm-prod on your own initiative: ask "
              f"the user explicitly, quote the {writes} state-changing request(s) above, "
              "and only pass it if they say yes. Never cached; asked every time.")
        return 2

    if prod and not confirm_prod:
        print(f"\nSTOP: {', '.join(prod)} looks like production. Do NOT pass --confirm-prod "
              "on your own initiative - ask the user explicitly, quote the "
              f"{writes} state-changing request(s) above, and only pass it if they say yes. "
              "This answer is never cached; it is asked every time.")
        return 2

    if unproven:
        print(f"\nASK: {', '.join(unproven)} cannot be classified from the name. Ask the user, "
              "per host, with AskUserQuestion. Show the request and state-changing counts "
              "above, put the safe option first, and never default to continuing. On a "
              "'this is a test environment' answer, record it so nobody is asked again:\n"
              f"    {me()} --repo {repo} --allow-host <host>")
        return 1

    print("\nPASS: every host is a known non-production environment.")
    return 0


def orchestrator_config(repo):
    """browser_tool and the raw `environments:` block from a legacy orchestrator.md.

    Read exactly once, when jira-test.yml is being created in a repo that already
    had this skill's keys in orchestrator.md. Migrating beats silently losing a
    populated multi-environment config; after that first run orchestrator.md is
    never consulted again.
    """
    orch = repo / ".claude" / "orchestrator.md"
    if not orch.exists():
        return None, None
    text = orch.read_text()
    tool = yaml_scalar(text, "browser_tool")
    block = re.search(r"^[ \t]*environments:[ \t]*\n((?:[ \t]+.*\n|[ \t]*\n)*)", text, re.M)
    envs = block.group(1).rstrip("\n") if block else None
    return tool, envs


def _environments_span(text):
    """(body_start, body_end, indent) of the `environments:` block body, or None.

    Absolute offsets, because every read and write below must stay inside one
    environment's own entry. A regex over the whole file cannot tell which entry
    it matched, which is how a key belonging to `staging` ended up answering for
    `uat` and how a shared URL got rewritten under the wrong name.
    """
    if not text:
        return None
    head = re.search(r"^([ \t]*)environments:[ \t]*\n", text, re.M)
    if not head:
        return None
    # This pattern can match empty, so match() never returns None here; the walrus
    # guard keeps that assumption explicit rather than implied.
    body = re.compile(r"(?:[ \t]+.*\n|[ \t]*\n)*").match(text, head.end())
    body_end = body.end() if body else head.end()
    return head.end(), body_end, head.group(1)


def env_entry_span(text, env):
    """(start, end, indent) of environments.<env>'s indented sub-block, or None."""
    span = _environments_span(text)
    if not span:
        return None
    body_start, body_end, _ = span
    region = text[body_start:body_end]
    m = re.search(rf"^([ \t]*){re.escape(env)}:[ \t]*\n((?:\1[ \t]+.*\n)*)", region, re.M)
    if not m:
        return None
    return body_start + m.start(2), body_start + m.end(2), m.group(1)


def find_env_scalar(text, env, key):
    """Read one scalar from environments.<env>, and only from that entry."""
    span = env_entry_span(text, env)
    if not span:
        return None
    start, end, _ = span
    m = re.search(rf"^[ \t]*{re.escape(key)}:[ \t]*(\S+)", text[start:end], re.M)
    return m.group(1).strip("\"'") if m else None


def find_env_url(text, env):
    """Read environments.<env>.url, accepting the url-only shorthand.

    Works on raw text rather than a parsed document so the gate needs no yaml
    dependency, and so a hand-edited config with unusual indentation still reads.
    """
    span = _environments_span(text)
    if not span:
        return None
    body_start, body_end, _ = span
    short = re.search(
        rf"^[ \t]*{re.escape(env)}:[ \t]*[\"']?(https?://[^\s\"']+)[\"']?[ \t]*$",
        text[body_start:body_end], re.M)
    if short:
        return short.group(1)
    return find_env_scalar(text, env, "url")


def set_browser_tool(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text() if path.exists() else ""
    if re.search(r"^[ \t]*browser_tool:.*$", text, re.M):
        text = re.sub(r"^([ \t]*)browser_tool:.*$", rf"\1browser_tool: {value}",
                      text, count=1, flags=re.M)
        path.write_text(text)
        return f"updated browser_tool: {value} in {path}"
    return _append(path, text, f"browser_tool: {value}")


def set_env_url(path, env, value):
    """Persist environments.<env>.url. Returns a status string.

    Editing in place when the key already exists matters more than tidiness:
    a second `environments:` block in the same file would make the next read
    order-dependent.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text() if path.exists() else ""

    span = _environments_span(text)
    if not span:
        return _append(path, text, f'environments:\n  {env}:\n    url: "{value}"',
                       label=f"environments.{env}.url")
    body_start, body_end, indent = span
    child = indent + "  "

    # Shorthand `env: "https://..."` — expand it in place, matched inside the
    # environments body and anchored to this env's own name.
    short = re.search(
        rf"^([ \t]*){re.escape(env)}:[ \t]*[\"']?https?://[^\s\"']+[\"']?[ \t]*$",
        text[body_start:body_end], re.M)
    if short:
        head = body_start + short.start()
        tail = body_start + short.end()
        pad = short.group(1)
        text = text[:head] + f'{pad}{env}:\n{pad}  url: "{value}"' + text[tail:]
        path.write_text(text)
        return f"updated environments.{env}.url in {path}"

    entry = env_entry_span(text, env)
    if entry:
        start, end, pad = entry
        sub = text[start:end]
        line = re.search(r"^[ \t]*url:[ \t]*.*$", sub, re.M)
        if line:
            # Rewrite only the url line inside THIS entry's span.
            lead_m = re.match(r"[ \t]*", line.group(0))
            lead = lead_m.group(0) if lead_m else ""
            text = (text[:start + line.start()] + f'{lead}url: "{value}"'
                    + text[start + line.end():])
            path.write_text(text)
            return f"updated environments.{env}.url in {path}"
        # Entry exists but carries no url (e.g. only `auth: none`) — add one.
        text = text[:start] + f'{pad}  url: "{value}"\n' + text[start:]
        path.write_text(text)
        return f"added url to existing environments.{env} in {path}"

    text = text[:body_start] + f'{child}{env}:\n{child}  url: "{value}"\n' + text[body_start:]
    path.write_text(text)
    return f"added environments.{env}.url to {path}"


def _append(path, text, body, label=None):
    """Add a key to a file that has no home for it yet."""
    label = label or body.splitlines()[0].split(":")[0]
    if not text.strip():
        text = HEADER
    path.write_text(text.rstrip("\n") + "\n" + body + "\n")
    return f"wrote {label} to {path}"


# --- probes -----------------------------------------------------------------

def git(repo, *args):
    try:
        out = subprocess.run(("git", "-C", str(repo)) + args, capture_output=True,
                             text=True, timeout=15)
        return out.returncode, (out.stdout or "").strip()
    except Exception as exc:
        return 1, str(exc)


def probe(url, timeout=15):
    """Return an HTTP status, or None when nothing answered at all.

    A 401 or a 404 still proves the environment is up — only a connection or
    DNS failure means there is nothing to test against.
    """
    req = urllib.request.Request(
        url, method="GET", headers={"User-Agent": "jira-test-preflight"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return None


# --- agent-browser install --------------------------------------------------

def install_agent_browser():
    """Install agent-browser and download its browser. Caller must have asked first.

    A global npm install mutates the machine, so this only ever runs on an
    explicit yes — the skill asks with AskUserQuestion and calls this on
    approval. It lives here rather than as a shell line in the skill so the
    failure modes (no npm, EACCES on a root-owned prefix) produce a usable
    message instead of a raw npm stack trace.
    """
    if not shutil.which("npm"):
        print("BLOCKED: npm is not installed, so agent-browser cannot be installed here.")
        print("Install Node.js (https://nodejs.org) or use a browser MCP server instead.")
        return 2

    print("Installing agent-browser (npm install -g agent-browser)...")
    try:
        out = subprocess.run(["npm", "install", "-g", "agent-browser"],
                             capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        print("BLOCKED: npm install timed out after 5 minutes.")
        return 2
    if out.returncode != 0:
        err = ((out.stderr or "") + (out.stdout or ""))
        print(f"BLOCKED: npm install failed.\n{err.strip()[:800]}")
        if "EACCES" in err or "permission denied" in err.lower():
            print("\nThis is a permissions failure on the global npm prefix, not a problem "
                  "with\nagent-browser. Either run the install yourself with sudo, or point "
                  "npm at a\nprefix you own:\n"
                  "    npm config set prefix ~/.npm-global\n"
                  "    export PATH=$HOME/.npm-global/bin:$PATH")
        return 2

    binary = shutil.which("agent-browser")
    if not binary:
        print("npm reported success but agent-browser is not on PATH.")
        print("Its global bin directory is probably not in PATH — check `npm bin -g`.")
        return 2
    print(f"  installed at {binary}")

    print("Downloading its browser (agent-browser install)...")
    try:
        out = subprocess.run(["agent-browser", "install"],
                             capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        print("WARN: the browser download timed out after 5 minutes. Re-run "
              "`agent-browser install`.")
        return 1
    if out.returncode != 0:
        print(f"WARN: `agent-browser install` failed.\n"
              f"{((out.stderr or '') + (out.stdout or '')).strip()[:500]}")
        return 1

    version = ""
    try:
        probe_out = subprocess.run(["agent-browser", "--version"], capture_output=True,
                                   text=True, timeout=30)
        first = ((probe_out.stdout or "") + (probe_out.stderr or "")).strip().splitlines()
        version = first[0] if first else ""
    except Exception:
        pass
    print(f"\n  INSTALLED: {version or 'agent-browser'}")
    print("  Re-run the gate; the browser row should now read OK.")
    return 0


# --- environment credential setup -------------------------------------------

def setup_env_auth(repo, env, url_arg, timeout, no_open=False):
    """Capture a credential through the local single-use autofill form."""
    url = url_arg
    if not url:
        path = resolve_config(repo)
        url = find_env_url(path.read_text() if path.exists() else "", env)
    if not url:
        print(f"No URL known for env '{env}'. Resolve it first (Step 0) or pass --url.")
        return 2

    host = env_auth.host_of(url)
    print(f"ENVIRONMENT CREDENTIAL - {env}\n")
    print(f"  target   {url}")
    existing = env_auth.load(env, host)
    if existing:
        print(f"  note     replacing the stored credential for user "
              f"{existing['username']}")

    if not env_auth.serve_form(env, host, timeout=timeout, no_open=no_open):
        print(f"\n  NOTHING ENTERED - the form expired after {timeout}s and nothing "
              "was stored.")
        print(f"  Re-run when ready: {me()} --setup-env-auth --env {env}")
        return 1
    stored = env_auth.load(env, host)
    print(f"\n  STORED: credential for {stored['username']}. Re-run the gate; the "
          "env auth row should read OK.")
    return 0


def bw_list(env, repo, url_arg):
    """Print vault candidates for this environment as JSON. No passwords."""
    url = url_arg
    if not url:
        path = resolve_config(repo)
        url = find_env_url(path.read_text() if path.exists() else "", env)
    if not url:
        print(json.dumps({"error": f"no URL known for env '{env}'"}))
        return 2
    host = env_auth.host_of(url)

    state = env_auth.bw_state()
    if state != "unlocked":
        print(json.dumps({
            "error": f"Bitwarden vault is {state}",
            "hint": ("run it in one shell so the session key never persists: "
                     f"BW_SESSION=$(bw unlock --raw) {me()} --bw-list --env {env}")
            if state == "locked" else
            ("bw is not usable here; use --setup-env-auth instead"),
        }, indent=2))
        return 2

    # Search the registrable domain, not the full host: vault items are usually
    # saved against the apex, and a subdomain search misses them.
    parts = host.split(".")
    needle = ".".join(parts[-2:]) if len(parts) > 2 else host
    items, err = env_auth.bw_candidates(needle)
    if err:
        print(json.dumps({"error": err}, indent=2))
        return 2

    print(json.dumps({
        "host": host,
        "searched": needle,
        "count": len(items),
        "candidates": items,
        "instructions": (
            "Present these with AskUserQuestion so the user picks one. Non-prod first. "
            "Entries with prod=true are production candidates: show them LAST, label them "
            "clearly as production, and require an explicit confirmation before use - then "
            "pass --confirm-prod. Never auto-pick when more than one matches, and never "
            "pick a prod=true item without asking. Then store the choice with: "
            f"{me()} --bw-use <id> --env {env}"),
    }, indent=2))
    return 0


def bw_use(env, repo, url_arg, item_id, confirm_prod):
    """Store a chosen vault item's credential in the keyring."""
    url = url_arg
    if not url:
        path = resolve_config(repo)
        url = find_env_url(path.read_text() if path.exists() else "", env)
    if not url:
        print(f"No URL known for env '{env}'.")
        return 2
    host = env_auth.host_of(url)

    if env_auth.bw_state() != "unlocked":
        print("Bitwarden vault is not unlocked. Run:\n"
              f"    BW_SESSION=$(bw unlock --raw) {me()} --bw-use {item_id} --env {env}")
        return 2

    parts = host.split(".")
    needle = ".".join(parts[-2:]) if len(parts) > 2 else host
    items, err = env_auth.bw_candidates(needle)
    if err:
        print(f"bw failed: {err}")
        return 2
    match = next((i for i in items if i["id"] == item_id), None)
    if not match:
        # Not in the host-scoped list; confirm it exists at all before trusting it.
        print(f"Item {item_id} is not among the candidates for {needle}. Re-run --bw-list "
              "and choose from that list.")
        return 2

    if match["prod"] and not confirm_prod:
        print(f"REFUSED: '{match['name']}' looks like a production credential "
              f"(uris: {', '.join(match['uris']) or 'none'}).\n"
              "Confirm with the user that they really want production credentials in a test "
              "run, then re-run with --confirm-prod.")
        return 2

    pw, err = env_auth.bw_password(item_id)
    if err:
        print(f"could not read the password: {err}")
        return 2
    detail = env_auth.save(env, host, match["username"], pw,
                           extra={"source": f"bitwarden:{match['name']}"})
    print(f"VALIDATED: credential for {match['username']} ({match['name']}) - {detail}")
    if match["prod"]:
        print("NOTE: this was flagged as a production credential and used on explicit "
              "confirmation.")
    return 0


# --- guided credential setup ------------------------------------------------

def me():
    return f"python3 {Path(__file__).resolve()}"


def setup_hint(creds):
    """The ACTION line for a missing or rejected credential set."""
    need = ", ".join(creds.missing) or "a working token"
    return ("STOP: Jira REST credentials are required and cannot be worked around - "
            f"screenshots cannot be embedded without them, and the MCP connector has no "
            f"attachment-upload tool. Missing: {need}. Run the guided setup - it opens the "
            f"token page, then serves ONE form in the user's own browser for site, email and "
            f"token together (a password manager can fill it). Validated against "
            f"/rest/api/3/myself before anything is stored, and retryable in place if the "
            f"token is rejected:\n"
            f"    {me()} --setup-jira-rest\n"
            "  Tell the user the form is open and waiting, and give the Bash call a timeout "
            "above --form-timeout (default 300s). Do not ask for a token in chat.")


def setup_page(sections, server_arg, login_arg, no_open, timeout=300):
    """One form, one tab, only the sections that still need answering.

    This used to be two phases with the token piped in on stdin, which asked a
    brand-new user to retype a long `printf ... | python3 /very/long/path` line
    accurately, and exited 1 in the middle to mean "your turn" — an exit code that
    reads as failure. Now it is one page in their own browser, where a password
    manager can fill the login and token directly, and the exit code means what it
    says.

    **Only the form opens.** Opening the Atlassian token page as well meant two
    tabs appearing at once, and people registered neither — they would come back
    to a terminal saying a page had been opened having seen no page at all. The
    token link now sits in the form as a numbered step, so every navigation is one
    the user chose. Same rule for the Postman key page; nothing is auto-opened but
    the thing being filled in.

    stdin is still honoured when something is piped in, so scripted and CI use
    keeps working without a browser.
    """
    want_jira = "jira" in sections
    want_postman = "postman" in sections
    creds = jira_auth.resolve()
    server = server_arg or creds.server or jira_auth.guess_server() or ""
    login = login_arg or creds.login or ""

    # Only read stdin when something is actually waiting on it. `isatty()` alone is
    # false for any non-terminal stdin, including the open-but-empty pipe an agent's
    # shell tool provides - and `read()` then blocks for ever, so the form is never
    # served and the caller sees nothing at all until its own timeout fires. That is
    # the primary invocation path, so a readiness check rather than a type check.
    piped = ""
    if not sys.stdin.isatty():
        try:
            import select
            if select.select([sys.stdin], [], [], 0.25)[0]:
                piped = sys.stdin.read().strip()
        except Exception:
            piped = ""

    print("JIRA-TEST SETUP\n")

    # Non-interactive path: a token on stdin, for scripts and CI. Jira only —
    # piping two secrets into one stdin has no sane framing.
    if piped:
        if not want_jira:
            print("  A secret was piped in, but --setup-postman has no stdin path. "
                  "Set POSTMAN_API_KEY instead, or run without a pipe to use the form.")
            return 2
        if not server or not login:
            print("  A token was piped in, but the site and login are unknown. Pass both:")
            print(f"    ... | {me()} --setup-jira-rest "
                  "--server https://SITE.atlassian.net --login you@company.com")
            return 2
        return _store_jira_rest(server, login, piped, creds)

    # Field notes are trusted HTML (authored here, never user input) so they can
    # carry links and structure. The token note is the long one on purpose: it is
    # the field people get wrong, and the one Atlassian makes unrecoverable.
    fields = []
    if want_jira:
        fields += [
            local_form.field(
                "server", "Atlassian site URL", "url", "url", server,
                "The address you open Jira at, no path — "
                "e.g. <code>https://yourcompany.atlassian.net</code>",
                section="Jira (required)"),
            local_form.field(
                "login", "Atlassian account email", "email", "username", login,
                "The account that will own the token. If this and the token belong to "
                "different accounts you get a 401.",
                section="Jira (required)"),
            local_form.field(
                "token", "API token", "password", "current-password", "",
                "<b>Not</b> your Atlassian password, and not a Server/Data Center PAT."
                "<ol>"
                f'<li>Open <b><a href="{jira_auth.TOKEN_PAGE}" target="_blank" '
                'rel="noreferrer">Create a Jira API token</a></b> — opens in a new tab.</li>'
                "<li>Give it any label — <code>jira-test</code> is fine. The label is just "
                "for you.</li>"
                "<li><b>Copy it now.</b> Atlassian shows the value once and never again.</li>"
                "<li>Paste it here.</li></ol>",
                section="Jira (required)"),
        ]

    if want_postman:
        found = postman_api.discover_key()
        fields += [
            local_form.field(
                "postman_enable", "Enable API testing with Postman", "checkbox",
                value="on" if found else "", required=False,
                note=("Lets /jira-test verify API tickets by running your Postman "
                      "collections. Without it, API tickets cannot be tested — browser "
                      "journeys are unaffected either way."
                      + ('<br><b style="color:#136c34">Found a Postman API key on this '
                         "machine</b> (from <code>~/.postman/postmanrc</code>) — prefilled "
                         "below, and validated before it is stored." if found else "")),
                section="API testing (optional)"),
            local_form.field(
                "postman_key", "Postman API key", "password", "off",
                value=found or "", required=False,
                note="<ol>"
                     f'<li>Open <b><a href="{postman_api.KEY_PAGE}" target="_blank" '
                     'rel="noreferrer">Postman → Account Settings → API Keys</a></b>, '
                     "then <b>Generate API Key</b>.</li>"
                     "<li><b>Copy it now.</b> Postman shows the value once.</li>"
                     "<li>Paste it here. It starts with <code>PMAK-</code>. "
                     f'<a href="{postman_api.DOCS_PAGE}" target="_blank" '
                     'rel="noreferrer">Docs</a></li></ol>',
                section="API testing (optional)", reveal_when="postman_enable"),
        ]

    title = "/jira-test setup"
    if want_jira and not want_postman:
        target = ('<p class="tgt">Jira Cloud REST access'
                  '<br><span style="color:#666">needed to attach screenshots to tickets'
                  '</span></p>')
    elif want_postman and not want_jira:
        target = ('<p class="tgt">Postman API access'
                  '<br><span style="color:#666">needed to run collections for API tickets'
                  '</span></p>')
    else:
        target = ('<p class="tgt">Jira access, and optionally Postman'
                  '<br><span style="color:#666">Jira is required; API testing is opt-in'
                  '</span></p>')

    hint_parts = []
    if want_jira:
        hint_parts.append(
            "<b>Already had a Jira token but lost it?</b> You cannot read an existing one "
            "back — create a new one. Old tokens keep working until you revoke them, so "
            "making another is safe.")
    hint_parts.append(
        "Your password manager can fill these. Every secret is checked against its own API "
        "before anything is kept, and stored in your OS keyring only, never in a file. If "
        "one is rejected the reason appears here and you can retry without restarting.")
    hint = "<br><br>".join(hint_parts)

    result = {}

    def submit(values):
        # Validate every section BEFORE persisting any of it. Storing Jira and then
        # rejecting Postman left the page saying nothing was saved while the Jira
        # half already had been - true, but not what the user was told.
        jira_probe = None
        postman_key = None
        postman_enabled = False

        if want_jira:
            jira_probe = jira_auth.Creds(values["server"].rstrip("/"), values["login"],
                                         values["token"], "form", creds.cfg,
                                         creds.installation, creds.auth_type)
            ok, detail = jira_auth.validate(jira_probe)
            if not ok:
                return False, f"Jira rejected: {detail}"
            result["who"] = detail

        if want_postman:
            # A hidden field is disabled and therefore absent, so an unticked
            # section cannot smuggle in a prefilled key.
            postman_enabled = bool(values.get("postman_enable"))
            postman_key = (values.get("postman_key") or "").strip()
            if postman_enabled and not postman_key:
                return False, "Tick-and-empty: enter a Postman API key, or untick API testing."
            if postman_enabled:
                if not postman_api.looks_like_key(postman_key):
                    return False, ("That does not look like a Postman API key — they start "
                                   "with PMAK-.")
                ok, detail = postman_api.validate(postman_key)
                if not ok:
                    return False, f"Postman rejected: {detail}"
                result["postman"] = detail

        notes = []
        if want_jira and jira_probe:
            pair = jira_auth.write_config_pair(jira_probe.server, jira_probe.login)
            stored = jira_auth.store_token_in_keyring(jira_probe.login, jira_probe.token)
            notes.append(f"Jira authenticated as {result['who']}. {pair}; token {stored}.")

        if want_postman:
            if postman_enabled:
                stored = postman_api.store_key(postman_key)
                postman_api.record_choice("enabled")
                notes.append(f"Postman authenticated as {result['postman']}; key {stored}.")
            else:
                postman_api.record_choice("declined")
                notes.append("API testing left disabled. Browser journeys are unaffected; "
                             "re-run --setup-postman whenever you want it.")

        return True, " ".join(notes) or "Nothing to store."

    if not local_form.serve(title, target, fields, submit,
                            button="Validate and save", hint=hint,
                            timeout=timeout, no_open=no_open,
                            opener=jira_auth.open_url):
        print(f"\n  NOTHING ENTERED - the form expired after {timeout}s and nothing "
              "was stored.")
        flag = "--setup-jira-rest" if want_jira else "--setup-postman"
        print(f"  Re-run when ready: {me()} {flag}")
        return 1

    if want_jira:
        print(f"\n  VALIDATED as {result.get('who', 'the given account')} and stored.")
    if want_postman:
        print("  Postman: " + (f"enabled as {result['postman']}." if result.get("postman")
                               else "left disabled."))
    print("  Re-run the gate; the affected rows should now read OK.")
    return 0


def _store_jira_rest(server, login, token, creds):
    """Validate then persist a piped token. Shared by the stdin path."""
    probe = jira_auth.Creds(server.rstrip("/"), login, token, "stdin", creds.cfg,
                            creds.installation, creds.auth_type)
    ok, detail = jira_auth.validate(probe)
    if not ok:
        print(f"  REJECTED: {detail}")
        print("\n  Nothing was stored. Check the token was copied whole and that the login "
              "matches\n  the account that created it.")
        return 2
    print(f"  authenticated as {detail}")
    print(f"  {jira_auth.write_config_pair(probe.server, probe.login)}")
    print(f"  token {jira_auth.store_token_in_keyring(probe.login, probe.token)}")
    print("\n  VALIDATED. Re-run the gate; the jira REST row should now read OK.")
    return 0


# --- gate -------------------------------------------------------------------

class Gate:
    def __init__(self):
        self.rows = []
        self.actions = []

    def add(self, state, name, detail):
        self.rows.append((state, name, detail))

    def act(self, text):
        self.actions.append(text)

    def worst(self):
        for state in ("BLOCK", "UNRESOLVED"):
            if any(r[0] == state for r in self.rows):
                return state
        return "PASS"

    def render(self, env):
        width = max((len(r[1]) for r in self.rows), default=0)
        state_width = max((len(r[0]) for r in self.rows), default=0)
        print(f"PREFLIGHT GATE - /jira-test (env: {env})\n")
        for state, name, detail in self.rows:
            print(f"  [{state:<{state_width}}] {name:<{width}}  {detail}")
        if self.actions:
            print()
            for text in self.actions:
                print(f"  {text}")
        counts = {}
        for state, _, _ in self.rows:
            counts[state] = counts.get(state, 0) + 1
        blocking = counts.get("BLOCK", 0)
        unresolved = counts.get("UNRESOLVED", 0)
        verdict = self.worst()
        print()
        print(f"  GATE: {verdict} ({blocking} blocking, {unresolved} unresolved, "
              f"{counts.get('ASK', 0)} to ask)")
        return {"PASS": 0, "UNRESOLVED": 1, "BLOCK": 2}[verdict]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="", help="The main clone /jira-test was invoked from")
    ap.add_argument("--env", default="uat")
    ap.add_argument("--tickets", default="", help="Comma-separated ticket IDs")
    ap.add_argument("--url", default="", help="Explicit base URL (--url flag); not persisted")
    ap.add_argument("--no-fix", action="store_true", help="Diagnose only; create nothing")
    ap.add_argument("--mode", default="browser", choices=["browser", "api", "both"],
                    help="What this ticket needs. 'browser' walks a journey (the default and "
                         "the pre-existing behaviour), 'api' runs a Postman collection, 'both' "
                         "does each - an API call to reach a state, then the browser to "
                         "evidence it visually. Determines which rows the gate checks.")
    ap.add_argument("--set-browser-tool", default="")
    ap.add_argument("--set-env-url", default="")
    ap.add_argument("--setup-jira-rest", action="store_true",
                    help="Guided Jira setup: serves one form for site, login and token, "
                         "validated before storing. Includes the opt-in API testing section "
                         "when that has never been offered on this machine. A token piped on "
                         "stdin is used instead when present.")
    ap.add_argument("--setup-postman", action="store_true",
                    help="Serve the API testing section on its own: a Postman API key, "
                         "validated against /me and stored in the OS keyring. Use when Jira "
                         "is already set up and only API testing needs enabling.")
    ap.add_argument("--server", default="", help="Atlassian site URL, for --setup-jira-rest")
    ap.add_argument("--login", default="", help="Atlassian account email, for --setup-jira-rest")
    ap.add_argument("--no-open", action="store_true",
                    help="Do not open the form in a browser (print its URL instead)")
    ap.add_argument("--install-agent-browser", action="store_true",
                    help="Install agent-browser globally via npm and download its "
                         "browser. Only run this after the user has agreed to it.")
    ap.add_argument("--setup-env-auth", action="store_true",
                    help="Capture an environment login through a single-use form served on "
                         "127.0.0.1 and opened in the user's own browser, so their password "
                         "manager extension can autofill it. Stores it in the OS keyring.")
    ap.add_argument("--form-timeout", type=int, default=180,
                    help="Seconds to wait for the form (default 180)")
    ap.add_argument("--bw-list", action="store_true",
                    help="List Bitwarden CLI candidates for this environment as JSON, without "
                         "passwords. Optional path; requires an unlocked vault.")
    ap.add_argument("--bw-use", default="",
                    help="Store the given Bitwarden item id's credential for this environment")
    ap.add_argument("--confirm-prod", action="store_true",
                    help="Required to use a vault item, or reach a host, that looks like "
                         "production. Never pass this on your own initiative.")
    ap.add_argument("--check-hosts", action="store_true",
                    help="Classify every host a collection and environment would reach, "
                         "before any request is sent. Exit 0 all known-safe, 1 ask the user "
                         "about the hosts listed, 2 production (or a fetch failed).")
    ap.add_argument("--collection", default="", help="Postman collection uid, for --check-hosts")
    ap.add_argument("--environment", default="",
                    help="Postman environment uid, for --check-hosts")
    ap.add_argument("--allow-host", default="",
                    help="Record a host as confirmed non-production, so nobody is asked "
                         "about it again. Only for a 'this is a test environment' answer; "
                         "production confirmations are deliberately never recorded.")
    args = ap.parse_args()

    # In CI, every interactive setup path is a deadlock waiting to happen:
    # --install-agent-browser prompts sudo, the credential flows serve a
    # form and open a browser, Bitwarden lookups need an unlocked vault.
    # Refuse them up front with a message pointing at the workflow env
    # vars they should use instead. Normal preflight (no --setup-*) still
    # runs — it just checks and reports, which is what the workflow needs.
    interactive_flags = {
        "--install-agent-browser": args.install_agent_browser,
        "--setup-jira-rest": args.setup_jira_rest,
        "--setup-env-auth": args.setup_env_auth,
        "--setup-postman": args.setup_postman,
        "--bw-list": args.bw_list,
        "--bw-use": bool(args.bw_use),
    }
    triggered = [f for f, v in interactive_flags.items() if v]
    if triggered and local_form.is_ci():
        sys.stderr.write(
            f"REFUSED in CI: {', '.join(triggered)} needs interactive input, "
            "but CI or GITHUB_ACTIONS is set. In GitHub Actions, provide the "
            "credentials via the workflow's env block:\n"
            "  - Jira REST: JIRA_API_TOKEN, JIRA_EMAIL, JIRA_BASE_URL\n"
            "  - Nacora env logins: NACORA_UAT_USER/PASS, NACORA_HOTFIX_USER/PASS\n"
            "  - Postman: POSTMAN_API_KEY (if API mode is used)\n"
            "  - agent-browser: install it as a workflow step "
            "(npm install -g agent-browser@0.35.1)\n"
        )
        return 2

    if args.install_agent_browser:
        return install_agent_browser()

    if args.setup_env_auth or args.bw_list or args.bw_use:
        if not args.repo and not args.url:
            ap.error("--repo (or --url) is required for the credential modes")
        repo = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd()
        if args.setup_env_auth:
            return setup_env_auth(repo, args.env, args.url, args.form_timeout,
                                  args.no_open)
        if args.bw_list:
            return bw_list(args.env, repo, args.url)
        return bw_use(args.env, repo, args.url, args.bw_use, args.confirm_prod)

    if args.setup_jira_rest or args.setup_postman:
        sections = set()
        if args.setup_jira_rest:
            sections.add("jira")
            # A colleague updating from a version without API testing has never
            # seen that section, so fold it into the same page rather than making
            # them discover a second command. Once they have answered either way,
            # the section stops appearing here.
            if not postman_api.offered_current_schema():
                sections.add("postman")
        if args.setup_postman:
            sections.add("postman")
        return setup_page(sections, args.server, args.login, args.no_open,
                          args.form_timeout)

    if not args.repo:
        ap.error("--repo is required except with --setup-jira-rest/--setup-postman")
    repo = Path(args.repo).expanduser().resolve()
    fix = not args.no_fix
    gate = Gate()

    if args.allow_host:
        message = add_confirmed_host(resolve_config(repo), args.allow_host)
        print(message)
        return 2 if message.startswith("REFUSED") else 0

    if args.check_hosts:
        return check_hosts(repo, args.collection, args.environment, args.confirm_prod)

    # --- persistence modes: do the write, report it, and stop ---------------
    if args.set_browser_tool or args.set_env_url:
        path = resolve_config(repo)
        results = []
        if args.set_browser_tool:
            results.append(set_browser_tool(path, args.set_browser_tool))
        if args.set_env_url:
            results.append(set_env_url(path, args.env, args.set_env_url))
        for result in results:
            print(result)
        return 2 if any(r.startswith("REFUSED") for r in results) else 0

    # --- repo ---------------------------------------------------------------
    # Not being in a repo is a limitation, not a failure. A collection-based API
    # test needs no checkout whatsoever, and blocking it on git-ness enforced the
    # cheap condition (is cwd a repo) while never checking the expensive one (is
    # it the *right* repo for this ticket). Artifacts and config fall back to a
    # user-level directory instead.
    top, repo_ok = repo_root(repo)
    rc_raw, top_raw = git(repo, "rev-parse", "--show-toplevel")
    home_repo = not repo_ok and rc_raw == 0 and bool(top_raw)

    if repo_ok:
        gate.add("OK", "repo", top)
    else:
        if home_repo:
            reason = ("resolved to your home directory, which is a git repo but not a "
                      "project clone")
        else:
            reason = f"{repo} is not a git repository"
        gate.add("WARN", "repo", f"{reason}; artifacts and config fall back to {USER_ROOT}")
        gate.act(f"NOTE: artifacts go to {USER_ROOT}/<TICKET>/test/ and config to "
                 f"{USER_ROOT}/{USER_CONFIG_NAME}; nothing is written into a repo. A "
                 "collection-based API test needs no checkout at all. A browser journey, or "
                 "an API test synthesised from the code, does read the repo - pass "
                 "--repo <path> when the ticket's code lives in a sibling clone.")

    # --- browser ------------------------------------------------------------
    needs_browser = args.mode in ("browser", "both")
    needs_api = args.mode in ("api", "both")

    found = next(((binary, name) for binary, name in BROWSERS if shutil.which(binary)), None)
    if not needs_browser:
        gate.add("OK", "browser", "not needed in api mode - nothing to drive")
    elif found and found[1] == "agent-browser":
        version = ""
        try:
            out = subprocess.run(["agent-browser", "--version"], capture_output=True,
                                 text=True, timeout=15)
            first = ((out.stdout or "") + (out.stderr or "")).strip().splitlines()
            version = first[0] if first else ""
        except Exception:
            pass
        gate.add("OK", "browser", version or "agent-browser")
        gate.act("Use agent-browser even if a browser MCP server is also connected - "
                 "the journey steps are written against its accessibility snapshot.")
    elif found:
        gate.add("ASK", "browser", f"{found[1]} present, agent-browser is NOT installed"
                                   + ("" if shutil.which("npm") else "; npm also missing"))
        gate.act(f"MUST: agent-browser is the tool this skill is written for. Ask the user "
                 f"with AskUserQuestion whether to install it FOR them, offering: install now, "
                 f"continue with {found[1]}, or pause. On approval run:\n"
                 f"    {me()} --install-agent-browser\n"
                 "  Do not skip the offer, and do not install without asking.")
    else:
        gate.add("UNRESOLVED", "browser", "no local browser automation binary"
                                          + ("" if shutil.which("npm") else "; npm missing too"))
        gate.act("MUST: check your own tool list for a browser MCP server (mcp__playwright__*, "
                 "chrome-devtools, puppeteer). Either way, ask the user with AskUserQuestion "
                 "whether to install agent-browser FOR them rather than handing them commands "
                 "and stopping. On approval run:\n"
                 f"    {me()} --install-agent-browser\n"
                 "  If they decline and no browser MCP is connected, STOP. Never substitute "
                 "curl or WebFetch for a browser.")

    # --- jira reading -------------------------------------------------------
    if shutil.which("jira"):
        gate.add("OK", "jira read", "jira CLI present (MCP getJiraIssue still preferred)")
    else:
        gate.add("UNRESOLVED", "jira read", "no jira CLI; MCP is invisible to a shell")
        gate.act("MUST: confirm an Atlassian MCP getJiraIssue tool exists in your tool list. "
                 "If not, STOP - the acceptance criteria are unreadable and everything "
                 "downstream depends on them.")

    # --- jira REST credentials (non-negotiable: screenshots need them) ------
    creds = jira_auth.resolve()
    if not creds.complete:
        # An api-only run has no screenshots, so the reason REST is non-negotiable
        # elsewhere - there being no MCP attachment-upload tool - does not apply.
        # The comment can go through the Atlassian MCP instead. Still a gap worth
        # closing, but not one that should stop a run whose evidence is text.
        if args.mode == "api":
            gate.add("WARN", "jira REST", f"missing {', '.join(creds.missing)}; api-mode "
                                          "evidence is text, so this is not blocking")
            gate.act("ACTION: post the comment with the Atlassian MCP "
                     "addCommentToJiraIssue instead - jira_test_comment.py needs REST. If "
                     "this ticket turns out to need a screenshot after all, stop and set "
                     f"credentials up first:\n    {me()} --setup-jira-rest")
        else:
            gate.add("BLOCK", "jira REST", f"missing {', '.join(creds.missing)}")
            gate.act(setup_hint(creds))
    else:
        ok, detail = jira_auth.validate(creds)
        if ok:
            gate.add("OK", "jira REST", f"{detail} via {creds.token_source}")
        else:
            gate.add("BLOCK", "jira REST", f"credentials present but rejected: {detail}")
            gate.act(setup_hint(creds))

    # --- Bitwarden CLI: reported, never required -----------------------------
    # Purely a shortcut when the user already has it. Its absence is normal and
    # must never turn into a recommendation to install anything.
    bw = env_auth.bw_state()
    if bw == "unavailable":
        gate.add("OK", "bitwarden cli", "not installed - optional, the local form covers this")
    elif bw == "unlocked":
        gate.add("OK", "bitwarden cli", f"{env_auth.bw_version()}, vault unlocked")
    else:
        gate.add("OK", "bitwarden cli", f"{env_auth.bw_version()}, vault {bw}")

    # --- API testing (Postman) ----------------------------------------------
    # Opt-in, and its absence must never block a browser run. The standing row is
    # how someone later works out why an API ticket will not go; the one-time
    # prose notice is emitted by the skill, not here.
    choice = postman_api.postman_choice()
    pm_key = postman_api.read_key()

    if not needs_api:
        if not postman_api.offered_current_schema():
            gate.add("ASK", "postman", "API testing is new in this version and not set up")
            gate.act("NOTE: mention this ONCE, in one line, then carry on with the browser "
                     "run - it is not needed here. Something like: \"/jira-test can now test "
                     "API tickets through Postman; not set up on this machine. Say the word "
                     "and I'll open the setup page.\" Do not interrupt and do not open "
                     "anything.\n"
                     f"    {me()} --setup-postman")
            # Record the offer here rather than trusting the notice to be shown
            # once. Whether the agent actually said it cannot be observed, and a
            # reminder that reappears every run is one people learn to skip.
            if fix:
                postman_api.record_choice("deferred")
        elif choice == "enabled" and pm_key:
            gate.add("OK", "postman", f"enabled via {postman_api.key_source()} (unused in "
                                      "browser mode)")
        elif choice == "enabled":
            # Opted in, but the key has since gone from the keyring. Saying
            # "disabled" here would send someone looking for a toggle they never
            # switched off.
            gate.add("OK", "postman", "enabled, but no key found - it was removed or the "
                                      "keyring is locked (only matters for API tickets)")
        else:
            gate.add("OK", "postman", "API testing disabled - browser journeys only")
    else:
        if not pm_key:
            gate.add("BLOCK", "postman",
                     "API testing is required for this ticket but no Postman API key is set")
            gate.act("STOP: offer to open the setup page, then continue this run once it is "
                     "stored - the user does not need to re-invoke /jira-test:\n"
                     f"    {me()} --setup-postman\n"
                     "  Give the Bash call a timeout above --form-timeout. If they decline, "
                     "say plainly that the API criteria cannot be evidenced and stop; do not "
                     "fall back to guessing from the code.")
        else:
            ok, detail = postman_api.validate(pm_key)
            if ok:
                gate.add("OK", "postman", f"{detail} via {postman_api.key_source()}")
            else:
                gate.add("BLOCK", "postman", f"key present but rejected: {detail}")
                gate.act("STOP: the Postman key no longer works. Re-run the setup page:\n"
                         f"    {me()} --setup-postman")

        # newman is fetched on demand, so npm is the only prerequisite - and in api
        # mode there is no agent-browser step to have surfaced its absence.
        if postman_run.npm_available():
            gate.add("OK", "npm", "present - newman is fetched on demand, nothing installed")
        else:
            gate.add("BLOCK", "npm", "npm not found; newman cannot be fetched")
            gate.act("STOP: install Node (which brings npm), then re-run the gate. Do not "
                     "hand-roll HTTP calls in place of newman: a collection carries scripts, "
                     "chained variables and auth helpers that a bare request loop drops.")

    installation = creds.installation
    if installation and installation.lower() != "cloud":
        gate.add("WARN", "jira flavour", f"installation: {installation} (not Cloud)")
        gate.act("WARNING: jira_test_comment.py is Jira Cloud only (needs /rest/api/3 + ADF). "
                 "On Server/DC post with /rest/api/2 wiki markup - !screenshot.png! renders "
                 "inline there natively.")

    # --- git excludes -------------------------------------------------------
    if not repo_ok:
        gate.add("OK", "git exclude", "not applicable - nothing is written inside a repo")
    else:
        rc, common = git(repo, "rev-parse", "--git-common-dir")
        common_dir = Path(common) if rc == 0 and os.path.isabs(common) else repo / (common if rc == 0 else ".git")
        exclude = common_dir / "info" / "exclude"
        lines = exclude.read_text().splitlines() if exclude.exists() else []

        missing = []
        for pattern in EXCLUDE_PATTERNS:
            rc_ignored, _ = git(repo, "check-ignore", "-q", pattern)
            if rc_ignored == 0 or pattern in lines:
                continue
            missing.append(pattern)

        if not missing:
            gate.add("OK", "git exclude", f"{', '.join(EXCLUDE_PATTERNS)} excluded")
        elif fix:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a") as handle:
                handle.write("\n" + "\n".join(missing) + "\n")
            gate.add("FIXED", "git exclude", f"added {', '.join(missing)} to {exclude}")
        else:
            gate.add("ASK", "git exclude", f"not excluded: {', '.join(missing)}")

    # --- artifact directories ----------------------------------------------
    artifact_root = (repo / "tasks") if repo_ok else USER_ROOT
    tickets = [t.strip().upper() for t in args.tickets.split(",") if t.strip()]
    if not tickets:
        gate.add("ASK", "artifact dirs",
                 f"no --tickets given; create {artifact_root}/<ID>/test/ per ticket")
    else:
        made = []
        for ticket in tickets:
            target = artifact_root / ticket / "test"
            if target.is_dir():
                continue
            if fix:
                target.mkdir(parents=True, exist_ok=True)
                made.append(ticket)
        shown = f"{artifact_root}/<{','.join(tickets)}>/test/"
        if made:
            gate.add("FIXED", "artifact dirs", f"created {shown}")
        else:
            gate.add("OK", "artifact dirs", f"{shown} ready")

    # --- config file --------------------------------------------------------
    path = resolve_config(repo)
    if path.exists():
        text = path.read_text()
        gate.add("OK", "config", str(path))
    elif fix:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Carry over this skill's keys from a legacy orchestrator.md exactly once.
        # Starting empty in a repo that already had a populated multi-environment
        # block would silently lose it and re-ask per environment.
        tool, envs = orchestrator_config(repo) if repo_ok else (None, None)
        body = HEADER
        if tool:
            body += f"browser_tool: {tool}\n"
        if envs:
            body += f"environments:\n{envs}\n"
        path.write_text(body)
        text = path.read_text()
        if tool or envs:
            carried = ", ".join(filter(None, [
                "browser_tool" if tool else None,
                "environments" if envs else None]))
            gate.add("FIXED", "config", f"created {path}; migrated {carried} "
                                        "from orchestrator.md (read once, never again)")
        else:
            gate.add("FIXED", "config", f"created {path}")
    else:
        text = ""
        gate.add("ASK", "config", f"{path} does not exist")

    tool = yaml_scalar(text, "browser_tool")
    if tool:
        gate.add("OK", "browser_tool", f"{tool} (persisted; honour it, skip the recommendation)")
    else:
        gate.add("ASK", "browser_tool", "not persisted; record it once resolved "
                                        "(--set-browser-tool)")

    gate.act("note: config is .claude/jira-test.yml only - orchestrator.md is never read or "
             "written. /jira-test is standalone; never run /setup-repo for the user.")

    # --- environment URL ----------------------------------------------------
    url = args.url or find_env_url(text, args.env)
    reachable = False
    if not url:
        gate.add("ASK", "env url", f"environments.{args.env}.url unset - resolve in Step 0")
    else:
        status = probe(url)
        source = "--url" if args.url else "config"
        if status is None:
            gate.add("BLOCK", "env url", f"{url} did not respond ({source})")
            gate.act("STOP: the environment is unreachable. Report that and stop - it is not "
                     "a ticket failure.")
        elif status >= 500:
            gate.add("WARN", "env url", f"{url} -> HTTP {status} ({source})")
            gate.act("The environment answered with a server error. Confirm it is usable "
                     "before trusting any verdict.")
            reachable = True
        else:
            gate.add("OK", "env url", f"{url} -> HTTP {status} ({source})")
            reachable = True

    # --- environment login credentials --------------------------------------
    # Asked here or not at all: a credential prompt that arrives mid-journey has
    # already wasted the walk it interrupts.
    if url and reachable:
        env_auth_row(gate, args.env, url, find_env_scalar(text, args.env, "auth"))

    return gate.render(args.env)


def env_auth_row(gate, env, url, configured):
    """Does the journey need a login, and do we already have one?"""
    host = env_auth.host_of(url)
    stored = env_auth.load(env, host)

    if (configured or "").lower() in ("none", "no", "false", "public"):
        gate.add("OK", "env auth", f"auth: {configured} in config - journey treated as public")
        return

    if stored:
        gate.add("OK", "env auth", f"credential for {host} in the OS keyring "
                                   f"(user {stored['username']})")
        return

    state, detail = env_auth.detect_login_wall(url)
    if state == "open":
        gate.add("OK", "env auth", "no HTTP-level login wall - "
                                   "re-check once in the browser (SPAs redirect in JS)")
        gate.act("note: the env auth probe is HTTP-only, so a single-page app that bounces to "
                 "/login in JavaScript reads as open. Right after your first `agent-browser "
                 "open`, check whether the app landed on a login page; if it did, set up a "
                 f"credential then - still before walking any step:\n"
                 f"    {me()} --setup-env-auth --env {env}")
        return
    if state == "unknown":
        gate.add("WARN", "env auth", f"could not tell whether a login is required - {detail}")
        gate.act("If the journey bounces to a login page, set up a credential then rather "
                 f"than guessing now:\n    {me()} --setup-env-auth --env {env}")
        return

    # A wall, and nothing stored. This is the one case worth interrupting for,
    # and now is the cheap moment to do it.
    gate.add("ASK", "env auth", f"login required ({detail}) and no stored credential")
    bw = env_auth.bw_state()
    if bw == "unlocked":
        gate.act(f"A login is required. Bitwarden CLI is unlocked, so offer BOTH paths and let "
                 f"the user choose:\n"
                 f"    (a) list vault candidates, present them, then store the chosen one:\n"
                 f"        {me()} --bw-list --env {env}\n"
                 f"    (b) the local autofill form, if they would rather type or their vault "
                 f"has no match:\n"
                 f"        {me()} --setup-env-auth --env {env}")
    elif bw == "locked":
        gate.act(f"A login is required. Bitwarden CLI is installed but locked. Offer either:\n"
                 f"    (a) unlock and list, which they run themselves so the session key stays "
                 f"out of the transcript:\n"
                 f"        BW_SESSION=$(bw unlock --raw) {me()} --bw-list --env {env}\n"
                 f"    (b) the local autofill form:\n"
                 f"        {me()} --setup-env-auth --env {env}")
    else:
        gate.act(f"A login is required. Use the local autofill form - it opens in the user's own "
                 f"browser so their password manager extension can fill it:\n"
                 f"    {me()} --setup-env-auth --env {env}\n"
                 "  Do NOT ask for a password in chat, and do not mention Bitwarden CLI as "
                 "something they ought to install - it is optional and merely a shortcut when "
                 "already present.")


if __name__ == "__main__":
    sys.exit(main())
