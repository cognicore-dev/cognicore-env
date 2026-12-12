"""AsyncMemoryBackend runs the wrapped backend's calls in a worker thread and passes arguments through."""
import asyncio
import threading

from cognicore.memory.async_wrapper import AsyncMemoryBackend
from cognicore.memory.base import MemoryEntry, MemoryScope
from cognicore.memory.tfidf_backend import TFIDFMemoryBackend


class RecordingBackend:
    """Stands in for a MemoryBackend: records each call, its arguments and the thread it ran on."""

    def __init__(self):
        self.calls = []

    def _record(self, name, *args):
        self.calls.append((name, args, threading.get_ident()))

    def store(self, entry):
        self._record("store", entry)
        return "id-1"

    def search(self, query, top_k, category, scope, scope_id):
        self._record("search", query, top_k, category, scope, scope_id)
        return []

    def get_by_category(self, category, top_k, success_filter):
        self._record("get_by_category", category, top_k, success_filter)
        return []

    def count(self):
        self._record("count")
        return 7

    def clear(self):
        self._record("clear")

    def save(self, path):
        self._record("save", path)

    def load(self, path):
        self._record("load", path)


def test_every_call_is_forwarded_with_its_arguments_and_leaves_the_event_loop_thread():
    backend = RecordingBackend()
    wrapper = AsyncMemoryBackend(backend)
    entry = MemoryEntry(text="hello")

    async def run():
        loop_thread = threading.get_ident()
        assert await wrapper.store(entry) == "id-1"
        assert await wrapper.search("q", 3, "cat", MemoryScope.GLOBAL, "s1") == []
        assert await wrapper.get_by_category("cat", 2, True) == []
        assert await wrapper.count() == 7
        assert await wrapper.clear() is None
        assert await wrapper.save("/tmp/x.json") is None
        assert await wrapper.load("/tmp/x.json") is None
        return loop_thread

    loop_thread = asyncio.run(run())
    assert [(n, a) for n, a, _ in backend.calls] == [
        ("store", (entry,)),
        ("search", ("q", 3, "cat", MemoryScope.GLOBAL, "s1")),
        ("get_by_category", ("cat", 2, True)),
        ("count", ()),
        ("clear", ()),
        ("save", ("/tmp/x.json",)),
        ("load", ("/tmp/x.json",)),
    ]
    assert all(tid != loop_thread for _, _, tid in backend.calls)


def test_defaults_match_the_sync_backend():
    backend = RecordingBackend()
    wrapper = AsyncMemoryBackend(backend)

    async def run():
        await wrapper.search("q")
        await wrapper.get_by_category("cat")
        await wrapper.save()
        await wrapper.load()

    asyncio.run(run())
    assert [(n, a) for n, a, _ in backend.calls] == [
        ("search", ("q", 5, None, None, None)),
        ("get_by_category", ("cat", 5, None)),
        ("save", (None,)),
        ("load", (None,)),
    ]


def test_it_stores_and_finds_entries_on_a_real_backend():
    wrapper = AsyncMemoryBackend(TFIDFMemoryBackend())

    async def run():
        await wrapper.store(MemoryEntry(text="the cat sat on the mat", category="animals"))
        await wrapper.store(MemoryEntry(text="quarterly revenue grew", category="finance"))
        assert await wrapper.count() == 2
        hits = await wrapper.search("cat on a mat", top_k=1)
        assert [h.entry.text for h in hits] == ["the cat sat on the mat"]
        assert [e.category for e in await wrapper.get_by_category("finance")] == ["finance"]
        await wrapper.clear()
        assert await wrapper.count() == 0

    asyncio.run(run())


def test_it_saves_and_loads_through_the_wrapper(tmp_path):
    path = str(tmp_path / "memory.json")
    source = AsyncMemoryBackend(TFIDFMemoryBackend())
    restored = AsyncMemoryBackend(TFIDFMemoryBackend())

    async def run():
        await source.store(MemoryEntry(text="persist me", category="notes"))
        await source.save(path)
        await restored.load(path)
        assert await restored.count() == 1

    asyncio.run(run())


def test_errors_from_the_backend_reach_the_caller():
    class Broken(RecordingBackend):
        def count(self):
            raise RuntimeError("disk gone")

    async def run():
        try:
            await AsyncMemoryBackend(Broken()).count()
        except RuntimeError as e:
            return str(e)

    assert asyncio.run(run()) == "disk gone"
