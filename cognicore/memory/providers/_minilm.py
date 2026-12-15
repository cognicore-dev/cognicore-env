"""MiniLM (BERT) sentence embeddings in numpy alone: no ONNX Runtime, tokenizers or PyTorch.

Reads the weights from the same pinned ONNX file the provider downloads, and tokenizes
with a WordPiece tokenizer written to match the ``tokenizers`` library's BERT pipeline
(normalizer, pre-tokenizer, WordPiece, [CLS] ... [SEP]). numpy is already a dependency,
so hybrid search adds nothing to the install.
"""

from __future__ import annotations

import ctypes
import glob
import json
import mmap
import os
import re
import tempfile
import threading
import unicodedata
from contextlib import contextmanager
from pathlib import Path

import numpy as np

# --------------------------------------------------------------------------- tokenizer


_CONTROL = frozenset(("Cc", "Cf", "Co", "Cs"))  # unassigned code points (Cn) are kept, as tokenizers does


def _is_control(ch: str) -> bool:
    return ch not in "\t\n\r" and unicodedata.category(ch) in _CONTROL


def _is_whitespace(ch: str) -> bool:
    return ch in "\t\n\r" or ch.isspace()


def _is_punctuation(ch: str) -> bool:
    cp = ord(ch)
    if 33 <= cp <= 47 or 58 <= cp <= 64 or 91 <= cp <= 96 or 123 <= cp <= 126:
        return True
    return unicodedata.category(ch).startswith("P")


def _is_cjk(cp: int) -> bool:
    return (0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0x20000 <= cp <= 0x2A6DF
            or 0x2A700 <= cp <= 0x2B73F or 0x2B740 <= cp <= 0x2B81F or 0x2B820 <= cp <= 0x2CEAF
            or 0xF900 <= cp <= 0xFAFF or 0x2F800 <= cp <= 0x2FA1F)


CHUNK_CHARS = 2048  # 256 tokens of English are about 1,200 characters
# Where long text may be cut. Other whitespace is not used: some of it (form feed, U+0085) is a
# control character, which normalization deletes rather than splitting words there.
_CUT = re.compile(r"[ \t\n\r]")


class WordPiece:
    """BERT uncased tokenization: clean, split CJK, strip accents, lowercase, split on
    whitespace and punctuation, then greedy longest-match WordPiece."""

    def __init__(self, tokenizer_json: Path, max_tokens: int):
        spec = json.loads(Path(tokenizer_json).read_text(encoding="utf-8"))
        model = spec["model"]
        self.vocab: dict[str, int] = model["vocab"]
        self.unk = self.vocab[model.get("unk_token", "[UNK]")]
        self.prefix = model.get("continuing_subword_prefix", "##")
        self.max_chars = int(model.get("max_input_chars_per_word", 100))
        self.cls, self.sep = self.vocab["[CLS]"], self.vocab["[SEP]"]
        self.max_tokens = max_tokens
        # Special tokens written in the text ("[SEP]") are kept whole, as the tokenizers library does.
        self.special = sorted((t["content"] for t in spec.get("added_tokens", []) if t.get("special")),
                              key=len, reverse=True)
        self._special_re = re.compile("(" + "|".join(map(re.escape, self.special)) + ")") if self.special else None
        self._cache: dict[str, list[int]] = {}

    def _normalize(self, text: str) -> str:
        out = []
        for ch in text:
            cp = ord(ch)
            if cp == 0 or cp == 0xFFFD or _is_control(ch):
                continue
            if _is_whitespace(ch):
                out.append(" ")
            elif _is_cjk(cp):
                out.append(f" {ch} ")
            else:
                out.append(ch)
        text = unicodedata.normalize("NFD", "".join(out))
        text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")  # accents only, as tokenizers does
        return "".join(ch.lower() for ch in text)  # per character: no final-sigma rule, as tokenizers does

    def _words(self, text: str):
        word = []
        for ch in text:
            if _is_whitespace(ch):
                if word:
                    yield "".join(word)
                    word = []
            elif _is_punctuation(ch):
                if word:
                    yield "".join(word)
                    word = []
                yield ch
            else:
                word.append(ch)
        if word:
            yield "".join(word)

    def _pieces(self, word: str) -> list[int]:
        cached = self._cache.get(word)
        if cached is not None:
            return cached
        if len(word) > self.max_chars:
            ids = [self.unk]
        else:
            ids, start = [], 0
            while start < len(word):
                end = len(word)
                while end > start:
                    piece = word[start:end] if start == 0 else self.prefix + word[start:end]
                    if piece in self.vocab:
                        ids.append(self.vocab[piece])
                        break
                    end -= 1
                else:
                    ids = [self.unk]
                    break
                start = end
        if len(self._cache) < 50_000:
            self._cache[word] = ids
        return ids

    def _segments(self, text: str):
        """(is_special, part) pieces: special tokens written literally in the text stay whole."""
        if self._special_re is None or not self._special_re.search(text):
            yield False, text
            return
        for i, part in enumerate(self._special_re.split(text)):
            if part:
                yield i % 2 == 1, part

    def _ids(self, text: str, room: int) -> list[int]:
        """Token ids of plain text, stopping once there are *room* of them.

        Long text is normalized CHUNK_CHARS at a time, cut before an ASCII space, tab or newline:
        no word or accent sequence crosses one, so the ids are those of the whole text, without
        normalizing what truncation drops.
        """
        ids: list[int] = []
        start, end_of_text = 0, len(text)
        while start < end_of_text and len(ids) < room:
            end = end_of_text
            if end_of_text - start > CHUNK_CHARS:
                cut = _CUT.search(text, start + CHUNK_CHARS)
                end = cut.start() if cut else end_of_text
            for word in self._words(self._normalize(text[start:end])):
                ids.extend(self._pieces(word))
                if len(ids) >= room:
                    break
            start = end
        return ids

    def encode(self, text: str) -> list[int]:
        """Token ids with [CLS] and [SEP], truncated to max_tokens."""
        budget = self.max_tokens - 2
        ids: list[int] = []
        for special, segment in self._segments(text):
            if special:
                ids.append(self.vocab[segment])
            else:
                ids.extend(self._ids(segment, budget - len(ids)))
            if len(ids) >= budget:
                break
        return [self.cls, *ids[:budget], self.sep]


# --------------------------------------------------------------------------- weights


def _varint(buf, i: int):
    result = shift = 0
    while True:
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return result, i


def _fields(buf, start: int, end: int):
    """(field number, value) for each field of the protobuf message in buf[start:end]. A
    length-delimited value is its (start, end) in buf, so nothing is copied until it is used."""
    i = start
    while i < end:
        key, i = _varint(buf, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 2:
            size, i = _varint(buf, i)
            value, i = (i, i + size), i + size
        elif wire == 1:
            value, i = (i, i + 8), i + 8
        elif wire == 5:
            value, i = (i, i + 4), i + 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        yield number, value


_DTYPES = {1: np.float32, 10: np.float16, 7: np.int64}
WORD_TABLE = "embeddings.word_embeddings.weight"


def read_onnx_weights(path: Path, mapped: frozenset = frozenset((WORD_TABLE,)),
                      only: frozenset | None = None) -> dict[str, np.ndarray]:
    """BERT weights from an ONNX export, keyed by their PyTorch names.

    Matrices exported under generated names ("onnx::MatMul_787") are named after the
    MatMul node that uses them ("/encoder/layer.0/attention/self/query/MatMul" ->
    "encoder.layer.0.attention.self.query.weight"), stored as (in, out).

    The file is read through a memory map, so only the weights are copied out of it. Tensors
    named in *mapped* stay in the file (read-only np.memmap): of the 23 MB word table only the
    rows looked up are read into memory. With *only*, the other tensors are left out.
    """
    path = Path(path)
    found: dict[str, tuple] = {}  # name -> (dtype, dims, (start, end))
    matmuls: dict[str, str] = {}
    with open(path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as buf:
        graph = next(value for number, value in _fields(buf, 0, len(buf)) if number == 7)
        for number, value in _fields(buf, *graph):
            if number == 5:  # initializer (TensorProto)
                dims, dtype, name, raw = [], None, None, None
                for field, item in _fields(buf, *value):
                    if field == 1:
                        if isinstance(item, int):
                            dims.append(item)
                        else:  # packed
                            j, stop = item
                            while j < stop:
                                dim, j = _varint(buf, j)
                                dims.append(dim)
                    elif field == 2:
                        dtype = item
                    elif field == 8:
                        name = buf[item[0]:item[1]].decode()
                    elif field == 9:
                        raw = item
                if name and raw is not None and dtype in _DTYPES:
                    found[name] = (_DTYPES[dtype], dims, raw)
            elif number == 1:  # node
                inputs, node_name, op = [], "", ""
                for field, item in _fields(buf, *value):
                    if field in (1, 3, 4):
                        text = buf[item[0]:item[1]].decode()
                        if field == 1:
                            inputs.append(text)
                        elif field == 3:
                            node_name = text
                        else:
                            op = text
                if op == "MatMul" and node_name.startswith("/encoder/") and len(inputs) == 2:
                    matmuls[inputs[1]] = node_name[1:].rsplit("/", 1)[0].replace("/", ".") + ".weight"
        tensors: dict[str, np.ndarray] = {}
        for source, (dtype, dims, (start, end)) in found.items():
            name = matmuls.get(source, source)
            if only is not None and name not in only:
                continue
            if name in mapped:
                tensors[name] = np.memmap(path, dtype=dtype, mode="r", offset=start, shape=tuple(dims))
            else:  # slicing a mmap copies, so the map can be closed
                tensors[name] = np.frombuffer(buf[start:end], dtype=dtype).reshape(dims)
    return tensors


# --------------------------------------------------------------------------- BLAS threads

# numpy's bundled OpenBLAS starts one thread per logical core. The encoder's matrices are small
# (10 x 384 for a question), and on them the threads mostly wait on each other. On 12 logical
# cores, a question took 332 ms to embed on 12 threads, 17 ms on 1 and 9.5 ms on 4 (4.3 s on 12
# with other work on the CPU). So the count is lowered for the length of each encoder call and
# then put back, leaving the rest of the process as it was. Other BLAS builds (MKL, Accelerate)
# are left alone.
THREADS = max(1, min(4, (os.cpu_count() or 2) // 2))  # COGNICORE_MINILM_THREADS overrides; 0: unchanged
_blas_api: tuple | None | bool = False  # False: not looked up yet; None: not available
_blas_lock = threading.Lock()
_blas_users = 0
_blas_before = 0
_blas_changed = False


def _openblas():
    """(get, set) for the thread count of the OpenBLAS numpy loaded, or None."""
    global _blas_api
    if _blas_api is not False:
        return _blas_api
    _blas_api = None
    base = Path(np.__file__).parent
    for folder in (base.parent / "numpy.libs", base / ".dylibs", base / ".libs"):
        for path in sorted(glob.glob(str(folder / "*openblas*"))):
            try:
                lib = ctypes.CDLL(path)  # already loaded by numpy: the same library is returned
            except OSError:
                continue
            for prefix, suffix in (("scipy_openblas", "64_"), ("openblas", "64_"), ("openblas", "")):
                set_ = getattr(lib, f"{prefix}_set_num_threads{suffix}", None)
                get = getattr(lib, f"{prefix}_get_num_threads{suffix}", None)
                if set_ is not None and get is not None:
                    set_.argtypes, set_.restype, get.restype = [ctypes.c_int], None, ctypes.c_int
                    _blas_api = (get, set_)
                    return _blas_api
    return None


def encoder_threads() -> int:
    try:
        return max(0, int(os.environ.get("COGNICORE_MINILM_THREADS", THREADS)))
    except ValueError:
        return THREADS


# Padded tokens per encoder call. Two full-length texts (512) instead of eight (2,048) held
# 35 MB less at the peak and ran 200 long chat turns no slower (28.9 s against 33.2 s).
BATCH_ROWS = 512


@contextmanager
def blas_threads(count: int):
    """Run the block with OpenBLAS limited to *count* threads (0: unchanged), then restore it.
    Calls from several threads at once share the limit the first one set; the last one out
    puts back what was there before."""
    global _blas_users, _blas_before, _blas_changed
    api = _openblas() if count > 0 else None
    if api is None:
        yield
        return
    get, set_ = api
    with _blas_lock:
        if _blas_users == 0:
            _blas_before = get()
            _blas_changed = _blas_before > count
            if _blas_changed:
                set_(count)
        _blas_users += 1
    try:
        yield
    finally:
        with _blas_lock:
            _blas_users -= 1
            if _blas_users == 0 and _blas_changed:
                set_(_blas_before)
                _blas_changed = False


# --------------------------------------------------------------------------- encoder


def _gelu(h: np.ndarray) -> np.ndarray:
    """Exact (erf) GELU, in place. erf by Abramowitz-Stegun 7.1.26 (error under 1.5e-7), as numpy
    has none; |x| is capped at 4 (erf(4) = 1 - 1.5e-8) so exp never underflows to slow denormals.
    Every step writes into one of three buffers: a short question spends its time in per-call
    overhead, not arithmetic, so the fewer arrays made the faster."""
    f32 = np.float32
    a = np.abs(h)
    x = a * f32(0.7071067811865476)
    np.minimum(x, _filled(4.0, x.shape), out=x)
    t = x * f32(0.3275911)
    t += f32(1.0)
    np.reciprocal(t, out=t)
    poly = t * f32(1.061405429)  # Horner, innermost first
    for c in (-1.453152027, 1.421413741, -0.284496736, 0.254829592):
        poly += f32(c)
        poly *= t
    np.square(x, out=x)
    np.negative(x, out=x)
    np.exp(x, out=x)
    poly *= x  # 1 - erf(|h| / sqrt 2)
    # gelu(h) = h/2 * (1 + erf(h / sqrt 2)), with erf odd: (h + |h| * (1 - poly)) / 2
    a *= poly
    h += np.abs(h, out=x)
    h -= a
    h *= f32(0.5)
    return h


_constants: dict[float, np.ndarray] = {}


def _filled(value: float, shape: tuple) -> np.ndarray:
    """A read-only float32 array of ``value``: np.minimum against an array is 4x faster than
    against a scalar, which numpy 2 takes a slow path for."""
    size = int(np.prod(shape))
    flat = _constants.get(value)
    if flat is None or flat.size < size:
        flat = np.full(size, value, dtype=np.float32)  # at most one feed-forward step: 786 KB
        flat.flags.writeable = False
        _constants[value] = flat  # replaced whole, so a thread reading the old one is unaffected
    return flat[:size].reshape(shape)


def _layer_norm(x: np.ndarray, weight: np.ndarray, bias: np.ndarray, eps: float = 1e-12) -> np.ndarray:
    """Layer norm over axis 0 of features x tokens, in place; weight and bias are columns.

    Column means are a row of 1/n times x: one BLAS call, 5x faster than x.mean(axis=0) on the
    few columns of a question."""
    average = _filled(1.0 / len(x), (1, len(x)))
    x -= average @ x
    var = average @ np.square(x)
    var += np.float32(eps)
    np.sqrt(var, out=var)
    x /= var
    x *= weight
    x += bias
    return x


ROWS = 128  # feed-forward tokens per step: 1536 x 128 floats (768 KB) stays in cache


LAYER_PARTS = ("qkv_w", "qkv_b", "o_w", "o_b", "ln1_w", "ln1_b", "i_w", "i_b", "f_w", "f_b", "ln2_w", "ln2_b")


def prepare(weights: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """The float32 arrays the encoder computes with, from read_onnx_weights' tensors.

    Matrices become output rows x input (query, key and value stacked into one), biases and
    norm scales become columns. Converted tensor by tensor, so a load never holds two float32
    copies of the model.
    """
    def vector(name: str) -> np.ndarray:
        return np.ascontiguousarray(weights[name], dtype=np.float32)

    def column(*names: str) -> np.ndarray:  # one value per feature row
        return np.concatenate([vector(n) for n in names])[:, None]

    def rows(*names: str) -> np.ndarray:  # (input, output) matrices as output rows, stacked
        return np.concatenate([np.asarray(weights[n]).T.astype(np.float32) for n in names])

    arrays = {
        "position": vector("embeddings.position_embeddings.weight"),
        "token_type": vector("embeddings.token_type_embeddings.weight")[0],
        "emb_norm_w": column("embeddings.LayerNorm.weight"),
        "emb_norm_b": column("embeddings.LayerNorm.bias"),
    }
    n = 0
    while f"encoder.layer.{n}.attention.self.query.weight" in weights:
        p = f"encoder.layer.{n}."
        qkv = [p + f"attention.self.{k}" for k in ("query", "key", "value")]
        parts = (
            rows(*(k + ".weight" for k in qkv)), column(*(k + ".bias" for k in qkv)),
            rows(p + "attention.output.dense.weight"), column(p + "attention.output.dense.bias"),
            column(p + "attention.output.LayerNorm.weight"), column(p + "attention.output.LayerNorm.bias"),
            rows(p + "intermediate.dense.weight"), column(p + "intermediate.dense.bias"),
            rows(p + "output.dense.weight"), column(p + "output.dense.bias"),
            column(p + "output.LayerNorm.weight"), column(p + "output.LayerNorm.bias"),
        )
        arrays.update((f"layer{n}.{name}", array) for name, array in zip(LAYER_PARTS, parts))
        n += 1
    return arrays


# The prepared arrays are written once to a file beside the model and memory-mapped from then on.
# Mapped, the 42 MB are file pages instead of private memory: the system can drop them under
# pressure without writing them out, processes running the model share one copy, and loading
# again after the model was released when idle is a map instead of a conversion. Bump the
# version when prepare's layout changes.
PREPARED_VERSION = 1


def prepared_path(model: Path) -> Path:
    model = Path(model)
    return model.with_name(f"{model.stem}.encoder-f32-v{PREPARED_VERSION}.bin")


def _source_key(model: Path) -> list[int]:
    st = os.stat(model)
    return [st.st_size, st.st_mtime_ns]


def _data_start(header_size: int) -> int:
    return -(-(8 + header_size) // 64) * 64  # float32 data aligned to 64 bytes


def write_prepared(model: Path, arrays: dict[str, np.ndarray]) -> bool:
    """Write the arrays beside the model (8-byte header size, JSON header, float32 data);
    False if that is not possible, as in a read-only folder."""
    target = prepared_path(model)
    layout, offset = [], 0
    for name, array in arrays.items():
        layout.append([name, list(array.shape), offset])
        offset += array.size
    header = json.dumps({"source": _source_key(model), "arrays": layout}).encode()
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
        with os.fdopen(fd, "wb") as fh:
            fh.write(len(header).to_bytes(8, "little"))
            fh.write(header)
            fh.write(bytes(_data_start(len(header)) - 8 - len(header)))
            for array in arrays.values():
                fh.write(np.ascontiguousarray(array, dtype=np.float32).tobytes())
        os.replace(tmp, target)  # whole or not at all; fails on Windows while another process maps it
        return True
    except OSError:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        return False


def read_prepared(model: Path) -> dict[str, np.ndarray] | None:
    """The arrays written for this model file, mapped read-only; None when missing or stale."""
    target = prepared_path(model)
    try:
        with open(target, "rb") as fh:
            size = int.from_bytes(fh.read(8), "little")
            if not 0 < size < 1 << 20:
                return None
            header = json.loads(fh.read(size))
        if header.get("source") != _source_key(model):
            return None
        layout = [(name, tuple(shape), int(offset)) for name, shape, offset in header["arrays"]]
        total = sum(int(np.prod(shape)) for _, shape, _ in layout)
        data = np.memmap(target, dtype=np.float32, mode="r", offset=_data_start(size), shape=(total,))
        return {name: data[offset:offset + int(np.prod(shape))].reshape(shape) for name, shape, offset in layout}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load_encoder(model: Path, heads: int = 12) -> Encoder:
    """The encoder for an ONNX model file, its arrays mapped from the prepared file (written first
    if needed). Where it cannot be written, they are held in memory as before."""
    arrays = read_prepared(model)
    if arrays is not None:
        return Encoder(read_onnx_weights(model, only=frozenset((WORD_TABLE,))), heads, arrays)
    weights = read_onnx_weights(model)
    arrays = prepare(weights)
    if write_prepared(model, arrays):
        arrays = read_prepared(model) or arrays
    return Encoder(weights, heads, arrays)


class Encoder:
    """BERT encoder with mean pooling, computed in float32.

    Activations are kept as features x tokens and each weight as output rows x input, so every
    projection is ``weight @ x``: the same arithmetic as ``x @ weight``, which OpenBLAS runs 28%
    faster on a batch.
    """

    def __init__(self, weights: dict[str, np.ndarray], heads: int = 12,
                 arrays: dict[str, np.ndarray] | None = None):
        # The word table stays float16 and, from read_onnx_weights, in the model file: rows are
        # looked up, so only those used take memory. *arrays* is prepare(weights), possibly mapped.
        self.word = weights[WORD_TABLE]
        arrays = prepare(weights) if arrays is None else arrays
        self.position = arrays["position"]
        self.token_type = arrays["token_type"]
        self.emb_norm = (arrays["emb_norm_w"], arrays["emb_norm_b"])
        self.heads = heads
        self.layers = []
        while f"layer{len(self.layers)}.qkv_w" in arrays:
            n = len(self.layers)
            self.layers.append(tuple(arrays[f"layer{n}.{part}"] for part in LAYER_PARTS))
        if not self.layers:
            raise ValueError("no encoder layers found in the model file")
        self.dimension = self.position.shape[1]

    def __call__(self, ids: np.ndarray, mask: np.ndarray) -> np.ndarray:
        """Unit-length mean-pooled embeddings for a padded batch (ids and mask: batch x seq).

        Attention runs one text at a time and the feed-forward step on ROWS tokens at a time,
        so the elementwise steps work on arrays that stay in the CPU cache.
        """
        f32 = np.float32
        batch, seq = ids.shape
        tokens = batch * seq
        dim, heads = self.dimension, self.heads
        head_dim = dim // heads
        x = self.word[ids].astype(f32)
        x += self.position[:seq]
        x += self.token_type
        x = _layer_norm(np.ascontiguousarray(x.reshape(tokens, dim).T), *self.emb_norm)
        bias = (mask == 0).astype(f32) * f32(-1e4)
        scale = f32(1.0 / np.sqrt(head_dim))
        context = np.empty_like(x)
        for qkv_w, qkv_b, o_w, o_b, ln1_w, ln1_b, i_w, i_b, f_w, f_b, ln2_w, ln2_b in self.layers:
            qkv = qkv_w @ x
            qkv += qkv_b
            for b in range(batch):
                cols = slice(b * seq, (b + 1) * seq)
                q = qkv[:dim, cols].reshape(heads, head_dim, seq)
                k = qkv[dim:2 * dim, cols].reshape(heads, head_dim, seq)
                v = qkv[2 * dim:, cols].reshape(heads, head_dim, seq)
                scores = q.transpose(0, 2, 1) @ k  # heads x query x key
                scores *= scale
                scores += bias[b]
                scores -= scores.max(axis=-1, keepdims=True)
                np.maximum(scores, f32(-80.0), out=scores)  # exp(-80) is 0 here and stays a normal float
                np.exp(scores, out=scores)
                scores /= scores.sum(axis=-1, keepdims=True)
                context[:, cols] = (v @ scores.transpose(0, 2, 1)).reshape(dim, seq)
            y = o_w @ context
            y += o_b
            y += x
            x = _layer_norm(y, ln1_w, ln1_b)
            out = np.empty_like(x) if tokens > ROWS else None
            for start in range(0, tokens, ROWS):
                part = i_w @ x[:, start:start + ROWS]
                part += i_b
                if out is None:  # a question: one step, no copy
                    out = f_w @ _gelu(part)
                else:
                    out[:, start:start + ROWS] = f_w @ _gelu(part)
            out += f_b
            out += x
            x = _layer_norm(out, ln2_w, ln2_b)
        m = mask.astype(f32)
        pooled = (x.reshape(dim, batch, seq) * m).sum(axis=2).T  # batch x dim
        pooled /= np.maximum(m.sum(axis=1), f32(1.0))[:, None]
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        return np.ascontiguousarray(pooled / np.where(norms > 0, norms, 1.0))
