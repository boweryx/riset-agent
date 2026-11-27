"""Keyless web research: gather sources for a topic, no API key needed.

Sources (all free, no key, verified in research 28 Nov 2026):

* DuckDuckGo Instant Answer API (the only official DDG API):
  ``GET https://api.duckduckgo.com/?q=<query>&format=json``
  Returns AbstractText / AbstractURL / RelatedTopics. Covers well-known
  topics only; most deep queries come back empty.
  Source: https://api.duckduckgo.com (community-documented format).
* DuckDuckGo HTML endpoint (UNOFFICIAL scrape, fragile, may rate-limit):
  ``GET https://html.duckduckgo.com/html/?q=<query>``
  Result links live in ``.result__a`` elements; the real URL is inside
  the ``uddg`` redirect parameter. Snippets in ``.result__snippet``.
  Source: github.com/maxgfr/ultrasearch backend-apis reference;
  github.com/tangledgroup/tangled-skills duckduckgo skill.
* Wikipedia REST API:
  search ``GET https://en.wikipedia.org/w/api.php?action=query&list=search
  &srsearch=<query>&srlimit=3&format=json``
  summary ``GET https://en.wikipedia.org/api/rest_v1/page/summary/<title>``
  Source: Wikipedia REST / MediaWiki API docs (public, keyless).

Every fetcher is best-effort: a failure yields an empty result and a
note, never an exception that kills the whole research run. The report
always lists exactly which sources were actually used.
"""

from __future__ import annotations

import html as html_lib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

USER_AGENT = "research-agent/0.1 (Fly.io Hacksgiving demo; keyless research)"
REQUEST_TIMEOUT = 15
MAX_RESULTS = 5


def _get_json(url, timeout=REQUEST_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_text(url, timeout=REQUEST_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def duckduckgo_instant_answer(topic):
    """Official DDG Instant Answer API. Returns a source dict or None.

    NOTE (verified 28 Nov 2026): AbstractText now comes back EMPTY even
    for well-known topics (e.g. 'Python'), while RelatedTopics is still
    populated — so we fall back to the first related topic with text.
    """
    params = urllib.parse.urlencode({
        "q": topic, "format": "json", "no_html": "1", "skip_disambig": "1",
    })
    try:
        data = _get_json("https://api.duckduckgo.com/?" + params)
    except Exception:
        return None
    abstract = (data.get("AbstractText") or "").strip()
    if abstract:
        return {
            "title": data.get("Heading") or topic,
            "url": data.get("AbstractURL") or "https://duckduckgo.com/?q=" + urllib.parse.quote(topic),
            "snippet": abstract,
            "via": "duckduckgo-instant-answer",
        }
    # Fallback: first RelatedTopic with text (flatten one level of
    # disambiguation groups, which carry a "Topics" list instead).
    flat = []
    for entry in data.get("RelatedTopics") or []:
        if isinstance(entry, dict) and entry.get("Topics"):
            flat.extend(entry["Topics"])
        else:
            flat.append(entry)
    for entry in flat:
        if not isinstance(entry, dict):
            continue
        text = (entry.get("Text") or "").strip()
        url = entry.get("FirstURL") or ""
        if text and url:
            return {
                "title": text.split(" - ")[0][:120] or topic,
                "url": url,
                "snippet": text,
                "via": "duckduckgo-instant-answer",
            }
    return None


class _DDGParser(HTMLParser):
    """Extract result links + snippets from DDG's HTML results page."""

    def __init__(self):
        super().__init__()
        self.results = []
        self._in_link = False
        self._in_snippet = False
        self._current = None
        self._buf = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        cls = attrs.get("class", "")
        if tag == "a" and "result__a" in cls:
            href = attrs.get("href", "")
            self._current = {"url": _unwrap_ddg_url(href), "title": "", "snippet": ""}
            self._in_link = True
            self._buf = []
        elif tag == "a" and "result__snippet" in cls:
            self._in_snippet = True
            self._buf = []

    def handle_endtag(self, tag):
        if tag == "a" and self._in_link:
            if self._current is not None:
                self._current["title"] = "".join(self._buf).strip()
                if self._current["url"]:
                    self.results.append(self._current)
            self._current = None
            self._in_link = False
        elif tag == "a" and self._in_snippet:
            if self._current is not None:
                self._current["snippet"] = "".join(self._buf).strip()
            elif self.results:
                self.results[-1]["snippet"] = "".join(self._buf).strip()
            self._in_snippet = False

    def handle_data(self, data):
        if self._in_link or self._in_snippet:
            self._buf.append(data)


def _unwrap_ddg_url(href):
    """DDG wraps result URLs: //duckduckgo.com/l/?uddg=<url-encoded real url>."""
    parsed = urllib.parse.urlparse(href)
    query = urllib.parse.parse_qs(parsed.query)
    uddg = query.get("uddg")
    if uddg:
        return urllib.parse.unquote(uddg[0])
    if href.startswith("//"):
        return "https:" + href
    return href


def duckduckgo_html_search(topic, max_results=MAX_RESULTS):
    """Unofficial DDG HTML scrape. Returns a list of source dicts."""
    params = urllib.parse.urlencode({"q": topic})
    try:
        page = _get_text("https://html.duckduckgo.com/html/?" + params)
    except Exception:
        return []
    parser = _DDGParser()
    try:
        parser.feed(page)
    except Exception:
        return []
    out = []
    for item in parser.results[:max_results]:
        if not item.get("url"):
            continue
        out.append({
            "title": html_lib.unescape(item.get("title") or item["url"]),
            "url": item["url"],
            "snippet": html_lib.unescape(item.get("snippet") or ""),
            "via": "duckduckgo-html",
        })
    return out


def _significant_words(text):
    """Words worth matching on: lowercase alnum tokens, length >= 4."""
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 4}


def _title_matches_topic(title, topic):
    """Guard against the search API's top hit being about something else
    (e.g. topic 'Fly.io Sprites' once matched 'Cocos2d' via 'sprite')."""
    t = title.lower()
    topic_words = _significant_words(topic)
    if not topic_words:
        return True
    if topic.lower() in t or t in topic.lower():
        return True
    return bool(topic_words & _significant_words(title))


def _wikipedia_summary(title):
    """Fetch the REST summary for an exact page title. None on any error."""
    try:
        summary = _get_json(
            "https://en.wikipedia.org/api/rest_v1/page/summary/"
            + urllib.parse.quote(title.replace(" ", "_"), safe=""))
        extract = (summary.get("extract") or "").strip()
        if not extract:
            return None
        return {
            "title": summary.get("title") or title,
            "url": (summary.get("content_urls") or {}).get("desktop", {}).get("page")
                   or "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_")),
            "snippet": extract,
            "via": "wikipedia",
        }
    except Exception:
        return None


def wikipedia_search(topic):
    """MediaWiki search + REST summary, with a title-relevance guard.

    Tries the topic as an exact page title first, then the top search
    hits — but only a hit whose title shares a significant word with the
    topic is accepted. Returns a source dict or None.
    """
    direct = _wikipedia_summary(topic)
    if direct is not None:
        return direct
    try:
        params = urllib.parse.urlencode({
            "action": "query", "list": "search", "srsearch": topic,
            "srlimit": "5", "format": "json",
        })
        data = _get_json("https://en.wikipedia.org/w/api.php?" + params)
        hits = (data.get("query") or {}).get("search") or []
        for hit in hits:
            title = hit.get("title") or ""
            if not _title_matches_topic(title, topic):
                continue
            summary = _wikipedia_summary(title)
            if summary is not None:
                return summary
        return None
    except Exception:
        return None


def gather_sources(topic):
    """Collect sources for ``topic``. Returns (sources, notes).

    ``sources`` is a deduped list of {title, url, snippet, via}.
    ``notes`` lists the fetchers that failed, for honesty in the report.
    """
    sources, notes, seen = [], [], set()

    def _add(item):
        if not item:
            return
        key = item["url"].rstrip("/").lower()
        if key in seen:
            return
        seen.add(key)
        sources.append(item)

    instant = duckduckgo_instant_answer(topic)
    if instant is None:
        notes.append("DuckDuckGo Instant Answer returned nothing for this topic.")
    _add(instant)

    wiki = wikipedia_search(topic)
    if wiki is None:
        notes.append("Wikipedia had no matching article/summary.")
    _add(wiki)

    ddg = duckduckgo_html_search(topic)
    if not ddg:
        notes.append("DuckDuckGo HTML search returned no results (endpoint may "
                     "have rate-limited or changed markup).")
    for item in ddg:
        _add(item)

    return sources, notes


def build_context(topic, sources):
    """Plain-text context block handed to the model, with numbered sources."""
    lines = ["Topic: %s" % topic, "", "Sources gathered from the public web:"]
    for i, src in enumerate(sources, 1):
        lines.append("")
        lines.append("[%d] %s (%s)" % (i, src["title"], src["url"]))
        if src.get("snippet"):
            lines.append(src["snippet"][:1200])
    return "\n".join(lines)


def build_messages(topic, context):
    """Chat messages asking for a structured Markdown research report.

    The report is written in the same language as the topic.
    """
    system = (
        "You are a careful research assistant. Write ONLY from the sources "
        "in the context below. Do not invent facts, dates, numbers, or "
        "quotes that are not in the sources. If the sources are thin or "
        "contradictory, say so explicitly. Structure the report as: "
        "## Summary (3-6 sentences), ## Key points (bullets, each tied to a "
        "source number like [1]), ## Open questions (what the sources do "
        "not answer). Keep the whole report under 600 words. Reply in the "
        "same language as the topic. Use Markdown, no HTML."
    )
    user = ("Research this topic and write the report.\n\n%s" % context)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def build_prompt(topic, context):
    """Single text prompt for the Gemini generateContent call.

    Flattens build_messages() (system instruction + user task) into one
    text block; Gemini takes one prompt, not a chat message list.
    """
    messages = build_messages(topic, context)
    return "\n\n".join(
        "%s:\n%s" % (m["role"].upper(), m["content"]) for m in messages)


def fallback_summary(topic, sources, notes):
    """Sources-only summary used when the LLM is unavailable (offline mode
    or connector failure). Clearly marked as un-summarized in the report."""
    lines = [
        "## Summary",
        "",
        "Automatic summarization was not available for this run, so this "
        "report lists the gathered sources verbatim. Read them directly.",
        "",
        "## Key points",
        "",
    ]
    for i, src in enumerate(sources, 1):
        snippet = (src.get("snippet") or "").strip().replace("\n", " ")
        lines.append("- **[%d] %s** — %s" % (i, src["title"], snippet[:400]))
    if not sources:
        lines.append("- No sources could be gathered for this topic.")
    lines += ["", "## Open questions", ""]
    lines.append("- Everything: no model summary was produced for this run.")
    if notes:
        lines += ["", "## Fetcher notes", ""]
        for note in notes:
            lines.append("- %s" % note)
    return "\n".join(lines)


def slugify(topic, max_len=50):
    slug = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")
    return slug[:max_len].strip("-") or "research"


def render_report(topic, sources, body_markdown, model, github_url=None):
    """Full Markdown report file content."""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "# Research: %s" % topic,
        "",
        "_Generated %s by the research agent (Sprite + Sprites connectors)._" % now,
        "",
        body_markdown.strip(),
        "",
        "## Sources",
        "",
    ]
    for i, src in enumerate(sources, 1):
        lines.append("%d. [%s](%s) — via %s" % (
            i, src["title"], src["url"], src.get("via", "?")))
    if not sources:
        lines.append("_(none gathered)_")
    lines += ["", "---", ""]
    if model:
        lines.append("Model: `%s` via the Google Gemini Sprites connector." % model)
    else:
        lines.append("Model: not used on this run (offline mode or connector "
                     "unavailable) — see the Summary section.")
    if github_url:
        lines.append("Report committed to GitHub — [view it](%s)." % github_url)
    else:
        lines.append("Report stored locally in `./reports/`; not committed to "
                     "GitHub on this run.")
    return "\n".join(lines) + "\n"
