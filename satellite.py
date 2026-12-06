#!/usr/bin/env python3
"""On-demand search-only proxy. Install as /home/gnat/satellite.py on satellite.

Invoked over SSH with --stdio; no listening port, persistent daemon, or API key.
Only an approved search query crosses the link. Search HTTP originates here.
"""
import argparse
import html
from html.parser import HTMLParser
import json
import os
import sys
from urllib import parse, request

MAX_BODY = 2 * 1024 * 1024


def public_url(url):
    parsed = parse.urlsplit(url)
    if parsed.hostname and parsed.hostname.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        url = parse.parse_qs(parsed.query).get("uddg", [url])[0]
    if url.startswith("//"):
        url = "https:" + url
    parsed = parse.urlsplit(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
        return None
    return url


class SearchHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.results, self.active, self.parts, self.url, self.depth = [], None, [], None, 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if self.active:
            self.depth += 1
        elif "result__a" in classes:
            self.active, self.parts, self.url, self.depth = "title", [], attrs.get("href", ""), 1
        elif "result__snippet" in classes:
            self.active, self.parts, self.depth = "snippet", [], 1

    def handle_data(self, text):
        if self.active:
            self.parts.append(text)

    def handle_endtag(self, tag):
        if not self.active:
            return
        self.depth -= 1
        if self.depth > 0:
            return
        text = html.unescape(" ".join(self.parts)).strip()
        if self.active == "title":
            url = public_url(self.url)
            if url:
                self.results.append({"title": text[:300], "url": url, "snippet": ""})
        elif self.results:
            self.results[-1]["snippet"] = text[:1500]
        self.active = None


def search(query, opener=None):
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 500:
        raise ValueError("Search query must be 1–500 characters")
    # Optional self-hosted SearXNG, configured only on the satellite by its admin.
    endpoint = os.environ.get("SATELLITE_SEARXNG_URL")
    if endpoint:
        parsed = parse.urlsplit(endpoint)
        if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Invalid SATELLITE_SEARXNG_URL")
        url = endpoint.rstrip("/") + "/search?" + parse.urlencode({"q": query, "format": "json"})
    else:
        url = "https://html.duckduckgo.com/html/?" + parse.urlencode({"q": query})
    # Ignore inherited proxy variables: this host makes the provider connection.
    opener = opener or request.build_opener(request.ProxyHandler({}))
    req = request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html,application/json"})
    with opener.open(req, timeout=20) as response:
        if response.status != 200:
            raise ValueError("Search provider refused the request")
        data = response.read(MAX_BODY + 1)
    if len(data) > MAX_BODY:
        raise ValueError("Search response exceeds 2 MiB")
    if endpoint:
        items = json.loads(data).get("results", [])
        results = [{"title": str(x.get("title", ""))[:300], "url": public_url(str(x.get("url", ""))),
                    "snippet": str(x.get("content", ""))[:1500]} for x in items[:8]]
        results = [x for x in results if x["url"]]
    else:
        parser = SearchHTML()
        parser.feed(data.decode("utf-8", errors="replace"))
        results = parser.results[:8]
    if not results:
        raise ValueError("No search results returned; provider may be blocking automation. Configure SearXNG on satellite")
    return {"query": query, "egress": "satellite", "results": results, "untrusted_source_data": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stdio", action="store_true", required=True)
    parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(8193)
        if len(raw) > 8192:
            raise ValueError("Request too large")
        message = json.loads(raw)
        if not isinstance(message, dict) or message.get("operation") != "search" or set(message) != {"operation", "query"}:
            raise ValueError("Only {operation: search, query: text} is accepted")
        result = search(message["query"])
        print(json.dumps(result))
        return 0
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
