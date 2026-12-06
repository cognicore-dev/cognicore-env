"""Lightweight embeddings with model2vec static models (no PyTorch).

The default model, ``minishlab/potion-base-8M``, is about 30 MB, loads in a
fraction of a second and embeds a memory in about 2 ms on a laptop CPU. It lives
in ``~/.cognicore/models/model2vec`` and is only downloaded with ``download=True``
(``cognicore models download``). Requires ``model2vec-rs`` (a small Rust wheel
whose only dependency is numpy); downloading also needs ``huggingface-hub``.
"""

import logging
import os

from cognicore.memory.base import EmbeddingProvider

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "minishlab/potion-base-8M"


class Model2VecProvider(EmbeddingProvider):
    """Embedding provider backed by a model2vec static model."""

    def __init__(self, model_name: str = "", download: bool = False):
        try:
            import model2vec_rs
        except ImportError:
            raise ImportError(
                "The 'model2vec-rs' package is required for Model2VecProvider. "
                "Install it with: pip install model2vec-rs"
            )
        self.model_name = model_name or os.environ.get("COGNICORE_EMBEDDING_MODEL", "") or DEFAULT_MODEL
        from cognicore.memory.providers import ModelMissing, public_downloads
        from cognicore.memory.providers.fastembed import models_dir

        folder = models_dir() / "model2vec" / self.model_name.replace("/", "--")
        if not (folder / "model.safetensors").is_file():
            if not download:
                raise ModelMissing(f"{self.model_name} is not downloaded yet")
            from huggingface_hub import snapshot_download

            with public_downloads():
                snapshot_download(self.model_name, local_dir=str(folder), token=False)
        self.model = model2vec_rs.StaticModel.from_pretrained(str(folder))
        self._dimension = len(self.model.encode(["test"])[0])
        logger.info("Initialized Model2VecProvider with model '%s' (dimension=%d)", self.model_name, self._dimension)

    def embed(self, text: str) -> list[float]:
        if not text:
            return [0.0] * self._dimension
        return [float(x) for x in self.model.encode([text])[0]]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        return [[float(x) for x in vec] for vec in self.model.encode(list(texts))]

    @property
    def dimension(self) -> int:
        return self._dimension
