from datetime import datetime, timezone

from news import cache, fetch


def _article(url="https://example.com/a"):
    return fetch.Article(
        title="Fed cuts rates", url=url, source="Reuters", topic="markets",
        weight=1.5, published=datetime(2026, 9, 22, 14, 30, tzinfo=timezone.utc),
        summary="<p>text</p>", matched=["Federal Reserve"],
        image_url="https://example.com/a.jpg", body="Full body text.")


def test_article_round_trips_through_a_dict():
    a = _article()
    back = fetch.Article.from_dict(a.to_dict())
    assert back == a


def test_article_round_trips_without_a_published_date():
    a = _article()
    a.published = None
    assert fetch.Article.from_dict(a.to_dict()).published is None


def test_first_fetch_writes_the_snapshot(monkeypatch):
    monkeypatch.setattr(fetch, "_fetch_fresh", lambda config: [_article()])
    got = fetch.fetch_all({})
    assert len(got) == 1
    assert (cache.day_dir() / fetch.SNAPSHOT_NAME).exists()


def test_second_fetch_reuses_the_snapshot_without_the_network(monkeypatch):
    monkeypatch.setattr(fetch, "_fetch_fresh", lambda config: [_article()])
    first = fetch.fetch_all({})

    def boom(config):
        raise AssertionError("fetch_all must not hit the network on a snapshot hit")

    monkeypatch.setattr(fetch, "_fetch_fresh", boom)
    assert fetch.fetch_all({}) == first


def test_a_corrupt_snapshot_falls_back_to_fetching(monkeypatch):
    monkeypatch.setattr(fetch, "_fetch_fresh", lambda config: [_article()])
    fetch.fetch_all({})
    (cache.day_dir() / fetch.SNAPSHOT_NAME).write_text("{not json", encoding="utf-8")
    assert len(fetch.fetch_all({})) == 1


def test_a_wrong_shape_object_snapshot_falls_back_to_fetching(monkeypatch):
    monkeypatch.setattr(fetch, "_fetch_fresh", lambda config: [_article()])
    fetch.fetch_all({})
    snapshot = cache.day_dir() / fetch.SNAPSHOT_NAME
    snapshot.write_text('{"not": "a list"}', encoding="utf-8")
    assert len(fetch.fetch_all({})) == 1


def test_a_wrong_shape_list_snapshot_falls_back_to_fetching(monkeypatch):
    monkeypatch.setattr(fetch, "_fetch_fresh", lambda config: [_article()])
    fetch.fetch_all({})
    snapshot = cache.day_dir() / fetch.SNAPSHOT_NAME
    snapshot.write_text("[1, 2, 3]", encoding="utf-8")
    assert len(fetch.fetch_all({})) == 1


def test_the_cli_does_not_freeze_the_snapshot(monkeypatch):
    """A developer running `python -m news.fetch` to eyeball feeds (e.g. at
    06:50) must not freeze the article set the unattended 07:00 run then
    builds its whole day from. The CLI should call _fetch_fresh directly,
    never touching articles.json."""
    monkeypatch.setattr(fetch, "load_config", lambda: {})
    monkeypatch.setattr(fetch, "_fetch_fresh", lambda config: [_article()])
    assert fetch.main([]) == 0
    assert not (cache.day_dir() / fetch.SNAPSHOT_NAME).exists()
