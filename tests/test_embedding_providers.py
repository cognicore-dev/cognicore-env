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
    env.setattr(providers, "load", _loader({"sentence-transformers": "ok", "fastembed": "ok"}))
    assert providers.default_provider().name == "sentence-transformers"
    env.setattr(providers, "load", _loader({"fastembed": "ok", "model2vec": "ok"}))
    assert providers.default_provider().name == "fastembed"
    env.setattr(providers, "load", _loader({"model2vec": "ok"}))
    assert providers.default_provider().name == "model2vec"


def test_a_missing_model_or_broken_install_means_keyword_search_not_an_error(env):
    calls = []
    env.setattr(providers, "load", _loader({"fastembed": providers.ModelMissing, "model2vec": RuntimeError}, calls))
    assert providers.default_provider() is None
    assert all(download is False for _, download in calls)  # the search path never downloads
    assert providers.missing_model() == "fastembed"


def test_missing_model_is_none_when_an_earlier_provider_works(env):
    env.setattr(providers, "load", _loader({"sentence-transformers": "ok", "fastembed": providers.ModelMissing}))
    assert providers.missing_model() is None


def test_download_fetches_the_missing_model(env):
    calls = []
    behaviour = {"fastembed": providers.ModelMissing}
    load = _loader(behaviour, calls)

    def load_or_download(name, download=False):
        if download:
            calls.append((name, True))
            return Fake(name)
        return load(name)

    env.setattr(providers, "load", load_or_download)
    assert providers.download().name == "fastembed"
    assert ("fastembed", True) in calls


def test_an_explicit_choice_is_the_only_candidate(env):
    env.setenv("COGNICORE_EMBEDDINGS", "model2vec")
    env.setattr(providers, "load", _loader({"fastembed": "ok"}))
    assert providers.default_provider() is None
    env.setenv("COGNICORE_EMBEDDINGS", "nonsense")  # unknown values fall back to auto
    assert providers.default_provider().name == "fastembed"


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
    env.setattr(providers, "load", _loader({"fastembed": providers.ModelMissing}))
    providers.main([])
    assert "cognicore models download" in capsys.readouterr().out
    assert providers.main(["bogus"]) == 2


def test_the_server_never_downloads_during_tests(env):
    pytest.importorskip("fastapi")
    from cognicore.connectors import remote

    env.setattr(providers, "missing_model", lambda: pytest.fail("must not look for a download under pytest"))
    remote._download_model_in_background(providers)


@pytest.mark.parametrize("name", ["fastembed", "model2vec"])
def test_real_light_models_when_installed_and_downloaded(name):
    pytest.importorskip("fastembed" if name == "fastembed" else "model2vec_rs")
    try:
        provider = providers.load(name)
    except providers.ModelMissing:
        pytest.skip(f"{name} model not downloaded on this machine")
    a, b, c = provider.embed_batch(["billing retries failed charges", "payment retry policy", "the cat sat"])
    dot = lambda x, y: sum(p * q for p, q in zip(x, y))
    assert len(a) == provider.dimension and dot(a, b) > dot(a, c)
