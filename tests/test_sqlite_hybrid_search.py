"""Hybrid search in SQLiteMemoryBackend: keyword + vector rankings fused with RRF.

These pin what the hybrid path must keep (exact lookups first, filters, score
bounds) and what it fixes (no 5,000-row cap, no embedding during search, old
rows converted or backfilled). The providers here are tiny fakes so the tests
need no ML packages.
"""

import hashlib
import json
from pathlib import Path
from typing import List

import pytest

from cognicore.memory import sqlite_backend as sb
from cognicore.memory.base import EmbeddingProvider, MemoryEntry, MemoryScope
from cognicore.memory.sqlite_backend import SQLiteMemoryBackend

SEARCH_SET = json.loads(
    (Path(__file__).resolve().parent.parent / "benchmarks" / "search" / "search_set.json").read_text(encoding="utf-8")
)


class HashedProvider(EmbeddingProvider):
    """Each word hashes into one of 64 buckets: noisy vectors, deterministic."""

    def __init__(self, dim: int = 64):
        self.dim = dim
        self.single = 0
        self.batched = 0

    def _vec(self, text: str) -> List[float]:
        vec = [0.0] * self.dim
        for tok in text.lower().split():
            vec[int(hashlib.md5(tok.encode()).hexdigest(), 16) % self.dim] += 1.0
        return vec

    def embed(self, text: str) -> List[float]:
        self.single += 1
        return self._vec(text)

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        self.batched += len(texts)
        return [self._vec(t) for t in texts]

    @property
    def dimension(self) -> int:
        return self.dim


class ConceptProvider(EmbeddingProvider):
    """Texts that mention a word from the same concept get the same direction.

    Lets a test find a memory by meaning when it shares no word with the query,
    which only the vector ranking can do.
    """

    CONCEPTS = [{"ocean", "sea", "waves"}, {"car", "vehicle", "truck"}]

    def embed(self, text: str) -> List[float]:
        words = set(text.lower().split())
        vec = [0.01, 0.0, 0.0]
        for i, concept in enumerate(self.CONCEPTS, start=1):
            if words & concept:
                vec[i] = 1.0
        return vec

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        return [self.embed(t) for t in texts]

    @property
    def dimension(self) -> int:
        return 3


def _load_search_set(backend, filler: int = 0):
    ids = backend.store_many([MemoryEntry(text=m["text"], category="general", timestamp=1000 + i)
                              for i, m in enumerate(SEARCH_SET["memories"])])
    id_map = dict(zip(ids, (m["id"] for m in SEARCH_SET["memories"])))
    if filler:
        backend.store_many([MemoryEntry(text=f"Note {i}: the weekly planning item was moved", timestamp=5000 + i)
                            for i in range(filler)])
    return id_map


@pytest.mark.parametrize("provider", [None, HashedProvider()], ids=["keyword", "hybrid"])
def test_exact_lookups_stay_first(tmp_path, provider):
    """Every id/version/path query returns its memory first, with and without embeddings."""
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=provider)
    id_map = _load_search_set(backend, filler=300)
    for q in (q for q in SEARCH_SET["queries"] if q["kind"] == "exact"):
        results = backend.search(q["q"], top_k=5)
        assert results, q["q"]
        assert id_map.get(results[0].entry.entry_id) == q["expect"], (q["q"], results[0].entry.text)
        if provider:  # an exact match scores in the top half, everything else below it
            assert results[0].score >= 0.5


def test_keyword_side_ignores_stop_words(tmp_path):
    """A question's filler words must not make unrelated memories look like keyword hits."""
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=ConceptProvider())
    backend.store(MemoryEntry(text="what we did with the build was not good"))
    target = backend.store(MemoryEntry(text="the sea was calm"))
    results = backend.search("what did we do about the ocean", top_k=2)
    assert results[0].entry.entry_id == target


def test_keyword_queries_stay_in_top_five(tmp_path):
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=HashedProvider())
    id_map = _load_search_set(backend, filler=300)
    for q in (q for q in SEARCH_SET["queries"] if q["kind"] == "keyword"):
        ranked = [id_map.get(r.entry.entry_id) for r in backend.search(q["q"], top_k=5)]
        assert q["expect"] in ranked, (q["q"], ranked)


def test_old_memory_found_by_meaning_past_5000_newer_rows(tmp_path):
    """The old cap only looked at the newest 5,000 rows; the oldest memory must still be found."""
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=ConceptProvider())
    target = backend.store(MemoryEntry(text="the sea was calm on launch day", timestamp=1.0))
    backend.store_many([MemoryEntry(text=f"filler note {i}", timestamp=10.0 + i) for i in range(5100)])

    results = backend.search("ocean", top_k=3)  # shares no word with the target
    assert results and results[0].entry.entry_id == target


def test_search_does_not_embed_stored_memories(tmp_path):
    provider = HashedProvider()
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=provider)
    backend.store_many([MemoryEntry(text=f"deploy note {i}") for i in range(20)])
    provider.single = provider.batched = 0

    backend.search("deploy note", top_k=5)
    assert provider.single == 1  # the query
    assert provider.batched == 0


def test_vectors_stored_as_unit_float16(tmp_path):
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=HashedProvider(dim=64))
    backend.store(MemoryEntry(text="alpha beta gamma"))
    with backend._get_conn() as conn:
        row = conn.execute("SELECT embedding_vec, embedding_json FROM memory_entries").fetchone()
    assert len(row["embedding_vec"]) == 64 * 2  # float16: two bytes per dimension
    assert row["embedding_json"] is None
    assert sum(x * x for x in sb._dot_all([row["embedding_vec"]], [1.0] * 64)) > 0


def _insert_legacy_row(backend, text, embedding_json=None):
    with backend._get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO memory_entries (text, category, scope, timestamp, state, embedding_json) "
            "VALUES (?, 'general', 'global', 1.0, 'candidate', ?)",
            (text, embedding_json),
        )
        return str(cur.lastrowid)


def test_legacy_json_vectors_are_converted_without_embedding(tmp_path):
    provider = ConceptProvider()
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=provider)
    old = _insert_legacy_row(backend, "the sea was calm", json.dumps(provider.embed("the sea was calm")))

    results = backend.search("ocean", top_k=1)
    assert results and results[0].entry.entry_id == old
    with backend._get_conn() as conn:
        assert conn.execute("SELECT embedding_vec FROM memory_entries WHERE entry_id = ?", (old,)).fetchone()[0]


def test_rows_without_vectors_are_backfilled_a_batch_per_search(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "BACKFILL_PER_SEARCH", 3)
    provider = HashedProvider()
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=provider)
    for i in range(10):
        _insert_legacy_row(backend, f"legacy memory {i}")

    def missing():
        with backend._get_conn() as conn:
            return conn.execute("SELECT COUNT(*) FROM memory_entries WHERE embedding_vec IS NULL").fetchone()[0]

    assert backend.search("legacy memory", top_k=5)  # keyword ranking finds them meanwhile
    assert missing() == 7
    assert backend.backfill_embeddings(batch_size=4) == 7
    assert missing() == 0
    assert backend.backfill_embeddings() == 0


def test_changing_model_dimension_reembeds(tmp_path):
    path = str(tmp_path / "m.db")
    SQLiteMemoryBackend(path, provider=HashedProvider(dim=16)).store(MemoryEntry(text="alpha"))
    backend = SQLiteMemoryBackend(path, provider=HashedProvider(dim=32))
    assert backend.backfill_embeddings() == 1
    with backend._get_conn() as conn:
        assert len(conn.execute("SELECT embedding_vec FROM memory_entries").fetchone()[0]) == 32 * 2


def test_filters_apply_to_both_rankings(tmp_path):
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=ConceptProvider())
    backend.store(MemoryEntry(text="sea trip notes", category="travel", metadata={"team": "a"}))
    keep = backend.store(MemoryEntry(text="sea trip notes", category="travel", metadata={"team": "b"},
                                     scope=MemoryScope.PROJECT, scope_id="p1"))
    backend.store(MemoryEntry(text="sea trip notes", category="work", metadata={"team": "b"}))
    archived = backend.store(MemoryEntry(text="sea trip notes", category="travel", metadata={"team": "b"}))
    backend.update(archived, state="archived")

    results = backend.search("ocean sea", top_k=10, category="travel", metadata_filters={"team": "b"})
    assert [r.entry.entry_id for r in results] == [keep]
    results = backend.search("ocean sea", top_k=10, scope=MemoryScope.PROJECT, scope_id="p1")
    assert [r.entry.entry_id for r in results] == [keep]


def test_hybrid_scores_bounded_and_sorted(tmp_path):
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=HashedProvider())
    _load_search_set(backend)
    for q in SEARCH_SET["queries"]:
        results = backend.search(q["q"], top_k=5)
        scores = [r.score for r in results]
        assert scores
        assert all(0.0 < s <= 1.0 for s in scores)
        assert scores == sorted(scores, reverse=True)
        assert all(r.source == "hybrid" for r in results)
        assert len(results) <= 5


def test_fts_syntax_in_query_is_safe(tmp_path, caplog):
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=HashedProvider())
    backend.store(MemoryEntry(text="payments-api NOT ready (see OR notes)"))
    for query in ['payments-api', 'NOT OR AND', '"unbalanced', '***', 'a']:
        backend.search(query, top_k=3)
    assert "FTS5 keyword ranking failed" not in caplog.text


@pytest.mark.parametrize("query,expected", [
    ("ENG-4127", ["eng-4127"]),
    ("PR #228", ["#228"]),
    ("port 9000", ["9000"]),
    ("auth/config.py", ["auth/config.py"]),
    ("what is COGNICORE_USE_SEMANTIC?", ["cognicore_use_semantic"]),
    ("numpy 1.26.4.", ["1.26.4"]),
    ("why did we pick sqlite", []),
])
def test_query_identifiers(query, expected):
    assert SQLiteMemoryBackend._query_identifiers(query) == expected


def test_pure_python_fallback_matches_numpy(monkeypatch):
    vecs = [[1.0, 2.0, 2.0], [0.0, 3.0, 4.0]]
    query = [1.0, 0.0, 0.0]
    with_numpy = sb._dot_all([sb._vec_to_blob(v) for v in vecs], query)
    monkeypatch.setattr(sb, "_np", None)
    without = sb._dot_all([sb._vec_to_blob(v) for v in vecs], query)
    assert without == pytest.approx(with_numpy, abs=1e-6)


def test_weak_meaning_only_matches_do_not_pad_the_results(tmp_path, monkeypatch):
    """Embeddings rate every memory; ones far below the best, with no strong keyword match, are dropped."""
    from cognicore.memory.base import MemoryEntry as _Entry
    from cognicore.memory.sqlite_backend import SQLiteMemoryBackend as _Backend

    monkeypatch.delenv("COGNICORE_MEANING_ONLY_KEEP", raising=False)

    class Provider:
        dimension = 2

        def embed(self, text):
            return [1.0, 0.0] if "retry" in text.lower() or "retries" in text.lower() else [0.3, 1.0]

        def embed_batch(self, texts):
            return [self.embed(t) for t in texts]

    backend = _Backend(str(tmp_path / "m.db"), provider=Provider())
    backend.store(_Entry(text="Billing retries failed charges three times", category="general"))
    for i in range(6):
        backend.store(_Entry(text=f"Unrelated note {i} about the office move", category="general"))
    found = [r.entry.text for r in backend.search("how often do we retry payments", top_k=5)]
    assert found == ["Billing retries failed charges three times"]
    assert [r.entry.entry_id for r in backend.search("office move", top_k=10)][:3] == \
        [r.entry.entry_id for r in backend.search("office move", top_k=3)]  # still rank-then-cut

    monkeypatch.setenv("COGNICORE_MEANING_ONLY_KEEP", "0")  # the switch restores padding
    assert len(backend.search("how often do we retry payments", top_k=5)) == 5


class _CountingProvider:
    dimension = 3

    def __init__(self):
        self.calls = 0

    def embed(self, text):
        self.calls += 1
        return [1.0, 0.5, 0.0] if "retr" in text.lower() else [0.0, 0.5, 1.0]

    def embed_batch(self, texts):
        return [self.embed(t) for t in texts]


def test_background_embedding_saves_without_waiting_and_fills_in_after(tmp_path):
    from cognicore.memory import sqlite_backend as sb
    from cognicore.memory.base import MemoryEntry as _Entry

    provider = _CountingProvider()
    backend = sb.SQLiteMemoryBackend(str(tmp_path / "bg.db"), provider=provider, embed_in_background=True)
    entry_id = backend.store(_Entry(text="Billing retries failed charges", category="general"))
    ids = backend.store_many([_Entry(text=f"Office note {i}", category="general") for i in range(3)])
    sb.wait_for_embeddings()
    with backend._get_conn() as conn:
        blobs = [r[0] for r in conn.execute("SELECT embedding_vec FROM memory_entries ORDER BY entry_id")]
    assert len(blobs) == 4 and all(sb._blob_fits(b, 3) for b in blobs)
    assert backend.search("how do we retry payments", top_k=1)[0].entry.entry_id == entry_id
    assert ids


def test_vectors_are_stored_as_float16_and_old_float32_rows_still_score(tmp_path, monkeypatch):
    import numpy as np

    from cognicore.memory import sqlite_backend as sb

    blob = sb._vec_to_blob([3.0, 4.0, 0.0])
    assert len(blob) == 3 * 2
    query = [0.6, 0.8, 0.0]
    legacy = np.asarray(query, dtype=np.float32).tobytes()
    new, old = sb._dot_all([blob, legacy], query)
    assert abs(new - 1.0) < 1e-3 and abs(old - 1.0) < 1e-6
    monkeypatch.setattr(sb, "_np", None)  # the same bytes and scores without numpy
    assert sb._vec_to_blob([3.0, 4.0, 0.0]) == blob
    assert [round(x, 3) for x in sb._dot_all([blob, legacy], query)] == [round(new, 3), round(old, 3)]


def test_background_embedding_never_recreates_a_deleted_database(tmp_path):
    from cognicore.memory import sqlite_backend as sb
    backend = sb.SQLiteMemoryBackend(str(tmp_path / "gone.db"), provider=_CountingProvider())
    backend.db_path = tmp_path / "deleted.db"  # as if the account was deleted after the save
    sb._embed_later(backend, [1])
    sb.wait_for_embeddings()
    assert not backend.db_path.exists()


class _WindowProvider:
    """Short "meaning" texts and the query "zebra" point the same way; everything else is orthogonal."""

    dimension = 3
    max_tokens = 50

    def embed(self, text):
        return [1.0, 0.0, 0.0] if text == "zebra" or "meaning" in text else [0.0, 1.0, 0.0]

    def embed_batch(self, texts):
        return [self.embed(t) for t in texts]


def test_memories_longer_than_the_model_window_are_ranked_by_keywords(tmp_path):
    from cognicore.memory import sqlite_backend as sb
    from cognicore.memory.base import MemoryEntry as _Entry

    backend = sb.SQLiteMemoryBackend(str(tmp_path / "w.db"), provider=_WindowProvider())
    long_id = backend.store(_Entry(text="We talked about the zebra exhibit. " + "filler words " * 60))
    short_id = backend.store(_Entry(text="a meaning match with no shared words"))
    ranked = [r.entry.entry_id for r in backend.search("zebra", top_k=2)]
    # The long memory's vector saw only its start; its keyword match ranks it first, the
    # short memory still comes back on meaning.
    assert ranked == [long_id, short_id]


class _CoverageProvider:
    dimension = 3

    def embed(self, text):
        if text == "credentials API keys":
            return [1.0, 0.0, 0.0]
        if "secrets" in text:
            return [0.15, 0.9887, 0.0]  # a weak meaning match (cosine 0.15)
        return [0.0, 0.0, 1.0]

    def embed_batch(self, texts):
        return [self.embed(t) for t in texts]


def test_one_shared_common_word_does_not_outrank_a_meaning_match(tmp_path):
    from cognicore.memory import sqlite_backend as sb
    from cognicore.memory.base import MemoryEntry as _Entry

    backend = sb.SQLiteMemoryBackend(str(tmp_path / "c.db"), provider=_CoverageProvider())
    answer = backend.store(_Entry(text="secrets are read from environment variables"))
    backend.store(_Entry(text="The payments API timeout is 30s"))  # shares only "API"
    assert sb._coverage(sb._query_terms("credentials API keys"), "The payments API timeout is 30s") == 1 / 3
    assert backend.search("credentials API keys", top_k=1)[0].entry.entry_id == answer


def test_hybrid_keyword_side_matches_other_word_forms():
    from cognicore.memory import sqlite_backend as sb

    assert sb._query_terms("where do periodic jobs get scheduled") == ["periodic", "jobs", "schedul"]
    assert [sb._stem(w) for w in ("access", "uses", "bus", "running")] == ["access", "uses", "bus", "runn"]


# The in-memory vector cache: served while nothing changes, reloaded as soon as a row does.


def _ids(results):
    return [r.entry.entry_id for r in results]


def test_vector_cache_serves_repeat_searches_without_reading_vectors(tmp_path, monkeypatch):
    sb.clear_vector_cache()
    backend = SQLiteMemoryBackend(str(tmp_path / "c.db"), provider=ConceptProvider())
    backend.store_many([MemoryEntry(text=t, category="general") for t in ["the sea was calm", "a red truck", "lunch"]])
    first = _ids(backend.search("ocean waves", top_k=2))
    calls = []
    real = sb._dot_all
    monkeypatch.setattr(sb, "_dot_all", lambda *a: calls.append(1) or real(*a))
    assert _ids(backend.search("ocean waves", top_k=2)) == first and not calls  # served from the cache


def test_vector_cache_sees_new_archived_and_other_process_changes(tmp_path):
    sb.clear_vector_cache()
    path = str(tmp_path / "c.db")
    backend = SQLiteMemoryBackend(path, provider=ConceptProvider())
    backend.store(MemoryEntry(text="lunch at noon", category="general"))
    backend.search("ocean", top_k=3)  # cached without the sea memory
    other = SQLiteMemoryBackend(path, provider=ConceptProvider())  # another connection, as another process
    sea = other.store(MemoryEntry(text="the sea was calm", category="general"))
    assert sea in _ids(backend.search("ocean", top_k=3))
    other.update(sea, state="archived")
    assert sea not in _ids(backend.search("ocean", top_k=3))


def test_vector_cache_never_serves_a_recreated_database(tmp_path):
    sb.clear_vector_cache()
    path = tmp_path / "c.db"
    backend = SQLiteMemoryBackend(str(path), provider=ConceptProvider())
    backend.store(MemoryEntry(text="the sea was calm", category="general"))
    assert backend.search("ocean", top_k=1)
    import gc

    del backend
    gc.collect()  # Windows keeps a file open until its connections are collected
    path.unlink()
    fresh = SQLiteMemoryBackend(str(path), provider=ConceptProvider())
    truck = fresh.store(MemoryEntry(text="a red truck", category="general"))
    assert _ids(fresh.search("ocean vehicle", top_k=3)) == [truck]


def test_vector_cache_is_bounded(tmp_path, monkeypatch):
    sb.clear_vector_cache()
    monkeypatch.setattr(sb, "VECTOR_CACHE_MB", 0)  # nothing fits: searches read the vectors each time
    backend = SQLiteMemoryBackend(str(tmp_path / "c.db"), provider=ConceptProvider())
    backend.store(MemoryEntry(text="the sea was calm", category="general"))
    assert backend.search("ocean", top_k=1) and not sb._vector_cache


def test_text_index_is_only_rewritten_when_text_changes(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    backend = SQLiteMemoryBackend(str(path))
    with sqlite3.connect(path) as conn:  # a database from before: the trigger fired on any update
        conn.execute("DROP TRIGGER memory_entries_au")
        conn.execute("CREATE TRIGGER memory_entries_au AFTER UPDATE ON memory_entries BEGIN "
                     "INSERT INTO memory_fts(memory_fts, rowid, text) VALUES('delete', old.entry_id, old.text); "
                     "INSERT INTO memory_fts(rowid, text) VALUES (new.entry_id, new.text); END")
    SQLiteMemoryBackend(str(path))
    with sqlite3.connect(path) as conn:
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'memory_entries_au'").fetchone()[0]
    assert "UPDATE OF text" in sql
    entry_id = backend.store(MemoryEntry(text="billing retries failed charges", category="general"))
    backend.update(entry_id, state="archived")
    backend.update(entry_id, state="active")
    assert _ids(backend.search("billing retries", top_k=1)) == [entry_id]


def test_saving_a_fact_needs_no_model_call(tmp_path):
    from cognicore.memory.consolidate import remember

    provider = HashedProvider()
    backend = SQLiteMemoryBackend(str(tmp_path / "s.db"), provider=provider, embed_in_background=True)
    first, action, _ = remember(backend, MemoryEntry(text="Staging deploys on Fridays", scope=MemoryScope.USER))
    sb.wait_for_embeddings()
    provider.single = provider.batched = 0
    assert remember(backend, MemoryEntry(text="staging deploys on fridays.", scope=MemoryScope.USER))[1] == "duplicate"
    _, action, old = remember(backend, MemoryEntry(text="Staging deploys on Mondays", scope=MemoryScope.USER))
    assert (action, old) == ("updated", first)
    assert provider.single == 0  # the lookup used keywords; the new fact is embedded in the background
    sb.wait_for_embeddings()


def test_similarity_top_matches_heapq_including_ties():
    import heapq
    import random

    np = pytest.importorskip("numpy")
    rng = random.Random(3)
    for trial in range(200):
        n = rng.randint(1, 120)
        ids = sorted(rng.sample(range(1, 10_000), n)) if trial % 2 else rng.sample(range(1, 10_000), n)
        scores = np.array([rng.choice([0.1, 0.5, 0.5, 0.9, rng.random()]) for _ in range(n)], dtype=np.float32)
        sim = sb._Similarity(np.array(ids, dtype=np.int64), scores)
        as_dict = dict(zip(ids, scores.tolist()))
        for k in (0, 1, 5, 50, n, n + 3):
            assert set(sim.top(k)) == set(heapq.nlargest(k, as_dict, key=as_dict.__getitem__)), (trial, k)
        for entry_id in ids[:10] + [0, 10_001]:
            assert sim.get(entry_id, -1.0) == as_dict.get(entry_id, -1.0)
        wanted = set(rng.sample(ids, min(n, 30))) | {0, 10_001}
        assert sim.subset(wanted) == {i: as_dict[i] for i in wanted if i in as_dict}


@pytest.mark.parametrize("background", [False, True])
def test_bulk_save_is_embedded_in_chunks_and_every_row_gets_a_vector(tmp_path, monkeypatch, background):
    provider = HashedProvider()
    calls = []
    real = provider.embed_batch
    monkeypatch.setattr(provider, "embed_batch", lambda texts: calls.append(len(texts)) or real(texts))
    monkeypatch.setattr(sb, "EMBED_CHUNK", 7)
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=provider, publish_events=False,
                                  embed_in_background=background)
    backend.store_many([MemoryEntry(text=f"note number {i} about topic {i % 5}") for i in range(30)])
    sb.wait_for_embeddings()
    assert calls and max(calls) <= 7 and sum(calls) == 30
    with backend._get_conn() as conn:
        missing = conn.execute("SELECT COUNT(*) FROM memory_entries WHERE embedding_vec IS NULL").fetchone()[0]
    assert missing == 0


@pytest.mark.parametrize("background", [False, True])
def test_bulk_save_batches_texts_by_length_and_each_row_keeps_its_own_vector(tmp_path, monkeypatch, background):
    provider = HashedProvider()
    batches = []
    real = provider.embed_batch
    monkeypatch.setattr(provider, "embed_batch", lambda texts: batches.append(texts) or real(texts))
    monkeypatch.setattr(sb, "EMBED_CHUNK", 4)
    texts = [("word " * (n % 7 + 1)) + f"note {n}" for n in range(23)]  # lengths out of order
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=provider, publish_events=False,
                                  embed_in_background=background)
    ids = backend.store_many([MemoryEntry(text=t) for t in texts])
    sb.wait_for_embeddings()
    lengths = [len(t) for batch in batches for t in batch]
    assert lengths == sorted(lengths) and max(len(b) for b in batches) <= 4
    with backend._get_conn() as conn:
        stored = dict(conn.execute("SELECT entry_id, embedding_vec FROM memory_entries").fetchall())
    for entry_id, text in zip(ids, texts):
        assert stored[int(entry_id)] == sb._vec_to_blob(real([text])[0])


def test_background_embedding_waits_for_a_burst_of_saves_and_writes_them_together(tmp_path, monkeypatch):
    provider = HashedProvider()
    calls = []
    real = provider.embed_batch
    monkeypatch.setattr(provider, "embed_batch", lambda texts: calls.append(len(texts)) or real(texts))
    monkeypatch.setattr(sb, "EMBED_QUIET", 0.5)  # generous, so a slow test machine still counts as one burst
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=provider, publish_events=False,
                                  embed_in_background=True)
    sb.wait_for_embeddings()
    for i in range(10):
        backend.store(MemoryEntry(text=f"burst note {i}"))
    sb.wait_for_embeddings()
    assert sum(calls) == 10 and len(calls) <= 2
    with backend._get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_entries WHERE embedding_vec IS NULL").fetchone()[0] == 0


# After a save the cached vectors are patched from the change log, not reloaded whole.


def _patches(monkeypatch):
    """Record what each _patch_vectors call returned (None: reloaded whole)."""
    seen = []
    real = SQLiteMemoryBackend._patch_vectors

    def spy(self, *args):
        out = real(self, *args)
        seen.append(out is not None)
        return out

    monkeypatch.setattr(SQLiteMemoryBackend, "_patch_vectors", spy)
    return seen


def _fresh_ids(backend, query, **kw):
    sb.clear_vector_cache()
    return _ids(backend.search(query, **kw))


@pytest.mark.parametrize("background", [False, True], ids=["sync", "background"])
def test_vector_cache_rereads_only_changed_rows_and_ranks_as_a_full_reload(tmp_path, monkeypatch, background):
    sb.clear_vector_cache()
    seen = _patches(monkeypatch)
    backend = SQLiteMemoryBackend(str(tmp_path / "p.db"), provider=HashedProvider(), embed_in_background=background)
    id_map = _load_search_set(backend, filler=50)
    sb.wait_for_embeddings()
    queries = [q["q"] for q in SEARCH_SET["queries"][:12]]
    for q in queries:
        backend.search(q, top_k=5)
    ids = list(id_map)
    steps = [
        lambda: backend.store(MemoryEntry(text="the release checklist moved to the wiki", category="general")),
        lambda: backend.store_many([MemoryEntry(text=f"standup note {i} about the wiki", category="general")
                                    for i in range(3)]),
        lambda: backend.update(ids[0], state="archived"),
        lambda: backend.update(ids[1], category="other"),
        lambda: backend.delete(ids[2]),
    ]
    for step in steps:
        step()
        for q in queries[:4]:
            patched = _ids(backend.search(q, top_k=5))
            assert patched == _fresh_ids(backend, q, top_k=5), q
            sb.wait_for_embeddings()
    assert seen and all(seen)  # every change was applied as a patch


def test_vector_cache_reloads_whole_when_the_change_log_is_trimmed(tmp_path, monkeypatch):
    sb.clear_vector_cache()
    monkeypatch.setattr(sb, "VECTOR_CHANGES_KEPT", 2)  # the log keeps two changes
    seen = _patches(monkeypatch)
    backend = SQLiteMemoryBackend(str(tmp_path / "t.db"), provider=ConceptProvider())
    backend.store(MemoryEntry(text="lunch at noon", category="general"))
    backend.search("ocean", top_k=3)
    sea = backend.store_many([MemoryEntry(text=f"the sea was calm {i}", category="general") for i in range(4)])
    assert set(_ids(backend.search("ocean", top_k=5))) == set(sea)
    assert seen == [False]
    with backend._get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_vector_changes").fetchone()[0] == 2


def test_database_from_before_the_change_log_gets_it(tmp_path, monkeypatch):
    import sqlite3

    sb.clear_vector_cache()
    path = tmp_path / "old.db"
    SQLiteMemoryBackend(str(path), provider=ConceptProvider()).store(MemoryEntry(text="lunch", category="general"))
    with sqlite3.connect(path) as conn:
        for name in ("ai", "ad", "au", "trim"):
            conn.execute(f"DROP TRIGGER memory_vector_log_{name}")
        conn.execute("DROP TABLE memory_vector_changes")
    seen = _patches(monkeypatch)
    backend = SQLiteMemoryBackend(str(path), provider=ConceptProvider())
    backend.search("ocean", top_k=3)
    sea = backend.store(MemoryEntry(text="the sea was calm", category="general"))
    assert _ids(backend.search("ocean", top_k=1)) == [sea] and seen == [True]


def test_background_search_leaves_its_vector_write_to_the_worker_which_embeds_nothing_twice(tmp_path, monkeypatch):
    sb.clear_vector_cache()
    monkeypatch.setattr(sb, "EMBED_QUIET", 0.5)  # the worker waits, so the search below comes first
    provider = HashedProvider()
    embedded = []
    real = provider.embed_batch
    monkeypatch.setattr(provider, "embed_batch", lambda texts: embedded.extend(texts) or real(texts))
    backend = SQLiteMemoryBackend(str(tmp_path / "w.db"), provider=provider, embed_in_background=True)
    backend.store(MemoryEntry(text="lunch at noon", category="general"))
    sb.wait_for_embeddings()
    backend.search("lunch", top_k=1)  # cached
    text = "the deploy runbook lives in the ops wiki"
    entry_id = backend.store(MemoryEntry(text=text, category="general"))
    assert _ids(backend.search("deploy runbook wiki", top_k=1)) == [entry_id]  # found by meaning at once
    sb.wait_for_embeddings()
    assert embedded.count(text) == 1
    with backend._get_conn() as conn:
        blob = conn.execute("SELECT embedding_vec FROM memory_entries WHERE entry_id = ?", (entry_id,)).fetchone()[0]
    assert blob == sb._vec_to_blob(provider._vec(text))


def test_saves_and_vector_writes_to_one_database_share_a_write_lock(tmp_path):
    one = SQLiteMemoryBackend(str(tmp_path / "l.db"))
    two = SQLiteMemoryBackend(str(tmp_path / "l.db"))
    assert sb._write_lock(one) is sb._write_lock(two)
    with sb._write_lock(one):  # reentrant: a vector write inside a held lock does not deadlock
        one.store(MemoryEntry(text="saved while the lock is held", category="general"))


def test_keyword_coverage_counts_word_prefixes_both_ways():
    import random
    import re

    def reference(terms, text):  # the word-by-word definition
        words = set(re.findall(r"\w+", text.lower()))
        return sum(1 for t in terms if any(w.startswith(t) or (len(w) > 2 and t.startswith(w)) for w in words)) / len(terms)

    assert sb._coverage(["schedul", "job"], "Cron schedules the jobs") == 1.0
    assert sb._coverage(["credential"], "the cred store") == 1.0  # a word of 3+ letters it starts with
    assert sb._coverage(["credential"], "cr ed") == 0.0  # shorter words do not count
    rng = random.Random(7)
    for _ in range(5000):
        text = " ".join("".join(rng.choice("abc_1") for _ in range(rng.randint(1, 5))) for _ in range(rng.randint(0, 6)))
        terms = ["".join(rng.choice("abc_1") for _ in range(rng.randint(1, 6))) for _ in range(rng.randint(1, 4))]
        assert sb._coverage(terms, text) == reference(terms, text), (terms, text)


# A backend per MCP tool call: the tables are set up once per database and process.


def _init_calls(monkeypatch):
    calls = []
    real = SQLiteMemoryBackend._init_db
    monkeypatch.setattr(SQLiteMemoryBackend, "_init_db", lambda self: calls.append(1) or real(self))
    return calls


def test_reopening_a_set_up_database_skips_the_table_checks(tmp_path, monkeypatch):
    calls = _init_calls(monkeypatch)
    path = str(tmp_path / "o.db")
    first = SQLiteMemoryBackend(path)
    entry_id = first.store(MemoryEntry(text="the sea was calm", category="general"))
    again = SQLiteMemoryBackend(path)
    with again._get_conn() as conn:
        assert conn.execute("SELECT text FROM memory_entries WHERE entry_id = ?", (entry_id,)).fetchone()[0] \
            == "the sea was calm"
    assert calls == [1]


def test_tables_are_checked_again_after_a_schema_change_or_a_new_file(tmp_path, monkeypatch):
    import gc
    import sqlite3
    from contextlib import closing

    calls = _init_calls(monkeypatch)
    path = tmp_path / "o.db"
    backend = SQLiteMemoryBackend(str(path))
    with closing(sqlite3.connect(path)) as conn:  # another program drops a trigger: set up again
        conn.execute("DROP TRIGGER memory_vector_log_ai")
    SQLiteMemoryBackend(str(path)).search("anything")  # checked on its first connection
    assert len(calls) == 2
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'memory_vector_log_ai'").fetchone()
    del backend
    gc.collect()  # Windows keeps a file open until its connections are collected
    path.unlink()  # a new database at the same path, even with the same schema: set up again
    fresh = SQLiteMemoryBackend(str(path))
    assert fresh.store(MemoryEntry(text="saved into the new file", category="general"))
    assert len(calls) == 3


def test_a_reopened_backend_searches_on_the_connection_that_checked_its_tables(tmp_path, monkeypatch):
    """An MCP tool call (a new backend, then one search) opens one connection, not two."""
    path = str(tmp_path / "c.db")
    SQLiteMemoryBackend(path).store(MemoryEntry(text="the harbour opens at dawn", category="general"))
    opened = []
    real = sb.sqlite3.connect
    monkeypatch.setattr(sb.sqlite3, "connect", lambda *a, **k: opened.append(1) or real(*a, **k))
    results = SQLiteMemoryBackend(path).search("harbour dawn")
    assert [r.entry.text for r in results] == ["the harbour opens at dawn"]
    assert len(opened) == 1


def test_the_checking_connection_goes_only_to_its_own_thread(tmp_path):
    import threading

    path = str(tmp_path / "t.db")
    SQLiteMemoryBackend(path).store(MemoryEntry(text="kept for its own thread", category="general"))
    backend = SQLiteMemoryBackend(path)
    first = backend._first_conn[0]
    seen = []

    def other():
        conn = backend._get_conn()  # another thread: a connection of its own; the kept one is closed
        seen.append(conn is not first and conn.execute("SELECT count(*) FROM memory_entries").fetchone()[0])
        conn.close()

    worker = threading.Thread(target=other)
    worker.start()
    worker.join()
    assert seen == [1]
    with pytest.raises(sb.sqlite3.ProgrammingError):
        first.execute("SELECT 1")  # closed
    assert backend.search("kept thread")  # this thread opens a new one


def test_connections_read_through_a_memory_map_only_where_it_pays(tmp_path):
    """Windows, 64-bit, a local fixed drive: there a read call per page is slow. Elsewhere a disk
    error under a map would stop the process for a gain of under 0.1 ms."""
    import os
    import sys

    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"))
    expected = sb.MMAP_BYTES if os.name == "nt" and sys.maxsize > 2**32 else 0
    with backend._get_conn() as conn:
        assert conn.execute("PRAGMA mmap_size").fetchone()[0] == expected
    assert sb._mmap_bytes(r"\\fileserver\share\memories.db") == 0  # a network share, on any system


def _closed_within(conn, seconds):
    """Whether a backend's kept connection is closed within *seconds*. The closing thread takes it
    from the backend before it closes it, so waiting for it to leave the backend is not enough."""
    import time

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            conn.cursor()  # raises once the connection is closed
        except sb.sqlite3.ProgrammingError:
            return True
        time.sleep(0.01)
    return False


def test_an_unused_checking_connection_is_closed_so_the_file_is_not_held_open(tmp_path, monkeypatch):
    import gc

    monkeypatch.setattr(sb, "FIRST_CONN_SECONDS", 0.3)
    path = tmp_path / "idle.db"
    SQLiteMemoryBackend(str(path)).store(MemoryEntry(text="made long before its first query", category="general"))
    gc.collect()
    idle = SQLiteMemoryBackend(str(path))
    first = idle._first_conn[0]
    assert _closed_within(first, 5)  # taken from the backend, then closed
    assert "_first_conn" not in idle.__dict__
    with pytest.raises(sb.sqlite3.ProgrammingError):
        first.execute("SELECT 1")
    path.unlink()  # nothing holds the file, even on Windows, while the backend lives on
    assert not path.exists()


def _made(path):
    import gc

    SQLiteMemoryBackend(str(path)).store(MemoryEntry(text="made before", category="general"))
    gc.collect()
    return path


def test_a_connection_due_later_does_not_hold_back_one_due_sooner(tmp_path, monkeypatch):
    """Unused connections are closed in the order they are due, not the order they were kept."""
    monkeypatch.setattr(sb, "FIRST_CONN_SECONDS", 30.0)
    late = SQLiteMemoryBackend(str(_made(tmp_path / "late.db")))
    monkeypatch.setattr(sb, "FIRST_CONN_SECONDS", 0.3)
    soon = SQLiteMemoryBackend(str(_made(tmp_path / "soon.db")))
    assert _closed_within(soon._first_conn[0], 5)
    assert "_first_conn" in late.__dict__  # not due yet
    late.__dict__.pop("_first_conn")[0].close()


def test_a_fake_clock_elsewhere_does_not_move_when_connections_are_closed(tmp_path, monkeypatch):
    """A test that swaps time.monotonic (as the rate-limit tests do) cannot stall the closing thread."""
    import time

    real = time.monotonic
    monkeypatch.setattr(sb, "FIRST_CONN_SECONDS", 0.3)
    monkeypatch.setattr(time, "monotonic", lambda: real() + 100_000)
    queued_under_fake_clock = SQLiteMemoryBackend(str(_made(tmp_path / "fake.db")))  # kept alive: the closing
    first = queued_under_fake_clock._first_conn[0]  # thread holds backends weakly
    monkeypatch.setattr(time, "monotonic", real)
    after = SQLiteMemoryBackend(str(_made(tmp_path / "after.db")))
    second = after._first_conn[0]
    assert _closed_within(first, 5) and _closed_within(second, 5)


def test_vacuum_leaves_no_deleted_text_in_the_file_while_another_connection_maps_it(tmp_path):
    """Windows will not cut off the end of a memory-mapped file, where VACUUM leaves the old pages."""
    from cognicore.utils.sqlite import vacuum_and_wipe

    path = tmp_path / "w.db"
    backend = SQLiteMemoryBackend(str(path))
    backend.store_many([MemoryEntry(text=f"secret plan number {i} for the merger", category="general")
                        for i in range(400)])
    backend.store(MemoryEntry(text="the one note that stays", category="general"))
    reader = backend._get_conn()  # maps the file, as a search in another request would
    assert reader.execute("SELECT count(*) FROM memory_entries").fetchone()[0] == 401
    with backend._get_conn() as conn:
        conn.execute("DELETE FROM memory_entries WHERE text LIKE 'secret plan%'")
    vacuum_and_wipe(path)
    assert b"secret plan" not in path.read_bytes()
    assert [r[0] for r in reader.execute("SELECT text FROM memory_entries")] == ["the one note that stays"]
    reader.close()


class _SmallWindowProvider(HashedProvider):
    max_tokens = 24  # characters around the window: the text-size shortcut decides often


def test_reading_text_only_where_needed_ranks_exactly_as_reading_every_candidate(tmp_path, monkeypatch):
    """Search skips the text of memories whose stored size shows they fit the window and that no
    keyword matched; results must equal reading every candidate's text. Sizes are bytes, so text
    with accents or CJK (more bytes than characters) is read, never guessed."""
    import random

    rng = random.Random(5)
    words = ["deploy", "token", "café", "naïve", "東京", "release", "port", "9000", "ENG-4127", "staging", "notes"]
    backend = SQLiteMemoryBackend(str(tmp_path / "s.db"), provider=_SmallWindowProvider())
    entries = []
    for i in range(240):
        text = " ".join(rng.choice(words) for _ in range(rng.randint(1, 9)))
        if i % 17 == 0:
            entries.append(MemoryEntry(text="", action=text, category="general"))  # action only
        else:
            entries.append(MemoryEntry(text=text, category="general"))
    backend.store_many(entries)
    questions = ["deploy token", "café staging", "東京 release", "port 9000", "ENG-4127 notes", "naïve", "zzz"]
    fast = [[(r.entry.entry_id, r.score) for r in backend.search(q, top_k=8)] for q in questions]
    monkeypatch.setattr(sb._Similarity, "within", lambda self, ids, limit: set())  # read every text
    every = [[(r.entry.entry_id, r.score) for r in backend.search(q, top_k=8)] for q in questions]
    assert fast == every and any(fast)


def test_editing_a_memory_text_in_place_refreshes_its_cached_size(tmp_path):
    from contextlib import closing

    backend = SQLiteMemoryBackend(str(tmp_path / "e.db"), provider=_SmallWindowProvider())
    entry_id = int(backend.store(MemoryEntry(text="short deploy note", category="general")))
    backend.search("deploy")  # caches the vectors with the text size
    with closing(sb.sqlite3.connect(tmp_path / "e.db")) as conn, conn:  # another program edits it
        conn.execute("UPDATE memory_entries SET text = ? WHERE entry_id = ?",
                     ("a deploy note now far longer than the model window " * 3, entry_id))
    cached = sb._cache_get(next(k for k in sb._vector_cache if k[0] == backend._resolved_path()))
    backend.search("deploy")
    refreshed = sb._cache_get(next(k for k in sb._vector_cache if k[0] == backend._resolved_path()))
    assert refreshed[0] != cached[0]  # the edit counted as a change
    assert int(refreshed[4][list(refreshed[2]).index(entry_id)]) > _SmallWindowProvider.max_tokens


def test_databases_from_before_text_edits_counted_get_the_new_triggers(tmp_path):
    from contextlib import closing

    path = tmp_path / "old.db"
    SQLiteMemoryBackend(str(path))
    old_columns = "embedding_vec, embedding_json, state, category, scope, scope_id"
    with closing(sb.sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TRIGGER memory_vectors_au")
        conn.execute("DROP TRIGGER memory_vector_log_au")
        conn.execute(f"CREATE TRIGGER memory_vectors_au AFTER UPDATE OF {old_columns} ON memory_entries {sb._BUMP}")
        conn.execute(f"CREATE TRIGGER memory_vector_log_au AFTER UPDATE OF {old_columns} ON memory_entries "
                     "BEGIN INSERT INTO memory_vector_changes (entry_id) VALUES (new.entry_id); END")
    SQLiteMemoryBackend(str(path))
    with closing(sb.sqlite3.connect(path)) as conn:
        sqls = [r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE name IN "
                                           "('memory_vectors_au', 'memory_vector_log_au')")]
    assert len(sqls) == 2 and all(sb._VECTOR_UPDATES in sql for sql in sqls)
