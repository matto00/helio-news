import json
from datetime import date

import pytest

from news import cache


@pytest.fixture(autouse=True)
def tmp_cache_root(tmp_path, monkeypatch):
    """Every test gets its own cache root — never touch the real state/."""
    monkeypatch.setattr(cache, "CACHE_ROOT", tmp_path / "cache")
    return tmp_path / "cache"


def _key():
    return cache.key("gpt-oss:latest", "sys", "user", {"temperature": 0.2}, "high")


def test_key_is_stable_across_calls():
    assert _key() == _key()


def test_key_changes_with_every_request_field():
    base = _key()
    assert cache.key("other:latest", "sys", "user", {"temperature": 0.2}, "high") != base
    assert cache.key("gpt-oss:latest", "SYS", "user", {"temperature": 0.2}, "high") != base
    assert cache.key("gpt-oss:latest", "sys", "USER", {"temperature": 0.2}, "high") != base
    assert cache.key("gpt-oss:latest", "sys", "user", {"temperature": 0.0}, "high") != base
    assert cache.key("gpt-oss:latest", "sys", "user", {"temperature": 0.2}, "low") != base


def test_key_ignores_option_ordering():
    a = cache.key("m", "s", "u", {"num_ctx": 8, "temperature": 0.2}, None)
    b = cache.key("m", "s", "u", {"temperature": 0.2, "num_ctx": 8}, None)
    assert a == b


def test_get_returns_none_on_miss():
    assert cache.get(_key()) is None


def test_put_then_get_round_trips():
    cache.put(_key(), {"stories": [{"slug": "fed-cut"}]})
    assert cache.get(_key()) == {"stories": [{"slug": "fed-cut"}]}


def test_get_returns_none_on_corrupt_entry(tmp_cache_root):
    k = _key()
    cache.put(k, {"ok": True})
    (cache.day_dir() / f"{k}.json").write_text("{not json", encoding="utf-8")
    assert cache.get(k) is None


def test_entries_are_scoped_to_their_day():
    k = _key()
    cache.put(k, {"ok": True}, day=date(2026, 9, 21))
    assert cache.get(k, day=date(2026, 9, 22)) is None
    assert cache.get(k, day=date(2026, 9, 21)) == {"ok": True}


def test_sweep_deletes_other_days_and_keeps_today():
    today, yesterday = date(2026, 9, 22), date(2026, 9, 21)
    cache.put(_key(), {"ok": True}, day=today)
    cache.put(_key(), {"ok": True}, day=yesterday)
    removed = cache.sweep(day=today)
    assert removed == 1
    assert cache.get(_key(), day=today) == {"ok": True}
    assert cache.get(_key(), day=yesterday) is None


def test_sweep_ignores_a_missing_root(tmp_cache_root):
    assert cache.sweep(day=date(2026, 9, 22)) == 0


def test_sweep_ignores_unexpected_entries(tmp_cache_root):
    tmp_cache_root.mkdir(parents=True)
    (tmp_cache_root / "README").write_text("not a day", encoding="utf-8")
    assert cache.sweep(day=date(2026, 9, 22)) == 0
    assert (tmp_cache_root / "README").exists()


def test_drop_day_removes_todays_entries():
    cache.put(_key(), {"ok": True})
    cache.drop_day()
    assert cache.get(_key()) is None
