import json
from datetime import date

import pytest

from news import agents, cache


@pytest.fixture(autouse=True)
def tmp_cache_root(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_ROOT", tmp_path / "cache")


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
    assert cache.get(cache.key("m", "sys", "user",
                               {"num_ctx": 1024,
                                "num_predict": agents.Ollama.NUM_PREDICT,
                                "temperature": 0.2}, None)) is None


def test_a_500_is_not_cached_and_the_retry_result_is(monkeypatch):
    calls = _patch_post(monkeypatch,
                        [FakeResponse(None, status_code=500), FakeResponse({"ok": True})])
    assert _client().chat_json("m", "sys", "user") == {"ok": True}
    assert len(calls) == 2
    # Replayed under the FIRST attempt's key, so a resume makes no HTTP call.
    assert _client().chat_json("m", "sys", "user") == {"ok": True}
    assert len(calls) == 2
