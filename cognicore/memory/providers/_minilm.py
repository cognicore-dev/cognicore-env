"""MiniLM (BERT) sentence embeddings in numpy alone: no ONNX Runtime, tokenizers or PyTorch.

Reads the weights from the same pinned ONNX file the provider downloads, and tokenizes
with a WordPiece tokenizer written to match the ``tokenizers`` library's BERT pipeline
(normalizer, pre-tokenizer, WordPiece, [CLS] ... [SEP]). numpy is already a dependency,
so hybrid search adds nothing to the install.
"""

from __future__ import annotations

import json
import re
import unicodedata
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

    def encode(self, text: str) -> list[int]:
        """Token ids with [CLS] and [SEP], truncated to max_tokens."""
        budget = self.max_tokens - 2
        ids: list[int] = []
        for special, segment in self._segments(text):
            if special:
                ids.append(self.vocab[segment])
            else:
                for word in self._words(self._normalize(segment)):
                    ids.extend(self._pieces(word))
                    if len(ids) >= budget:
                        break
            if len(ids) >= budget:
                break
        return [self.cls, *ids[:budget], self.sep]


# --------------------------------------------------------------------------- weights


def _varint(buf: memoryview, i: int):
    result = shift = 0
    while True:
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return result, i


def _fields(buf: memoryview):
    """(field number, value) for each field of a protobuf message."""
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 2:
            size, i = _varint(buf, i)
            value, i = buf[i:i + size], i + size
        elif wire == 1:
            value, i = buf[i:i + 8], i + 8
        elif wire == 5:
            value, i = buf[i:i + 4], i + 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        yield number, value


_DTYPES = {1: np.float32, 10: np.float16, 7: np.int64}


def read_onnx_weights(path: Path) -> dict[str, np.ndarray]:
    """BERT weights from an ONNX export, keyed by their PyTorch names.

    Matrices exported under generated names ("onnx::MatMul_787") are named after the
    MatMul node that uses them ("/encoder/layer.0/attention/self/query/MatMul" ->
    "encoder.layer.0.attention.self.query.weight"), stored as (in, out).
    """
    data = memoryview(Path(path).read_bytes())
    graph = next(value for number, value in _fields(data) if number == 7)
    tensors: dict[str, np.ndarray] = {}
    matmuls: dict[str, str] = {}
    for number, value in _fields(graph):
        if number == 5:  # initializer (TensorProto)
            dims, dtype, name, raw = [], None, None, None
            for field, item in _fields(value):
                if field == 1:
                    if isinstance(item, int):
                        dims.append(item)
                    else:  # packed
                        j = 0
                        while j < len(item):
                            dim, j = _varint(item, j)
                            dims.append(dim)
                elif field == 2:
                    dtype = item
                elif field == 8:
                    name = bytes(item).decode()
                elif field == 9:
                    raw = item
            if name and raw is not None and dtype in _DTYPES:
                tensors[name] = np.frombuffer(raw, dtype=_DTYPES[dtype]).reshape(dims)
        elif number == 1:  # node
            inputs, node_name, op = [], "", ""
            for field, item in _fields(value):
                if field == 1:
                    inputs.append(bytes(item).decode())
                elif field == 3:
                    node_name = bytes(item).decode()
                elif field == 4:
                    op = bytes(item).decode()
            if op == "MatMul" and node_name.startswith("/encoder/") and len(inputs) == 2:
                matmuls[inputs[1]] = node_name[1:].rsplit("/", 1)[0].replace("/", ".") + ".weight"
    for source, name in matmuls.items():
        if source in tensors:
            tensors[name] = tensors.pop(source)
    return tensors


# --------------------------------------------------------------------------- encoder


def _gelu(h: np.ndarray) -> np.ndarray:
    """Exact (erf) GELU, in place. erf by Abramowitz-Stegun 7.1.26 (error under 1.5e-7), as numpy
    has none; |x| is capped at 4 (erf(4) = 1 - 1.5e-8) so exp never underflows to slow denormals."""
    x = np.abs(h) * np.float32(0.7071067811865476)
    np.minimum(x, np.float32(4.0), out=x)
    t = np.float32(1.0) / (np.float32(1.0) + np.float32(0.3275911) * x)
    poly = t * (np.float32(0.254829592) + t * (np.float32(-0.284496736) + t * (
        np.float32(1.421413741) + t * (np.float32(-1.453152027) + t * np.float32(1.061405429)))))
    np.square(x, out=x)
    np.negative(x, out=x)
    np.exp(x, out=x)
    erf_abs = np.float32(1.0) - poly * x  # erf(|h| / sqrt 2)
    # gelu(h) = h/2 * (1 + erf(h / sqrt 2)), with erf odd: (h + |h| * erf_abs) / 2
    h += np.abs(h) * erf_abs
    h *= np.float32(0.5)
    return h


def _layer_norm(x: np.ndarray, weight: np.ndarray, bias: np.ndarray, eps: float = 1e-12) -> np.ndarray:
    mean = x.mean(axis=-1, keepdims=True)
    centered = x - mean
    var = (centered * centered).mean(axis=-1, keepdims=True)
    return centered / np.sqrt(var + eps) * weight + bias


ROWS = 128  # feed-forward rows per step: 128 x 1536 floats (768 KB) stays in cache


class Encoder:
    """BERT encoder with mean pooling, computed in float32."""

    def __init__(self, weights: dict[str, np.ndarray], heads: int = 12):
        # The word table stays float16 (rows are looked up, 23 MB); the rest is float32.
        self.word = np.array(weights["embeddings.word_embeddings.weight"])  # a copy, so the file buffer is freed
        f32 = {k: np.ascontiguousarray(v, dtype=np.float32) for k, v in weights.items()
               if k != "embeddings.word_embeddings.weight" and v.dtype != np.int64}
        self.position = f32["embeddings.position_embeddings.weight"]
        self.token_type = f32["embeddings.token_type_embeddings.weight"][0]
        self.emb_norm = (f32["embeddings.LayerNorm.weight"], f32["embeddings.LayerNorm.bias"])
        self.heads = heads
        self.layers = []
        n = 0
        while f"encoder.layer.{n}.attention.self.query.weight" in f32:
            p = f"encoder.layer.{n}."
            qkv_w = np.concatenate([f32[p + f"attention.self.{k}.weight"] for k in ("query", "key", "value")], axis=1)
            qkv_b = np.concatenate([f32[p + f"attention.self.{k}.bias"] for k in ("query", "key", "value")])
            self.layers.append((
                qkv_w, qkv_b,
                f32[p + "attention.output.dense.weight"], f32[p + "attention.output.dense.bias"],
                f32[p + "attention.output.LayerNorm.weight"], f32[p + "attention.output.LayerNorm.bias"],
                f32[p + "intermediate.dense.weight"], f32[p + "intermediate.dense.bias"],
                f32[p + "output.dense.weight"], f32[p + "output.dense.bias"],
                f32[p + "output.LayerNorm.weight"], f32[p + "output.LayerNorm.bias"],
            ))
            n += 1
        if not self.layers:
            raise ValueError("no encoder layers found in the model file")
        self.dimension = self.position.shape[1]

    def __call__(self, ids: np.ndarray, mask: np.ndarray) -> np.ndarray:
        """Unit-length mean-pooled embeddings for a padded batch (ids and mask: batch x seq).

        Attention runs one text at a time and the feed-forward step on ROWS rows at a time,
        so the elementwise steps work on arrays that stay in the CPU cache.
        """
        batch, seq = ids.shape
        dim, heads = self.dimension, self.heads
        head_dim = dim // heads
        x = self.word[ids].astype(np.float32) + self.position[:seq] + self.token_type
        x = _layer_norm(x, *self.emb_norm).reshape(batch * seq, dim)
        bias = (mask == 0).astype(np.float32) * np.float32(-1e4)
        scale = np.float32(1.0 / np.sqrt(head_dim))
        context = np.empty_like(x)
        for qkv_w, qkv_b, o_w, o_b, ln1_w, ln1_b, i_w, i_b, f_w, f_b, ln2_w, ln2_b in self.layers:
            qkv = (x @ qkv_w + qkv_b).reshape(batch, seq, 3, heads, head_dim)
            for b in range(batch):
                q = qkv[b, :, 0].transpose(1, 0, 2)
                k = qkv[b, :, 1].transpose(1, 2, 0)
                v = qkv[b, :, 2].transpose(1, 0, 2)
                scores = q @ k
                scores *= scale
                scores += bias[b]
                scores -= scores.max(axis=-1, keepdims=True)
                np.maximum(scores, np.float32(-80.0), out=scores)  # exp(-80) is 0 here and stays a normal float
                np.exp(scores, out=scores)
                scores /= scores.sum(axis=-1, keepdims=True)
                context[b * seq:(b + 1) * seq] = (scores @ v).transpose(1, 0, 2).reshape(seq, dim)
            x = _layer_norm(x + context @ o_w + o_b, ln1_w, ln1_b)
            out = np.empty_like(x)
            for start in range(0, len(x), ROWS):
                part = x[start:start + ROWS]
                out[start:start + ROWS] = _gelu(part @ i_w + i_b) @ f_w
            out += f_b
            out += x
            x = _layer_norm(out, ln2_w, ln2_b)
        x = x.reshape(batch, seq, dim)
        m = mask[..., None].astype(np.float32)
        pooled = (x * m).sum(axis=1) / np.maximum(m.sum(axis=1), 1.0)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        return pooled / np.where(norms > 0, norms, 1.0)
