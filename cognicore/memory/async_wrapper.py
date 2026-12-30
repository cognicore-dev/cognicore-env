import asyncio
import logging
from typing import List, Optional

from cognicore.memory.base import MemoryBackend, MemoryEntry, SearchResult, MemoryScope

logger = logging.getLogger(__name__)

class AsyncMemoryBackend:
    """
    Asynchronous wrapper for MemoryBackend implementations.
    Executes synchronous storage and retrieval operations in a thread pool
    to prevent blocking the async event loop.
    """

    def __init__(self, backend: MemoryBackend):
        self.backend = backend

    async def store(self, entry: MemoryEntry) -> str:
        return await asyncio.to_thread(self.backend.store, entry)

    async def search(self, query: str, top_k: int = 5,
                     category: str | None = None,
                     scope: MemoryScope | None = None,
                     scope_id: str | None = None,
                     question_timestamp: float | None = None,
                     metadata_filters: dict[str, str] | None = None) -> list[SearchResult]:
        """MemoryBackend.search in a worker thread, with the same arguments ("as of"
        question_timestamp and metadata_filters included). Those two are passed on only when
        given, so backends whose search does not take them work as before."""
        extra = {}
        if question_timestamp is not None:
            extra["question_timestamp"] = question_timestamp
        if metadata_filters is not None:
            extra["metadata_filters"] = metadata_filters
        return await asyncio.to_thread(
            self.backend.search, query, top_k, category, scope, scope_id, **extra
        )

    async def get_by_category(self, category: str, top_k: int = 5,
                              success_filter: Optional[bool] = None) -> List[MemoryEntry]:
        return await asyncio.to_thread(
            self.backend.get_by_category, category, top_k, success_filter
        )

    async def count(self) -> int:
        return await asyncio.to_thread(self.backend.count)

    async def clear(self) -> None:
        await asyncio.to_thread(self.backend.clear)

    async def save(self, path: Optional[str] = None) -> None:
        await asyncio.to_thread(self.backend.save, path)

    async def load(self, path: Optional[str] = None) -> None:
        await asyncio.to_thread(self.backend.load, path)
