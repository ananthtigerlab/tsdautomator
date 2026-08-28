"""Build a throwaway Postman request from a deployed API's own schema.

For the case where a ticket's endpoint has no authored collection. Rather than
inferring routes from source - which at the scale of a real backend means reading
hundreds of url modules and guessing - this asks the running service what it
serves. drf-yasg, drf-spectacular and FastAPI all publish a schema, and the one on
the environment under test is authoritative in a way a branch checkout is not.

A useful side effect: the skill otherwise has no way to tell whether a change is
deployed, and says so. If an endpoint is absent from the live schema it is not
deployed, which is a precise BLOCKED rather than a FAIL that is really stale code.

**This module builds requests, never expectations.** `operation_request` returns no
`tests`. Deriving the expected response from the same schema the implementation
generated would make the test circular - it would assert that the code agrees with
itself and pass no matter what the ticket asked for. Assertions come from the
acceptance criteria, and the caller writes them.

Nothing here is uploaded to Postman. The result is written to a temp file, run by
newman, and deleted.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

# Ordered by how likely each is to be the schema rather than a UI page. drf-yasg
# mounts the JSON at whatever the project chose, so this is a probe list and not a
# convention: /api/v3/docs/ is where one real deployment serves it.
SCHEMA_PATHS = (
    "/api/v3/docs/",
    "/api/v3/swagger.json",
    "/api/v3/swagger/?format=openapi",
    "/swagger.json",
    "/api/swagger.json",
    "/api/docs/",
    "/openapi.json",
    "/api/openapi.json",
    "/api/schema/",
    "/docs/",
)

METHODS = ("get", "post", "put", "patch", "delete")
MAX_SCHEMA_BYTES = 20_000_000


def fetch_schema(base_url, timeout=60):
    """(spec, schema_url, error). Tries the probe list and returns the first hit."""
    base = (base_url or "").rstrip("/")
    if not base:
        return None, None, "no base URL given"
    tried = []
    for path in SCHEMA_PATHS:
        url = base + path
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as res:
                raw = res.read(MAX_SCHEMA_BYTES)
            spec = json.loads(raw)
        except urllib.error.HTTPError as exc:
            tried.append(f"{path} -> HTTP {exc.code}")
            continue
        except json.JSONDecodeError:
            # A docs *page* rather than the schema behind it. Common, and not an
            # error worth surfacing on its own.
            tried.append(f"{path} -> not JSON")
            continue
        except Exception as exc:
            tried.append(f"{path} -> {type(exc).__name__}")
            continue
        if isinstance(spec, dict) and (spec.get("swagger") or spec.get("openapi")):
            return spec, url, None
        tried.append(f"{path} -> JSON but not a schema")
    return None, None, ("no OpenAPI schema found. Tried: " + "; ".join(tried))


def base_path(spec):
    """The prefix the schema's paths hang off, for both Swagger 2 and OpenAPI 3."""
    if spec.get("basePath"):
        return "/" + str(spec["basePath"]).strip("/")
    servers = spec.get("servers") or []
    if servers:
        parsed = urllib.parse.urlsplit(str(servers[0].get("url") or ""))
        if parsed.path:
            return "/" + parsed.path.strip("/")
    return ""


def find_operations(spec, hint, method=None):
    """Operations whose path matches `hint`, best first.

    Returns [(path, method, operation, confidence)] where confidence is "exact",
    "suffix" or "contains". Ranked and plural on purpose: presenting one guessed
    endpoint hides the right one, which is worse than presenting a shortlist.
    """
    want = (hint or "").strip().strip("/").lower()
    if not want:
        return []
    wanted_method = (method or "").lower() or None
    out = []
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        low = path.strip("/").lower()
        if low == want:
            confidence = "exact"
        elif low.endswith(want):
            confidence = "suffix"
        elif want in low:
            confidence = "contains"
        else:
            continue
        for verb in METHODS:
            if verb not in item:
                continue
            if wanted_method and verb != wanted_method:
                continue
            out.append((path, verb.upper(), item[verb], confidence))
    order = {"exact": 0, "suffix": 1, "contains": 2}
    out.sort(key=lambda row: (order[row[3]], len(row[0]), row[0], row[1]))
    return out


def auth_header_template(spec, token_var="token"):
    """An Authorization header template matching the schema's security scheme.

    Only ever a *template* - the value is a Postman variable, so the real token
    comes from the environment at run time and never passes through here.
    """
    defs = (spec.get("securityDefinitions")
            or ((spec.get("components") or {}).get("securitySchemes")) or {})
    for name, scheme in defs.items():
        if not isinstance(scheme, dict):
            continue
        kind = str(scheme.get("type") or "").lower()
        if kind == "apikey" and str(scheme.get("in") or "").lower() == "header":
            return str(scheme.get("name") or "Authorization"), "{{%s}}" % token_var
        if kind in ("http", "basic") or "bearer" in str(scheme.get("scheme") or "").lower():
            return "Authorization", "Bearer {{%s}}" % token_var
        if "jwt" in name.lower():
            return "Authorization", "{{%s}}" % token_var
    return "Authorization", "{{%s}}" % token_var


def _example_for(schema, spec, depth=0):
    """A minimal placeholder value for a schema node.

    Only used for *required* fields, and only to make a request well-formed enough
    to reach the code under test. These are not expected values and must never be
    asserted on.
    """
    if not isinstance(schema, dict) or depth > 4:
        return None
    if "$ref" in schema:
        ref = str(schema["$ref"]).split("/")[-1]
        target = ((spec.get("definitions") or {}).get(ref)
                  or ((spec.get("components") or {}).get("schemas") or {}).get(ref))
        return _example_for(target, spec, depth + 1) if target else None
    if schema.get("example") is not None:
        return schema["example"]
    if schema.get("enum"):
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "object" or schema.get("properties"):
        props = schema.get("properties") or {}
        required = schema.get("required") or []
        return {key: _example_for(props.get(key) or {}, spec, depth + 1)
                for key in required if key in props}
    if kind == "array":
        return []
    if kind == "integer":
        return 0
    if kind == "number":
        return 0
    if kind == "boolean":
        return False
    fmt = str(schema.get("format") or "")
    if fmt == "date":
        return "2024-01-01"
    if fmt == "date-time":
        return "2024-01-01T00:00:00Z"
    return "string"


def operation_request(spec, path, method, operation, base_var="url",
                      token_var="token", path_values=None, query=None):
    """A request spec for postman_run.synth_collection.

    Returns no `tests` - see the module docstring. Path parameters are filled from
    `path_values` where given and otherwise left as `{{name}}`, so an unresolved
    one shows up as a Postman variable rather than being silently invented.
    """
    prefix = base_path(spec)
    url_path = path if path.startswith("/") else "/" + path

    # Substitute and convert path parameters *before* the base variable is
    # prepended. Doing it afterwards re-wrapped the already-doubled {{url}} into
    # {{{url}}}, which newman then failed to resolve at all.
    for name, value in (path_values or {}).items():
        url_path = url_path.replace("{" + name + "}", str(value))
    # Anything still in {braces} becomes a Postman variable, so an unfilled path
    # parameter surfaces as unresolved rather than sending a literal "{uuid}".
    url_path = re.sub(r"\{([^{}]+)\}", r"{{\1}}", url_path)

    full = "{{" + base_var + "}}" + prefix + url_path

    if query:
        full += ("&" if "?" in full else "?") + urllib.parse.urlencode(query)

    header_name, header_value = auth_header_template(spec, token_var)
    spec_request = {
        "name": operation.get("operationId") or f"{method} {path}",
        "method": method.upper(),
        "url": full,
        "headers": {header_name: header_value},
    }

    body_schema = None
    for param in operation.get("parameters") or []:
        if isinstance(param, dict) and param.get("in") == "body":
            body_schema = param.get("schema")
    if body_schema is None:
        content = ((operation.get("requestBody") or {}).get("content") or {})
        json_ct = content.get("application/json") or {}
        body_schema = json_ct.get("schema")

    if body_schema and method.upper() in ("POST", "PUT", "PATCH"):
        example = _example_for(body_schema, spec)
        if example not in (None, {}):
            spec_request["body"] = json.dumps(example, indent=2)

    return spec_request


def summarise_operation(path, method, operation):
    """One line for presenting a candidate to a human."""
    summary = (operation.get("summary") or operation.get("operationId") or "").strip()
    return f"{method} {path}" + (f" - {summary[:70]}" if summary else "")
