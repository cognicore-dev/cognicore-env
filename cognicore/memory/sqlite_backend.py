import bisect
import heapq
import json
import logging
import math
import os
import queue
import re
import sqlite3
import struct
import sys
import threading
import time
import weakref
from collections import Counter, OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import count, islice
from pathlib import Path
from typing import Any, Dict, List, Optional

from cognicore.memory.base import EmbeddingProvider, MemoryBackend, MemoryEntry, MemoryScope, MemoryState, SearchResult
from cognicore.memory.events import event_bus

logger = logging.getLogger(__name__)

try:  # numpy comes with every embedding provider we ship; the fallback keeps it optional
    import numpy as _np
except ImportError:  # pragma: no cover - exercised only without numpy
    _np = None

# Hybrid search: score = VECTOR_WEIGHT * cosine + KEYWORD_WEIGHT * normalized BM25,
# over the best CANDIDATE_POOL memories of each ranking. Was 0.7 / 0.3: on
# benchmarks/search (scripts/bench_search.py --semantic) 0.85 / 0.15 finds more
# questions asked in other words, and exact and keyword lookups stay at 100%
# (identifier matches are ranked first separately; the keyword side is there
# for rare names an embedding model does not know).
VECTOR_WEIGHT = 0.85
KEYWORD_WEIGHT = 0.15
CANDIDATE_POOL = 50
# Old rows without a vector embedded during a search, at most this many per search.
BACKFILL_PER_SEARCH = 64
# Texts embedded per call when saving or indexing many. One model batch at a time: larger calls
# held every padded batch's activations and Python-float vectors (12 KB a text) until written,
# which raised RAM in use by 15-30 MB without making indexing faster.
EMBED_CHUNK = 8
# Words the hybrid keyword ranking ignores. Questions are full of them ("what did
# we decide about the ..."), and matching on them ranks unrelated memories high
# enough to push out what the vector ranking found. Keyword-only search keeps them.
STOP_WORDS = frozenset("""
a about above after again all also am an and any are as at be because been before being below
between both but by can could did do does doing done down during each few for from further get
got had has have having he her here hers him his how i if in into is it its itself just me more
most my no nor not now of off on once only or other our ours out over own same she should so
some such than that the their theirs them then there these they this those through to too under
until up us very was we were what when where which while who whom why will with would you your
yours someone something anything thing things really
""".split())


MEANING_ONLY_KEEP = 0.4  # hybrid results below this share of the best score are dropped ...
KEYWORD_KEEP = 0.5  # ... unless they match most of the query words this strongly (share of the best keyword score)


def _meaning_only_keep() -> float:
    try:
        return float(os.environ.get("COGNICORE_MEANING_ONLY_KEEP", MEANING_ONLY_KEEP))
    except ValueError:
        return MEANING_ONLY_KEEP


# Embedding models read a fixed window (MiniLM: 256 word pieces) and drop the rest, so a long
# memory's vector describes only its start. Such memories are ranked by keywords alone, at full
# weight, unless no memory matches the keywords at all. Providers may set ``max_tokens``.
MEANING_WINDOW = 256
_PIECES = re.compile(r"\w+|[^\w\s]")


def _fits_window(text: str, window: int) -> bool:
    """Whether *text* fits the model window (words and punctuation, a close lower bound on word pieces).

    Counting stops one past the window, so a long chat log costs no more than a short note.
    """
    if not text or len(text) <= window:  # every piece is at least one character
        return True
    if len(text.split(None, window)) > window:  # every space-separated word holds a piece
        return False
    return next(islice(_PIECES.finditer(text), window, None), None) is None


_SUFFIXES = ("ing", "ed", "es", "s")


def _stem(word: str) -> str:
    """Drop one common ending so the prefix match also finds other forms ("scheduled" -> "schedul*"
    finds "scheduler", "credentials" -> "credential*"). At least four letters are kept."""
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4 and not word.endswith("ss"):
            return word[:-len(suffix)]
    return word


def _query_terms(query: str) -> list[str]:
    """The words the hybrid keyword ranking matches on (STOP_WORDS and single letters dropped), stemmed."""
    return [_stem(w.lower()) for w in re.findall(r"\w+", query) if len(w) > 1 and w.lower() not in STOP_WORDS]


def _coverage(terms: list[str], text: str) -> float:
    """Share of the query words found in *text* (as a word prefix, as FTS5 matches them).

    The hybrid blend weighs a short memory's keyword score by it: one shared common word
    ("API" in "how should credentials and API keys be handled") should not lift a memory whose
    meaning is unrelated above one that answers the question in other words.
    """
    if not terms:
        return 1.0
    words = set(re.findall(r"\w+", (text or "").lower()))
    ordered = sorted(words)
    hits = 0
    for t in terms:
        # A word that starts with t (the first word sorted at or after t does, if any does), or a
        # word of 3+ letters that t starts with.
        at = bisect.bisect_left(ordered, t)
        if (at < len(ordered) and ordered[at].startswith(t)) or any(t[:k] in words for k in range(3, len(t))):
            hits += 1
    return hits / len(terms)


AS_OF_POOL_FACTOR = 20  # search(question_timestamp=...) ranks this many times top_k before dropping later memories
AS_OF_MIN_POOL = 200


# Stored embeddings: unit-length float16 (dim * 2 bytes, half of float32). Cosine scores stay
# within about 0.0005 of float32 and rankings on benchmarks/search are unchanged (an int8 form, a
# quarter of the size, lost a paraphrased question there). Older rows hold float32 (dim * 4 bytes)
# and are still read.


def _length_chunks(texts: list[str]) -> list[list[int]]:
    """Positions of ``texts`` in EMBED_CHUNK groups of similar length, shortest first.

    Grouping before chunking keeps each model batch evenly sized: chunks cut in save order mix short
    and long texts, and every short one is padded to the longest in its batch.
    """
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    return [order[start:start + EMBED_CHUNK] for start in range(0, len(order), EMBED_CHUNK)]


def _vec_to_blob(vec) -> bytes:
    """The stored form of an embedding: unit length, float16."""
    if _np is not None:
        arr = _np.asarray(vec, dtype=_np.float32)
        norm = float(_np.linalg.norm(arr))
        return (arr / norm if norm > 0 else arr).astype(_np.float16).tobytes()
    vals = [float(x) for x in vec]
    norm = sum(x * x for x in vals) ** 0.5
    vals = [x / norm for x in vals] if norm > 0 else vals
    return struct.pack(f"<{len(vals)}e", *vals)


def _blob_fits(blob: Optional[bytes], dim: int) -> bool:
    """Whether a stored vector has *dim* dimensions (float16, or float32 from older versions)."""
    return blob is not None and len(blob) in (dim * 2, dim * 4)


def _dot_all(blobs: List[bytes], query_vec: List[float]) -> List[float]:
    """Dot product of the (unit) query vector with each stored vector (float16 or float32)."""
    dim = len(query_vec)
    if _np is not None:
        query = _np.asarray(query_vec, dtype=_np.float32)
        out = _np.zeros(len(blobs), dtype=_np.float32)
        for width, dtype in ((2, _np.float16), (4, _np.float32)):
            rows = [i for i, b in enumerate(blobs) if len(b) == dim * width]
            if rows:
                matrix = _np.frombuffer(b"".join(blobs[i] for i in rows), dtype=dtype).reshape(len(rows), dim)
                out[rows] = matrix.astype(_np.float32) @ query
        return out.tolist()
    result = []
    for blob in blobs:
        fmt = "e" if len(blob) == dim * 2 else "f"
        vals = struct.unpack(f"<{len(blob) // struct.calcsize(fmt)}{fmt}", blob)
        result.append(sum(a * b for a, b in zip(vals, query_vec)))
    return result


def _sorted_matrix(ids: list[int], blobs: list[bytes], dim: int, sizes: list[int] | None = None) -> tuple:
    """(int64 ids ascending, float32 matrix with a row per id, int64 text sizes) from stored
    float16/float32 vectors and the rows' text sizes in bytes (see TEXT_BYTES)."""
    matrix = _np.zeros((len(blobs), dim), dtype=_np.float32)
    for width, dtype in ((2, _np.float16), (4, _np.float32)):
        rows = [i for i, b in enumerate(blobs) if len(b) == dim * width]
        if rows:
            matrix[rows] = _np.frombuffer(b"".join(blobs[i] for i in rows), dtype=dtype).reshape(len(rows), dim)
    ids_arr = _np.asarray(ids, dtype=_np.int64)
    sizes_arr = _np.asarray(sizes if sizes is not None else [-1] * len(ids), dtype=_np.int64)
    if len(ids_arr) > 1 and not (ids_arr[1:] > ids_arr[:-1]).all():
        order = _np.argsort(ids_arr, kind="stable")
        ids_arr, matrix, sizes_arr = ids_arr[order], matrix[order], sizes_arr[order]
    return ids_arr, matrix, sizes_arr


def _merge_rows(ids, matrix, sizes, changed: list[int], new_ids, new_matrix, new_sizes) -> tuple:
    """The cached (ids, matrix, sizes) with the *changed* rows replaced by the new ones: rows not
    in new_ids are dropped (deleted, archived, filtered out). Arrays are never changed in place, as
    other searches may be reading them; nothing is copied when no vector changed (as when a search
    re-reads a vector it just wrote), and new rows at the end cost one copy."""
    changed_arr = _np.asarray(changed, dtype=_np.int64)
    cached = _np.isin(new_ids, ids)
    at = _np.searchsorted(ids, new_ids[cached])
    differs = not (matrix[at] == new_matrix[cached]).all() or not (sizes[at] == new_sizes[cached]).all()
    dropped = _np.isin(ids, _np.setdiff1d(changed_arr, new_ids)).any()
    if not differs and not dropped:
        add = ~cached
        if not add.any():
            return ids, matrix, sizes
        if not len(ids) or new_ids[add][0] > ids[-1]:
            return (_np.concatenate([ids, new_ids[add]]), _np.concatenate([matrix, new_matrix[add]]),
                    _np.concatenate([sizes, new_sizes[add]]))
    keep = ~_np.isin(ids, changed_arr)  # every changed row is dropped, and the current ones added back
    all_ids = _np.concatenate([ids[keep], new_ids])
    order = _np.argsort(all_ids, kind="stable")
    return (all_ids[order], _np.concatenate([matrix[keep], new_matrix])[order],
            _np.concatenate([sizes[keep], new_sizes])[order])


# Search scores every stored vector. Reading them out of SQLite each time cost about 60 ms at
# 6,000 memories, so each database's vectors are kept in memory as one float32 matrix (0.3 ms
# to score), reloaded when memory_vector_version changes. Bounded: VECTOR_CACHE_MB in all, and a
# matrix unused for VECTOR_CACHE_IDLE seconds is dropped.
VECTOR_CACHE_MB = 64
VECTOR_CACHE_IDLE = 300.0
# After a save, a cached matrix is brought up to date by re-reading only the rows that changed
# (memory_vector_changes); reloading every vector after each save made the next search take
# 50-70 ms at 6,000 memories. The log keeps the last VECTOR_CHANGES_KEPT changes; a matrix further
# behind, or more than VECTOR_PATCH_MAX changes behind, is reloaded whole.
VECTOR_CHANGES_KEPT = 4096
VECTOR_PATCH_MAX = 512
# Columns whose change marks a row changed for the vector cache (fixed names, not user input). Text
# and action count because the cache keeps each row's text size.
_VECTOR_UPDATES = "embedding_vec, embedding_json, state, category, scope, scope_id, text, action"
_BUMP = "BEGIN UPDATE memory_vector_version SET n = n + 1 WHERE id = 1; END"
# Each matrix row also keeps its memory's text size in bytes (TEXT_BYTES), an upper bound on its
# characters: a memory no longer than the model window in bytes fits it, so search reads the text
# only of keyword matches and of longer memories (reading 100 candidates' text was 1.4 ms a call).
TEXT_BYTES = "length(CAST(coalesce(nullif(m.text, ''), m.action, '') AS BLOB))"
_vector_cache: "OrderedDict[tuple, tuple]" = OrderedDict()  # key -> (version, seq, ids, matrix, sizes, last used)
_vector_cache_lock = threading.Lock()
_vector_reaper: threading.Thread | None = None


class _Similarity:
    """Cosine similarity of every memory with a vector, kept as numpy arrays.

    Search reads it two ways: the best few (``top``) and the score of a given memory (``get``).
    Building a dict of all of them and taking the best with heapq cost about 5 ms a search at
    6,000 memories; this picks the same memories (ties go to the earlier row, as heapq did) and
    makes Python floats only for those asked for.
    """

    def __init__(self, ids, scores, sizes=None):
        self.ids = ids  # int64, in row order
        self.scores = scores  # float32
        self.sizes = sizes  # int64 text sizes in bytes (-1: unknown), or None
        self._sorted: bool | None = None
        self._where: dict[int, int] | None = None  # id -> row, only if ids are out of order

    def __len__(self) -> int:
        return len(self.ids)

    def top(self, n: int) -> list[int]:
        scores = self.scores
        if n >= len(scores):
            return self.ids.tolist()
        if n <= 0:
            return []
        kth = _np.partition(scores, len(scores) - n)[len(scores) - n]  # the n-th best score
        above = _np.flatnonzero(scores > kth)
        ties = _np.flatnonzero(scores == kth)[:n - len(above)]
        return self.ids[_np.concatenate([above, ties])].tolist()

    def get(self, entry_id: int, default: float = 0.0) -> float:
        ids = self.ids
        if self._sorted is None:
            self._sorted = bool(len(ids) < 2 or (ids[1:] > ids[:-1]).all())
        if self._sorted:  # rows come in id order: binary search, no dict
            at = int(_np.searchsorted(ids, entry_id))
            return float(self.scores[at]) if at < len(ids) and ids[at] == entry_id else default
        if self._where is None:
            self._where = dict(zip(ids.tolist(), range(len(ids))))
        at = self._where.get(entry_id)
        return default if at is None else float(self.scores[at])

    def subset(self, entry_ids) -> dict[int, float]:
        """entry_id -> score for the given ids that have a vector, in one numpy step (looking
        200 candidates up one by one cost 1.5 ms a search)."""
        wanted = _np.fromiter(entry_ids, dtype=_np.int64)
        if not len(wanted) or not len(self.ids):
            return {}
        if self._sorted is None:
            self._sorted = bool(len(self.ids) < 2 or (self.ids[1:] > self.ids[:-1]).all())
        if not self._sorted:
            return {i: s for i in wanted.tolist() if (s := self.get(i, None)) is not None}
        at = _np.minimum(_np.searchsorted(self.ids, wanted), len(self.ids) - 1)
        found = self.ids[at] == wanted
        return dict(zip(wanted[found].tolist(), self.scores[at[found]].tolist()))

    def within(self, entry_ids, limit: int) -> set:
        """The given ids whose text is known to be at most *limit* bytes."""
        wanted = _np.fromiter(entry_ids, dtype=_np.int64)
        if self.sizes is None or not len(wanted) or not len(self.ids):
            return set()
        if self._sorted is None:
            self._sorted = bool(len(self.ids) < 2 or (self.ids[1:] > self.ids[:-1]).all())
        if not self._sorted:
            return set()
        at = _np.minimum(_np.searchsorted(self.ids, wanted), len(self.ids) - 1)
        ok = (self.ids[at] == wanted) & (self.sizes[at] >= 0) & (self.sizes[at] <= limit)
        return set(wanted[ok].tolist())


def _similar_subset(similarity, entry_ids) -> dict[int, float]:
    if isinstance(similarity, _Similarity):
        return similarity.subset(entry_ids)
    return {i: similarity[i] for i in entry_ids if i in similarity}


_query_executor: ThreadPoolExecutor | None = None
_query_executor_lock = threading.Lock()


def _query_pool() -> ThreadPoolExecutor:
    """Threads that embed questions while the searching thread ranks by keywords."""
    global _query_executor
    with _query_executor_lock:
        if _query_executor is None:
            _query_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cognicore-question")
        return _query_executor


def _top_similar(similarity, n: int) -> list[int]:
    if isinstance(similarity, _Similarity):
        return similarity.top(n)
    return heapq.nlargest(n, similarity, key=similarity.__getitem__)


def _cache_get(key):
    """(version, seq, ids, matrix, sizes) cached for *key*, whatever its version, or None."""
    with _vector_cache_lock:
        hit = _vector_cache.get(key)
        if hit is None:
            return None
        _vector_cache[key] = (*hit[:5], time.monotonic())
        _vector_cache.move_to_end(key)
        return hit[:5]


def _cache_put(key, version, seq, ids, matrix, sizes) -> None:
    global _vector_reaper
    limit = VECTOR_CACHE_MB * 2**20
    if matrix.nbytes > limit:
        return
    with _vector_cache_lock:
        _vector_cache[key] = (version, seq, ids, matrix, sizes, time.monotonic())
        _vector_cache.move_to_end(key)
        while sum(v[3].nbytes for v in _vector_cache.values()) > limit:
            _vector_cache.popitem(last=False)
        if _vector_reaper is None or not _vector_reaper.is_alive():
            _vector_reaper = threading.Thread(target=_reap_vectors, name="cognicore-vector-cache", daemon=True)
            _vector_reaper.start()


def _reap_vectors() -> None:
    while True:
        time.sleep(min(VECTOR_CACHE_IDLE, 30.0))
        with _vector_cache_lock:
            now = time.monotonic()
            for key in [k for k, v in _vector_cache.items() if now - v[5] >= VECTOR_CACHE_IDLE]:
                del _vector_cache[key]
            if not _vector_cache:
                return


def clear_vector_cache() -> None:
    with _vector_cache_lock:
        _vector_cache.clear()


# Background embedding: servers save first and embed right after, off the request path.
_embed_queue: "queue.Queue" = queue.Queue()
_embed_thread: threading.Thread | None = None
_embed_lock = threading.Lock()
# Saves that come in a burst are embedded together once EMBED_QUIET seconds pass without a new
# one (EMBED_MAX_WAIT at most). Writing each vector as its save came in made a save wait for that
# write about one time in four, a 15-30 ms wait on Windows.
EMBED_QUIET = 0.05
EMBED_MAX_WAIT = 1.0


def _embed_worker() -> None:
    while True:
        items = [_embed_queue.get()]
        deadline = time.monotonic() + EMBED_MAX_WAIT
        while time.monotonic() < deadline:
            try:
                items.append(_embed_queue.get(timeout=EMBED_QUIET))
            except queue.Empty:
                break
        try:
            grouped: dict[int, tuple] = {}
            for backend, ids, pairs in items:
                group = grouped.setdefault(id(backend), (backend, [], []))
                group[1].extend(ids)
                group[2].extend(pairs)
            for backend, ids, pairs in grouped.values():
                try:
                    if not backend.db_path.exists():  # deleted meanwhile: never recreate it
                        continue
                    with backend._get_conn() as conn:
                        if pairs:  # vectors a search already made
                            backend._write_vectors(conn, pairs)
                        backend._embed_rows(conn, backend._without_vector(conn, ids))
                except Exception as e:  # noqa: BLE001 - the next search embeds whatever is missing
                    logger.warning(f"Background embedding failed: {e}")
        finally:
            for _ in items:
                _embed_queue.task_done()


# Saves and the background embedder's vector writes in this process take turns on a lock per
# database. Without it the second writer got SQLITE_BUSY, and SQLite's retry sleep rounds up to
# the 15.6 ms timer tick on Windows: a save that met a vector write took 15-30 ms longer. Striped,
# so the number of locks stays fixed however many databases (hosted: one per user) are open.
_write_locks = tuple(threading.RLock() for _ in range(64))


def _write_lock(backend) -> "threading.RLock":
    return _write_locks[hash(backend._resolved_path()) % len(_write_locks)]


def _embed_later(backend, ids: list[int], pairs: list | None = None) -> None:
    """Embed *ids* in the background, and write (entry_id, blob) *pairs* already embedded."""
    global _embed_thread
    with _embed_lock:
        if _embed_thread is None or not _embed_thread.is_alive():
            _embed_thread = threading.Thread(target=_embed_worker, name="cognicore-embed", daemon=True)
            _embed_thread.start()
    _embed_queue.put((backend, ids, pairs or []))


def wait_for_embeddings() -> None:
    """Block until every queued background embedding is written (tests, shutdown)."""
    _embed_queue.join()


# Databases whose tables this process has set up: (class's _init_db, path) -> (token, schema
# version). A few hundred bytes each; the oldest are forgotten past SCHEMA_READY_KEPT.
SCHEMA_READY_KEPT = 4096

# On Windows, connections read the database through a memory map of its file (up to MMAP_BYTES of
# it): a page comes straight from the system's file cache instead of one read call per page. The
# MCP servers open a connection per tool call, and each starts with an empty page cache; reading
# the 100 candidates of a search took 1.24 ms without the map and 0.70 ms with it. On Linux a read
# call is cheap (0.48 against 0.40 ms), and a disk error under a map stops the process instead of
# failing the query, so it is used only where it pays: Windows, 64-bit (a 256 MB view per
# connection), a database on a local fixed drive (not a network share). Writes go through the file.
MMAP_BYTES = 256 << 20
_mmap_drives: dict = {}  # drive -> whether it is local and fixed


def _mmap_bytes(path: str) -> int:
    """The mmap_size for a database at *path* (absolute): MMAP_BYTES where the map pays, else 0."""
    if os.name != "nt" or sys.maxsize <= 2**32:
        return 0
    drive = os.path.splitdrive(path)[0]
    known = _mmap_drives.get(drive)
    if known is None:
        known = False
        if len(drive) == 2 and drive[1] == ":":  # a drive letter; UNC shares are remote
            try:
                import ctypes

                known = ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 3  # DRIVE_FIXED
            except (AttributeError, OSError):
                known = False
        _mmap_drives[drive] = known
    return MMAP_BYTES if known else 0


# The connection kept from a reopened database's table check (see _schema_known) is closed if the
# backend has not used it after FIRST_CONN_SECONDS, so a backend made long before its first query
# does not hold the file open meanwhile (on Windows an open file cannot be deleted or replaced).
# One thread closes them; it sleeps while there are none. They are kept in order of when they are
# due, not of when they were kept, so one due later (a longer FIRST_CONN_SECONDS at the time) never
# holds back one due sooner. The clock is bound here: a test that swaps time.monotonic for a fake
# one does not move this thread's deadlines.
FIRST_CONN_SECONDS = 1.0
_first_conns: "list[tuple[float, int, weakref.ref]]" = []  # a heap of (due, order kept, backend)
_first_conns_order = count()
_first_conns_cv = threading.Condition()
_first_conns_thread: threading.Thread | None = None
_clock = time.monotonic


def _close_unused_first_conns() -> None:
    while True:
        with _first_conns_cv:
            while not _first_conns:
                _first_conns_cv.wait()
            delay = _first_conns[0][0] - _clock()
            if delay > 0:
                _first_conns_cv.wait(delay)
                continue
            ref = heapq.heappop(_first_conns)[2]
        backend = ref()
        first = backend.__dict__.pop("_first_conn", None) if backend is not None else None
        if first is not None:  # popped here, so the backend can no longer hand it out
            first[0].close()
        del backend


def _keep_first_conn(backend, conn) -> None:
    global _first_conns_thread
    backend._first_conn = (conn, threading.get_ident())
    with _first_conns_cv:
        heapq.heappush(_first_conns, (_clock() + FIRST_CONN_SECONDS, next(_first_conns_order), weakref.ref(backend)))
        if _first_conns_thread is None or not _first_conns_thread.is_alive():
            _first_conns_thread = threading.Thread(target=_close_unused_first_conns,
                                                   name="cognicore-idle-conn", daemon=True)
            _first_conns_thread.start()
        _first_conns_cv.notify()


_schema_ready: "OrderedDict[tuple, tuple]" = OrderedDict()
_schema_ready_lock = threading.Lock()


class SQLiteMemoryBackend(MemoryBackend):
    """
    SQLite-backed memory store with FTS5 for text search and optional
    in-python cosine similarity for embeddings.
    """

    def __init__(self, db_path: str, provider: Optional[EmbeddingProvider] = None, *, publish_events: bool = True,
                 embed_in_background: bool = False):
        self.db_path = Path(db_path).expanduser()
        self.provider = provider
        self.publish_events = publish_events
        # Save without waiting for the embedding model; a worker thread embeds right after, and a
        # search before it finishes still finds the memory by keyword (and embeds missing rows).
        self.embed_in_background = embed_in_background
        if not self.db_path.parent.is_dir():  # mkdir on an existing folder costs 0.3 ms on Windows
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # The MCP servers open a backend per tool call, and checking every table, column and
        # trigger again cost 3 ms each time; a database this process has set up already is
        # checked with one small read instead. Either way it is set up when this returns.
        if not self._schema_known():
            self._init_db()
            self._remember_schema()

    @staticmethod
    def _schema_identity_of(conn):
        """(database token, schema version, 1) read on *conn*, or None. The token is random per
        database, so a file deleted and made again, or swapped for another, never matches; the
        schema version changes with every table, column or trigger added by anyone; without the
        project-key marker the full set-up runs, and with it that migration."""
        try:
            row = conn.execute(
                "SELECT (SELECT token FROM memory_vector_version WHERE id = 1), "
                "(SELECT schema_version FROM pragma_schema_version), "
                "EXISTS (SELECT 1 FROM cognicore_meta WHERE key = 'project_keys_v2:sessions')"
            ).fetchone()
        except sqlite3.Error:
            return None
        return tuple(row) if row and row[0] is not None and row[2] else None

    def _schema_identity(self):
        with closing(self._get_conn()) as conn:
            return self._schema_identity_of(conn)

    def _schema_key(self) -> tuple:
        return (type(self)._init_db, self._resolved_path())

    def _schema_known(self) -> bool:
        """Whether this process has set up this database's tables already and nothing changed since.

        The connection that checked is kept for this backend's first query on the same thread: an
        MCP tool call then opens one connection instead of two, and SQLite reads the schema once
        (0.85 ms a connection on Windows, 0.34 ms on Linux). It is closed when the backend is, or
        after FIRST_CONN_SECONDS if no query came."""
        known = _schema_ready.get(self._schema_key())
        if known is None:
            return False
        conn = self._connect(check_same_thread=False)  # any thread may close it, see _get_conn
        if self._schema_identity_of(conn) != known:
            conn.close()
            return False
        if type(self)._get_conn is SQLiteMemoryBackend._get_conn:  # a subclass opens its own kind
            _keep_first_conn(self, conn)
        else:
            conn.close()
        return True

    def _remember_schema(self) -> None:
        identity = self._schema_identity()
        if identity is None:
            return
        with _schema_ready_lock:
            _schema_ready[self._schema_key()] = identity
            _schema_ready.move_to_end(self._schema_key())
            while len(_schema_ready) > SCHEMA_READY_KEPT:
                _schema_ready.popitem(last=False)

    def _resolved_path(self) -> str:
        """The database's absolute path (the vector and schema cache key), made once per backend.
        A relative path is made again if the working folder changes. A string operation, not
        Path.resolve, which asks the file system (0.3 ms on Windows, paid per MCP tool call): two
        spellings of one file only get two cache entries, each checked against the database."""
        where = None if self.db_path.is_absolute() else os.getcwd()
        memo = getattr(self, "_resolved", None)
        if memo is None or memo[0] != self.db_path or memo[1] != where:
            memo = (self.db_path, where, os.path.normcase(os.path.abspath(self.db_path)))
            self._resolved = memo
        return memo[2]

    def _connect(self, **options):
        conn = sqlite3.connect(self.db_path, **options)
        conn.row_factory = sqlite3.Row
        mapped = _mmap_bytes(self._resolved_path())
        if mapped:
            conn.execute(f"PRAGMA mmap_size = {mapped}")  # nosec B608 - an integer constant, not user input
        return conn

    def _get_conn(self):
        first = self.__dict__.pop("_first_conn", None)  # one taker: pop is atomic
        if first is not None:
            conn, thread = first
            if thread == threading.get_ident():
                return conn
            conn.close()  # another thread (the background embedder) came first
        return self._connect()

    def _init_db(self):
        with self._get_conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS memory_entries (
                    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL,
                    category TEXT,
                    correct INTEGER,
                    action TEXT,
                    scope TEXT,
                    scope_id TEXT,
                    metadata_json TEXT,
                    embedding_json TEXT,
                    timestamp REAL,
                    relevance REAL,
                    state TEXT DEFAULT 'candidate',
                    memory_type TEXT DEFAULT 'semantic',
                    importance REAL DEFAULT 0.5,
                    utility_score REAL DEFAULT 0.0,
                    retrieval_count INTEGER DEFAULT 0,
                    used_count INTEGER DEFAULT 0,
                    ignored_count INTEGER DEFAULT 0,
                    positive_outcomes INTEGER DEFAULT 0,
                    negative_outcomes INTEGER DEFAULT 0,
                    last_accessed REAL DEFAULT 0.0,
                    creation_reason TEXT DEFAULT '',
                    source_component TEXT DEFAULT '',
                    source_agent TEXT DEFAULT '',
                    source_task TEXT DEFAULT '',
                    confidence REAL DEFAULT 1.0,
                    session_id TEXT DEFAULT 'default',
                    sequence_id INTEGER DEFAULT 0,
                    supersedes TEXT,
                    invalidated_by TEXT,
                    invalidated_reason TEXT
                )
            """)
            # Auto-migrate: add new columns to existing databases
            self._migrate_schema(conn)
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    text,
                    content='memory_entries',
                    content_rowid='entry_id'
                )
            """)
            # Triggers to keep FTS synchronized
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS memory_entries_ai AFTER INSERT ON memory_entries BEGIN
                    INSERT INTO memory_fts(rowid, text) VALUES (new.entry_id, new.text);
                END;
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS memory_entries_ad AFTER DELETE ON memory_entries BEGIN
                    INSERT INTO memory_fts(memory_fts, rowid, text) VALUES('delete', old.entry_id, old.text);
                END;
            """)
            # Only a change of text re-indexes it (not every vector or state written to the row).
            au = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'memory_entries_au'"
                              ).fetchone()
            if au is None or "UPDATE OF text" not in au[0]:
                conn.execute("DROP TRIGGER IF EXISTS memory_entries_au")
                conn.execute("""
                    CREATE TRIGGER memory_entries_au AFTER UPDATE OF text ON memory_entries BEGIN
                        INSERT INTO memory_fts(memory_fts, rowid, text) VALUES('delete', old.entry_id, old.text);
                        INSERT INTO memory_fts(rowid, text) VALUES (new.entry_id, new.text);
                    END;
                """)
            self._init_vector_version(conn)
            self._init_vector_changes(conn)

    @staticmethod
    def _init_vector_version(conn) -> None:
        """A counter bumped by triggers whenever a row search scores by vector changes, so the
        in-memory vector cache knows when to reload (from any process writing the file)."""
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_vector_version'"
                        ).fetchone():
            return
        conn.execute("CREATE TABLE IF NOT EXISTS memory_vector_version "
                     "(id INTEGER PRIMARY KEY CHECK (id = 1), token TEXT NOT NULL, n INTEGER NOT NULL)")
        conn.execute("INSERT OR IGNORE INTO memory_vector_version VALUES (1, lower(hex(randomblob(8))), 0)")
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS memory_vectors_ai AFTER INSERT ON memory_entries {_BUMP}")
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS memory_vectors_ad AFTER DELETE ON memory_entries {_BUMP}")
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS memory_vectors_au AFTER UPDATE OF {_VECTOR_UPDATES} "
                     f"ON memory_entries {_BUMP}")

    @staticmethod
    def _init_vector_changes(conn) -> None:
        """Which rows each counter bump was for (the last VECTOR_CHANGES_KEPT), so the vector cache
        re-reads only those rows after a save instead of every vector in the database. Every
        statement is IF NOT EXISTS, so a trigger dropped by another program is put back."""
        conn.execute("CREATE TABLE IF NOT EXISTS memory_vector_changes "
                     "(seq INTEGER PRIMARY KEY, entry_id INTEGER NOT NULL)")
        log = "INSERT INTO memory_vector_changes (entry_id) VALUES"
        # The same events as the counter's triggers, one row each, so the two always agree.
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS memory_vector_log_ai AFTER INSERT ON memory_entries "
                     f"BEGIN {log} (new.entry_id); END")
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS memory_vector_log_ad AFTER DELETE ON memory_entries "
                     f"BEGIN {log} (old.entry_id); END")
        # Databases made before text and action counted get both update triggers replaced together.
        old = [name for name, sql in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
            "AND name IN ('memory_vectors_au', 'memory_vector_log_au')") if _VECTOR_UPDATES not in (sql or "")]
        if old:
            conn.execute("DROP TRIGGER IF EXISTS memory_vectors_au")
            conn.execute("DROP TRIGGER IF EXISTS memory_vector_log_au")
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS memory_vectors_au AFTER UPDATE OF {_VECTOR_UPDATES} "
                     f"ON memory_entries {_BUMP}")
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS memory_vector_log_au AFTER UPDATE OF {_VECTOR_UPDATES} "
                     f"ON memory_entries BEGIN {log} (new.entry_id); END")
        # The newest row is never deleted, so seq keeps counting up. VECTOR_CHANGES_KEPT is a
        # fixed number (no user input) in this statement.
        conn.execute("CREATE TRIGGER IF NOT EXISTS memory_vector_log_trim AFTER INSERT ON memory_vector_changes "
                     f"BEGIN DELETE FROM memory_vector_changes WHERE seq <= new.seq - {VECTOR_CHANGES_KEPT}; END")

    def _migrate_schema(self, conn):
        """Auto-add v2 lifecycle columns and session tables to existing databases."""
        cursor = conn.execute("PRAGMA table_info(memory_entries)")
        existing_cols = {row[1] for row in cursor.fetchall()}
        migrations = [
            ("state", "TEXT DEFAULT 'candidate'"),
            ("memory_type", "TEXT DEFAULT 'semantic'"),
            ("importance", "REAL DEFAULT 0.5"),
            ("utility_score", "REAL DEFAULT 0.0"),
            ("retrieval_count", "INTEGER DEFAULT 0"),
            ("used_count", "INTEGER DEFAULT 0"),
            ("ignored_count", "INTEGER DEFAULT 0"),
            ("positive_outcomes", "INTEGER DEFAULT 0"),
            ("negative_outcomes", "INTEGER DEFAULT 0"),
            ("last_accessed", "REAL DEFAULT 0.0"),
            ("creation_reason", "TEXT DEFAULT ''"),
            ("source_component", "TEXT DEFAULT ''"),
            ("source_agent", "TEXT DEFAULT ''"),
            ("source_task", "TEXT DEFAULT ''"),
            ("confidence", "REAL DEFAULT 1.0"),
            ("session_id", "TEXT DEFAULT 'default'"),
            ("sequence_id", "INTEGER DEFAULT 0"),
            ("supersedes", "TEXT"),
            ("invalidated_by", "TEXT"),
            ("invalidated_reason", "TEXT"),
            # Unit-length float32 embedding, written at save time (replaces embedding_json)
            ("embedding_vec", "BLOB"),
        ]
        for col_name, col_def in migrations:
            if col_name not in existing_cols:
                try:
                    conn.execute(f"ALTER TABLE memory_entries ADD COLUMN {col_name} {col_def}")  # nosec B608 - names from the fixed migrations list
                except Exception as e:
                    logger.warning(f"Migration error for {col_name}: {e}")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                name TEXT,
                timestamp REAL,
                message_count INTEGER,
                total_tokens_estimated INTEGER,
                summary_memory_id INTEGER
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS session_memories (
                session_id TEXT,
                memory_id INTEGER,
                PRIMARY KEY (session_id, memory_id)
            )
        """)

        # v1 handoff columns. Sessions saved before this have NULL handoff_json
        # and are converted from their memory rows when resumed.
        session_cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
        for col_name, col_def in [
            ("handoff_json", "TEXT"),
            ("conversation_hash", "TEXT"),
            ("agent", "TEXT DEFAULT ''"),
            ("client", "TEXT DEFAULT ''"),
            # The client's own session id (e.g. Claude Code's), so repeated automatic
            # saves of one conversation update one session; and its project directory.
            ("external_id", "TEXT"),
            ("project", "TEXT"),
        ]:
            if col_name not in session_cols:
                try:
                    conn.execute(f"ALTER TABLE sessions ADD COLUMN {col_name} {col_def}")  # nosec B608 - names from the fixed list above
                except Exception as e:
                    logger.warning(f"Migration error for sessions.{col_name}: {e}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_conversation_hash ON sessions(conversation_hash)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_timestamp ON sessions(timestamp)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_external_id ON sessions(external_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project, timestamp)")
        # A session's memories in save order (resume, lean recall's neighbouring memories)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_entries_session ON memory_entries(session_id, entry_id)")
        try:  # once per database: sessions saved under a subfolder move to their repository's key
            from cognicore.memory.context_preservation import migrate_project_keys

            moved = migrate_project_keys(conn)
            if moved:
                logger.info(f"Re-keyed {moved} sessions to their repository root")
        except Exception as e:  # never block opening the database
            logger.warning(f"Project key migration skipped: {e}")

    def _row_to_entry(self, row: sqlite3.Row) -> MemoryEntry:
        scope_str = row["scope"]
        try:
            scope = MemoryScope(scope_str)
        except ValueError:
            scope = MemoryScope.GLOBAL

        metadata = {}
        if row["metadata_json"]:
            try:
                metadata = json.loads(row["metadata_json"])
            except Exception:
                pass

        return MemoryEntry(
            text=row["text"],
            category=row["category"] or "general",
            correct=bool(row["correct"]) if row["correct"] is not None else None,
            action=row["action"] or "",
            scope=scope,
            scope_id=row["scope_id"] or "",
            metadata=metadata,
            entry_id=str(row["entry_id"]),
            timestamp=row["timestamp"] or 0.0,
            relevance=row["relevance"] or 1.0,
            # v2 fields
            state=row["state"] if "state" in row.keys() else "candidate",
            memory_type=row["memory_type"] if "memory_type" in row.keys() else "semantic",
            importance=row["importance"] if "importance" in row.keys() else 0.5,
            utility_score=row["utility_score"] if "utility_score" in row.keys() else 0.0,
            retrieval_count=row["retrieval_count"] if "retrieval_count" in row.keys() else 0,
            used_count=row["used_count"] if "used_count" in row.keys() else 0,
            ignored_count=row["ignored_count"] if "ignored_count" in row.keys() else 0,
            positive_outcomes=row["positive_outcomes"] if "positive_outcomes" in row.keys() else 0,
            negative_outcomes=row["negative_outcomes"] if "negative_outcomes" in row.keys() else 0,
            last_accessed=row["last_accessed"] if "last_accessed" in row.keys() else 0.0,
            creation_reason=row["creation_reason"] if "creation_reason" in row.keys() else "",
            source_component=row["source_component"] if "source_component" in row.keys() else "",
            source_agent=row["source_agent"] if "source_agent" in row.keys() else "",
            source_task=row["source_task"] if "source_task" in row.keys() else "",
            confidence=row["confidence"] if "confidence" in row.keys() else 1.0,
            session_id=row["session_id"] if "session_id" in row.keys() else "default",
            sequence_id=row["sequence_id"] if "sequence_id" in row.keys() else 0,
            supersedes=row["supersedes"] if "supersedes" in row.keys() else None,
            invalidated_by=row["invalidated_by"] if "invalidated_by" in row.keys() else None,
            invalidated_reason=row["invalidated_reason"] if "invalidated_reason" in row.keys() else "",
        )

    @staticmethod
    def _embedding_json(vec) -> bytes:
        """Kept for callers of the old name (cognicore.history): the stored form of an embedding,
        now unit-length float32 bytes for ``_insert``."""
        return _vec_to_blob(vec)

    def store(self, entry: MemoryEntry) -> str:
        embedding = None
        if self.provider and not self.embed_in_background:
            embedding = _vec_to_blob(self.provider.embed(entry.text or entry.action))

        with _write_lock(self), self._get_conn() as conn:
            entry_id = self._insert(conn, entry, embedding)
        if self.provider and self.embed_in_background:
            _embed_later(self, [int(entry_id)])
        if self.publish_events:
            event_bus.publish("on_store", entry=entry, entry_id=entry_id)
        return entry_id

    def store_many(self, entries: List[MemoryEntry]) -> List[str]:
        """Store several entries in one transaction, with one batched embedding call.

        Same result as calling ``store`` for each entry, but a session save no
        longer pays a connection, a commit and an embed call per row.
        """
        if not entries:
            return []
        embeddings: List[Optional[bytes]] = [None] * len(entries)
        if self.provider and not self.embed_in_background:
            texts = [e.text or e.action for e in entries]
            for chunk in _length_chunks(texts):
                vecs = self.provider.embed_batch([texts[i] for i in chunk])
                for i, vec in zip(chunk, vecs):
                    embeddings[i] = _vec_to_blob(vec)

        with _write_lock(self), self._get_conn() as conn:
            ids = [self._insert(conn, e, emb) for e, emb in zip(entries, embeddings)]
        if self.provider and self.embed_in_background:
            _embed_later(self, [int(i) for i in ids])
        if self.publish_events:
            for entry, entry_id in zip(entries, ids):
                event_bus.publish("on_store", entry=entry, entry_id=entry_id)
        return ids

    def _insert(self, conn: sqlite3.Connection, entry: MemoryEntry, embedding: Optional[bytes], *,
                preserve_timestamp: bool = False) -> str:
        metadata_json = json.dumps(entry.metadata) if entry.metadata else None
        timestamp = entry.timestamp if preserve_timestamp else entry.timestamp or time.time()
        last_accessed = entry.last_accessed or timestamp

        cursor = conn.execute("""
                INSERT INTO memory_entries (
                    text, category, correct, action, scope, scope_id,
                    metadata_json, embedding_vec, timestamp, relevance,
                    state, memory_type, importance, utility_score,
                    retrieval_count, used_count, ignored_count,
                    positive_outcomes, negative_outcomes, last_accessed,
                    creation_reason, source_component, source_agent, source_task,
                    confidence, session_id, sequence_id, supersedes,
                    invalidated_by, invalidated_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                entry.text,
                entry.category,
                1 if entry.correct else 0 if entry.correct is False else None,
                entry.action,
                entry.scope.value,
                entry.scope_id,
                metadata_json,
                embedding,
                timestamp,
                entry.relevance,
                entry.state,
                entry.memory_type,
                entry.importance,
                entry.utility_score,
                entry.retrieval_count,
                entry.used_count,
                entry.ignored_count,
                entry.positive_outcomes,
                entry.negative_outcomes,
                last_accessed,
                entry.creation_reason,
                entry.source_component,
                entry.source_agent,
                entry.source_task,
                entry.confidence,
                entry.session_id,
                entry.sequence_id,
                entry.supersedes,
                entry.invalidated_by,
                entry.invalidated_reason,
            ))
        entry_id = str(cursor.lastrowid)
        entry.entry_id = entry_id
        return entry_id

    def _query_vector(self, query: str) -> list[float] | None:
        """The unit-length vector of a question, or None if it cannot be embedded."""
        try:
            vec = self.provider.embed(query)
        except Exception as e:
            logger.warning(f"Failed to embed query: {e}")
            return None
        norm = sum(x * x for x in vec) ** 0.5
        return [x / norm for x in vec] if norm > 0 else (vec or None)

    def search(self, query: str, top_k: int = 5,
               category: Optional[str] = None,
               scope: Optional[MemoryScope] = None,
               scope_id: Optional[str] = None,
               question_timestamp: Optional[float] = None,
               metadata_filters: Optional[Dict[str, str]] = None) -> List[SearchResult]:
        if question_timestamp is not None:
            # "As of" a moment: rank a wider pool, drop memories saved after it, then cut, so
            # the result is the top_k of what was known then (rank-then-cut, as below).
            pool = self.search(query, top_k=max(top_k * AS_OF_POOL_FACTOR, AS_OF_MIN_POOL), category=category,
                               scope=scope, scope_id=scope_id, metadata_filters=metadata_filters)
            return [r for r in pool if not r.entry.timestamp or r.entry.timestamp <= question_timestamp][:top_k]

        # If we have an embedding provider, we use it for semantic search + BM25 score. The
        # question is embedded in a worker thread while this one runs the keyword ranking.
        if self.provider and query.strip():
            pending = _query_pool().submit(self._query_vector, query)
            with self._get_conn() as conn:
                final_results = self._hybrid_search(
                    conn, query, pending.result, top_k, category, scope, scope_id, metadata_filters
                )
            if final_results is not None:
                if self.publish_events:
                    event_bus.publish("on_search", query=query, top_k=top_k, results=final_results)
                return final_results
            # the question could not be embedded: keyword search below

        with self._get_conn() as conn:
            # Lexical / BM25 mode: FTS5 prefix search with full-corpus BM25 fallback
            rows = []
            if query.strip():
                # Quote each word token (the same split FTS5's unicode61 tokenizer makes), so
                # "payments-api", paths and FTS keywords (AND/OR/NOT) are not parsed as syntax.
                fts_tokens = ' '.join(f'"{w}"*' for w in re.findall(r"\w+", query))
                if not fts_tokens:  # punctuation only: nothing for FTS5 to match
                    return self._fallback_search(conn, query, top_k, category, scope, scope_id, metadata_filters)
                
                fts_sql = """
                    SELECT rowid, rank as bm25_score
                    FROM memory_fts
                    WHERE memory_fts MATCH ?
                """
                sql = f"""
                    SELECT m.*, COALESCE(f.bm25_score, 0) as bm25_score
                    FROM memory_entries m
                    INNER JOIN ({fts_sql}) f ON m.entry_id = f.rowid
                    WHERE 1=1
                      AND m.state NOT IN ('archived', 'deleted')
                """  # nosec B608
                params = [fts_tokens]
            
                if category:
                    sql += " AND m.category = ?"
                    params.append(category)
                if scope:
                    sql += " AND m.scope = ?"
                    params.append(scope.value)
                if scope_id:
                    sql += " AND m.scope_id = ?"
                    params.append(scope_id)

                try:
                    cursor = conn.execute(sql, params)
                    rows = cursor.fetchall()
                except Exception as e:
                    logger.warning(f"FTS5 search failed: {e}")
                    rows = []

                if not rows:
                    logger.info("FTS5 returned no results; running BM25 fallback")
                    return self._fallback_search(
                        conn, query, top_k, category, scope, scope_id, metadata_filters
                    )
            else:
                sql = """
                    SELECT m.*, 0 as bm25_score
                    FROM memory_entries m
                    WHERE 1=1
                      AND m.state NOT IN ('archived', 'deleted')
                """
                params = []

                if category:
                    sql += " AND m.category = ?"
                    params.append(category)
                if scope:
                    sql += " AND m.scope = ?"
                    params.append(scope.value)
                if scope_id:
                    sql += " AND m.scope_id = ?"
                    params.append(scope_id)

                sql += " ORDER BY timestamp DESC LIMIT 1000"
                cursor = conn.execute(sql, params)
                rows = cursor.fetchall()
            
            results = []
            for row in rows:
                if metadata_filters:
                    try:
                        meta = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
                        if not all(meta.get(k) == v for k, v in metadata_filters.items()):
                            continue
                    except Exception:
                        continue
                        
                entry = self._row_to_entry(row)
                bm25_score = -row["bm25_score"]
                results.append(SearchResult(entry=entry, score=bm25_score, source="sqlite"))
            
            # Bound lexical scores to (0.0, 1.0]: raw FTS5 BM25 is unbounded,
            # while the hybrid path normalizes its BM25 component. Same rule here.
            results = self._normalize_scores(results)
            results.sort(key=lambda x: x.score, reverse=True)
            final_results = results[:top_k]
            if self.publish_events:
                event_bus.publish("on_search", query=query, top_k=top_k, results=final_results)
            return final_results

    # ------------------------------------------------------------------
    # Hybrid search (used when an embedding provider is configured)
    # ------------------------------------------------------------------

    def _hybrid_search(self, conn, query: str, query_vec, top_k: int,
                       category: str | None, scope: MemoryScope | None,
                       scope_id: str | None,
                       metadata_filters: dict[str, str] | None) -> list[SearchResult] | None:
        """Blend vector similarity and keyword (BM25) relevance over every active memory.

        score = VECTOR_WEIGHT * cosine + KEYWORD_WEIGHT * BM25 / best BM25, the
        same blend as before, now without a cap on how many rows are compared and
        without embedding stored memories during a search. Candidates are the
        best CANDIDATE_POOL of each ranking.

        When the query names identifiers (an id, version, path or value such as
        "ENG-4127" or "port 9000") and some memories contain all of them
        verbatim, those memories score 0.5 + score / 2 and the rest score / 2, so
        exact lookups stay on top while scores keep the result order and 0..1.

        query_vec is the question's vector, or a function that returns it (or None when it
        could not be embedded, and then so does this): the keyword ranking runs first, while
        the question is still being embedded.
        """
        pool = max(CANDIDATE_POOL, top_k * 10)
        where, params = self._filter_clause(category, scope, scope_id)
        stored: dict = {}  # entry_id -> (text, action), as far as read
        keyword = self._keyword_scores(conn, query, pool, where, params, metadata_filters, texts=stored)
        if callable(query_vec):
            query_vec = query_vec()
        if not query_vec:
            return None
        similarity = self._vector_scores(conn, query_vec, where, params, metadata_filters)

        candidates = set(keyword)
        candidates.update(_top_similar(similarity, pool))
        window = int(getattr(self.provider, "max_tokens", None) or MEANING_WINDOW)
        # Text is read for keyword matches (coverage) and for memories that may not fit the window.
        short = (similarity.within(candidates, window) - keyword.keys()
                 if keyword and isinstance(similarity, _Similarity) else set())
        similarity = _similar_subset(similarity, candidates)  # only the candidates are scored below
        best_keyword = max(keyword.values(), default=0.0) or 1.0
        # A memory longer than the model window is ranked by keywords alone (its vector saw only
        # the start), unless nothing matches the keywords. On LongMemEval, whose memories are
        # chat windows, blending in the truncated vectors lost 9 points of recall.
        if keyword:
            stored.update(self._text_and_action(conn, [i for i in candidates if i not in short and i not in stored]))
        texts = {entry_id: text or action for entry_id, (text, action) in stored.items()}
        terms = _query_terms(query)
        scores = {}
        strong_keyword = set()  # kept by the floor below whatever their blended score
        for entry_id in candidates:
            kw = keyword.get(entry_id, 0.0) / best_keyword
            if keyword and not _fits_window(texts.get(entry_id, ""), window):
                score = kw
                if kw >= KEYWORD_KEEP:
                    strong_keyword.add(entry_id)
            else:
                # Keyword credit counts in proportion to the query words matched (half of it
                # always), and only a match on most of the query is "strong", so one shared
                # common word neither outranks nor outlasts a memory that answers in other words.
                coverage = _coverage(terms, texts.get(entry_id, "")) if kw else 0.0
                if kw * coverage >= KEYWORD_KEEP:
                    strong_keyword.add(entry_id)
                kw *= 0.5 + 0.5 * coverage
                score = VECTOR_WEIGHT * max(0.0, similarity.get(entry_id, 0.0)) + KEYWORD_WEIGHT * kw
            if score > 0.0:
                scores[entry_id] = min(score, 1.0)
        if not scores:
            return []

        identifiers = self._query_identifiers(query)
        if identifiers:
            # Memory text only (not the action): read above for some candidates, here for the rest.
            own = {entry_id: stored[entry_id][0] for entry_id in scores if entry_id in stored}
            unread = [entry_id for entry_id in scores if entry_id not in stored]
            if unread:
                own.update(self._texts(conn, unread))
            exact = {entry_id for entry_id, text in own.items()
                     if all(ident in text.lower() for ident in identifiers)}
            if exact:
                scores = {entry_id: (0.5 if entry_id in exact else 0.0) + score / 2
                          for entry_id, score in scores.items()}

        # Embeddings rate every memory, so without a floor each recall is padded to top_k with
        # weak look-alikes (+56% tokens on benchmarks/answers). A memory is kept when its score
        # is close to the best one, or when it is a strong keyword match (what keyword search
        # alone ranks well). Both compare with the best of the whole search, not of top_k, so
        # search still ranks then cuts and search(n)[:k] == search(k).
        keep = _meaning_only_keep()
        if keep > 0:
            floor = keep * max(scores.values())
            scores = {entry_id: score for entry_id, score in scores.items()
                      if score >= floor or entry_id in strong_keyword}

        best = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:top_k]
        rows = self._rows_by_id(conn, [entry_id for entry_id, _ in best])
        return [
            SearchResult(entry=self._row_to_entry(rows[entry_id]), score=round(score, 4), source="hybrid")
            for entry_id, score in best
            if entry_id in rows
        ]

    def search_keywords(self, query: str, top_k: int = 5, category: str | None = None,
                        scope: MemoryScope | None = None, scope_id: str | None = None) -> list[SearchResult]:
        """Best keyword (BM25) matches on any query word, without the embedding model.

        For lookups that compare words, such as the save-time check for repeated or updated
        facts: no model call and no vector scan on the save path.
        """
        pool = max(top_k, 1)
        where, params = self._filter_clause(category, scope, scope_id)
        with self._get_conn() as conn:
            keyword = self._keyword_scores(conn, query, pool, where, params, None)
            ranked = sorted(keyword.items(), key=lambda kv: kv[1], reverse=True)[:top_k]
            rows = self._rows_by_id(conn, [entry_id for entry_id, _ in ranked])
        best = ranked[0][1] if ranked and ranked[0][1] > 0 else 1.0
        return [SearchResult(entry=self._row_to_entry(rows[entry_id]), score=round(score / best, 4), source="keyword")
                for entry_id, score in ranked if entry_id in rows]

    @staticmethod
    def _filter_clause(category: Optional[str], scope: Optional[MemoryScope],
                       scope_id: Optional[str]):
        """SQL conditions (on table alias ``m``) shared by both hybrid rankings."""
        where = " AND m.state NOT IN ('archived', 'deleted')"
        params: List[Any] = []
        if category:
            where += " AND m.category = ?"
            params.append(category)
        if scope:
            where += " AND m.scope = ?"
            params.append(scope.value)
        if scope_id:
            where += " AND m.scope_id = ?"
            params.append(scope_id)
        return where, params

    @staticmethod
    def _metadata_matches(metadata_json: Optional[str], metadata_filters: Optional[Dict[str, str]]) -> bool:
        if not metadata_filters:
            return True
        try:
            meta = json.loads(metadata_json) if metadata_json else {}
        except Exception:
            return False
        return all(meta.get(k) == v for k, v in metadata_filters.items())

    def _keyword_scores(self, conn, query: str, pool: int, where: str, params: List[Any],
                        metadata_filters: dict[str, str] | None, texts: dict | None = None) -> dict[int, float]:
        """entry_id -> BM25 relevance (higher is better) for the best ``pool`` matches.

        Matches any query word, not all of them, ignoring STOP_WORDS. With *texts*, the matches'
        (text, action) are put in it too: the join reads their rows anyway.
        """
        words = _query_terms(query)
        if not words:
            return {}
        # Quoted so FTS5 never parses user text as syntax; prefix-match words of 3+ letters.
        match = " OR ".join(f'"{w}"*' if len(w) > 2 else f'"{w}"' for w in words)
        sql = (
            "SELECT m.entry_id, m.metadata_json, f.rank" + (", m.text, m.action" if texts is not None else "")
            + " FROM memory_fts f "
            "JOIN memory_entries m ON m.entry_id = f.rowid "
            "WHERE memory_fts MATCH ?" + where + " ORDER BY f.rank"
        )  # nosec B608 - `where` is built from fixed column names; values are ? parameters
        args: List[Any] = [match, *params]
        if not metadata_filters:
            sql += " LIMIT ?"
            args.append(pool)
        try:
            rows = conn.execute(sql, args).fetchall()
        except sqlite3.Error as e:
            logger.warning(f"FTS5 keyword ranking failed: {e}")
            return {}
        matches = [row for row in rows if self._metadata_matches(row["metadata_json"], metadata_filters)][:pool]
        if texts is not None:
            texts.update((row["entry_id"], (row["text"] or "", row["action"] or "")) for row in matches)
        # FTS5 rank is BM25 negated (lower is better)
        return {row["entry_id"]: max(0.0, -row["rank"]) for row in matches}

    def _vector_scores(self, conn, query_vec: List[float], where: str, params: List[Any],
                       metadata_filters: Optional[Dict[str, str]]) -> Dict[int, float]:
        """entry_id -> cosine similarity, for every active memory with a vector.

        Vectors are stored as float16 blobs at save time. Rows saved before that
        (JSON vectors) are converted here once; rows with no vector, or one from a
        different model, are embedded a batch at a time (BACKFILL_PER_SEARCH) so
        an old database catches up without one slow search. Until then those rows
        are still found by the keyword ranking. Once every row has a vector, the
        vectors are served from the in-memory cache until a row changes.
        """
        dim = len(query_vec)
        key = version = seq = None
        if _np is not None and not metadata_filters:
            version, seq = self._vector_version(conn)
            if version is not None:
                key = (self._resolved_path(), where, tuple(params), dim)
                cached = _cache_get(key)
                if cached is not None and cached[0] != version:
                    cached = self._patch_vectors(conn, key, cached, version, seq, where, params, dim)
                if cached is not None and cached[0] == version:
                    return _Similarity(cached[2], cached[3] @ _np.asarray(query_vec, dtype=_np.float32), cached[4])
        sql = (
            "SELECT m.entry_id, m.embedding_vec, "
            "CASE WHEN m.embedding_vec IS NULL THEN m.embedding_json END AS legacy_json, "
            + TEXT_BYTES + " AS text_bytes"
            + (", m.metadata_json" if metadata_filters else "")
            + " FROM memory_entries m WHERE 1=1" + where
        )  # nosec B608 - fixed column names only; values are ? parameters
        ids: List[int] = []
        blobs: List[bytes] = []
        sizes: dict[int, int] = {}
        converted: List[tuple] = []
        missing: List[int] = []
        for row in conn.execute(sql, params):
            if metadata_filters and not self._metadata_matches(row["metadata_json"], metadata_filters):
                continue
            sizes[row["entry_id"]] = row["text_bytes"]
            blob = row["embedding_vec"]
            if blob is None and row["legacy_json"]:
                try:
                    blob = _vec_to_blob(json.loads(row["legacy_json"]))
                    converted.append((blob, row["entry_id"]))
                except Exception:
                    blob = None
            if not _blob_fits(blob, dim):
                missing.append(row["entry_id"])
                continue
            ids.append(row["entry_id"])
            blobs.append(blob)

        if converted:
            conn.executemany("UPDATE memory_entries SET embedding_vec = ? WHERE entry_id = ?", converted)
        embedded = (self._embed_rows(conn, missing[:BACKFILL_PER_SEARCH], write=not self.embed_in_background)
                    if missing else [])
        for entry_id, blob in embedded:
            ids.append(entry_id)
            blobs.append(blob)

        if key is not None and not converted and len(embedded) == len(missing):
            # Every row has a current vector: keep them as one matrix for the next searches. The
            # vectors just embedded were written after `version`; the next search re-reads them.
            ids_arr, matrix, sizes_arr = _sorted_matrix(ids, blobs, dim, [sizes[i] for i in ids])
            _cache_put(key, version, seq, ids_arr, matrix, sizes_arr)
            if not ids:
                return {}
            return _Similarity(ids_arr, matrix @ _np.asarray(query_vec, dtype=_np.float32), sizes_arr)
        if not ids:
            return {}
        return dict(zip(ids, _dot_all(blobs, query_vec)))

    @staticmethod
    def _vector_version(conn) -> tuple:
        """((token, n), last change seq) read together, or (None, None) without the counter."""
        try:
            row = conn.execute("SELECT token, n, (SELECT max(seq) FROM memory_vector_changes) "
                               "FROM memory_vector_version WHERE id = 1").fetchone()
        except sqlite3.Error:
            row = None
        if row is None:
            return None, None
        return (row[0], row[1]), row[2] or 0

    def _patch_vectors(self, conn, key, cached, version, seq, where: str, params: list[Any], dim: int):
        """The cached (version, seq, ids, matrix) brought up to *version* by re-reading only the
        rows logged as changed since it was made, or None when it has to be reloaded whole."""
        old_version, old_seq, ids, matrix, sizes = cached
        if old_version[0] != version[0] or old_seq > seq or version[1] - old_version[1] > VECTOR_PATCH_MAX:
            return None
        changed = [row[0] for row in conn.execute(
            "SELECT entry_id FROM memory_vector_changes WHERE seq > ? AND seq <= ?", (old_seq, seq))]
        if len(changed) != version[1] - old_version[1]:
            return None  # the log no longer covers every change since then
        changed = sorted(set(changed))
        marks = ",".join("?" * len(changed))  # placeholder count only; ids are parameters
        sql = (
            "SELECT m.entry_id, m.embedding_vec, m.embedding_vec IS NULL AND m.embedding_json IS NOT NULL, "
            + TEXT_BYTES + f" FROM memory_entries m WHERE m.entry_id IN ({marks})" + where
        )  # nosec B608 - fixed column names only; values are ? parameters
        new_ids: list[int] = []
        new_blobs: list[bytes] = []
        new_sizes: dict[int, int] = {}
        missing: list[int] = []
        for entry_id, blob, legacy, text_bytes in conn.execute(sql, [*changed, *params]):
            if legacy:
                return None  # converted on the full read
            new_sizes[entry_id] = text_bytes
            if _blob_fits(blob, dim):
                new_ids.append(entry_id)
                new_blobs.append(blob)
            else:
                missing.append(entry_id)
        if len(missing) > BACKFILL_PER_SEARCH:
            return None
        if missing:
            embedded = self._embed_rows(conn, missing, write=not self.embed_in_background)
            if len(embedded) != len(missing):
                return None
            for entry_id, blob in embedded:
                new_ids.append(entry_id)
                new_blobs.append(blob)
        ids, matrix, sizes = _merge_rows(ids, matrix, sizes, changed,
                                         *_sorted_matrix(new_ids, new_blobs, dim, [new_sizes[i] for i in new_ids]))
        _cache_put(key, version, seq, ids, matrix, sizes)
        return version, seq, ids, matrix, sizes

    def _without_vector(self, conn, entry_ids: list[int]) -> list[int]:
        """The given rows that still have no vector of the provider's size. A search right after
        a save embeds the new row itself; the background worker then skips it."""
        dim = getattr(self.provider, "dimension", None)
        if not entry_ids or not isinstance(dim, int):
            return entry_ids
        done: set = set()
        for start in range(0, len(entry_ids), 500):
            chunk = entry_ids[start:start + 500]
            marks = ",".join("?" * len(chunk))  # placeholder count only; ids are parameters
            done.update(entry_id for entry_id, blob in conn.execute(
                f"SELECT entry_id, embedding_vec FROM memory_entries WHERE entry_id IN ({marks})",  # nosec B608
                chunk) if _blob_fits(blob, dim))
        return [entry_id for entry_id in entry_ids if entry_id not in done]

    def _embed_rows(self, conn, entry_ids: list[int], write: bool = True) -> list[tuple]:
        """Embed the given rows, save their vectors, and return (entry_id, blob) pairs.

        With write=False the background worker saves them instead, so a search does not wait for
        the write (and its sync to disk, 10-15 ms on Windows).
        """
        if not entry_ids or not self.provider:
            return []
        texts = self._texts(conn, entry_ids, include_action=True)
        todo = [(entry_id, texts[entry_id]) for entry_id in entry_ids if texts.get(entry_id)]
        if not todo:
            return []
        pairs: list[tuple] = []
        for positions in _length_chunks([text for _, text in todo]):
            chunk = [todo[i] for i in positions]
            try:
                vecs = self.provider.embed_batch([text for _, text in chunk])
            except Exception as e:  # noqa: BLE001 - any provider failure; the next search embeds the rest
                logger.warning(f"Embedding backfill failed: {e}")
                break  # what was embedded is kept
            pairs.extend((entry_id, _vec_to_blob(vec)) for (entry_id, _), vec in zip(chunk, vecs))
        if pairs and write:
            self._write_vectors(conn, pairs)
        elif pairs:
            _embed_later(self, [], pairs)
        return pairs

    def _write_vectors(self, conn, pairs: list[tuple]) -> None:
        """Save (entry_id, blob) pairs. One write after the model has run (768 bytes a vector): no
        transaction is open while embedding, so saves never wait behind the model, and a batch
        costs one commit, not one per chunk, each a chance to collide with a save."""
        with _write_lock(self):
            conn.executemany("UPDATE memory_entries SET embedding_vec = ? WHERE entry_id = ?",
                             [(blob, entry_id) for entry_id, blob in pairs])
            conn.commit()

    def backfill_embeddings(self, batch_size: int = 256) -> int:
        """Embed every active memory that has no vector from the current provider.

        Search does this a little at a time; run it once after enabling an
        embedding provider (or changing its model) to finish the work up front.
        Returns the number of memories embedded.
        """
        if not self.provider:
            return 0
        dim = self.provider.dimension
        done = 0
        last_id = 0
        while True:
            with self._get_conn() as conn:
                rows = conn.execute(
                    "SELECT entry_id, embedding_vec FROM memory_entries "
                    "WHERE entry_id > ? AND state NOT IN ('archived', 'deleted') ORDER BY entry_id LIMIT ?",
                    (last_id, batch_size * 4),
                ).fetchall()
                if not rows:
                    return done
                last_id = rows[-1]["entry_id"]
                stale = [r["entry_id"] for r in rows
                         if not _blob_fits(r["embedding_vec"], dim)]
                for start in range(0, len(stale), batch_size):
                    done += len(self._embed_rows(conn, stale[start:start + batch_size]))

    def _texts(self, conn, entry_ids: List[int], include_action: bool = False) -> Dict[int, str]:
        """entry_id -> text (or action, when the text is empty and include_action is set)."""
        return {entry_id: text or (action if include_action else "")
                for entry_id, (text, action) in self._text_and_action(conn, entry_ids).items()}

    @staticmethod
    def _text_and_action(conn, entry_ids: list[int]) -> dict[int, tuple]:
        """entry_id -> (text, action), each "" when empty."""
        out: dict[int, tuple] = {}
        for start in range(0, len(entry_ids), 500):
            chunk = entry_ids[start:start + 500]
            marks = ",".join("?" * len(chunk))  # placeholder count only; ids are parameters
            for row in conn.execute(
                f"SELECT entry_id, text, action FROM memory_entries WHERE entry_id IN ({marks})",  # nosec B608
                chunk,
            ):
                out[row["entry_id"]] = (row["text"] or "", row["action"] or "")
        return out

    def _rows_by_id(self, conn, entry_ids: List[int]) -> Dict[int, sqlite3.Row]:
        if not entry_ids:
            return {}
        marks = ",".join("?" * len(entry_ids))  # placeholder count only; ids are parameters
        rows = conn.execute(
            f"SELECT * FROM memory_entries WHERE entry_id IN ({marks})", entry_ids  # nosec B608
        ).fetchall()
        return {row["entry_id"]: row for row in rows}

    @staticmethod
    def _query_identifiers(query: str) -> List[str]:
        """Words in the query that look like ids, versions, paths or values.

        A word counts when it contains a digit or one of ``_ . / : # -`` inside it,
        e.g. "ENG-4127", "1.26.4", "auth/config.py", "COGNICORE_USE_SEMANTIC", "9000".
        Returned lower-cased, with surrounding punctuation stripped.
        """
        out = []
        for raw in query.split():
            word = raw.strip("\"'`,;!?()[]{}<>").rstrip(".:")
            if len(word) < 2:
                continue
            if any(ch.isdigit() for ch in word) or re.search(r"\w[_./:#-]\w", word) or word.startswith("#"):
                out.append(word.lower())
        return out

    # ------------------------------------------------------------------
    # BM25 Semantic Search (zero extra deps, uses stdlib math only)
    # ------------------------------------------------------------------

    @staticmethod
    def _tokenize(text: str) -> List[str]:
        """Simple whitespace + punctuation tokenizer (mirrors TFIDFMemoryBackend)."""
        if not text:
            return []
        text = text.lower()
        text = re.sub(r"[^a-z0-9\s]", " ", text)
        return [t for t in text.split() if len(t) > 1]

    def _bm25_search(self, rows: list, query: str, top_k: int,
                     category: Optional[str], scope: Optional[MemoryScope],
                     scope_id: Optional[str],
                     metadata_filters: Optional[Dict[str, str]] = None) -> List[SearchResult]:
        """BM25 Okapi ranking over a list of sqlite3.Row objects.
        
        This gives proper term-importance scoring so natural-language queries
        like "who built CogniCore" correctly rank memories mentioning
        "built" and "CogniCore" even when stop-words differ.
        """
        if not rows:
            return []

        q_tokens = self._tokenize(query)
        if not q_tokens:
            return []

        # Build per-document token lists
        texts = [row["text"] or "" for row in rows]
        tokenized = [self._tokenize(t) for t in texts]

        # Document frequency for IDF
        N = len(tokenized)
        df: Dict[str, int] = defaultdict(int)
        for toks in tokenized:
            for tok in set(toks):
                df[tok] += 1

        # BM25 hyper-parameters (standard values)
        k1, b = 1.5, 0.75
        avgdl = sum(len(t) for t in tokenized) / N if N else 1

        scores = []
        for idx, toks in enumerate(tokenized):
            row = rows[idx]
            # Apply hard filters
            if category and (row["category"] or "") != category:
                continue
            if scope and (row["scope"] or "") != scope.value:
                continue
            if scope_id and (row["scope_id"] or "") != scope_id:
                continue
                
            if metadata_filters:
                try:
                    meta = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
                    if not all(meta.get(k) == v for k, v in metadata_filters.items()):
                        continue
                except Exception:
                    continue

            dl = len(toks) or 1
            tf_map = Counter(toks)
            score = 0.0
            for tok in q_tokens:
                if tok not in tf_map:
                    continue
                idf = math.log((N - df[tok] + 0.5) / (df[tok] + 0.5) + 1)
                tf = tf_map[tok]
                score += idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * dl / avgdl))
            scores.append((score, idx))

        scores.sort(key=lambda x: x[0], reverse=True)
        results = []
        for score, idx in scores[:top_k]:
            if score <= 0:
                break
            entry = self._row_to_entry(rows[idx])
            results.append(SearchResult(entry=entry, score=score, source="bm25"))
        # Bound to (0.0, 1.0] so lexical callers see the same range the hybrid
        # path guarantees (it divides this method's output by its own max, which
        # is idempotent after normalization).
        return self._normalize_scores(results)

    @staticmethod
    def _normalize_scores(results: List[SearchResult]) -> List[SearchResult]:
        """Normalize result scores so the best match in the set scores 1.0.

        Raw BM25 (both FTS5 ``rank`` and the Okapi implementation above) is
        unbounded above; callers that mix or threshold these scores against the
        documented 0..1 range silently break. Dividing by the max of the result
        set preserves the ranking and relative gaps while restoring the bound.
        """
        if not results:
            return results
        max_score = max(r.score for r in results)
        if max_score <= 0:
            return results
        return [
            SearchResult(entry=r.entry, score=r.score / max_score, source=r.source)
            for r in results
        ]

    def _fallback_search(self, conn, query: str, top_k: int,
                         category: Optional[str], scope: Optional[MemoryScope],
                         scope_id: Optional[str],
                         metadata_filters: Optional[Dict[str, str]] = None) -> List[SearchResult]:
        """Load all rows and run BM25; fall back to LIKE only for empty corpora."""
        all_sql = (
            "SELECT *, 0 as bm25_score FROM memory_entries "
            "WHERE state NOT IN ('archived', 'deleted') ORDER BY timestamp DESC"
        )
        all_rows = conn.execute(all_sql).fetchall()

        if not all_rows:
            return []

        results = self._bm25_search(all_rows, query, top_k, category, scope, scope_id, metadata_filters)
        if results:
            logger.info("BM25 fallback found %d results", len(results))
            return results

        # Last resort: LIKE scan (handles very short corpora where BM25 scores all 0)
        logger.info("BM25 scored 0; falling back to LIKE scan")
        clean_query = query.replace('"', '').replace("'", '').strip()
        like_sql = (
            "SELECT *, 0 as bm25_score FROM memory_entries "
            "WHERE text LIKE ? AND state NOT IN ('archived', 'deleted')"
        )
        like_params: List = [f"%{clean_query}%"]
        if category:
            like_sql += " AND category = ?"
            like_params.append(category)
        if scope:
            like_sql += " AND scope = ?"
            like_params.append(scope.value)
        if scope_id:
            like_sql += " AND scope_id = ?"
            like_params.append(scope_id)
        like_sql += " ORDER BY timestamp DESC LIMIT 1000"
        like_rows = conn.execute(like_sql, like_params).fetchall()  # nosec B608
        
        if metadata_filters:
            filtered_like_rows = []
            for row in like_rows:
                try:
                    meta = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
                    if all(meta.get(k) == v for k, v in metadata_filters.items()):
                        filtered_like_rows.append(row)
                except Exception:
                    pass
            like_rows = filtered_like_rows

        return [
            SearchResult(entry=self._row_to_entry(r), score=1.0, source="like")
            for r in like_rows[:top_k]
        ]

    def get_by_category(self, category: str, top_k: int = 5,
                        success_filter: Optional[bool] = None) -> List[MemoryEntry]:
        sql = "SELECT * FROM memory_entries WHERE category = ?"
        params = [category]
        if success_filter is not None:
            sql += " AND correct = ?"
            params.append(1 if success_filter else 0)
        
        sql += " ORDER BY entry_id DESC LIMIT ?"
        params.append(top_k)

        with self._get_conn() as conn:
            cursor = conn.execute(sql, params)
            rows = cursor.fetchall()
            return [self._row_to_entry(row) for row in rows]

    def count(self) -> int:
        with self._get_conn() as conn:
            cursor = conn.execute("SELECT COUNT(*) FROM memory_entries WHERE state NOT IN ('archived', 'deleted')")
            return cursor.fetchone()[0]

    def clear(self) -> None:
        with self._get_conn() as conn:
            conn.execute("DELETE FROM memory_entries")

    # ------------------------------------------------------------------
    # v2 Lifecycle Methods
    # ------------------------------------------------------------------

    def update(self, entry_id: str, **fields) -> bool:
        """Update fields on an existing entry via SQL UPDATE."""
        allowed = {
            'state', 'importance', 'utility_score', 'retrieval_count',
            'used_count', 'ignored_count', 'positive_outcomes', 'negative_outcomes',
            'last_accessed', 'relevance', 'confidence', 'memory_type',
            'creation_reason', 'source_component', 'source_agent', 'source_task',
            'supersedes', 'invalidated_by', 'invalidated_reason'
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return False

        set_clause = ', '.join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [entry_id]
        with self._get_conn() as conn:
            cursor = conn.execute(
                f"UPDATE memory_entries SET {set_clause} WHERE entry_id = ?",  # nosec B608
                values
            )
            return cursor.rowcount > 0

    def get_by_id(self, entry_id: str):
        """Retrieve a single entry by its ID."""
        with self._get_conn() as conn:
            cursor = conn.execute("SELECT * FROM memory_entries WHERE entry_id = ?", (entry_id,))
            row = cursor.fetchone()
            if row:
                return self._row_to_entry(row)
        return None

    def get_by_state(self, state: str, limit: int = 100):
        """Retrieve entries in a given lifecycle state."""
        with self._get_conn() as conn:
            cursor = conn.execute(
                "SELECT * FROM memory_entries WHERE state = ? LIMIT ?",
                (state, limit)
            )
            return [self._row_to_entry(row) for row in cursor.fetchall()]

    def get_by_type(self, memory_type: str, limit: int = 100):
        """Retrieve entries of a given memory type."""
        with self._get_conn() as conn:
            cursor = conn.execute(
                "SELECT * FROM memory_entries WHERE memory_type = ? AND state NOT IN ('archived', 'deleted') LIMIT ?",
                (memory_type, limit)
            )
            return [self._row_to_entry(row) for row in cursor.fetchall()]

    def get_all(self, limit: int = 10000):
        """Retrieve all active entries."""
        with self._get_conn() as conn:
            cursor = conn.execute(
                "SELECT * FROM memory_entries WHERE state NOT IN ('deleted') ORDER BY timestamp DESC LIMIT ?",
                (limit,)
            )
            return [self._row_to_entry(row) for row in cursor.fetchall()]

    def delete(self, entry_id: str) -> bool:
        """Hard-delete an entry."""
        with self._get_conn() as conn:
            cursor = conn.execute("DELETE FROM memory_entries WHERE entry_id = ?", (entry_id,))
            return cursor.rowcount > 0

    def _get_all_entries(self):
        return self.get_all()
