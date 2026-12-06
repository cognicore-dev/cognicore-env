"""MiniLM-quality embeddings without PyTorch, through fastembed (ONNX Runtime).

Runs ``sentence-transformers/all-MiniLM-L6-v2`` exported to ONNX: the same model
as the sentence-transformers provider, with about 140 MB on disk instead of a
PyTorch install. The model lives in ``~/.cognicore/models`` (or
``$COGNICORE_DATA_DIR/models``), not the system temp folder, so it survives
temp clean-ups. Loading never downloads unless ``download=True``
(``cognicore models download``); a missing model raises ModelMissing.
Requires ``fastembed``.
"""

import logging
import os
from pathlib import Path

from cognicore.memory.base import EmbeddingProvider

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "sentence-transformers/all-MiniLM-L6-v2"


def models_dir() -> Path:
    root = os.environ.get("COGNICORE_DATA_DIR")
    return (Path(root) if root else Path.home() / ".cognicore") / "models"


class FastEmbedProvider(EmbeddingProvider):
    """Embedding provider backed by fastembed's ONNX models."""

    def __init__(self, model_name: str = "", download: bool = False):
        try:
            from fastembed import TextEmbedding
        except ImportError:
            raise ImportError(
                "The 'fastembed' package is required for FastEmbedProvider. Install it with: pip install fastembed"
            )
        self.model_name = model_name or os.environ.get("COGNICORE_EMBEDDING_MODEL", "") or DEFAULT_MODEL
        from cognicore.memory.providers import ModelMissing, public_downloads

        try:
            with public_downloads():
                self.model = TextEmbedding(self.model_name, cache_dir=str(models_dir()), local_files_only=not download)
        except ValueError as exc:  # fastembed: "Could not load model ... from any source"
            if download:
                raise
            raise ModelMissing(f"{self.model_name} is not downloaded yet") from exc
        self._dimension = len(next(iter(self.model.embed(["test"]))))
        logger.info("Initialized FastEmbedProvider with model '%s' (dimension=%d)", self.model_name, self._dimension)

    def embed(self, text: str) -> list[float]:
        if not text:
            return [0.0] * self._dimension
        return [float(x) for x in next(iter(self.model.embed([text])))]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        return [[float(x) for x in vec] for vec in self.model.embed(list(texts))]

    @property
    def dimension(self) -> int:
        return self._dimension
