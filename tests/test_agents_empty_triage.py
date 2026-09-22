"""An empty triage must fail loudly, never quietly produce an empty day.

On 2026-09-22 triage ran to the generation cap twice, returned {}, and the run
finished with zero stories — which on a dashboard is indistinguishable from a
quiet news day. The model failing to answer is an error, not an editorial
judgement that nothing happened.
"""

import pytest

from news import agents
from news.fetch import Article


class FakeOllama:
    """Stub matching Ollama.chat_json's signature — no network/ollama needed."""

    def __init__(self, responses):
        self.responses = list(responses)

    def chat_json(self, model, system, user, temperature=0.2, think=None):
        return self.responses.pop(0) if self.responses else {}


def _articles(n=3):
    return [Article(title=f"Story {i}", url=f"https://example.com/{i}",
                    source="Reuters", topic="markets", weight=1.0, published=None)
            for i in range(n)]


def _config():
    return {"defaults": {"top_stories": 8, "triage_candidates": 80,
                         "per_section_stories": 2},
            "models": {}, "reasoning": {}, "ollama": {}}


def test_empty_triage_over_real_candidates_raises(monkeypatch):
    monkeypatch.setattr(agents, "Ollama", lambda *a, **k: FakeOllama([{}]))
    with pytest.raises(agents.EmptyTriageError):
        agents.enrich(_articles(), _config())


def test_the_error_names_how_many_candidates_were_offered(monkeypatch):
    monkeypatch.setattr(agents, "Ollama", lambda *a, **k: FakeOllama([{}]))
    with pytest.raises(agents.EmptyTriageError, match="3 candidate"):
        agents.enrich(_articles(3), _config())


def test_no_articles_at_all_is_not_a_triage_failure(monkeypatch):
    """Nothing fetched is a different problem, and the existing empty-plan path
    already reports it — don't blame triage for an empty input."""
    monkeypatch.setattr(agents, "Ollama", lambda *a, **k: FakeOllama([{}]))
    plan = agents.enrich([], _config())
    assert plan.stories == []
