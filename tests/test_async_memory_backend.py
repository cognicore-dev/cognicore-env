"""AsyncMemoryBackend passes every search argument through to the wrapped backend."""

import asyncio

from cognicore.memory.async_wrapper import AsyncMemoryBackend
from cognicore.memory.base import MemoryEntry
from cognicore.memory.sqlite_backend import SQLiteMemoryBackend


def test_async_search_supports_as_of_and_metadata_filters(tmp_path):
    backend = SQLiteMemoryBackend(str(tmp_path / "m.db"), publish_events=False)
    backend.store(MemoryEntry(text="staging deploys on Monday", timestamp=1000.0, metadata={"team": "web"}))
    backend.store(MemoryEntry(text="staging deploys on Friday", timestamp=2000.0, metadata={"team": "api"}))
    wrapped = AsyncMemoryBackend(backend)

    async def run():
        everything = await wrapped.search("staging deploys", top_k=5)
        as_of = await wrapped.search("staging deploys", top_k=5, question_timestamp=1500.0)
        filtered = await wrapped.search("staging deploys", top_k=5, metadata_filters={"team": "api"})
        return everything, as_of, filtered

    everything, as_of, filtered = asyncio.run(run())
    assert len(everything) == 2
    assert [r.entry.text for r in as_of] == ["staging deploys on Monday"]
    assert [r.entry.text for r in filtered] == ["staging deploys on Friday"]


def test_async_search_leaves_backends_without_the_new_arguments_working():
    class OldBackend:
        def search(self, query, top_k=5, category=None, scope=None, scope_id=None):
            return [query, top_k]

    assert asyncio.run(AsyncMemoryBackend(OldBackend()).search("q", top_k=3)) == ["q", 3]
