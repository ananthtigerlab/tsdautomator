"""Shared Jira REST credential resolution for /jira-test.

Both the preflight gate and the comment poster need to answer "can we reach
Jira REST, and as whom" identically. Resolution drifting between the two would
mean the gate passes and the post then fails — the exact late failure the gate
exists to prevent — so it lives here once.

Resolution order
----------------
server, login   JIRA_SERVER / JIRA_LOGIN, then the jira-cli config
                (`$JIRA_CONFIG_FILE`, else ~/.config/.jira/.config.yml).
token           JIRA_API_TOKEN, then the OS keyring.

The keyring matters more than it looks. Every Bash tool call is a fresh shell,
so an `export JIRA_API_TOKEN=...` the user runs in their own terminal is not
visible to this session, and one exported inside a tool call does not survive to
the next. A token in the keyring is readable from any shell without ever sitting
in plaintext on disk or in shell history. Storage itself lives in `keyring_store`,
which every credential in this plugin shares.
"""

import base64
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
import keyring_store  # noqa: E402  (sibling module, resolved from this file's dir)

DEFAULT_CONFIG = Path.home() / ".config" / ".jira" / ".config.yml"
KEYRING_SERVICE = "jira-test-api-token"
TOKEN_PAGE = "https://id.atlassian.com/manage-profile/security/api-tokens"

# Last-resort prefill for the setup form. This plugin is used inside one company,
# so defaulting to its site saves every colleague typing the same URL. It is only
# ever a *prefill*: an existing config, a git remote, an explicit --server, or
# anything the user types over it all win, and JIRA_TEST_DEFAULT_SITE overrides it
# for anyone outside that org.
DEFAULT_SITE = os.environ.get("JIRA_TEST_DEFAULT_SITE",
                              "https://tigerlab.atlassian.net")


def config_path():
    """Match jira-cli's own precedence: JIRA_CONFIG_FILE overrides the default."""
    override = os.environ.get("JIRA_CONFIG_FILE")
    return Path(override) if override else DEFAULT_CONFIG


def yaml_scalar(text, key):
    m = re.search(rf"^[ \t]*{re.escape(key)}:[ \t]*(\S+)", text or "", re.M)
    return m.group(1).strip("\"'") if m else None


# --- keyring ----------------------------------------------------------------

def read_token_from_keyring(login):
    return keyring_store.get(KEYRING_SERVICE, login or "default")


def store_token_in_keyring(login, token):
    return keyring_store.store(KEYRING_SERVICE, login or "default", token,
                               "Jira API token (/jira-test)")


# --- resolution -------------------------------------------------------------

class Creds:
    def __init__(self, server, login, token, token_source, cfg, installation, auth_type):
        self.server = server.rstrip("/") if server else None
        self.login = login
        self.token = token
        self.token_source = token_source
        self.cfg = cfg
        self.installation = installation
        self.auth_type = auth_type

    @property
    def missing(self):
        return [name for name, value in (("server", self.server),
                                         ("login", self.login),
                                         ("token", self.token)) if not value]

    @property
    def complete(self):
        return not self.missing


def resolve():
    cfg = config_path()
    text = cfg.read_text() if cfg.exists() else ""

    server = os.environ.get("JIRA_SERVER") or yaml_scalar(text, "server")
    login = os.environ.get("JIRA_LOGIN") or yaml_scalar(text, "login")

    token = os.environ.get("JIRA_API_TOKEN")
    source = "JIRA_API_TOKEN" if token else None
    if not token:
        token = read_token_from_keyring(login)
        source = f"keyring ({keyring_store.backend()})" if token else None

    return Creds(server, login, token, source, cfg,
                 yaml_scalar(text, "installation"), yaml_scalar(text, "auth_type"))


def validate(creds, timeout=20):
    """Confirm the credentials actually work. Returns (ok, detail).

    A token that exists but has expired or been revoked looks identical to a
    working one until the first real call, which on the old flow was after the
    journey had already been walked.
    """
    if not creds.complete:
        return False, f"missing {', '.join(creds.missing)}"
    auth = base64.b64encode(f"{creds.login}:{creds.token}".encode()).decode()
    req = urllib.request.Request(
        f"{creds.server}/rest/api/3/myself",
        headers={"Authorization": f"Basic {auth}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            body = json.loads(res.read() or b"{}")
        return True, body.get("displayName") or body.get("emailAddress") or "authenticated"
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return False, f"HTTP {exc.code} - the token is invalid, expired or revoked"
        return False, f"HTTP {exc.code} from {creds.server}"
    except Exception as exc:
        return False, f"could not reach {creds.server}: {exc}"


def write_config_pair(server, login):
    """Persist the non-secret half into the jira-cli config so it is resolved
    automatically from then on. The token never goes here."""
    cfg = config_path()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    text = cfg.read_text() if cfg.exists() else ""
    changed = []
    for key, value in (("server", server), ("login", login)):
        if not value:
            continue
        if re.search(rf"^[ \t]*{key}:", text, re.M):
            text = re.sub(rf"^([ \t]*){key}:.*$", rf"\1{key}: {value}", text,
                          count=1, flags=re.M)
        else:
            text = text.rstrip("\n") + f"\n{key}: {value}\n" if text.strip() else f"{key}: {value}\n"
        changed.append(key)
    if "installation:" not in text:
        text = text.rstrip("\n") + "\ninstallation: cloud\n"
        changed.append("installation")
    cfg.write_text(text)
    return f"wrote {', '.join(changed)} to {cfg}" if changed else f"no changes to {cfg}"


def guess_server():
    """A best-effort Atlassian site URL, so the user confirms rather than types.

    Sources, in order: an existing config, then any Atlassian host in the git
    remotes (teams often reference their site in repo metadata), then DEFAULT_SITE.
    The last one means the field is effectively never empty for a colleague, while
    staying a prefill anyone can type over.
    """
    text = config_path().read_text() if config_path().exists() else ""
    existing = yaml_scalar(text, "server")
    if existing:
        return existing
    try:
        out = subprocess.run(["git", "remote", "-v"], capture_output=True,
                             text=True, timeout=10)
        m = re.search(r"([a-z0-9-]+)\.atlassian\.net", out.stdout or "", re.I)
        if m:
            return f"https://{m.group(0)}"
    except Exception:
        pass
    return DEFAULT_SITE or None


def open_url(url):
    """Open a URL in the user's browser. Returns True when a handler ran."""
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    if not shutil.which(opener):
        return False
    try:
        subprocess.run([opener, url], capture_output=True, timeout=15)
        return True
    except Exception:
        return False
