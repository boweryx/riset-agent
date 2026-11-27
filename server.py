"""Research agent HTTP server — Python standard library only.

Run:  python3 server.py            (listens on 0.0.0.0:8080 by default)
Env:  PORT, GITHUB_REPO, GITHUB_BRANCH, GITHUB_REPORTS_PATH,
      GEMINI_MODEL, GITHUB_CONNECTION_ID, GEMINI_CONNECTION_ID,
      SPRITES_GATEWAY_LIST_URL, RESEARCH_AGENT_OFFLINE=1 (local dev:
      skip all connector calls, still fetch real web sources).

Routes:
  GET  /                  topic form + list of reports + connector status
  GET  /healthz           {"status": "ok"}
  GET  /connected         JSON: discovered connectors (no credentials)
  GET  /reports/<file>    a saved Markdown report
  POST /research          {topic} as JSON or form field; runs the pipeline:
                          gather sources -> Gemini summary via the
                          Sprites connector -> save Markdown report ->
                          commit it to GitHub via the Sprites connector.

On a Sprite this is registered as a service on port 8080, e.g.:
  sprite-env services create research-agent --cmd "python3 server.py" \
      --dir "$HOME/research-agent" --http-port 8080
and made public with:
  sprite config update --url-auth public -s <sprite-name>
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

import connectors
import research

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPORTS_DIR = os.path.join(BASE_DIR, "reports")

PORT = int(os.environ.get("PORT", "8080"))
OFFLINE = os.environ.get("RESEARCH_AGENT_OFFLINE", "") == "1"

GITHUB_REPO = os.environ.get("GITHUB_REPO", "")          # "owner/repo"
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main")
GITHUB_REPORTS_PATH = os.environ.get("GITHUB_REPORTS_PATH", "research")
# Model verified working on the free tier 28 Nov 2026 (gemini-3.1-pro
# has free-tier quota 0; gemini-2.5-flash is retired). Override with
# GEMINI_MODEL if needed.
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")

MAX_TOPIC_LEN = 200
MAX_BODY_BYTES = 64 * 1024

# One research run at a time: connector + git-commit steps are not
# re-entrant for the same report filename.
_run_lock = threading.Lock()


def _now_stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _list_reports():
    """Saved reports, newest first: [{file, title, mtime}]."""
    out = []
    if not os.path.isdir(REPORTS_DIR):
        return out
    for name in sorted(os.listdir(REPORTS_DIR)):
        if not name.endswith(".md"):
            continue
        path = os.path.join(REPORTS_DIR, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                first = fh.readline().strip()
            title = first.lstrip("# ").strip() or name
            out.append({"file": name, "title": title,
                        "mtime": os.path.getmtime(path)})
        except OSError:
            continue
    out.sort(key=lambda r: r["mtime"], reverse=True)
    return out


def _save_report(filename, content):
    os.makedirs(REPORTS_DIR, exist_ok=True)
    path = os.path.join(REPORTS_DIR, filename)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


def run_research(topic):
    """The full pipeline. Returns a result dict (no exceptions leak out
    as crashes; connector failures are reported in the result)."""
    topic = (topic or "").strip()
    if not topic:
        raise ValueError("topic is empty")
    if len(topic) > MAX_TOPIC_LEN:
        raise ValueError("topic is too long (max %d chars)" % MAX_TOPIC_LEN)

    sources, notes = research.gather_sources(topic)
    context = research.build_context(topic, sources)

    summary = None
    model_used = None
    llm_note = None
    if OFFLINE:
        llm_note = "offline mode: LLM summary skipped (RESEARCH_AGENT_OFFLINE=1)."
        summary = research.fallback_summary(topic, sources, notes)
    else:
        try:
            gw = connectors.get_gemini_gateway()
            prompt = research.build_prompt(topic, context)
            summary = connectors.gemini_generate(gw, GEMINI_MODEL, prompt)
            model_used = GEMINI_MODEL
        except connectors.ConnectorError as exc:
            llm_note = "Gemini connector failed (%s); used sources-only summary." % exc
            summary = research.fallback_summary(topic, sources, notes)

    filename = "%s-%s.md" % (_now_stamp(), research.slugify(topic))
    github_url = None
    commit_note = None
    if OFFLINE:
        commit_note = "offline mode: GitHub commit skipped."
    elif not GITHUB_REPO:
        commit_note = "GITHUB_REPO is not set; report saved locally only."
    else:
        try:
            gh = connectors.get_github_gateway()
            repo_path = "%s/%s" % (GITHUB_REPORTS_PATH.strip("/"), filename)
            # Render once for local save (without link), then re-render
            # with the link after the commit returns the URL: two-pass.
            content = research.render_report(topic, sources, summary,
                                             model_used, github_url=None)
            _save_report(filename, content)
            result = connectors.github_commit_file(
                gh, GITHUB_REPO, GITHUB_BRANCH, repo_path, content,
                "Research: %s" % topic)
            github_url = result.get("html_url")
            if github_url:
                content = research.render_report(topic, sources, summary,
                                                 model_used, github_url=github_url)
                _save_report(filename, content)
        except connectors.ConnectorError as exc:
            commit_note = "GitHub commit failed (%s); report saved locally only." % exc
            content = research.render_report(topic, sources, summary,
                                             model_used, github_url=None)
            _save_report(filename, content)
    if github_url is None and not os.path.exists(os.path.join(REPORTS_DIR, filename)):
        content = research.render_report(topic, sources, summary,
                                         model_used, github_url=None)
        _save_report(filename, content)

    return {
        "topic": topic,
        "report_file": filename,
        "report_url": "/reports/" + quote(filename),
        "github_url": github_url,
        "sources": sources,
        "notes": [n for n in (notes + [llm_note, commit_note]) if n],
        "model": model_used,
        "offline": OFFLINE,
    }


# --------------------------------------------------------------------------
# HTTP layer
# --------------------------------------------------------------------------

PAGE_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Research Agent (Sprite)</title>
<style>body{font-family:system-ui,sans-serif;max-width:720px;margin:2em auto;padding:0 1em}
input[type=text]{width:70%%;padding:.5em}button{padding:.5em 1em}
li{margin:.3em 0}.muted{color:#666;font-size:.9em}</style></head>
<body>
<h1>Research Agent</h1>
<p class="muted">Runs on a Fly.io Sprite. Researches a topic from the public
web, summarizes it through the Google Gemini Sprites connector, and commits
the Markdown report to GitHub through the GitHub Sprites connector.
No API keys live on this machine.</p>
<form method="post" action="/research">
<input type="text" name="topic" placeholder="Topic, e.g. Fly.io Sprites" required>
<button type="submit">Research</button></form>
<h2>Reports</h2>
%s
<p class="muted"><a href="/connected">Connector status (JSON)</a> ·
<a href="/healthz">healthz</a></p>
</body></html>"""

RESULT_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Research: {topic}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:720px;margin:2em auto;padding:0 1em}}
pre{{background:#f4f4f4;padding:1em;overflow:auto;white-space:pre-wrap}}</style></head>
<body>
<h1>Research: {topic}</h1>
<p>Report file: <a href="{report_url}">{report_file}</a></p>
<p>GitHub: {github}</p>
<p>Sources used: {nsources}</p>
{notes}
<pre>{summary}</pre>
<p><a href="/">Back</a></p>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep stdout logs tidy
        print("[%s] %s" % (datetime.now(timezone.utc).strftime("%H:%M:%S"),
                           fmt % args), flush=True)

    # -- helpers ------------------------------------------------------
    def _send(self, status, body, content_type="text/html; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status, obj):
        self._send(status, json.dumps(obj, indent=2),
                   "application/json; charset=utf-8")

    # -- routes -------------------------------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
            reports = _list_reports()
            if reports:
                items = "".join(
                    '<li><a href="/reports/%s">%s</a> <span class="muted">%s</span></li>'
                    % (quote(r["file"]), html_lib.escape(r["title"]),
                       datetime.fromtimestamp(r["mtime"], timezone.utc).strftime("%Y-%m-%d %H:%M"))
                    for r in reports)
                listing = "<ul>%s</ul>" % items
            else:
                listing = "<p class=\"muted\">No reports yet — research a topic above.</p>"
            self._send(200, PAGE_TEMPLATE % listing)
        elif path == "/healthz":
            self._send_json(200, {"status": "ok"})
        elif path == "/connected":
            self._send_json(200, {"connectors": connectors.discovery_status()})
        elif path.startswith("/reports/"):
            name = unquote(path[len("/reports/"):])
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.md", name):
                self._send_json(400, {"error": "invalid report name"})
                return
            fpath = os.path.join(REPORTS_DIR, name)
            if not os.path.isfile(fpath):
                self._send_json(404, {"error": "report not found"})
                return
            with open(fpath, "rb") as fh:
                self._send(200, fh.read(), "text/markdown; charset=utf-8")
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/research":
            self._send_json(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "request too large"})
            return
        raw = self.rfile.read(length) if length else b""
        content_type = self.headers.get("Content-Type", "")
        topic = ""
        if "application/json" in content_type:
            try:
                topic = (json.loads(raw.decode("utf-8") or "{}").get("topic") or "")
            except (ValueError, AttributeError):
                self._send_json(400, {"error": "invalid JSON body"})
                return
        else:
            topic = parse_qs(raw.decode("utf-8", "replace")).get("topic", [""])[0]
        try:
            with _run_lock:
                result = run_research(topic)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        if "application/json" in content_type:
            self._send_json(200, result)
            return
        notes_html = ""
        if result["notes"]:
            notes_html = "<ul>" + "".join(
                "<li>%s</li>" % html_lib.escape(n) for n in result["notes"]) + "</ul>"
        github_html = ('<a href="%s">%s</a>' % (
            html_lib.escape(result["github_url"]), html_lib.escape(result["github_url"]))
            if result["github_url"] else "not committed (see notes)")
        # The saved report file holds the full summary; show the sources
        # list here instead of re-printing the model text.
        sources_txt = "\n".join(
            "[%d] %s — %s" % (i + 1, s["title"], s["url"])
            for i, s in enumerate(result["sources"])) or "(none gathered)"
        self._send(200, RESULT_TEMPLATE.format(
            topic=html_lib.escape(result["topic"]),
            report_url=html_lib.escape(result["report_url"]),
            report_file=html_lib.escape(result["report_file"]),
            github=github_html,
            nsources=len(result["sources"]),
            notes=notes_html,
            summary=html_lib.escape(sources_txt)))


def main():
    for risky in ("GITHUB_TOKEN", "GEMINI_API_KEY", "GH_TOKEN"):
        if os.environ.get(risky):
            print("WARNING: %s is set in the environment. This agent is "
                  "designed to hold no raw tokens; the variable is ignored "
                  "and must be removed." % risky, flush=True)
    print("research-agent listening on 0.0.0.0:%d (offline=%s, repo=%s)"
          % (PORT, OFFLINE, GITHUB_REPO or "(not set)"), flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
