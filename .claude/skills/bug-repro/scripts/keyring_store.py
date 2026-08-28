"""OS keyring access, shared by every credential this plugin stores.

Three kinds of secret now live here — the Jira API token, per-environment login
credentials, and the Postman API key — and none of them belongs to any of the
others. The helpers used to sit in `jira_auth`, which meant `env_auth` reached
through a Jira module to store an environment password. Same code, misleading
call site.

The keyring matters more than it looks. Every Bash tool call is a fresh shell, so
an `export` a user runs in their own terminal is invisible to the session, and one
exported inside a tool call does not survive to the next. A keyring secret is
readable from any shell and never sits in plaintext on disk or in shell history.

Backends: `security` on macOS, `secret-tool` (libsecret) on Linux. When neither
exists, storage is unavailable and the caller falls back to telling the user to
export a variable instead.
"""

import os
import re
import shutil
import subprocess
import sys


def backend():
    if sys.platform == "darwin" and shutil.which("security"):
        return "security"
    if shutil.which("secret-tool"):
        return "secret-tool"
    return None


def _env_key(service, account):
    """Env var name for a (service, account) pair. Uppercased, non-alnum → _.

    Example: (jira-test-env-credential, uat@nacora-bo.i2go.io) →
    KEYRING_JIRA_TEST_ENV_CREDENTIAL_UAT_NACORA_BO_I2GO_IO. Not pretty, but
    unambiguous, and no operator ever types this by hand — the CI workflow
    exports it, this reads it.
    """
    slug = re.sub(r"[^A-Za-z0-9]+", "_", f"{service}_{account}").strip("_")
    return f"KEYRING_{slug.upper()}"


def get(service, account):
    """Read a secret, or None.

    Lookup order: env var → OS keyring → None. The env-var layer exists so
    headless environments (GitHub Actions, docker, ...) can inject
    credentials the same way local users get them from the OS keyring. No
    behaviour change locally when the env var is not set.
    """
    envvar = _env_key(service, account)
    from_env = os.environ.get(envvar)
    if from_env:
        return from_env

    which = backend()
    try:
        if which == "security":
            out = subprocess.run(
                ["security", "find-generic-password", "-a", account,
                 "-s", service, "-w"],
                capture_output=True, text=True, timeout=15)
        elif which == "secret-tool":
            out = subprocess.run(
                ["secret-tool", "lookup", "service", service, "account", account],
                capture_output=True, text=True, timeout=15)
        else:
            return None
    except Exception:
        return None
    secret = (out.stdout or "").strip()
    return secret if out.returncode == 0 and secret else None


def store(service, account, secret, label):
    """Store a secret. Returns a human-readable status string."""
    which = backend()
    if not which:
        return ("no OS keyring available (need `security` on macOS or "
                "`secret-tool` on Linux); nothing stored")
    try:
        if which == "security":
            # -U updates an existing item instead of erroring on a duplicate.
            # `security` has no stdin mode, so the secret goes via argv here; it
            # is still never written to a file.
            out = subprocess.run(
                ["security", "add-generic-password", "-a", account,
                 "-s", service, "-w", secret, "-U"],
                capture_output=True, text=True, timeout=15)
        else:
            out = subprocess.run(
                ["secret-tool", "store", f"--label={label}",
                 "service", service, "account", account],
                input=secret, capture_output=True, text=True, timeout=15)
    except Exception as exc:
        return f"could not store: {exc}"
    if out.returncode != 0:
        return f"could not store: {(out.stderr or '').strip()[:200]}"
    return f"stored in the OS keyring ({which}, account {account})"
