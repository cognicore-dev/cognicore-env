"""Time awareness: "as of <date>" recall answers from what was known, and true, at that date."""

from datetime import datetime

import pytest

from cognicore.memory import as_of
from cognicore.memory.base import MemoryEntry, MemoryScope
from cognicore.memory.compact_recall import compact_search
from cognicore.memory.consolidate import remember
from cognicore.memory.sqlite_backend import SQLiteMemoryBackend

NOW = datetime(2026, 12, 6, 12).timestamp()


def day(text):
    return datetime.strptime(text, "%Y-%m-%d").timestamp()


@pytest.mark.parametrize("query, expected, rest", [
    ("which database did we use as of March 2026?", "2026-03-31", "which database did we use"),
    ("deploy day as of 2026-03-14", "2026-03-14", "deploy day"),
    ("owner as of March 14, 2026", "2026-03-14", "owner"),
    ("as of 14 March 2026 who owned billing", "2026-03-14", "who owned billing"),
    ("what was the timeout back in March", "2026-03-31", "what was the timeout"),
    ("as of May", "2026-05-31", "as of May"),  # nothing left to search with: keep the query
    ("plan as of last week", "2026-11-29", "plan"),
    ("as of 3 months ago what did we use", "2026-09-07", "what did we use"),
])
def test_parse(query, expected, rest):
    ts, cleaned = as_of.parse(query, NOW)
    assert datetime.fromtimestamp(ts).strftime("%Y-%m-%d") == expected and cleaned == rest


@pytest.mark.parametrize("query", [
    "what caused the outage on 1 March?",  # a date as the subject, not "as of"
    "what may happen next",
    "as of 31 February 2026 who owned billing",  # not a date
    "billing retries",
])
def test_no_as_of(query):
    assert as_of.parse(query, NOW) == (None, query)


def test_a_month_without_a_year_is_the_latest_one_not_in_the_future():
    ts, _ = as_of.parse("as of December", datetime(2026, 3, 1).timestamp())
    assert datetime.fromtimestamp(ts).strftime("%Y-%m-%d") == "2025-12-31"


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.delenv("COGNICORE_CONSOLIDATE", raising=False)
    return SQLiteMemoryBackend(str(tmp_path / "m.db"))


def save(backend, text, when):
    entry = MemoryEntry(text=text, category="general", scope=MemoryScope.USER, scope_id="", timestamp=day(when))
    return remember(backend, entry)


def test_search_honours_question_timestamp(backend):
    save(backend, "Billing uses Stripe for card payments", "2026-02-01")
    save(backend, "Billing moved invoices to Paddle", "2026-06-01")
    texts = [r.entry.text for r in backend.search("billing", top_k=5, question_timestamp=day("2026-03-01"))]
    assert texts == ["Billing uses Stripe for card payments"]


def test_recall_as_of_shows_the_value_that_was_current_then(backend):
    save(backend, "Staging deploys on Fridays", "2026-02-01")
    save(backend, "Staging deploys on Mondays", "2026-06-01")  # an update of the same fact

    now = [r.entry.text for r in compact_search(backend, "when does staging deploy", top_k=3)]
    assert now == ["Staging deploys on Mondays"]
    then = [r.entry.text for r in compact_search(backend, "when does staging deploy as of March 2026", top_k=3)]
    assert then == ["Staging deploys on Fridays"]  # current back then: not labelled outdated
    later = [r.entry.text for r in compact_search(backend, "when does staging deploy as of July 2026", top_k=3)]
    assert later == ["Staging deploys on Mondays"]


def test_a_date_before_anything_was_saved_falls_back_to_plain_recall(backend):
    save(backend, "Staging deploys on Fridays", "2026-02-01")
    out = compact_search(backend, "when does staging deploy as of 2025-01-01", top_k=3)
    assert [r.entry.text for r in out] == ["Staging deploys on Fridays"]


def test_queries_without_as_of_are_unchanged(backend):
    for i in range(8):
        backend.store(MemoryEntry(text=f"Billing note number {i} about retries", category="general",
                                  scope=MemoryScope.USER, scope_id=""))
    assert [r.entry.entry_id for r in compact_search(backend, "billing retries", top_k=3)][:3] == \
        [r.entry.entry_id for r in backend.search("billing retries", top_k=3)]
