"""_parse_feed caps a feed in size and wall time (redirects included) and never
lets feedparser treat the body as a filename. Runs against a real local HTTP
server, because the bugs these guard against live in how the socket is read."""
import gzip
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from news import fetch

RSS = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
       b'<item><title>Hello</title><link>https://example.com/a</link></item>'
       b'</channel></rss>')


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, body=b"", headers=()):
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        if not any(k.lower() == "transfer-encoding" for k, _ in headers):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _drip(self, chunked: bool):
        """One byte every 0.2s, forever (until the client hangs up)."""
        self.send_response(200)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Content-Length", str(10_000_000))
        self.end_headers()
        while True:
            self.wfile.write(b"1\r\nx\r\n" if chunked else b"x")
            self.wfile.flush()
            time.sleep(0.2)

    def _raw_drip(self, head: bytes, unit: bytes):
        """Write `head` verbatim, then `unit` every 0.2s, forever."""
        self.wfile.write(head)
        while True:
            self.wfile.flush()
            time.sleep(0.2)
            self.wfile.write(unit)

    def do_GET(self):
        try:
            p = self.path
            if p == "/drip-headers":
                self._raw_drip(b"HTTP/1.1 200 OK\r\nX-Slow: ", b"a")
            if p == "/drip-gzip-preamble":
                # gzip header with FNAME set, then a filename that never ends:
                # the decoder never yields a byte.
                self._raw_drip(b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\n"
                               b"Content-Length: 10000000\r\n\r\n"
                               b"\x1f\x8b\x08\x08\x00\x00\x00\x00\x00\x03", b"n")
            if p == "/drip-until-close":
                # No length, no chunking: the body ends when the socket closes,
                # so a watchdog shutdown reads like a normal end.
                self._raw_drip(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + RSS[:40], b"x")
            if p == "/rss":
                self._send(200, RSS, [("Content-Type", "application/rss+xml")])
            elif p == "/rss-gzip":
                self._send(200, gzip.compress(RSS), [("Content-Encoding", "gzip")])
            elif p == "/path-body":
                self._send(200, b"/etc/passwd")
            elif p == "/big":
                self._send(200, b"x" * 5000)
            elif p == "/drip":
                self._drip(chunked=False)
            elif p == "/drip-chunked":
                self._drip(chunked=True)
            elif p == "/redirect":
                self._send(302, b"", [("Location", "/rss")])
            elif p == "/redirect-stalled-body":
                # Promises a 10 MB redirect body, sends a few bytes, then stalls.
                self.send_response(302)
                self.send_header("Location", "/rss")
                self.send_header("Content-Length", str(10_000_000))
                self.end_headers()
                self.wfile.write(b"x" * 10)
                self.wfile.flush()
                time.sleep(30)
            elif p == "/loop":
                self._send(302, b"", [("Location", "/loop")])
            elif p == "/bad-location":
                self._send(302, b"", [("Location", "http://[bad/")])
            elif p == "/to-file":
                self._send(302, b"", [("Location", "file:///etc/passwd")])
            else:
                self._send(404)
        except (BrokenPipeError, ConnectionResetError):
            pass


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture(autouse=True)
def tight_limits(monkeypatch):
    monkeypatch.setattr(fetch, "FEED_TIMEOUT", (2, 2))
    monkeypatch.setattr(fetch, "FEED_DEADLINE", 1)
    monkeypatch.setattr(fetch, "FEED_MAX_BYTES", 1000)


def _timed(url):
    t0 = time.monotonic()
    parsed = fetch._parse_feed(url)
    return parsed, time.monotonic() - t0


def test_normal_feed_parses(server):
    parsed = fetch._parse_feed(server + "/rss")
    assert [e.title for e in parsed.entries] == ["Hello"]
    assert parsed["status"] == 200


def test_gzip_feed_is_decoded(server):
    assert [e.title for e in fetch._parse_feed(server + "/rss-gzip").entries] == ["Hello"]


def test_body_that_is_a_path_is_not_opened(server):
    parsed = fetch._parse_feed(server + "/path-body")
    assert parsed.entries == [] and "root:" not in str(parsed)


def test_oversized_feed_is_dead(server):
    parsed = fetch._parse_feed(server + "/big")
    assert parsed.entries == [] and isinstance(parsed.bozo_exception, fetch.FeedTooLarge)


@pytest.mark.parametrize("path", ["/drip", "/drip-chunked", "/drip-headers",
                                  "/drip-gzip-preamble", "/drip-until-close"])
def test_dripping_feed_hits_the_deadline(server, path):
    parsed, elapsed = _timed(server + path)
    assert isinstance(parsed.bozo_exception, fetch.FeedTooLarge)
    assert elapsed < 1.8  # deadline 1s + one drip interval, not a 64 KB fill


def test_redirect_is_followed(server):
    assert [e.title for e in fetch._parse_feed(server + "/redirect").entries] == ["Hello"]


def test_redirect_body_is_not_read(server):
    parsed, elapsed = _timed(server + "/redirect-stalled-body")
    assert [e.title for e in parsed.entries] == ["Hello"]
    assert elapsed < 1.5  # reading the stalled body would wait out the 2s read timeout


def test_redirect_loop_is_dead(server):
    parsed = fetch._parse_feed(server + "/loop")
    assert isinstance(parsed.bozo_exception, fetch.FeedRejected)


def test_redirect_off_http_is_dead(server):
    parsed = fetch._parse_feed(server + "/to-file")
    assert isinstance(parsed.bozo_exception, fetch.FeedRejected)


def test_malformed_redirect_is_dead_not_a_crash(server):
    parsed = fetch._parse_feed(server + "/bad-location")
    assert isinstance(parsed.bozo_exception, fetch.FeedRejected)


@pytest.fixture
def tls_dripper():
    """A raw TCP server that answers a TLS ClientHello with a record header
    promising 16 KB, then drips it one byte every 0.2s."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()

    def drip(conn):
        try:
            conn.recv(4096)
            conn.send(b"\x16\x03\x03\x40\x00")
            while True:
                conn.send(b"\x00")
                time.sleep(0.2)
        except OSError:
            pass

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=drip, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    yield f"https://127.0.0.1:{srv.getsockname()[1]}/"
    srv.close()


def test_dripping_tls_handshake_hits_the_deadline(tls_dripper):
    parsed, elapsed = _timed(tls_dripper)
    assert isinstance(parsed.bozo_exception, fetch.FeedTooLarge)
    assert elapsed < 1.8
