"""Phase 1 — RSS/Atom ingestion.

Pulls every feed in config/outlets.yaml, normalises entries to `Article`, dedupes
by URL, and keeps only entries inside the configured lookback window. Deliberately
dumb: gathering is robust structured RSS; all interpretation happens later in the
gemma passes. `python -m news.fetch --check` validates feed URLs.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import feedparser
import requests
import urllib3
import urllib3.connection
import yaml

from . import cache as _cache

# feedparser.parse(url) fetches via urllib with NO timeout — one stalled feed
# (2026-09-22: a CloudFront host that accepted the TLS connection and never
# answered) hung the whole daily run indefinitely. Fetch with a bounded timeout
# ourselves and hand feedparser the bytes; a dead feed just yields no entries.
FEED_TIMEOUT = (10, 30)  # connect, read seconds — read is the gap between bytes
# The read timeout alone doesn't bound a feed that never stops sending (or drips
# a byte every 20s, into the body, the headers or a gzip preamble), so also cap
# the whole fetch in size and wall time. The wall-time cap is a watchdog that
# shuts the sockets down from outside, so no blocked read inside urllib3 can
# outlast it; worst case is FEED_DEADLINE plus one connect timeout.
FEED_MAX_BYTES = 5 * 1024 * 1024
FEED_DEADLINE = 60  # seconds for every hop of one feed, redirects included
FEED_MAX_REDIRECTS = 5


class FeedTooLarge(requests.RequestException):
    """A feed exceeded FEED_MAX_BYTES or FEED_DEADLINE; treated as a dead feed."""


class FeedRejected(requests.RequestException):
    """Too many redirects, or a redirect off http(s); treated as a dead feed."""


class _Watchdog:
    """At the deadline, shut down every socket the fetch opened, so whatever
    urllib3 is blocked in (headers, body, decoding) returns at once."""

    def __init__(self, seconds: float):
        self.fired = False
        self._socks: list[socket.socket] = []
        self._lock = threading.Lock()
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True

    def add(self, sock: socket.socket) -> None:
        with self._lock:
            self._socks.append(sock)
            if self.fired:
                _shutdown(sock)

    def _fire(self) -> None:
        with self._lock:
            self.fired = True
            for sock in self._socks:
                _shutdown(sock)

    def __enter__(self) -> "_Watchdog":
        _WATCH.dog = self
        self._timer.start()
        return self

    def __exit__(self, *exc) -> None:
        self._timer.cancel()
        _WATCH.dog = None


def _shutdown(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


_WATCH = threading.local()  # the fetching thread's current _Watchdog


def _watched(conn_cls):
    """A urllib3 connection class that hands its raw socket (before any TLS
    wrap) to the current thread's watchdog."""
    class Watched(conn_cls):
        def _new_conn(self):
            sock = super()._new_conn()
            dog = getattr(_WATCH, "dog", None)
            if dog is not None:
                dog.add(sock)
            return sock
    return Watched


class _WatchedHTTPPool(urllib3.HTTPConnectionPool):
    ConnectionCls = _watched(urllib3.connection.HTTPConnection)


class _WatchedHTTPSPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = _watched(urllib3.connection.HTTPSConnection)


def _read_capped(resp) -> bytes:
    """read1 returns as soon as decoded bytes arrive, so the size cap is
    checked as the body grows rather than after a full 64 KB fill."""
    buf = bytearray()
    while True:
        chunk = resp.read1(64 * 1024)
        if not chunk:
            return bytes(buf)
        buf += chunk
        if len(buf) > FEED_MAX_BYTES:
            raise FeedTooLarge(f"body over {FEED_MAX_BYTES} bytes")


_REDIRECTS = (301, 302, 303, 307, 308)


def _get_capped(url: str) -> tuple[int, dict, bytes]:
    """GET a feed with urllib3, following redirects by hand. requests reads a
    redirect's whole body, uncapped, even with allow_redirects=False; here each
    3xx is closed unread. One watchdog deadline covers every hop.
    Returns (status, headers, body)."""
    timeout = urllib3.Timeout(connect=FEED_TIMEOUT[0], read=FEED_TIMEOUT[1])
    with _Watchdog(FEED_DEADLINE) as dog:
        try:
            result = _follow(url, timeout)
        except requests.RequestException:
            if dog.fired:
                raise FeedTooLarge(f"feed took over {FEED_DEADLINE}s") from None
            raise  # ours, and an OSError subclass, so it must come first
        except (urllib3.exceptions.HTTPError, OSError) as exc:
            if dog.fired:
                raise FeedTooLarge(f"feed took over {FEED_DEADLINE}s") from exc
            raise requests.ConnectionError(f"{type(exc).__name__}: {exc}") from exc
        except ValueError as exc:  # a malformed URL or Location header
            raise FeedRejected(f"bad URL: {exc}") from exc
        if dog.fired:
            # A shutdown socket can read as a clean EOF; never pass a truncated
            # body off as the whole feed.
            raise FeedTooLarge(f"feed took over {FEED_DEADLINE}s")
        return result


def _follow(url: str, timeout) -> tuple[int, dict, bytes]:
    with urllib3.PoolManager(headers={"User-Agent": feedparser.USER_AGENT}) as pool:
        pool.pool_classes_by_scheme = {"http": _WatchedHTTPPool, "https": _WatchedHTTPSPool}
        for _ in range(FEED_MAX_REDIRECTS + 1):
            if urlsplit(url).scheme not in ("http", "https"):
                raise FeedRejected(f"not an http(s) URL: {url}")
            resp = pool.request("GET", url, preload_content=False, redirect=False,
                                retries=False, timeout=timeout)
            try:
                if resp.status in _REDIRECTS and resp.headers.get("location"):
                    url = urljoin(url, resp.headers["location"])
                    continue
                if resp.status >= 400:
                    raise requests.HTTPError(f"HTTP {resp.status} for {url}")
                return resp.status, dict(resp.headers), _read_capped(resp)
            finally:
                resp.close()  # drops the connection without reading the rest
    raise FeedRejected(f"over {FEED_MAX_REDIRECTS} redirects")


def _dead_feed(url: str, exc: Exception):
    print(f"! feed {url}: {exc}", file=sys.stderr)
    parsed = feedparser.parse(io.BytesIO(b""))
    parsed["bozo"], parsed["bozo_exception"] = 1, exc
    return parsed


def _parse_feed(url: str):
    try:
        status, headers, body = _get_capped(url)
    except requests.RequestException as exc:
        return _dead_feed(url, exc)
    # A stream, never bare bytes: feedparser open()s a bytes argument as a
    # local filename first, so a body like b"/etc/passwd" would read that file.
    parsed = feedparser.parse(io.BytesIO(body), response_headers=headers)
    parsed["status"] = status
    return parsed


CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "outlets.yaml"

# Full article bodies are cached here so a dev `--plan-only` loop (and any re-run)
# doesn't re-scrape the same URLs. `state/` is already gitignored.
BODY_CACHE = Path(__file__).resolve().parent.parent / "state" / "bodies"

# The day's frozen article set, inside cache.day_dir() — see fetch_all().
SNAPSHOT_NAME = "articles.json"


@dataclass
class Article:
    title: str
    url: str
    source: str
    topic: str                       # feed group it came from (grounding/politics/…)
    weight: float                    # topic weight from config
    published: datetime | None
    summary: str = ""                # raw RSS summary/description (may be HTML)
    matched: list[str] = field(default_factory=list)  # watchlist entities present
    image_url: str = ""              # lead image, if the feed carried one
    body: str = ""                   # full readable article text (hydrated on demand)

    def as_row(self) -> dict:
        return {
            "title": self.title,
            "url": self.url,
            "source": self.source,
            "topic": self.topic,
            "published": self.published.isoformat() if self.published else "",
            "summary": self.summary,
            "matched": ", ".join(self.matched),
        }

    def to_dict(self) -> dict:
        """Full round-trip form for the day's snapshot — unlike as_row(), which
        is the lossy shape a helio table wants."""
        return {
            "title": self.title, "url": self.url, "source": self.source,
            "topic": self.topic, "weight": self.weight,
            "published": self.published.isoformat() if self.published else None,
            "summary": self.summary, "matched": list(self.matched),
            "image_url": self.image_url, "body": self.body,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Article":
        published = d.get("published")
        return cls(
            title=d["title"], url=d["url"], source=d["source"], topic=d["topic"],
            weight=float(d["weight"]),
            published=datetime.fromisoformat(published) if published else None,
            summary=d.get("summary", ""), matched=list(d.get("matched", [])),
            image_url=d.get("image_url", ""), body=d.get("body", ""),
        )


# ── lead images ───────────────────────────────────────────────────────────────
# Feeds advertise images four different ways, and roughly 2/3 of ours carry one
# at all (ESPN, Al Jazeera, TechCrunch and CNBC carry none) — which is why image
# selection happens per-STORY: a story with several sources usually has at least
# one illustrated member even when its lead article has no photo.
#
# Size is the whole game here. Feeds offer several renditions of the same photo
# and the first listed is usually the smallest: the Guardian advertises 140 /
# 460 / 700px in that order, so taking the first gets you a thumbnail stretched
# across half a dashboard. We take the WIDEST advertised variant instead.

_IMG_SRC_RE = re.compile(r'<img[^>]+src="([^"]+)"', re.I)

# Below this the image is a thumbnail, not a photo — better no panel than a
# blurry one. The Guardian's smallest rendition is 140px, the BBC's is 240px.
MIN_IMAGE_WIDTH = 400

# Feeds whose only rendition is too small, but whose CDN serves a wider one at a
# predictable path. BBC ships 240px thumbnails and accepts /800/ (verified).
# NB: only safe for UNSIGNED urls — the Guardian's carry an `&s=` signature over
# the width, so their variants must be *selected*, never rewritten.
_CDN_UPGRADES = (
    (re.compile(r"(ichef\.bbci\.co\.uk/(?:ace|news)/)(?:standard|cpsprodpb)/\d+/"),
     r"\g<1>standard/800/"),
)

# Tracking pixels, share badges and social chrome — never a story's lead image.
_IMG_REJECT = re.compile(r"(doubleclick|pixel|1x1|spacer|avatar|logo|icon|badge"
                         r"|feedburner|gravatar|/rss/|button)", re.I)


def _upgrade_image(url: str) -> tuple[str, int]:
    """Rewrite known-tiny CDN renditions to a usable width. Returns (url, width)
    where width is the upgraded width when we rewrote, else 0 (= unknown)."""
    for pattern, repl in _CDN_UPGRADES:
        new = pattern.sub(repl, url)
        if new != url:
            return new, 800
    return url, 0


def _width_of(url: str, advertised: str | int | None) -> int:
    """Best guess at a candidate's pixel width: the feed's own attribute, else a
    `width=` query param, else 0 for "unknown" (we keep those — an <img> in the
    body is usually full size — but rank them below anything measurable)."""
    try:
        if advertised and int(advertised) > 0:
            return int(advertised)
    except (TypeError, ValueError):
        pass
    m = re.search(r"[?&]width=(\d+)", url)
    return int(m.group(1)) if m else 0


def _entry_image(entry) -> str:
    """Best-effort lead image for one feed entry ("" when the feed carries none
    or offers only thumbnails). Picks the widest usable rendition."""
    candidates: list[tuple[int, str]] = []      # (width, url)

    for key in ("media_content", "media_thumbnail"):
        for m in entry.get(key) or []:
            if isinstance(m, dict) and m.get("url"):
                url = m["url"].strip()
                candidates.append((_width_of(url, m.get("width")), url))

    for link in entry.get("links") or []:
        if (link.get("rel") == "enclosure"
                and str(link.get("type", "")).startswith("image")
                and link.get("href")):
            url = link["href"].strip()
            candidates.append((_width_of(url, None), url))

    # Last resort: the first <img> inside the entry body.
    for key in ("content", "summary"):
        val = entry.get(key)
        html = ""
        if isinstance(val, list) and val:
            html = val[0].get("value", "") if isinstance(val[0], dict) else ""
        elif isinstance(val, str):
            html = val
        m = _IMG_SRC_RE.search(html or "")
        if m:
            url = m.group(1).strip()
            candidates.append((_width_of(url, None), url))

    usable: list[tuple[int, str]] = []
    for width, url in candidates:
        if not url.startswith("http") or _IMG_REJECT.search(url):
            continue
        if width and width < MIN_IMAGE_WIDTH:
            url, upgraded = _upgrade_image(url)
            if not upgraded:
                continue          # too small and no upgrade path — skip it
            width = upgraded
        usable.append((width, url))

    if not usable:
        return ""
    # Widest wins; unknown widths (0) rank last but still beat nothing.
    return max(usable, key=lambda c: c[0])[1]


def load_config(path: Path = CONFIG_PATH) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _entry_time(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        t = getattr(entry, key, None) or entry.get(key)
        if t:
            return datetime.fromtimestamp(time.mktime(t), tz=timezone.utc)
    return None


def _watchlist_matches(text: str, watchlist: dict) -> list[str]:
    low = text.lower()
    hits: list[str] = []
    for bucket in ("companies", "people", "teams"):
        for ent in watchlist.get(bucket, []) or []:
            if any(kw.lower() in low for kw in ent.get("keywords", [])):
                hits.append(ent["name"])
    return hits


def _fetch_fresh(config: dict) -> list[Article]:
    lookback = timedelta(hours=config.get("defaults", {}).get("lookback_hours", 30))
    cutoff = datetime.now(timezone.utc) - lookback
    watchlist = config.get("watchlist", {})

    seen: set[str] = set()
    articles: list[Article] = []
    for topic, group in config.get("feeds", {}).items():
        weight = float(group.get("weight", 1.0))
        for src in group.get("sources", []):
            parsed = _parse_feed(src["url"])
            for e in parsed.entries:
                url = (e.get("link") or "").strip()
                if not url or url in seen:
                    continue
                published = _entry_time(e)
                if published and published < cutoff:
                    continue
                seen.add(url)
                title = (e.get("title") or "").strip()
                summary = (e.get("summary") or "").strip()
                articles.append(Article(
                    title=title,
                    url=url,
                    source=src["name"],
                    topic=topic,
                    weight=weight,
                    published=published,
                    summary=summary[:1000],
                    matched=_watchlist_matches(f"{title} {summary}", watchlist),
                    image_url=_entry_image(e),
                ))
    # Freshest first; unknown timestamps sink to the bottom.
    articles.sort(key=lambda a: a.published or datetime.min.replace(tzinfo=timezone.utc),
                  reverse=True)
    return articles


def fetch_all(config: dict | None = None) -> list[Article]:
    """The day's articles, frozen on first fetch.

    A resumed run MUST see the identical article set: triage's prompt embeds
    this list, so a re-fetch (381 vs 385 articles on 2026-09-22) would change
    its cache key and cascade a miss through every downstream pass. Use
    `--fresh` to start a clean day."""
    config = config or load_config()
    snapshot = _cache.day_dir() / SNAPSHOT_NAME
    try:
        rows = json.loads(snapshot.read_text(encoding="utf-8"))
        arts = [Article.from_dict(r) for r in rows]
        print(f"· reusing today's {len(arts)}-article snapshot", file=sys.stderr)
        return arts
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    arts = _fetch_fresh(config)
    print(f"· fetched {len(arts)} fresh articles", file=sys.stderr)
    try:
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        # The pid keeps two concurrent writers from colliding on one tmp name.
        tmp = snapshot.with_suffix(f".json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps([a.to_dict() for a in arts]), encoding="utf-8")
        tmp.replace(snapshot)
    except (OSError, TypeError, ValueError):
        pass
    return arts


# ── full-text hydration ─────────────────────────────────────────────────────────
# RSS gives us only a title + teaser blurb. Every model pass downstream is only as
# deep as its input, so for the handful of articles that actually anchor a built
# story we fetch the real body with trafilatura. Kept deliberately fail-soft: any
# scrape that errors, times out, or comes back thin degrades to the RSS summary,
# so the pipeline never *depends* on a fetch succeeding.

# Below this an extraction is nav chrome / a paywall stub, not an article body —
# not worth trusting over the RSS teaser.
MIN_BODY_CHARS = 500


def _body_cache_path(url: str) -> Path:
    return BODY_CACHE / f"{hashlib.sha1(url.encode('utf-8')).hexdigest()}.txt"


def article_body(url: str) -> str:
    """Readable full text for one article URL, cached on disk. Returns "" on any
    failure or a too-thin extraction. Only successful, substantial fetches are
    cached — a miss is retried next run rather than poisoned to empty forever."""
    if not url.startswith("http"):
        return ""
    cache = _body_cache_path(url)
    if cache.exists():
        return cache.read_text(encoding="utf-8")

    text = ""
    try:
        import trafilatura

        downloaded = trafilatura.fetch_url(url)
        if downloaded:
            text = (trafilatura.extract(
                downloaded, include_comments=False, include_tables=False,
                favor_precision=True,
            ) or "").strip()
    except Exception:
        text = ""

    if len(text) < MIN_BODY_CHARS:
        return ""                       # don't cache misses; let a later run retry
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(text, encoding="utf-8")
    return text


def hydrate_bodies(arts: list[Article], limit: int = 3) -> int:
    """Fill `Article.body` in place for the top `limit` articles of a story — the
    ones that carry its substance. Extraction is the expensive step, so we cap it.
    Returns how many bodies were successfully hydrated."""
    got = 0
    for a in arts[:limit]:
        if not a.body:
            a.body = article_body(a.url)
        if a.body:
            got += 1
    return got


def check_feeds(config: dict | None = None) -> int:
    """Validate every feed URL; returns count of problem feeds (for exit code)."""
    config = config or load_config()
    problems = 0
    for topic, group in config.get("feeds", {}).items():
        for src in group.get("sources", []):
            parsed = _parse_feed(src["url"])
            n = len(parsed.entries)
            bozo = getattr(parsed, "bozo", 0)
            status = getattr(parsed, "status", "?")
            ok = n > 0 and not (bozo and n == 0)
            flag = "ok " if ok else "BAD"
            if not ok:
                problems += 1
            # Image coverage isn't a failure — several good feeds carry none —
            # but it's the thing that decides whether stories get hero images.
            imgs = sum(1 for e in parsed.entries[:10] if _entry_image(e))
            print(f"[{flag}] {topic:9} {src['name']:20} entries={n:<4} "
                  f"http={status:<4} img={imgs}/{min(10, n)}")
    print(f"\n{problems} feed(s) need attention." if problems else "\nAll feeds OK.")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fetch/validate news RSS feeds.")
    ap.add_argument("--check", action="store_true", help="validate feed URLs and exit")
    ap.add_argument("--limit", type=int, default=20, help="how many articles to print")
    args = ap.parse_args(argv)

    if args.check:
        return 1 if check_feeds() else 0

    # Deliberately bypass fetch_all's snapshot: freezing the day's article set
    # is a property of a RUN, not of any process that happens to call this. A
    # developer eyeballing feeds ahead of the unattended run must not freeze
    # the set that run then builds its whole day from.
    arts = _fetch_fresh(load_config())
    print(f"Fetched {len(arts)} fresh articles.\n")
    for a in arts[: args.limit]:
        tag = f" [{', '.join(a.matched)}]" if a.matched else ""
        print(f"· {a.source:18} {a.title[:80]}{tag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
