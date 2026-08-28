"""Execute a Postman collection with newman and turn the result into evidence.

newman rather than a hand-rolled HTTP loop: a real collection carries pre-request
and test scripts, `{{variable}}` templating, auth helpers and values chained from
one response into the next request. Reimplementing that is fine on a three-request
collection and wrong on a twenty-eight-request policy-creation flow.

newman is not installed and does not need to be — `npm exec --yes -- newman`
fetches it on demand. Anyone who installed Claude Code or agent-browser through
npm already has the only prerequisite.

**The fetched environment holds live credentials.** So the collection and
environment are written to a 0700 temporary directory and removed in a finally
block, and nothing is left in the repo or in /tmp with default permissions.
"""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

# Long enough for a chained flow against a slow UAT box, short enough that a hung
# request does not hold a test run open indefinitely.
DEFAULT_TIMEOUT = 300
BODY_PREVIEW = 1500
# Bodies above this are not parsed, to keep one runaway response from being held
# in memory twice. Assertions on a 4MB payload want a different approach anyway.
JSON_PARSE_CAP = 2_000_000


def npm_available():
    return bool(shutil.which("npm"))


def run(collection, environment=None, folder=None, env_overrides=None,
        timeout=DEFAULT_TIMEOUT, extra_args=None):
    """Run a collection. Returns (result, error).

    `collection` and `environment` are the plain dicts as fetched from the Postman
    API — unwrapped, i.e. the value of the "collection"/"environment" key rather
    than the envelope around it.
    """
    if not npm_available():
        return None, ("npm is not installed, so newman cannot be fetched. "
                      "Install Node (which brings npm), then retry.")

    workdir = tempfile.mkdtemp(prefix="jira-test-api-")
    try:
        os.chmod(workdir, 0o700)  # the environment file holds live tokens
        col_path = Path(workdir) / "collection.json"
        col_path.write_text(json.dumps(collection))
        cmd = ["npm", "exec", "--yes", "--", "newman", "run", str(col_path),
               "--reporters", "cli,json",
               "--reporter-json-export", str(Path(workdir) / "report.json"),
               "--reporter-cli-no-banner"]
        if environment:
            env_path = Path(workdir) / "environment.json"
            env_path.write_text(json.dumps(environment))
            os.chmod(env_path, 0o600)
            cmd += ["-e", str(env_path)]
        if folder:
            cmd += ["--folder", folder]
        # env_overrides land in argv, which any local user can read via `ps`. Fine
        # for a base URL or an id; never put a token here. Secrets belong in the
        # environment file, which is written 0600 into a 0700 directory below.
        for key, value in (env_overrides or {}).items():
            cmd += ["--env-var", f"{key}={value}"]
        cmd += list(extra_args or [])

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=timeout, cwd=workdir)
        except subprocess.TimeoutExpired:
            return None, f"newman did not finish within {timeout}s"

        report_path = Path(workdir) / "report.json"
        if not report_path.exists():
            detail = (proc.stderr or proc.stdout or "").strip()[-600:]
            return None, f"newman produced no report (exit {proc.returncode}): {detail}"

        raw = json.loads(report_path.read_text())
        result = summarise(raw)
        # newman exits non-zero when assertions fail, which is a test result
        # rather than a tooling error, so the exit code is reported and not
        # treated as a failure to run.
        result["exit_code"] = proc.returncode
        result["cli_tail"] = (proc.stdout or "").strip()[-1200:]
        return result, None
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def summarise(raw):
    """Flatten newman's JSON report into what a test comment needs."""
    run_data = (raw or {}).get("run") or {}
    stats = run_data.get("stats") or {}
    calls = []

    for execution in run_data.get("executions") or []:
        item = execution.get("item") or {}
        request = execution.get("request") or {}
        response = execution.get("response") or {}

        url = request.get("url")
        if isinstance(url, dict):
            # `raw` is the resolved URL when newman provides it; reconstructing
            # from protocol/host/path is the fallback, and printing "https:" for
            # a URL that failed to parse is worse than printing nothing.
            shown = url.get("raw") or ""
            if not shown:
                host = url.get("host")
                host = ".".join(host) if isinstance(host, list) else str(host or "")
                path = "/".join(str(seg) for seg in (url.get("path") or []))
                shown = f"{url.get('protocol', 'https')}://{host}/{path}" if host else ""
        else:
            shown = str(url or "")

        body = ""
        stream = response.get("stream") or {}
        if isinstance(stream, dict) and stream.get("data") is not None:
            try:
                body = bytes(stream["data"]).decode("utf-8", "replace")
            except Exception:
                body = ""
        elif isinstance(response.get("body"), str):
            body = response["body"]

        assertions = []
        for a in execution.get("assertions") or []:
            assertions.append({"name": a.get("assertion"),
                               "failed": bool(a.get("error"))})

        # Parse the *whole* body, not the display preview. A list endpoint easily
        # exceeds the preview cap, and parsing the truncated text fails on every
        # one of them — which would silently push assertions back to substring
        # matching on prose.
        parsed = None
        if body and len(body) <= JSON_PARSE_CAP:
            try:
                parsed = json.loads(body)
            except Exception:
                parsed = None

        calls.append({
            "name": item.get("name") or shown,
            "method": (request.get("method") or "GET").upper(),
            "url": shown,
            "status": response.get("code"),
            "status_text": response.get("status"),
            "time_ms": response.get("responseTime"),
            "size": response.get("responseSize"),
            "body_preview": body[:BODY_PREVIEW],
            "body_truncated": len(body) > BODY_PREVIEW,
            "json": parsed,
            "assertions": assertions,
            "error": (execution.get("requestError") or None),
        })

    failures = []
    for f in run_data.get("failures") or []:
        failures.append({
            "name": ((f.get("source") or {}).get("name")
                     or (f.get("error") or {}).get("test") or "failure"),
            "message": (f.get("error") or {}).get("message") or "",
        })

    return {
        "calls": calls,
        "failures": failures,
        "totals": {
            "requests": (stats.get("requests") or {}).get("total", 0),
            "failed_requests": (stats.get("requests") or {}).get("failed", 0),
            "assertions": (stats.get("assertions") or {}).get("total", 0),
            "failed_assertions": (stats.get("assertions") or {}).get("failed", 0),
        },
    }


def call_failed(call):
    """Whether one call counts as a failure.

    Defined here and imported by the comment builder rather than implemented
    twice: two copies of this predicate drifting apart would mean a run reported
    green in one place and red in the other.

    A 4xx/5xx or a missing response is a failure even with no assertion attached.
    Reporting a 500 as a pass because nobody wrote an expectation for it is the
    worst outcome available.
    """
    call = call or {}
    status = call.get("status")
    if any(a.get("failed") for a in call.get("assertions") or []):
        return True
    if call.get("error"):
        return True
    if status is None:
        return True
    return isinstance(status, int) and status >= 400


def to_section(result, heading, paragraphs=None, details=None, status=None):
    """Turn a run result into a report.json section, `calls` included.

    Exists so nobody hand-transcribes status codes and assertion outcomes out of
    a run result and into a report. That transcription has no upside and one
    failure mode that matters: writing a failed call down as a passing one.

    Body excerpts are passed through untrimmed. Truncation belongs to the comment
    builder alone: when both trimmed, this one silently cut the text to exactly the
    length at which the builder's "... truncated" marker stops being added, so a
    clipped response rendered on the ticket as though it were the whole thing.
    """
    calls = []
    for call in (result or {}).get("calls") or []:
        excerpt = call.get("body_preview") or ""
        calls.append({
            "method": call.get("method"),
            "url": call.get("url"),
            "status": call.get("status"),
            "status_text": call.get("status_text"),
            "time_ms": call.get("time_ms"),
            "assertions": call.get("assertions") or [],
            "body_excerpt": excerpt,
            "error": call.get("error"),
        })

    if status is None:
        status = "FAIL" if any(call_failed(c) for c in calls) else "PASS"

    section = {"heading": heading, "status": status, "calls": calls}
    if paragraphs:
        section["paragraphs"] = list(paragraphs)
    if details:
        section["details"] = list(details)
    return section


def json_body(call):
    """A call's response parsed as JSON, or None. Assertions read fields off this
    rather than substring-matching the raw text. Parsed from the full body during
    summarise, so it is unaffected by the display preview's truncation."""
    return (call or {}).get("json")


def synth_collection(name, requests, auth_header=None):
    """Build a throwaway collection for endpoints that have no authored one.

    `requests` is a list of dicts: {name, method, url, headers?, body?}. Nothing
    here is ever uploaded to Postman — it is written to a temp file, run, and
    deleted, so a test run leaves no debris in a shared workspace.
    """
    items = []
    for spec in requests:
        headers = [{"key": k, "value": v}
                   for k, v in (spec.get("headers") or {}).items()]
        if auth_header and not any(h["key"].lower() == "authorization" for h in headers):
            headers.append({"key": "Authorization", "value": auth_header})
        item = {
            "name": spec.get("name") or spec["url"],
            "request": {
                "method": (spec.get("method") or "GET").upper(),
                "header": headers,
                # A plain string, not {"raw": ...}. newman rejects a url object
                # carrying only `raw` with "request url is empty" — the parsed
                # form needs host/path split out, and a string is normalised for
                # us, variables and all.
                "url": spec["url"],
            },
        }
        if spec.get("body") is not None:
            item["request"]["body"] = {
                "mode": "raw",
                "raw": spec["body"] if isinstance(spec["body"], str)
                       else json.dumps(spec["body"]),
                "options": {"raw": {"language": "json"}},
            }
            if not any(h["key"].lower() == "content-type" for h in headers):
                headers.append({"key": "Content-Type", "value": "application/json"})
        if spec.get("tests"):
            item["event"] = [{"listen": "test",
                              "script": {"type": "text/javascript",
                                         "exec": spec["tests"]}}]
        items.append(item)

    return {
        "info": {
            "name": name,
            "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
            "description": ("Synthesised by /jira-test. Not authored by a human and "
                            "never uploaded to Postman."),
        },
        "item": items,
    }
