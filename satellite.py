#!/usr/bin/env python3
"""Satellite-hosted HTML crawler with authenticated CURVE ZeroMQ JSON RPC."""
import argparse
import html
from html.parser import HTMLParser
import json
import os
import sys
from urllib import parse, request

MAX_BODY = 2 * 1024 * 1024
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


def public_url(url):
    parsed = parse.urlsplit(url)
    if (parsed.hostname and (parsed.hostname == "duckduckgo.com" or parsed.hostname.endswith(".duckduckgo.com"))
            and parsed.path.startswith("/l/")):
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
            if tag not in VOID_TAGS:
                self.depth += 1
        elif "result__a" in classes:
            self.active, self.parts, self.url, self.depth = "title", [], attrs.get("href", ""), 1
        elif "result__snippet" in classes:
            self.active, self.parts, self.depth = "snippet", [], 1

    def handle_data(self, text):
        if self.active:
            self.parts.append(text)

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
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


def search(query, opener=None, deadline=None):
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
    remaining = 20 if deadline is None else min(20, deadline - time.monotonic())
    if remaining <= 0:
        raise ValueError("Crawl deadline reached before search")
    with opener.open(req, timeout=remaining) as response:
        if response.status != 200:
            raise ValueError("Search provider refused the request")
        if deadline is None:
            data = response.read(MAX_BODY + 1)
        else:
            # A slowly streamed search body must not bypass the crawl's deadline.
            chunks, size = [], 0
            read_chunk = getattr(response, 'read1', response.read)
            while size <= MAX_BODY:
                if time.monotonic() >= deadline:
                    raise ValueError("Crawl deadline reached during search")
                chunk = read_chunk(min(65536, MAX_BODY + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            data = b''.join(chunks)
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



import hashlib
import http.client
import ipaddress
from pathlib import Path
import queue
import re
import secrets
import signal
import socket
import ssl
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib import robotparser

PROTOCOL = 1
SERVICE = "hal-satellite-crawler"
MAX_MESSAGE = 512 * 1024
USER_AGENT = "halCrawler/1.0"
BUILD_HASH = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def require_zmq():
    try:
        import zmq
    except ImportError as exc:
        raise ValueError("Install pyzmq: python3 -m pip install 'pyzmq>=26,<28'") from exc
    if not zmq.has("curve"):
        raise ValueError("pyzmq/libzmq must support CURVE")
    return zmq


def credentials(state_dir):
    path = Path(state_dir) / "credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.exists():
        zmq = require_zmq()
        public, secret = zmq.curve_keypair()
        value = dict(server_public=public.decode(), server_secret=secret.decode(), token=secrets.token_urlsafe(32))
        # Bootstrap and the listener may race; exclusive creation never rotates a live key.
        try:
            with path.open("x") as out:
                os.chmod(path, 0o600)
                json.dump(value, out)
        except FileExistsError:
            pass
    return json.loads(path.read_text())


def public_address(url):
    parsed = parse.urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password
            or len(url) > 2048 or parsed.port not in (None, 80, 443)):
        raise ValueError("Only public HTTP(S) URLs on ports 80/443 are allowed")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    ips = [item[4][0] for item in addresses]
    if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
        raise ValueError("Private, loopback, link-local, and reserved targets are blocked")
    return parsed, ips[0], port


def download(url, deadline, limit=MAX_BODY, resolved=None, content_types=None):
    if resolved is None:
        parsed, ip, port = public_address(url)
    else:
        verified, ip, port = resolved
        parsed = parse.urlsplit(url)
        # Reuse one verified answer only for this page and its same-origin robots
        # request. Every new page/redirect is resolved and checked again.
        if (parsed.scheme, parsed.hostname, parsed.port) != (verified.scheme, verified.hostname, verified.port):
            raise ValueError("Resolved address does not match request origin")
    timeout = min(10, deadline - time.monotonic())
    if timeout <= 0:
        raise ValueError("Crawl deadline reached")
    cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = cls(parsed.hostname, port, timeout=timeout)
    # Pin the verified address, retaining the hostname for TLS certificate and Host checks.
    conn._create_connection = lambda address, timeout, source_address=None: socket.create_connection((ip, port), timeout, source_address)
    try:
        conn.request("GET", parse.urlunsplit(("", "", parsed.path or "/", parsed.query, "")),
                     headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity", "Accept": "text/html,text/plain"})
        response = conn.getresponse()
        headers = {k.lower():v for k,v in response.getheaders()}
        if response.status != 200 or (content_types is not None
                and headers.get('content-type', '').split(';')[0].lower() not in content_types):
            # Neither errors/redirects nor unsupported binary bodies are used.
            return response.status, headers, b"", False
        chunks, size, truncated = [], 0, False
        while size <= limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Crawl deadline reached")
            if conn.sock:
                conn.sock.settimeout(min(10, remaining))
            chunk = response.read1(min(65536, limit + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        data = b"".join(chunks)
        truncated = len(data) > limit
        return response.status, headers, data[:limit], truncated
    finally:
        conn.close()


class Document(HTMLParser):
    def __init__(self, url):
        super().__init__(convert_charrefs=True)
        self.url, self.parts, self.title, self.links = url, [], [], []
        self.hidden, self.in_title = 0, False
        self.preformatted = 0
        self.seen_links = set()

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "template"):
            self.hidden += 1
        if tag == "title":
            self.in_title = True
        if not self.hidden and tag in {'p','div','section','article','main','h1','h2','h3','h4','h5','h6','li','pre','blockquote','tr','br','hr'}:
            self.parts.append('\n')
        if not self.hidden and tag in {'td','th'}:
            self.parts.append('\t')
        if tag == 'pre':
            self.preformatted += 1
        if tag == "a" and not self.hidden:
            href = dict(attrs).get("href", "")
            url = public_url(parse.urljoin(self.url, href))
            if url:
                url = parse.urldefrag(url)[0]
            if url and url not in self.seen_links and len(self.links) < 50:
                self.seen_links.add(url)
                self.links.append(url)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "template"):
            self.hidden = max(0, self.hidden - 1)
        if tag == "title":
            self.in_title = False
        if tag == 'pre':
            self.preformatted = max(0, self.preformatted - 1)
        if not self.hidden and tag in {'p','div','section','article','main','h1','h2','h3','h4','h5','h6','li','pre','blockquote','tr'}:
            self.parts.append('\n')

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)
        elif not self.hidden:
            self.parts.append(data if self.preformatted else re.sub(r'\s+', ' ', data))

    def text(self):
        # Keep code indentation and paragraph boundaries for documentation tasks.
        return ''.join(self.parts).strip('\r\n')


class RobotsCache:
    """Bounded, expiring robots rules with one fetch per origin during contention."""
    def __init__(self, ttl=300, max_entries=128, clock=None):
        self.ttl, self.max_entries = ttl, max_entries
        self.clock = clock or time.monotonic
        self.entries, self.pending = OrderedDict(), {}
        self.lock = threading.Lock()

    def get(self, origin, load, deadline):
        while True:
            with self.lock:
                previous = self.entries.get(origin)
                if previous is not None and previous[0] > self.clock():
                    self.entries.move_to_end(origin)
                    return previous[1]
                self.entries.pop(origin, None)
                event = self.pending.get(origin)
                owner = event is None
                if owner:
                    event = self.pending[origin] = threading.Event()
            if owner:
                try:
                    value = load()
                    with self.lock:
                        self.entries[origin] = (self.clock() + self.ttl, value)
                        while len(self.entries) > self.max_entries:
                            self.entries.popitem(last=False)
                    return value
                finally:
                    with self.lock:
                        self.pending.pop(origin, None)
                        event.set()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError('Crawl deadline reached waiting for robots.txt')
            event.wait(min(.1, remaining))


class Crawler:
    def __init__(self, robots=None):
        self.robots = robots or RobotsCache()

    def allowed(self, url, deadline, resolved=None):
        parsed = parse.urlsplit(url)
        origin = parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
        def load():
            status, _, body, truncated = download(origin + "/robots.txt", deadline, 128000, resolved=resolved)
            if status == 404:
                return None
            elif status == 200 and not truncated:
                rules = robotparser.RobotFileParser()
                rules.parse(body.decode("utf-8", errors="replace").splitlines())
                return rules
            else:
                raise ValueError(f"Cannot verify robots.txt (HTTP {status})")
        rules = self.robots.get(origin, load, deadline)
        return rules is None or rules.can_fetch(USER_AGENT, url)

    def page(self, url, source_id, max_chars, deadline):
        original = url
        for _ in range(6):
            resolved = public_address(url)
            if not self.allowed(url, deadline, resolved=resolved):
                raise ValueError("Disallowed by robots.txt")
            status, headers, body, truncated = download(url, deadline, resolved=resolved,
                content_types={'text/html','application/xhtml+xml','text/plain'})
            if status in (301, 302, 303, 307, 308):
                if not headers.get("location"):
                    raise ValueError("Redirect is missing a Location header")
                url = parse.urljoin(url, headers["location"])
                continue
            if status != 200:
                raise ValueError(f"HTTP {status}")
            content_type = headers.get("content-type", "").split(";")[0].lower()
            if content_type not in ("text/html", "application/xhtml+xml", "text/plain"):
                raise ValueError("Unsupported content type: " + content_type)
            text = body.decode("utf-8", errors="replace")
            doc = Document(url)
            if content_type == "text/plain":
                title, links = url, []
            else:
                doc.feed(text)
                title, text, links = " ".join(doc.title), doc.text(), doc.links
            text = text.strip('\r\n')
            return dict(source_id=source_id, url=original, final_url=url, title=title[:300] or url,
                        text=text[:max_chars], links=links, fetched_at=timestamp(), status=status,
                        content_type=content_type, truncated=truncated or len(text) > max_chars)
        raise ValueError("Too many redirects")

    def crawl(self, params):
        if not isinstance(params, dict) or set(params) - {"query", "urls", "max_pages", "max_chars", "depth"}:
            raise ValueError("Invalid crawl parameters")
        query, urls = params.get("query"), params.get("urls", [])
        if not isinstance(urls, list) or len(urls) > 5 or any(not isinstance(u, str) or len(u)>2048 for u in urls):
            raise ValueError("urls must contain at most five URL strings")
        if query is not None and (not isinstance(query, str) or not 1 <= len(query.strip()) <= 500):
            raise ValueError("query must be 1–500 characters")
        if not query and not urls:
            raise ValueError("A query or URL is required")
        pages, chars, depth = params.get("max_pages", 3), params.get("max_chars", 6000), params.get("depth", 0)
        for value, low, high in ((pages,1,5),(chars,200,12000),(depth,0,1)):
            if type(value) is not int or not low <= value <= high:
                raise ValueError("Invalid crawl limits")
        deadline = time.monotonic() + 45
        results = search(query, deadline=deadline)["results"] if query else []
        pending = [(u, 0) for u in urls + [r["url"] for r in results]]
        seen, sources, errors = set(), [], []
        attempts = 0
        while pending and attempts < pages and time.monotonic() < deadline:
            url, level = pending.pop(0)
            if url in seen:
                continue
            seen.add(url)
            attempts += 1
            try:
                item = self.page(url, f"S{len(sources)+1}", chars, deadline)
                sources.append(item)
                if level < depth:
                    origin = parse.urlsplit(item["final_url"]).netloc
                    pending.extend((link,level+1) for link in item["links"] if parse.urlsplit(link).netloc == origin)
            except (OSError, ValueError, http.client.HTTPException) as exc:
                errors.append({"url":url,"error":str(exc)[:500]})
        if pending and time.monotonic() >= deadline:
            errors.append({'url':pending[0][0], 'error':'Crawl deadline reached before remaining pages were fetched'})
        return dict(query=query, egress="satellite", sources=sources, search_results=results,
                    errors=errors, fetched_at=timestamp(), untrusted_source_data=True)


def envelope(request_id, data=None, error=None):
    return dict(version=PROTOCOL, request_id=request_id, ok=error is None, data=data, error=error)


class RPC:
    def __init__(self, keys, crawler_factory=Crawler):
        self.keys, self.crawler_factory = keys, crawler_factory
        self.cache, self.lock = OrderedDict(), threading.Lock()
        self.robots = RobotsCache()

    def validate(self, message):
        if not isinstance(message, dict) or set(message) != {"version","request_id","token","operation","params"}:
            raise ValueError("Invalid RPC envelope")
        if not isinstance(message["token"], str) or not secrets.compare_digest(message["token"], self.keys["token"]):
            raise ValueError("Unauthorized")
        if type(message["version"]) is not int or message["version"] != PROTOCOL or not isinstance(message["request_id"],str) or not 8 <= len(message["request_id"]) <= 64:
            raise ValueError("Invalid protocol version or request ID")
        if message["operation"] not in ("health", "crawl"):
            raise ValueError("Unknown operation")

    def handle(self, message):
        request_id = message.get("request_id") if isinstance(message,dict) else None
        try:
            self.validate(message)
            if message["operation"] == "health":
                return envelope(request_id, dict(service=SERVICE, protocol=PROTOCOL,
                    build=BUILD_HASH))
            fingerprint = hashlib.sha256(json.dumps(message["params"],sort_keys=True).encode()).hexdigest()
            with self.lock:
                previous = self.cache.get(request_id)
                if previous:
                    if previous[0] != fingerprint:
                        raise ValueError("Request ID reused with different parameters")
                    return previous[1]
            crawler = self.crawler_factory()
            if isinstance(crawler, Crawler):
                crawler.robots = self.robots
            response = envelope(request_id, crawler.crawl(message["params"]))
            with self.lock:
                self.cache[request_id] = (fingerprint,response)
                while len(self.cache) > 64:
                    self.cache.popitem(last=False)
            return response
        except Exception as exc:
            return envelope(request_id, error={"code":"crawl_failed", "message":str(exc)[:1000]})


def serve(bind, keys, stop=None, crawler_factory=Crawler):
    zmq = require_zmq()
    stop = stop or threading.Event()
    context = zmq.Context()
    listener = context.socket(zmq.ROUTER)
    listener.linger, listener.maxmsgsize = 0, 65536
    listener.sndhwm = listener.rcvhwm = 64
    listener.curve_server = True
    listener.curve_secretkey = keys["server_secret"].encode()
    listener.bind(bind)
    replies, capacity = queue.Queue(), threading.BoundedSemaphore(8)
    rpc = RPC(keys,crawler_factory)
    pool = ThreadPoolExecutor(max_workers=4)
    def process(identity, message):
        try:
            replies.put((identity,rpc.handle(message)))
        finally:
            capacity.release()
    try:
        while not stop.is_set():
            if listener.poll(50):
                frames = listener.recv_multipart()
                if len(frames) == 3 and frames[1] == b"":
                    identity, _, raw = frames
                    try:
                        message = json.loads(raw)
                        rpc.validate(message)
                        if message["operation"] == "health":
                            replies.put((identity,rpc.handle(message)))
                        elif capacity.acquire(blocking=False):
                            pool.submit(process,identity,message)
                        else:
                            replies.put((identity,envelope(message["request_id"],error={"code":"busy","message":"Crawler queue is full"})))
                    except (ValueError, TypeError, KeyError) as exc:
                        replies.put((identity,envelope(None,error={"code":"bad_request","message":str(exc)})))
            while not replies.empty():
                identity, response = replies.get_nowait()
                raw = json.dumps(response).encode()
                if len(raw) > MAX_MESSAGE:
                    raw = json.dumps(envelope(response["request_id"],error={"code":"too_large","message":"Response too large"})).encode()
                try:
                    listener.send_multipart([identity,b"",raw],flags=zmq.DONTWAIT)
                except zmq.Again:
                    pass
    finally:
        pool.shutdown(wait=True,cancel_futures=True)
        listener.close()
        context.term()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir",type=Path,default=Path("~/.local/share/hal-satellite").expanduser())
    parser.add_argument("--bind",default="tcp://*:5557")
    parser.add_argument("--init",action="store_true",help="Print client credentials for delivery over trusted SSH")
    args = parser.parse_args(argv)
    try:
        keys = credentials(args.state_dir)
        if args.init:
            print(json.dumps({k:keys[k] for k in ("server_public","token")}))
            return 0
        stop = threading.Event()
        for sig in (signal.SIGINT,signal.SIGTERM):
            signal.signal(sig,lambda *_:stop.set())
        serve(args.bind,keys,stop)
        return 0
    except (OSError,ValueError) as exc:
        print(str(exc),file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
