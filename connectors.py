"""Sprites connector client (zero-key design).

How a Sprite talks to a provider, verified against official sources:

* A Sprite NEVER holds a provider token. It calls the Sprites gateway and
  the gateway attaches the stored credential on the way out:
  ``https://api.sprites.dev/v1/gateway/<provider>/<connection_id>/<path>``
  Source: https://docs.fly.io/sprites/concepts/connectors
  ("A Sprite calls this URL; Sprites authenticates the call using the
  requesting Sprite's identity, checks the policy, and forwards to the
  provider with the stored credential attached." "The Sprite never holds
  the provider token. It only knows the connector ID and the gateway URL.")
* NO ``Authorization`` header is ever sent from inside the Sprite. The
  gateway identifies the calling Sprite from Fly.io's request signature.
  Gateway calls MUST originate from inside a running Sprite; the same
  call from a laptop or CI gets ``401 unauthorized``.
  Source: same docs page, "Common errors" section.
* Discovery: the agent finds its connectors by calling the gateway list
  endpoint from inside the Sprite. The response tells it which providers
  are connected (with ``gateway_base_url`` and ``usage_snippet``) and
  which are available but not yet set up (with a ``setup_url``).
  Source: same docs page, "Using connectors with a coding agent" section,
  plus the live snorecenter project, which states: "Every outbound call
  discovers its gateway dynamically from
  ``GET https://api.sprites.dev/v1/gateway/list``"
  (https://github.com/itsolaph/snorecenter).
* Access is deny-by-default: a connector with no policy refuses every
  Sprite. Grant access by Sprite name prefix, labels, or allow-all.
  Endpoint allow/block lists exist; block rules are checked first.
  Source: same docs page, "Configuring access" + "Endpoint allow- and
  block-lists" sections.

List shape VERIFIED live 28 Nov 2026 (GET /v1/gateway/list from inside
a Sprite): top-level keys ``available`` (57 providers, no gateway URL)
and ``connections`` (connected only, each with ``provider``,
``gateway_base_url``, ``id`` and ``usage_snippet``).
``discover()`` still parses tolerantly, so a shape change is a visible
error, not a silent wrong call.

This module reads configuration ONLY from environment variables. It never
reads, stores, or sends any API key / token / password.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

# Gateway list endpoint (discovery, called from INSIDE a Sprite, no auth).
# Source: snorecenter README (live project) + Fly docs prose ("calling the
# gateway list endpoint"). Exact response shape: TBD, see module docstring.
DEFAULT_GATEWAY_LIST_URL = "https://api.sprites.dev/v1/gateway/list"

# Gateway base pattern. The provider slug + connection id come from the
# list endpoint (discovery) or from env overrides, never hardcoded per
# provider beyond the documented examples. "github" as a slug is confirmed
# by the example URL in the public Fly research note
# (https://github.com/flotilla-org/flotilla/blob/HEAD/docs/research/2026-08-21-fly-sprites-as-vessel-backend.md):
#   https://api.sprites.dev/v1/gateway/github/conn_gh789abc012/repos/...
# Slugs confirmed live 28 Nov 2026 from the gateway list endpoint:
# "github" (available, not connected yet) and "gemini" (connected, id
# _z300A462bGkbLWzGrCKNg). Discovery makes hardcoded slugs unnecessary
# in practice, but env overrides still accept them.
GATEWAY_BASE = "https://api.sprites.dev/v1/gateway"


class ConnectorError(Exception):
    """A connector call failed (gateway, provider, or config problem)."""

    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body


def _http_json(method, url, json_body=None, timeout=60):
    """One JSON HTTP call. NEVER attaches an Authorization header."""
    data = None
    headers = {"Accept": "application/json"}
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:500]
        raise ConnectorError(
            "%s %s -> HTTP %s: %s" % (method, url, exc.code, body),
            status=exc.code,
            body=body,
        ) from exc
    except urllib.error.URLError as exc:
        raise ConnectorError(
            "%s %s -> network error: %s" % (method, url, exc.reason)
        ) from exc
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConnectorError(
            "%s %s -> non-JSON response: %s" % (method, url, raw[:200])
        ) from exc


def _iter_connection_entries(data):
    """Yield plausible connection-entry dicts from a gateway-list payload.

    TBD: exact top-level shape is unpublished. We accept a bare list, or a
    dict holding a list under any of the obvious keys, and entries nested
    one level under "connection"/"connector".
    """
    candidates = []
    if isinstance(data, list):
        candidates = data
    elif isinstance(data, dict):
        for key in ("connections", "connectors", "providers", "ready",
                    "available", "items", "data"):
            value = data.get(key)
            if isinstance(value, list):
                candidates.extend(value)
        if not candidates and data:
            # Maybe the payload IS one entry, or keyed by provider slug.
            candidates = [data]
    for entry in candidates:
        if isinstance(entry, dict):
            nested = entry.get("connection") or entry.get("connector")
            yield nested if isinstance(nested, dict) else entry


def _entry_provider_slug(entry):
    for key in ("provider", "slug", "type", "name", "id"):
        value = entry.get(key)
        if isinstance(value, str) and value:
            return value.lower()
    return ""


def _entry_gateway_base(entry):
    for key in ("gateway_base_url", "gateway_url", "base_url", "url"):
        value = entry.get(key)
        if isinstance(value, str) and value.startswith("http"):
            return value.rstrip("/")
    return None


def discover_gateway_base(provider, list_url=None, timeout=30):
    """Discover a provider's gateway base URL from inside the Sprite.

    Returns ``(gateway_base_url, entry_keys)`` where ``entry_keys`` is the
    sorted list of keys seen on the matched entry (for debugging / TBD
    shape confirmation). Raises ConnectorError when nothing matches.
    """
    list_url = list_url or os.environ.get(
        "SPRITES_GATEWAY_LIST_URL", DEFAULT_GATEWAY_LIST_URL)
    data = _http_json("GET", list_url, timeout=timeout)
    provider = provider.lower()
    for entry in _iter_connection_entries(data):
        slug = _entry_provider_slug(entry)
        if provider in slug or slug in provider:
            base = _entry_gateway_base(entry)
            if base:
                return base, sorted(entry.keys())
    seen = sorted({_entry_provider_slug(e) for e in _iter_connection_entries(data)})
    raise ConnectorError(
        "no '%s' connector found in gateway list %s (providers seen: %s). "
        "Set it up in the dashboard (org -> Connectors) and grant this "
        "Sprite access, or set %s_CONNECTION_ID."
        % (provider, list_url, seen or "none",
           provider.upper().replace("-", "_")))


def gateway_base_for(provider):
    """Gateway base URL for ``provider`` ('github' / 'gemini').

    Prefers an explicit ``<PROVIDER>_CONNECTION_ID`` env override (builds
    the documented ``/v1/gateway/<provider>/<connection_id>`` URL);
    otherwise discovers it from the gateway list endpoint at runtime.
    Returns ``(base_url, how)`` where ``how`` is 'env' or 'discovered'.
    """
    env_key = "%s_CONNECTION_ID" % provider.upper().replace("-", "_")
    connection_id = os.environ.get(env_key, "").strip()
    if connection_id:
        return "%s/%s/%s" % (GATEWAY_BASE, provider.lower(), connection_id), "env"
    base, _keys = discover_gateway_base(provider)
    return base, "discovered"


class Gateway:
    """Minimal client for one provider through the Sprites gateway.

    Sends no credentials of its own. Any ``Authorization`` header is
    refused by construction: this class has no code path that adds one
    (mirrors the `gateway.py` stance of the leakwatch project).
    """

    def __init__(self, base_url):
        self.base_url = base_url.rstrip("/")

    def request(self, method, path, json_body=None, timeout=60):
        url = self.base_url + path
        return _http_json(method, url, json_body=json_body, timeout=timeout)


# --------------------------------------------------------------------------
# GitHub (through the gateway). The path after the connection id is
# forwarded verbatim to api.github.com, so the calls below are the plain
# GitHub REST API. Source: docs.github.com/en/rest/repos/contents
# ("Create or update file contents", PUT /repos/{owner}/{repo}/contents/{path}).
# --------------------------------------------------------------------------

GITHUB_API_VERSION = "2026-03-10"  # TBD: whether the gateway forwards this
# header; harmless if stripped, GitHub defaults sensibly without it.


def _github_headers():
    # Only content-negotiation headers. No Authorization, ever.
    return {"Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION}


def _github_request(gateway, method, path, json_body=None, timeout=60):
    # _http_json sets Accept: application/json; GitHub wants its own media
    # type, so do the call here with the GitHub headers instead.
    data = None
    headers = dict(_github_headers())
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    url = gateway.base_url + path
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:500]
        hint = ""
        if exc.code in (401, 403, 404):
            hint = (" (check the GitHub connector's OAuth scopes include "
                    "'repo', and the access policy allows this Sprite + path)")
        raise ConnectorError(
            "%s %s -> HTTP %s: %s%s" % (method, path, exc.code, body, hint),
            status=exc.code, body=body) from exc
    except urllib.error.URLError as exc:
        raise ConnectorError(
            "%s %s -> network error: %s" % (method, path, exc.reason)) from exc
    return json.loads(raw) if raw.strip() else {}


def github_commit_file(gateway, repo, branch, path, content_text, message,
                       timeout=60):
    """Create or update ``path`` in ``repo`` ('owner/name'), one commit.

    Uses PUT /repos/{owner}/{repo}/contents/{path} with base64 content.
    Updating an existing file requires its blob SHA, so we GET it first
    (404 -> create). Returns {"html_url", "sha", "created"}.
    """
    import base64

    owner, _, name = repo.partition("/")
    if not owner or not name:
        raise ConnectorError("GITHUB_REPO must be 'owner/repo', got %r" % repo)
    encoded_path = "/".join(
        urllib.parse.quote(part, safe="") for part in path.split("/"))
    get_path = "/repos/%s/%s/contents/%s?ref=%s" % (
        owner, name, encoded_path, urllib.parse.quote(branch, safe=""))
    sha = None
    try:
        existing = _github_request(gateway, "GET", get_path, timeout=timeout)
        if isinstance(existing, dict):
            sha = existing.get("sha")
    except ConnectorError as exc:
        if exc.status != 404:
            raise
        sha = None  # file does not exist yet -> create
    body = {
        "message": message,
        "content": base64.b64encode(content_text.encode("utf-8")).decode("ascii"),
        "branch": branch,
    }
    if sha:
        body["sha"] = sha
    put_path = "/repos/%s/%s/contents/%s" % (owner, name, encoded_path)
    result = _github_request(gateway, "PUT", put_path, json_body=body,
                             timeout=timeout)
    content = result.get("content") or {}
    commit = result.get("commit") or {}
    return {
        "html_url": content.get("html_url"),
        "sha": commit.get("sha"),
        "created": sha is None,
    }


# --------------------------------------------------------------------------
# Google Gemini (through the gateway). generateContent API.
# Gateway route confirmed live 28 Nov 2026 from the connector's own
# usage_snippet (GET /v1/gateway/list from inside the Sprite):
#   POST /v1beta/models/<model>:generateContent
#   {"contents": [{"parts": [{"text": "..."}]}]}
# --------------------------------------------------------------------------

def gemini_generate(gateway, model, prompt, timeout=180):
    """Generate text with Gemini through the gateway.

    Returns the response text (candidates[0].content.parts[].text joined).
    ``model`` comes from GEMINI_MODEL; the connector holds the key, no
    key is ever sent from the Sprite.
    """
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    path = "/v1beta/models/%s:generateContent" % urllib.parse.quote(
        model, safe="")
    result = gateway.request("POST", path, json_body=payload, timeout=timeout)
    try:
        candidates = result["candidates"]
        parts = candidates[0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts
                       if isinstance(p, dict))
    except (KeyError, IndexError, TypeError) as exc:
        raise ConnectorError(
            "unexpected Gemini response shape: %s" % json.dumps(result)[:300]
        ) from exc
    if not text.strip():
        feedback = result.get("promptFeedback") or {}
        raise ConnectorError(
            "Gemini returned no text (promptFeedback: %s)"
            % json.dumps(feedback)[:300])
    return text


def get_github_gateway():
    """Gateway client for GitHub, resolving its base URL (env/discovery)."""
    base, _how = gateway_base_for("github")
    return Gateway(base)


def get_gemini_gateway():
    """Gateway client for Google Gemini, resolving its base URL."""
    base, _how = gateway_base_for("gemini")
    return Gateway(base)


def discovery_status():
    """Best-effort status of both connectors for the /connected endpoint.

    Returns {provider: {"ok": bool, "via": "env"|"discovered"|None,
    "detail": str}} — never includes any credential.
    """
    status = {}
    for provider in ("github", "gemini"):
        try:
            base, how = gateway_base_for(provider)
            status[provider] = {"ok": True, "via": how,
                                "gateway_base_url": base}
        except ConnectorError as exc:
            status[provider] = {"ok": False, "via": None, "detail": str(exc)}
    return status
