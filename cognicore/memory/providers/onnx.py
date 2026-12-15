"""MiniLM embeddings without PyTorch: the default for hybrid search.

Runs ``sentence-transformers/all-MiniLM-L6-v2`` (Apache-2.0), the same model as the
sentence-transformers provider, from the float16 ONNX export published at
``Xenova/all-MiniLM-L6-v2`` (43 MB). (The 22 MB int8 export found fewer paraphrased questions
on benchmarks/search: 0.786 against 0.929.)

Nothing is added to the install: the model runs in numpy (already a dependency, see
``_minilm``). If ``onnxruntime`` and ``tokenizers`` are installed (``pip install
"cognicore-env[semantic]"``), they are used instead, about 4x faster at embedding, with the
same vectors. The weights are loaded on first use and released after IDLE_SECONDS without
one, so a server between searches holds no model memory. In numpy they are converted once into
a file beside the model (``*.encoder-f32-v1.bin``, 43 MB) and mapped from it: about 0.05 s to
load, and file pages the system can reclaim and share between processes rather than private
memory.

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
import threading
import time
import urllib.request
from collections import OrderedDict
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
DIMENSION = 384
# COGNICORE_MODEL_IDLE_SECONDS; 0 keeps the model loaded. Loading again takes 0.05 s in numpy
# (mapped weights) and 0.15 s in ONNX Runtime (76 MB), so the model is not kept through long pauses.
IDLE_SECONDS = 60.0
RECENT = 256  # single texts whose vectors are kept (1.5 KB each): a repeated question skips the model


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


def _idle_seconds() -> float:
    try:
        return float(os.environ.get("COGNICORE_MODEL_IDLE_SECONDS", IDLE_SECONDS))
    except ValueError:
        return IDLE_SECONDS


class _OrtEngine:
    """ONNX Runtime and the tokenizers library: the fast path, when both are installed."""

    def __init__(self, folder: Path):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self._np = np
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(MAX_TOKENS)
        self.tokenizer.enable_padding()
        options = ort.SessionOptions()
        options.log_severity_level = 3
        # Without the arena, memory used by a batch is given back: 91 MB held after embedding
        # long texts instead of 406 MB, at the same speed.
        options.enable_cpu_mem_arena = False
        # Worker threads otherwise spin waiting for the next run: 0.56 s of CPU in the second
        # after each search, with none of it faster (4.1 ms a question either way).
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.session = ort.InferenceSession(str(folder / "model_fp16.onnx"), options,
                                            providers=["CPUExecutionProvider"])
        self._inputs = {i.name for i in self.session.get_inputs()}

    def __call__(self, texts: list[str]):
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


class _NumpyEngine:
    """The same model in numpy alone (see ``_minilm``): nothing extra to install."""

    def __init__(self, folder: Path):
        import numpy as np

        from cognicore.memory.providers import _minilm

        self._np = np
        self._minilm = _minilm
        self.tokenizer = _minilm.WordPiece(folder / "tokenizer.json", MAX_TOKENS)
        self.encoder = _minilm.load_encoder(folder / "model_fp16.onnx")

    def __call__(self, texts: list[str]):
        np = self._np
        minilm = self._minilm
        rows = [self.tokenizer.encode(text) for text in texts]
        out = []
        start = 0
        with minilm.blas_threads(minilm.encoder_threads()):
            while start < len(rows):
                # At most minilm.BATCH_ROWS padded tokens at a time: 2 full-length texts instead of
                # 8 cut peak memory by 35 MB and ran no slower.
                end, width = start + 1, len(rows[start])
                while end < len(rows) and (end - start + 1) * max(width, len(rows[end])) <= minilm.BATCH_ROWS:
                    width = max(width, len(rows[end]))
                    end += 1
                ids = np.zeros((end - start, width), dtype=np.int64)
                mask = np.zeros_like(ids)
                for i, row in enumerate(rows[start:end]):
                    ids[i, :len(row)] = row
                    mask[i, :len(row)] = 1
                out.append(self.encoder(ids, mask))
                start = end
        return out[0] if len(out) == 1 else np.concatenate(out)


def _engine_class():
    choice = os.environ.get("COGNICORE_MINILM_ENGINE", "auto").strip().lower()
    if choice != "numpy":
        try:
            import onnxruntime  # noqa: F401
            import tokenizers  # noqa: F401
            return _OrtEngine
        except ImportError:
            if choice == "onnxruntime":
                raise ImportError("onnxruntime and tokenizers are required: pip install onnxruntime tokenizers")
    return _NumpyEngine


class OnnxMiniLMProvider(EmbeddingProvider):
    """Mean-pooled, unit-length MiniLM embeddings (384 dimensions), in numpy or on ONNX Runtime."""

    max_tokens = MAX_TOKENS  # longer text is truncated; search ranks such memories by keywords

    def __init__(self, download: bool = False):
        try:
            import numpy  # noqa: F401
        except ImportError:
            raise ImportError("numpy is required for MiniLM embeddings")
        from cognicore.memory.providers import ModelMissing

        self._folder = model_dir()
        if not _present(self._folder):
            if not download:
                raise ModelMissing("the MiniLM model is not downloaded yet")
            fetch_model(self._folder)
        self.model_name = MODEL_NAME
        self._engine_type = _engine_class()
        self._engine = None
        self._lock = threading.Lock()
        self._active = 0  # embeds running now; the model is not released under them
        self._last_used = 0.0
        self._reaper: threading.Thread | None = None
        self._recent: OrderedDict[str, object] = OrderedDict()  # text -> float32 vector
        self._recent_lock = threading.Lock()
        self._dimension = DIMENSION
        logger.info("Initialized OnnxMiniLMProvider (%s; loaded on first use)", self._engine_type.__name__)

    @property
    def loaded(self) -> bool:
        return self._engine is not None

    def _encode(self, texts: list[str]):
        # The lock covers loading only. Both engines can run several calls at once, so a search
        # does not wait for a background batch to finish (up to a second for long texts).
        with self._lock:
            if self._engine is None:
                self._engine = self._engine_type(self._folder)
                self._start_reaper()
            engine = self._engine
            self._active += 1
            self._last_used = time.monotonic()
        try:
            return engine(texts)
        finally:
            with self._lock:
                self._active -= 1
                self._last_used = time.monotonic()

    def _start_reaper(self) -> None:
        idle = _idle_seconds()
        if idle <= 0 or (self._reaper is not None and self._reaper.is_alive()):
            return

        def reap():
            while True:
                time.sleep(min(idle, 30.0))
                with self._lock:
                    if self._engine is None:
                        return
                    if not self._active and time.monotonic() - self._last_used >= idle:
                        self._engine = None  # the weights are freed; the next embed loads them again
                        logger.info("MiniLM model released after %.0f s idle", idle)
                        return

        self._reaper = threading.Thread(target=reap, name="cognicore-model-idle", daemon=True)
        self._reaper.start()

    def release(self) -> None:
        """Free the model weights now (they are loaded again on the next embed). Vectors of
        recent texts are kept (RECENT of them, 400 KB): a repeated question needs no model."""
        with self._lock:
            self._engine = None

    def embed(self, text: str) -> list[float]:
        if not text:
            return [0.0] * self._dimension
        with self._recent_lock:
            vector = self._recent.get(text)
            if vector is not None:
                self._recent.move_to_end(text)
        if vector is None:
            vector = self._encode([text])[0]
            with self._recent_lock:
                self._recent[text] = vector
                if len(self._recent) > RECENT:
                    self._recent.popitem(last=False)
        return vector.astype(float).tolist()

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float] | None] = [None] * len(texts)
        # Texts of similar length are batched together, so short ones are not padded to long ones.
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        for start in range(0, len(order), BATCH):
            chunk = order[start:start + BATCH]
            vectors = self._encode([texts[i] or " " for i in chunk]).astype(float).tolist()
            for i, vec in zip(chunk, vectors):
                out[i] = vec if texts[i] else [0.0] * self._dimension
        return out  # type: ignore[return-value]

    @property
    def dimension(self) -> int:
        return self._dimension
