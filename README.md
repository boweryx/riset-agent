# Research Agent — Fly.io Hacksgiving 2026

A personal research agent that lives on a Fly.io Sprite. Open its public
URL, type a topic, and it researches the public web (no API key), writes
a Markdown report, and commits the report to GitHub. It uses **two
Sprites connectors** and holds **zero credentials** itself:

- **GitHub connector** (OAuth) — commits the report file.
- **Google Gemini connector** (free API key, held by the gateway) — writes
  the report summary.

## How connectors work (verified 28 Nov 2026)

A Sprite never holds a provider token. It calls the Sprites gateway and
the gateway attaches the stored credential on the way out:

```
https://api.sprites.dev/v1/gateway/<provider>/<connection_id>/<path>
```

No `Authorization` header is sent from the Sprite — the gateway
identifies the calling Sprite from Fly.io's request signature, checks the
deny-by-default access policy, and forwards the request. Gateway calls
must originate from inside a running Sprite (a laptop/CI gets 401).

At startup the agent discovers its connectors from the gateway list
endpoint (`GET https://api.sprites.dev/v1/gateway/list`), which returns
each connected provider's `gateway_base_url` and `usage_snippet`. The
code in `connectors.py` therefore never hardcodes a connection id; set
`GITHUB_CONNECTION_ID` / `GEMINI_CONNECTION_ID` only to skip
discovery. **Verified live 28 Nov 2026:** calling that endpoint from
outside a Sprite returns `HTTP 401 {"error":"authentication failed"}`,
and from inside the Sprite it returns `available` (57 providers) plus
`connections` — currently just Gemini, with its `gateway_base_url` and
a working `usage_snippet`.

Sources: https://docs.fly.io/sprites/concepts/connectors ·
live reference projects https://github.com/alhaiqi/leakwatch and
https://github.com/itsolaph/snorecenter (both call the same gateway
from inside a Sprite with no `Authorization` header).

Concrete calls used by this agent:

| Call | Gateway path (after the connection id) |
|---|---|
| Gemini generate | `POST /v1beta/models/<model>:generateContent` `{"contents": [{"parts": [{"text": "..."}]}]}` |
| GitHub: read file (get blob SHA) | `GET /repos/{owner}/{repo}/contents/{path}?ref={branch}` |
| GitHub: create/update file | `PUT /repos/{owner}/{repo}/contents/{path}` `{message, content (base64), branch, sha?}` |

## Run locally

```bash
cd research-agent
python3 server.py            # http://localhost:8080 (needs Python 3.11+)
```

No dependencies — standard library only. Local dev (no Sprite, no
connectors): the agent still fetches real web sources and saves the
report to `./reports/`, but skips the LLM and GitHub steps:

```bash
RESEARCH_AGENT_OFFLINE=1 python3 server.py
curl -X POST localhost:8080/research -H 'Content-Type: application/json' \
  -d '{"topic": "Fly.io Sprites"}'
```

## Environment variables

| Variable | Default | Notes |
|---|---|---|
| `PORT` | `8080` | Sprite services serve on 8080. |
| `GITHUB_REPO` | _(unset)_ | `owner/repo` the reports are committed to. |
| `GITHUB_BRANCH` | `main` | Branch for the report commits. |
| `GITHUB_REPORTS_PATH` | `research` | Folder inside the repo. |
| `GEMINI_MODEL` | `gemini-3.8-flash` | Verified on the free tier (live). |
| `GITHUB_CONNECTION_ID` | _(unset)_ | Optional: skip discovery for GitHub. |
| `GEMINI_CONNECTION_ID` | _(unset)_ | Optional: skip discovery for Gemini. |
| `SPRITES_GATEWAY_LIST_URL` | `https://api.sprites.dev/v1/gateway/list` | Discovery endpoint. |
| `RESEARCH_AGENT_OFFLINE` | _(unset)_ | `1` = local dev, skip connector calls. |

Never set `GITHUB_TOKEN` / `GEMINI_API_KEY` / `GH_TOKEN` — the
server warns on startup if one is present and ignores it.

## Deploy on a Sprite

```bash
sprite create riset-agent
# Dashboard (org -> Connectors): add GitHub (OAuth, scope `repo`) and
# Google Gemini (free API key), each with access policy name prefix
# `riset-agent`.
sprite file push -s riset-agent ./server.py ~/research-agent/server.py
sprite file push -s riset-agent ./connectors.py ~/research-agent/connectors.py
sprite file push -s riset-agent ./research.py ~/research-agent/research.py
# set GITHUB_REPO etc. (env file or sprite-env), then:
sprite-env services create research-agent --cmd "python3 server.py" \
    --dir "$HOME/research-agent" --http-port 8080
sprite config update --url-auth public -s riset-agent
# Public URL: https://riset-agent-b625z.sprites.app
```

Verify connectors from the Sprite with `GET /connected` (JSON, no
secrets). Test the GitHub policy first with the dashboard's Gateway
Playground before the first live research run.

## Files

- `server.py` — stdlib HTTP server: `GET /`, `/healthz`, `/connected`,
  `/reports/<file>`; `POST /research` (JSON or form).
- `connectors.py` — gateway discovery + GitHub/Gemini clients.
  No auth headers, ever.
- `research.py` — keyless sources (DuckDuckGo Instant Answer + HTML,
  Wikipedia), prompt building, Markdown rendering.
- `reports/` — saved reports (also committed to GitHub when live).

## TBD — must be confirmed on the Sprite before the first live run

- **TBD-1 — Gateway list response shape. RESOLVED 28 Nov 2026:**
  top-level keys `available` (57 providers) and `connections`; each
  connection carries `provider`, `gateway_base_url`, `id` and
  `usage_snippet`. `discover()` parses this shape (tolerantly).
- **TBD-2 — Gateway slugs. RESOLVED 28 Nov 2026:** `github` and
  `gemini` confirmed from the live list response; the Gemini connection
  id is `_z300A462bGkbLWzGrCKNg`, access policy name prefix
  `riset-agent`.
- **TBD-3 — Header forwarding.** Unclear whether the gateway forwards
  `Accept: application/vnd.github+json` / `X-GitHub-Api-Version` to
  GitHub. The calls work without them (GitHub defaults), so this is
  low-risk.
- **TBD-4 — GitHub OAuth scopes.** The connector must be authorized
  with the `repo` scope for contents write. A 403 mentioning
  "Resource not accessible by integration" means re-authorize with
  `repo` scope in the dashboard.
- **TBD-5 — Gemini model id. RESOLVED 28 Nov 2026:** the connector's
  `usage_snippet` example model `gemini-3.1-pro-preview` has free-tier
  quota 0 (HTTP 429), and `gemini-2.5-flash` is retired (HTTP 404, use
  `gemini-3.8-flash`). Default is now `gemini-3.8-flash`, verified live
  with a real generateContent call from inside the Sprite.
- **TBD-6 — Gateway error body shape.** 401/403 bodies are surfaced as
  status + first 500 chars; the exact JSON error schema is unconfirmed.
- **TBD-7 — DuckDuckGo HTML endpoint is unofficial.** It may
  rate-limit or change markup; the Instant Answer API + Wikipedia
  fallbacks cover the common cases, and failures are reported honestly
  in the report's fetcher notes.
- **TBD-8 — Sprite env vars.** No env var exposing connector ids or
  Sprite identity was found in the docs; config is env-override +
  discovery only. If the Sprite exposes something like
  `SPRITE_NAME`, it is not needed by this code.
