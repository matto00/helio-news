import json

from news import agents, cache


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return {"message": {"content": json.dumps(self._payload)}}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError("unexpected raise_for_status in test")


def _client():
    return agents.Ollama("http://localhost:11434", timeout=5, num_ctx=1024)


def _patch_post(monkeypatch, responses):
    """Record each POST and return queued responses."""
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append(json)
        return responses.pop(0)

    monkeypatch.setattr(agents.requests, "post", fake_post)
    return calls


def test_result_is_cached_and_second_call_skips_http(monkeypatch):
    calls = _patch_post(monkeypatch, [FakeResponse({"stories": [1]})])
    assert _client().chat_json("m", "sys", "user") == {"stories": [1]}
    assert len(calls) == 1
    # Second identical call: the queue is empty, so any HTTP would IndexError.
    assert _client().chat_json("m", "sys", "user") == {"stories": [1]}
    assert len(calls) == 1


def test_a_changed_prompt_is_a_miss(monkeypatch):
    calls = _patch_post(monkeypatch, [FakeResponse({"a": 1}), FakeResponse({"b": 2})])
    _client().chat_json("m", "sys", "user")
    assert _client().chat_json("m", "sys", "DIFFERENT") == {"b": 2}
    assert len(calls) == 2


def test_empty_fallback_is_not_cached(monkeypatch):
    unparseable = FakeResponse(None)
    unparseable.json = lambda: {"message": {"content": "not json"}}
    another = FakeResponse(None)
    another.json = lambda: {"message": {"content": "still not json"}}
    _patch_post(monkeypatch, [unparseable, another])
    assert _client().chat_json("m", "sys", "user") == {}
    # Assert on the day directory directly rather than reconstructing the key
    # from options literals: if the key formula's shape ever changes, a
    # hand-built key would silently assert None on a key nothing wrote,
    # staying green through a real caching regression.
    assert list(cache.day_dir().glob("*.json")) == []


def test_an_empty_object_result_is_not_cached_and_a_second_call_reissues(monkeypatch):
    """A runaway generation that hits num_predict can still emit a parseable but
    empty `{}` — that's a failure in disguise, not a real answer, so it must not
    be cached: caching it would turn a loud multi-minute failure into a silent,
    permanently-empty day on every replay until --fresh."""
    calls = _patch_post(monkeypatch, [FakeResponse({}), FakeResponse({})])
    assert _client().chat_json("m", "sys", "user") == {}
    assert len(calls) == 1
    # No cache entry was written, so a second identical call re-issues the
    # HTTP request rather than replaying a phantom empty answer.
    assert _client().chat_json("m", "sys", "user") == {}
    assert len(calls) == 2
    assert list(cache.day_dir().glob("*.json")) == []


def test_an_unwritable_cache_root_degrades_to_a_miss(monkeypatch):
    """A cache failure must never abort a run — it degrades to a miss. Deleting
    the try/except from cache.put would leave every other test green while
    making an unwritable state/ abort the 07:00 run, so exercise that path
    directly: chat_json must still return the parsed answer, not raise."""
    calls = _patch_post(monkeypatch, [FakeResponse({"stories": [1]})])
    root = cache.day_dir().parent  # == cache.CACHE_ROOT for the patched root
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o500)
    try:
        assert _client().chat_json("m", "sys", "user") == {"stories": [1]}
        assert len(calls) == 1
    finally:
        # Restore permissions so pytest's tmp_path cleanup can remove the
        # directory tree; a stray 0o500 dir would otherwise resist deletion
        # and could break later tests.
        root.chmod(0o700)


def test_a_500_is_not_cached_and_the_retry_result_is(monkeypatch):
    calls = _patch_post(monkeypatch,
                        [FakeResponse(None, status_code=500), FakeResponse({"ok": True})])
    assert _client().chat_json("m", "sys", "user") == {"ok": True}
    assert len(calls) == 2
    # Replayed under the FIRST attempt's key, so a resume makes no HTTP call.
    assert _client().chat_json("m", "sys", "user") == {"ok": True}
    assert len(calls) == 2


def test_repeat_penalty_is_pinned_on_every_attempt(monkeypatch):
    # ollama 0.34 dropped the default repeat_penalty from 1.1 to 1.0, and
    # gpt-oss's high-effort thinking then looped (triage 24k → 54k tokens,
    # runs to the cap parsed as nothing). Send it explicitly so a server
    # upgrade can't silently change sampling again.
    unparseable = FakeResponse(None)
    unparseable.json = lambda: {"message": {"content": "not json"}}
    calls = _patch_post(monkeypatch, [unparseable, FakeResponse({"ok": 1})])
    _client().chat_json("m", "sys", "user")
    assert [c["options"]["repeat_penalty"] for c in calls] == [1.1, 1.1]
