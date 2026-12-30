"""Choosing the embedding provider: light models on by default, never a download or a failure on the search path."""

import os

import pytest

from cognicore.memory import providers


class Fake:
    dimension = 3
    model_name = "fake"

    def __init__(self, name):
        self.name = name


@pytest.fixture
def env(monkeypatch):
    for var in ("COGNICORE_EMBEDDINGS", "COGNICORE_USE_SEMANTIC", "HF_HUB_DISABLE_IMPLICIT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def _loader(behaviour, calls=None):
    def load(name, download=False):
        if calls is not None:
            calls.append((name, download))
        outcome = behaviour.get(name, ImportError)
        if isinstance(outcome, type) and issubclass(outcome, BaseException):
            raise outcome(f"{name} unavailable")
        return Fake(name)
    return load


def test_off_switches(env):
    env.setenv("COGNICORE_EMBEDDINGS", "off")
    assert providers.default_provider() is None
    env.setenv("COGNICORE_EMBEDDINGS", "auto")
    env.setenv("COGNICORE_USE_SEMANTIC", "0")  # the older switch still works
    assert providers.default_provider() is None


def test_auto_prefers_an_installed_sentence_transformers_then_the_light_models(env):
    env.setattr(providers, "load", _loader({"sentence-transformers": "ok", "onnx": "ok"}))
    assert providers.default_provider().name == "sentence-transformers"
    env.setattr(providers, "load", _loader({"onnx": "ok", "model2vec": "ok"}))
    assert providers.default_provider().name == "onnx"
    env.setattr(providers, "load", _loader({"model2vec": "ok"}))
    assert providers.default_provider().name == "model2vec"


def test_a_missing_model_or_broken_install_means_keyword_search_not_an_error(env):
    calls = []
    env.setattr(providers, "load", _loader({"onnx": providers.ModelMissing, "model2vec": RuntimeError}, calls))
    assert providers.default_provider() is None
    assert all(download is False for _, download in calls)  # the search path never downloads
    assert providers.missing_model() == "onnx"


def test_missing_model_is_none_when_an_earlier_provider_works(env):
    env.setattr(providers, "load", _loader({"sentence-transformers": "ok", "onnx": providers.ModelMissing}))
    assert providers.missing_model() is None


def test_download_fetches_the_missing_model(env):
    calls = []
    behaviour = {"onnx": providers.ModelMissing}
    load = _loader(behaviour, calls)

    def load_or_download(name, download=False):
        if download:
            calls.append((name, True))
            return Fake(name)
        return load(name)

    env.setattr(providers, "load", load_or_download)
    assert providers.download().name == "onnx"
    assert ("onnx", True) in calls


def test_an_explicit_choice_is_the_only_candidate(env):
    env.setenv("COGNICORE_EMBEDDINGS", "model2vec")
    env.setattr(providers, "load", _loader({"onnx": "ok"}))
    assert providers.default_provider() is None
    env.setenv("COGNICORE_EMBEDDINGS", "nonsense")  # unknown values fall back to auto
    assert providers.default_provider().name == "onnx"


def test_public_downloads_sends_no_stored_token_and_restores_the_setting(env):
    with providers.public_downloads():
        assert os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] == "1"
    assert "HF_HUB_DISABLE_IMPLICIT_TOKEN" not in os.environ
    env.setenv("HF_HUB_DISABLE_IMPLICIT_TOKEN", "0")
    with providers.public_downloads():
        pass
    assert os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] == "0"


def test_models_command(env, capsys):
    env.setenv("COGNICORE_EMBEDDINGS", "off")
    assert providers.main(["status"]) == 0
    assert "keyword search only" in capsys.readouterr().out
    env.setenv("COGNICORE_EMBEDDINGS", "auto")
    env.setattr(providers, "load", _loader({"onnx": providers.ModelMissing}))
    providers.main([])
    assert "cognicore models download" in capsys.readouterr().out
    assert providers.main(["bogus"]) == 2


def test_the_server_never_downloads_during_tests(env):
    pytest.importorskip("fastapi")
    from cognicore.connectors import remote

    env.setattr(providers, "missing_model", lambda: pytest.fail("must not look for a download under pytest"))
    remote._download_model_in_background(providers)


@pytest.mark.parametrize("name", ["onnx", "model2vec"])
def test_real_light_models_when_installed_and_downloaded(name):
    if name == "model2vec":
        pytest.importorskip("model2vec_rs")  # MiniLM ("onnx") needs only numpy
    try:
        provider = providers.load(name)
    except providers.ModelMissing:
        pytest.skip(f"{name} model not downloaded on this machine")
    a, b, c = provider.embed_batch(["billing retries failed charges", "payment retry policy", "the cat sat"])
    dot = lambda x, y: sum(p * q for p, q in zip(x, y))
    assert len(a) == provider.dimension and dot(a, b) > dot(a, c)


# MiniLM without ONNX Runtime: numpy engine, loaded on first use and released when idle.


class _FakeEngine:
    loads = 0

    def __init__(self, folder):
        type(self).loads += 1

    def __call__(self, texts):
        import numpy as np

        return np.ones((len(texts), 384), dtype=np.float32) / np.sqrt(384)


def _minilm(monkeypatch, idle="0"):
    from cognicore.memory.providers import onnx

    _FakeEngine.loads = 0
    monkeypatch.setenv("COGNICORE_MODEL_IDLE_SECONDS", idle)
    monkeypatch.setattr(onnx, "_present", lambda folder: True)
    monkeypatch.setattr(onnx, "_engine_class", lambda: _FakeEngine)
    return onnx.OnnxMiniLMProvider()


def test_minilm_loads_its_weights_on_first_use_not_at_startup(monkeypatch):
    provider = _minilm(monkeypatch)
    assert provider.dimension == 384 and not provider.loaded and _FakeEngine.loads == 0
    provider.embed("hello")
    provider.embed_batch(["a", "", "bc"])
    assert provider.loaded and _FakeEngine.loads == 1


def test_minilm_batch_keeps_input_order_and_empty_texts_are_zero(monkeypatch):
    vecs = _minilm(monkeypatch).embed_batch(["long text here", "", "x"] * 4)
    assert len(vecs) == 12 and vecs[1] == [0.0] * 384 and vecs[0] == vecs[2] != vecs[1]


def test_minilm_is_released_when_idle_and_loaded_again_on_demand(monkeypatch):
    import time

    provider = _minilm(monkeypatch, idle="0.05")
    provider.embed("hello")
    deadline = time.monotonic() + 5
    while provider.loaded and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not provider.loaded
    provider.embed("again")
    assert provider.loaded and _FakeEngine.loads == 2


def test_minilm_engine_prefers_onnxruntime_only_when_installed(monkeypatch):
    import builtins

    from cognicore.memory.providers import onnx

    real_import = builtins.__import__

    def no_ort(name, *args, **kwargs):
        if name in ("onnxruntime", "tokenizers"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_ort)
    monkeypatch.delenv("COGNICORE_MINILM_ENGINE", raising=False)
    assert onnx._engine_class() is onnx._NumpyEngine
    monkeypatch.setenv("COGNICORE_MINILM_ENGINE", "onnxruntime")
    with pytest.raises(ImportError):
        onnx._engine_class()


def _downloaded_minilm():
    from cognicore.memory.providers import onnx

    if not onnx._present(onnx.model_dir()):
        pytest.skip("MiniLM model not downloaded on this machine")
    return onnx


TOKENIZER_SAMPLES = [
    "How should credentials and API keys be handled?",
    "billing retries failed charges three times; see ENG-4127 (v1.26.4) at auth/config.py:42",
    "Café naïve résumé, Ελληνικά ΣΑΣ, İstanbul, straße, 東京タワー, 한국어, मोक्ष (moksha)",
    "emoji \U0001f600 1\ufe0f\u20e3 keycap, zero\u200bwidth, odd\ufffe char, tab\tand\r\nnewlines",
    "literal [SEP] and [MASK] tokens, ﬁ ligature, ½ fraction, “quotes” — dashes…",
    "x" * 120 + " " + "word " * 300,
    "form\x0cfeed next\x85line é ́accent 中文 [SEP]x a b " * 40,
]


@pytest.mark.parametrize("chunk", [None, 1, 7])
def test_numpy_tokenizer_matches_the_tokenizers_library(monkeypatch, chunk):
    """Also with text normalized a few characters at a time (chunk), as long text is."""
    tokenizers = pytest.importorskip("tokenizers")
    onnx = _downloaded_minilm()
    from cognicore.memory.providers import _minilm

    if chunk:
        monkeypatch.setattr(_minilm, "CHUNK_CHARS", chunk)
    path = onnx.model_dir() / "tokenizer.json"
    ref = tokenizers.Tokenizer.from_file(str(path))
    ref.no_padding()
    ref.enable_truncation(onnx.MAX_TOKENS)
    ours = _minilm.WordPiece(path, onnx.MAX_TOKENS)
    for text in TOKENIZER_SAMPLES:
        assert ours.encode(text) == ref.encode(text).ids, text


def test_numpy_engine_keeps_the_word_table_in_the_model_file():
    import numpy as np

    onnx = _downloaded_minilm()
    from cognicore.memory.providers import _minilm

    weights = _minilm.read_onnx_weights(onnx.model_dir() / "model_fp16.onnx")
    assert isinstance(weights[_minilm.WORD_TABLE], np.memmap)
    assert weights[_minilm.WORD_TABLE].shape == (30522, 384)
    assert not any(isinstance(v, np.memmap) for k, v in weights.items() if k != _minilm.WORD_TABLE)


def test_prepared_weights_are_mapped_back_and_ignored_once_stale_or_damaged(tmp_path):
    import gc

    import numpy as np

    from cognicore.memory.providers import _minilm

    model = tmp_path / "model.onnx"
    model.write_bytes(b"model v1")
    rng = np.random.default_rng(0)
    arrays = {"m": rng.standard_normal((3, 4)).astype(np.float32), "col": rng.standard_normal(5).astype(np.float32)[:, None]}
    assert _minilm.write_prepared(model, arrays)
    got = _minilm.read_prepared(model)
    assert list(got) == list(arrays)
    for name, array in arrays.items():
        assert isinstance(got[name], np.memmap) and got[name].shape == array.shape
        assert np.array_equal(got[name], array)
    del got, name
    gc.collect()  # unmapped, so the file can be changed on Windows

    model.write_bytes(b"model v2, another size")  # the model changed: the arrays are stale
    assert _minilm.read_prepared(model) is None
    assert _minilm.write_prepared(model, arrays)
    path = _minilm.prepared_path(model)
    path.write_bytes(path.read_bytes()[:-8])  # cut short
    assert _minilm.read_prepared(model) is None
    path.write_bytes(b"\xff" * 64)
    assert _minilm.read_prepared(model) is None


def test_prepared_weights_not_written_where_the_folder_is_read_only(tmp_path, monkeypatch):
    import tempfile

    import numpy as np

    from cognicore.memory.providers import _minilm

    model = tmp_path / "model.onnx"
    model.write_bytes(b"model")

    def refuse(*args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(tempfile, "mkstemp", refuse)
    assert not _minilm.write_prepared(model, {"m": np.ones((2, 2), np.float32)})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["model.onnx"]


def test_numpy_engine_maps_its_weights_and_gives_the_same_vectors(tmp_path, monkeypatch):
    import gc
    import shutil

    import numpy as np

    onnx = _downloaded_minilm()
    from cognicore.memory.providers import _minilm

    model = tmp_path / "model_fp16.onnx"
    shutil.copy2(onnx.model_dir() / "model_fp16.onnx", model)
    ids = np.array([[101, 7592, 2088, 2003, 1037, 3231, 102, 0], [101, 2054, 2106, 2057, 5630, 102, 0, 0]])
    mask = (ids != 0).astype(np.int64)
    in_memory = _minilm.Encoder(_minilm.read_onnx_weights(model))(ids, mask)

    first = _minilm.load_encoder(model)  # writes the prepared file, then maps it
    assert _minilm.prepared_path(model).is_file()
    again = _minilm.load_encoder(model)  # maps it without reading the weights again
    for encoder in (first, again):
        assert all(isinstance(array, np.memmap) for layer in encoder.layers for array in layer)
        assert np.array_equal(encoder(ids, mask), in_memory)
    del first, again, encoder
    gc.collect()

    monkeypatch.setattr(_minilm, "write_prepared", lambda *a: False)
    _minilm.prepared_path(model).unlink()
    held = _minilm.load_encoder(model)  # cannot write: held in memory, same vectors
    assert not any(isinstance(array, np.memmap) for layer in held.layers for array in layer)
    assert np.array_equal(held(ids, mask), in_memory)


def test_blas_threads_are_lowered_for_the_call_and_restored(monkeypatch):
    import threading

    from cognicore.memory.providers import _minilm

    state = {"n": 12}
    monkeypatch.setattr(_minilm, "_blas_api", (lambda: state["n"], lambda n: state.update(n=n)))
    with _minilm.blas_threads(2):
        assert state["n"] == 2
        with _minilm.blas_threads(2):  # a second caller, as from another thread
            assert state["n"] == 2
        assert state["n"] == 2  # still lowered while the first runs
    assert state["n"] == 12
    with _minilm.blas_threads(0):  # 0 leaves it alone
        assert state["n"] == 12
    seen = []
    barrier = threading.Barrier(4)

    def call():
        with _minilm.blas_threads(2):
            barrier.wait()
            seen.append(state["n"])

    workers = [threading.Thread(target=call) for _ in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert seen == [2] * 4 and state["n"] == 12


def test_blas_threads_does_nothing_without_openblas(monkeypatch):
    from cognicore.memory.providers import _minilm

    monkeypatch.setattr(_minilm, "_blas_api", None)
    with _minilm.blas_threads(2):
        pass


def test_blas_threads_restored_when_callers_ask_for_different_counts(monkeypatch):
    from cognicore.memory.providers import _minilm

    state = {"n": 3}
    monkeypatch.setattr(_minilm, "_blas_api", (lambda: state["n"], lambda n: state.update(n=n)))
    with _minilm.blas_threads(2):  # a batch lowers 3 to 2
        assert state["n"] == 2
        with _minilm.blas_threads(4):  # a question arrives meanwhile and leaves last
            assert state["n"] == 2
    assert state["n"] == 3


def test_minilm_reuses_the_vector_of_a_repeated_text(monkeypatch):
    from cognicore.memory.providers import onnx

    provider = _minilm(monkeypatch)
    calls = []
    real = provider._encode
    monkeypatch.setattr(provider, "_encode", lambda texts: calls.append(texts) or real(texts))
    first = provider.embed("payment retry policy")
    assert provider.embed("payment retry policy") == first and len(calls) == 1
    provider.release()  # the weights go; the 1.5 KB vector stays, so no model is needed
    assert provider.embed("payment retry policy") == first and len(calls) == 1
    assert not provider.loaded
    for i in range(onnx.RECENT + 5):
        provider.embed(f"text {i}")
    assert len(provider._recent) == onnx.RECENT


def test_minilm_question_does_not_wait_for_a_running_batch(monkeypatch):
    import threading
    import time

    import numpy as np

    started, finish = threading.Event(), threading.Event()

    class SlowBatches(_FakeEngine):
        def __call__(self, texts):
            if len(texts) > 1:
                started.set()
                finish.wait(5)
            return np.ones((len(texts), 384), dtype=np.float32) / np.sqrt(384)

    from cognicore.memory.providers import onnx

    monkeypatch.setenv("COGNICORE_MODEL_IDLE_SECONDS", "0")
    monkeypatch.setattr(onnx, "_present", lambda folder: True)
    monkeypatch.setattr(onnx, "_engine_class", lambda: SlowBatches)
    provider = onnx.OnnxMiniLMProvider()
    worker = threading.Thread(target=provider.embed_batch, args=(["a long note", "another note"],))
    worker.start()
    assert started.wait(5)
    t = time.monotonic()
    provider.embed("a question")
    waited = time.monotonic() - t
    finish.set()
    worker.join()
    assert waited < 1.0


def test_numpy_engine_splits_batches_without_changing_vectors(monkeypatch):
    import numpy as np

    onnx = _downloaded_minilm()
    from cognicore.memory.providers import _minilm

    texts = TOKENIZER_SAMPLES + ["payment retry policy", "the cat sat on the mat"]
    engine = onnx._NumpyEngine(onnx.model_dir())
    whole = np.array(engine(texts))
    monkeypatch.setattr(_minilm, "BATCH_ROWS", 1)  # one text per encoder call
    split = np.array(engine(texts))
    assert split.shape == whole.shape and (split * whole).sum(axis=1).min() > 0.99999


def test_numpy_engine_gives_the_same_vectors_as_onnxruntime(monkeypatch):
    pytest.importorskip("onnxruntime")
    pytest.importorskip("tokenizers")
    import numpy as np

    onnx = _downloaded_minilm()
    texts = TOKENIZER_SAMPLES + ["payment retry policy", "the cat sat on the mat"]
    numpy_vecs = np.array(onnx._NumpyEngine(onnx.model_dir())(texts))
    ort_vecs = np.array(onnx._OrtEngine(onnx.model_dir())(texts))
    assert (numpy_vecs * ort_vecs).sum(axis=1).min() > 0.9999
