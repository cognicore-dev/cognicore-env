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
]


def test_numpy_tokenizer_matches_the_tokenizers_library():
    tokenizers = pytest.importorskip("tokenizers")
    onnx = _downloaded_minilm()
    from cognicore.memory.providers._minilm import WordPiece

    path = onnx.model_dir() / "tokenizer.json"
    ref = tokenizers.Tokenizer.from_file(str(path))
    ref.no_padding()
    ref.enable_truncation(onnx.MAX_TOKENS)
    ours = WordPiece(path, onnx.MAX_TOKENS)
    for text in TOKENIZER_SAMPLES:
        assert ours.encode(text) == ref.encode(text).ids, text


def test_numpy_engine_gives_the_same_vectors_as_onnxruntime(monkeypatch):
    pytest.importorskip("onnxruntime")
    pytest.importorskip("tokenizers")
    import numpy as np

    onnx = _downloaded_minilm()
    texts = TOKENIZER_SAMPLES + ["payment retry policy", "the cat sat on the mat"]
    numpy_vecs = np.array(onnx._NumpyEngine(onnx.model_dir())(texts))
    ort_vecs = np.array(onnx._OrtEngine(onnx.model_dir())(texts))
    assert (numpy_vecs * ort_vecs).sum(axis=1).min() > 0.9999
