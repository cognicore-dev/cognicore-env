"""Facts are merged or updated when saved, and recall shows the current version."""

import pytest

from cognicore.memory.base import MemoryEntry, MemoryScope
from cognicore.memory.compact_recall import compact_search
from cognicore.memory.consolidate import classify, remember
from cognicore.memory.sqlite_backend import SQLiteMemoryBackend


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.delenv("COGNICORE_CONSOLIDATE", raising=False)
    return SQLiteMemoryBackend(str(tmp_path / "m.db"))


def fact(text, scope=MemoryScope.USER, category="general"):
    return MemoryEntry(text=text, category=category, scope=scope, scope_id="", memory_type="semantic")


@pytest.mark.parametrize("new, old, verdict", [
    ("Staging deploys on Fridays.", "staging deploys on fridays", "duplicate"),
    ("Staging deploys on Mondays", "Staging deploys on Fridays", "update"),
    ("Billing retries failed charges five times", "Billing retries failed charges three times", "update"),
    ("The API timeout is 30s", "The API timeout is 10s", "update"),
    ("We pin Postgres 16 in production", "We pin Postgres 15 in production", "update"),
    ("Dark mode is enabled by default", "Dark mode is disabled by default", "update"),
    # names are not values: two different facts
    ("The prod API key is in Vault", "The staging API key is in Vault", None),
    ("Bob owns billing", "Alice owns billing", None),
    # added or dropped detail, or a different sentence
    ("Staging deploys on Fridays after the freeze", "Staging deploys on Fridays", None),
    ("Use Redis for caching", "Use Postgres for billing", None),
    ("5", "3", None),  # nothing in common to anchor an update
    # identifiers name different things
    ("Billing note number 5", "Billing note number 4", None),
    ("Ticket 4128 is blocked on QA", "Ticket 4127 is blocked on QA", None),
    ("ENG-4128 is blocked on QA", "ENG-4127 is blocked on QA", None),
])
def test_classify(new, old, verdict):
    assert classify(new, old) == verdict


def test_a_repeated_fact_is_not_stored_twice(backend):
    first, action, _ = remember(backend, fact("Staging deploys on Fridays"))
    again, action2, _ = remember(backend, fact("staging deploys on fridays."))
    assert (action, action2) == ("stored", "duplicate") and again == first
    assert backend.count() == 1


def test_an_updated_value_replaces_the_old_fact_without_deleting_it(backend):
    old_id, _, _ = remember(backend, fact("Staging deploys on Fridays"))
    new_id, action, replaced = remember(backend, fact("Staging deploys on Mondays"))
    assert action == "updated" and replaced == old_id
    old = backend.get_by_id(old_id)
    assert old.invalidated_by == new_id and backend.get_by_id(new_id).supersedes == old_id
    assert backend.count() == 2  # kept for history

    out = [r.entry for r in compact_search(backend, "when does staging deploy", top_k=3)]
    assert [e.text for e in out] == ["Staging deploys on Mondays"]  # the new one, in the old one's place


def test_an_outdated_fact_found_alone_is_labelled(backend):
    old_id, _, _ = remember(backend, fact("Staging deploys on Fridays"))
    remember(backend, fact("Staging deploys on Mondays"))
    out = compact_search(backend, "Fridays", top_k=3)
    assert len(out) == 1 and out[0].entry.text.startswith("[outdated: replaced by id=")
    assert backend.get_by_id(old_id).text == "Staging deploys on Fridays"  # the stored text is unchanged


def test_scopes_and_documents_are_never_merged(backend):
    remember(backend, fact("Staging deploys on Fridays", scope=MemoryScope.PROJECT))
    _, action, _ = remember(backend, fact("Staging deploys on Mondays", scope=MemoryScope.USER))
    assert action == "stored"
    backend.store(MemoryEntry(text="Refunds take 5 days", category="document:policy.pdf",
                              scope=MemoryScope.USER, scope_id="", session_id="doc:1"))
    _, action, _ = remember(backend, fact("Refunds take 7 days"))
    assert action == "stored"


def test_switch_off(backend, monkeypatch):
    monkeypatch.setenv("COGNICORE_CONSOLIDATE", "0")
    remember(backend, fact("Staging deploys on Fridays"))
    _, action, _ = remember(backend, fact("Staging deploys on Fridays"))
    assert action == "stored" and backend.count() == 2


def test_recall_without_updates_is_unchanged(backend):
    for i in range(8):
        backend.store(fact(f"Billing note number {i} about retries"))
    assert [r.entry.entry_id for r in compact_search(backend, "billing retries", top_k=3)][:3] == \
        [r.entry.entry_id for r in backend.search("billing retries", top_k=3)]


def test_hosted_remember_reports_repeats_and_updates(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace

    jwt = pytest.importorskip("jwt")
    from cognicore.connectors import remote

    monkeypatch.setenv("COGNICORE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNICORE_USE_SEMANTIC", "0")
    monkeypatch.delenv("COGNICORE_DB_PATH", raising=False)
    token = jwt.encode({"sub": "github:1", "typ": "access", "exp": int(time.time()) + 600},
                       remote.JWT_SECRET, algorithm=remote.JWT_ALGORITHM)
    request = SimpleNamespace(headers={"Authorization": f"Bearer {token}"}, query_params={})
    ctx = SimpleNamespace(request_context=SimpleNamespace(request=request, meta=None))

    first = remote.cognicore_remember("Staging deploys on Fridays", ctx)
    assert first.startswith("Stored 1 fact (id=") and "already" not in first
    assert "was already saved" in remote.cognicore_remember("Staging deploys on Fridays", ctx)
    updated = remote.cognicore_remember("Staging deploys on Mondays", ctx)
    assert "replaces id=" in updated
    recall = remote.cognicore_recall("staging deploys", ctx)
    assert "Mondays" in recall and "Fridays" not in recall


def test_a_value_updated_twice_shows_the_newest(backend):
    remember(backend, fact("The payments API timeout is 10s"))
    remember(backend, fact("The payments API timeout is 30s"))
    newest, _, _ = remember(backend, fact("The payments API timeout is 45s"))
    out = compact_search(backend, "payments API timeout", top_k=5)
    assert [r.entry.text for r in out] == ["The payments API timeout is 45s"]
    assert str(out[0].entry.entry_id) == newest
