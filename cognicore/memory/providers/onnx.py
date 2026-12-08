"""MiniLM embeddings on ONNX Runtime, without PyTorch: the default for hybrid search.

Runs ``sentence-transformers/all-MiniLM-L6-v2`` (Apache-2.0), the same model as the
sentence-transformers provider, as the float16 ONNX export published at
``Xenova/all-MiniLM-L6-v2``: a 43 MB file instead of a PyTorch install. (The 22 MB int8
export found fewer paraphrased questions on benchmarks/search: 0.786 against 0.929.) Needs only
``onnxruntime`` and ``tokenizers`` (numpy is already a dependency).

The two files are fetched from a pinned revision and checked against SHA-256 hashes,
into ``~/.cognicore/models`` (or ``$COGNICORE_DATA_DIR/models``). Loading never
downloads unless ``download=True`` (``cognicore models download``); a missing model
raises ModelMissing so search can fall back to keywords.
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import urllib.request
from pathlib import Path

from cognicore.memory.base import EmbeddingProvider

logger = logging.getLogger(__name__)

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2 (fp16 ONNX)"
REPO = "Xenova/all-MiniLM-L6-v2"
REVISION = "751bff37182d3f1213fa05d7196b954e230abad9"
FILES = {  # file in the repository -> SHA-256
    "onnx/model_fp16.onnx": "2cdb5e58291813b6d6e248ed69010100246821a367fa17b1b81ae9483744533d",
    "tokenizer.json": "da0e79933b9ed51798a3ae27893d3c5fa4a201126cef75586296df9b4d2c62a0",
}
MAX_TOKENS = 256  # what MiniLM was trained on; longer text is truncated
BATCH = 8  # as fast per text as 32, with under half the peak memory on long texts


def models_dir() -> Path:
    root = os.environ.get("COGNICORE_DATA_DIR")
    return (Path(root) if root else Path.home() / ".cognicore") / "models"


def model_dir() -> Path:
    return models_dir() / "minilm-l6-fp16"


def _present(folder: Path) -> bool:
    return all((folder / Path(name).name).is_file() for name in FILES)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_model(folder: Path | None = None) -> Path:
    """Fetch the pinned model files, verify their hashes and move them into place."""
    folder = folder or model_dir()
    folder.mkdir(parents=True, exist_ok=True)
    for name, expected in FILES.items():
        target = folder / Path(name).name
        if target.is_file() and _sha256(target) == expected:
            continue
        url = f"https://huggingface.co/{REPO}/resolve/{REVISION}/{name}"
        fd, tmp = tempfile.mkstemp(dir=folder, suffix=".part")
        os.close(fd)
        try:
            with urllib.request.urlopen(url, timeout=60) as response, open(tmp, "wb") as out:  # nosec B310 - fixed https URL
                while chunk := response.read(1 << 20):
                    out.write(chunk)
            if _sha256(Path(tmp)) != expected:
                raise ValueError(f"{name}: checksum mismatch, download discarded")
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return folder


class OnnxMiniLMProvider(EmbeddingProvider):
    """Mean-pooled, unit-length MiniLM embeddings (384 dimensions) on ONNX Runtime."""

    max_tokens = MAX_TOKENS  # longer text is truncated; search ranks such memories by keywords

    def __init__(self, download: bool = False):
        try:
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError:
            raise ImportError("onnxruntime and tokenizers are required: pip install onnxruntime tokenizers")
        from cognicore.memory.providers import ModelMissing

        folder = model_dir()
        if not _present(folder):
            if not download:
                raise ModelMissing("the MiniLM model is not downloaded yet")
            fetch_model(folder)
        self._np = np
        self.model_name = MODEL_NAME
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(MAX_TOKENS)
        self.tokenizer.enable_padding()
        options = ort.SessionOptions()
        options.log_severity_level = 3
        # Without the arena, memory used by a batch is given back: 91 MB held after embedding
        # long texts instead of 406 MB, at the same speed.
        options.enable_cpu_mem_arena = False
        self.session = ort.InferenceSession(str(folder / "model_fp16.onnx"), options,
                                            providers=["CPUExecutionProvider"])
        self._inputs = {i.name for i in self.session.get_inputs()}
        self._dimension = len(self.embed("test"))
        logger.info("Initialized OnnxMiniLMProvider (dimension=%d)", self._dimension)

    def _encode(self, texts: list[str]):
        np = self._np
        enc = self.tokenizer.encode_batch(texts)
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self._inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        hidden = self.session.run(None, feed)[0].astype(np.float32)
        pooled = (hidden * mask[..., None]).sum(axis=1) / np.maximum(mask.sum(axis=1, keepdims=True), 1)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        return pooled / np.where(norms > 0, norms, 1.0)

    def embed(self, text: str) -> list[float]:
        if not text:
            return [0.0] * getattr(self, "_dimension", 384)
        return self._encode([text])[0].astype(float).tolist()

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for start in range(0, len(texts), BATCH):
            out.extend(self._encode(list(texts[start:start + BATCH])).astype(float).tolist())
        return out

    @property
    def dimension(self) -> int:
        return self._dimension
