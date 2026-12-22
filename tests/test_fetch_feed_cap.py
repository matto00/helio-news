"""_parse_feed caps a feed's body in size and wall time, and never lets
feedparser treat the body as a filename."""
from unittest.mock import MagicMock, patch

from news import fetch

RSS = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
       b'<item><title>Hello</title><link>https://example.com/a</link></item>'
       b'</channel></rss>')


def _resp(chunks, status=200):
    resp = MagicMock()
    resp.__enter__.return_value = resp
    resp.status_code = status
    resp.headers = {"content-type": "application/rss+xml"}
    resp.iter_content.return_value = iter(chunks)
    return resp


def test_normal_feed_parses():
    with patch("news.fetch.requests.get", return_value=_resp([RSS[:50], RSS[50:]])) as get:
        parsed = fetch._parse_feed("https://example.com/feed")
    assert get.call_args.kwargs["stream"] is True
    assert [e.title for e in parsed.entries] == ["Hello"]
    assert parsed["status"] == 200


def test_oversized_feed_is_dead(monkeypatch):
    monkeypatch.setattr(fetch, "FEED_MAX_BYTES", 100)
    with patch("news.fetch.requests.get", return_value=_resp([b"x" * 60] * 10)):
        parsed = fetch._parse_feed("https://example.com/feed")
    assert parsed.entries == [] and parsed.bozo
    assert isinstance(parsed.bozo_exception, fetch.FeedTooLarge)


def test_slow_drip_feed_is_dead(monkeypatch):
    clock = iter(range(0, 1000, 30))  # each monotonic() call advances 30s
    monkeypatch.setattr(fetch.time, "monotonic", lambda: next(clock))
    with patch("news.fetch.requests.get", return_value=_resp([b"x"] * 10)):
        parsed = fetch._parse_feed("https://example.com/feed")
    assert parsed.entries == [] and isinstance(parsed.bozo_exception, fetch.FeedTooLarge)


def test_body_that_is_a_path_is_not_opened():
    with patch("news.fetch.requests.get", return_value=_resp([b"/etc/passwd"])):
        parsed = fetch._parse_feed("https://example.com/feed")
    assert parsed.entries == [] and "root:" not in str(parsed)
