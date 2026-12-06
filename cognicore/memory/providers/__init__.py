"""Embedding providers for CogniCore, and the choice of which one search uses."""

import contextlib
import logging
import os

logger = logging.getLogger(__name__)

CHOICES = ("auto", "sentence-transformers", "fastembed", "model2vec", "off")
# auto: sentence-transformers only if someone installed it on purpose, then the light ones.
AUTO_ORDER = ("sentence-transformers", "fastembed", "model2vec")


class ModelMissing(Exception):
    """The provider's package is installed but its model has not been downloaded yet."""


@contextlib.contextmanager
def public_downloads():
    """Download public models without sending a stored Hugging Face token.

    An expired token makes the Hub answer 401 even for public models; none of the
    models used here need one.
    """
    old = os.environ.get("HF_HUB_DISABLE_IMPLICIT_TOKEN")
    os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("HF_HUB_DISABLE_IMPLICIT_TOKEN", None)
        else:
            os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = old


def _choice() -> str:
    choice = os.environ.get("COGNICORE_EMBEDDINGS", "auto").strip().lower() or "auto"
    if os.environ.get("COGNICORE_USE_SEMANTIC", "1").strip() == "0":
        return "off"
    if choice not in CHOICES:
        logger.warning("COGNICORE_EMBEDDINGS=%s is not one of %s; using auto", choice, ", ".join(CHOICES))
        return "auto"
    return choice


def _candidates():
    choice = _choice()
    return () if choice == "off" else AUTO_ORDER if choice == "auto" else (choice,)


def load(name: str, download: bool = False):
    """Load one provider by name; raises ImportError, ModelMissing or the library's own errors."""
    if name == "sentence-transformers":
        from cognicore.memory.providers.sentence_transformers import SentenceTransformerProvider

        return SentenceTransformerProvider()
    if name == "fastembed":
        from cognicore.memory.providers.fastembed import FastEmbedProvider

        return FastEmbedProvider(download=download)
    if name == "model2vec":
        from cognicore.memory.providers.model2vec import Model2VecProvider

        return Model2VecProvider(download=download)
    raise ValueError(f"unknown embedding provider {name!r}")


def default_provider():
    """The embedding provider search should use, or None for keyword search only.

    ``COGNICORE_EMBEDDINGS`` picks it: ``auto`` (default), ``sentence-transformers``,
    ``fastembed``, ``model2vec`` or ``off``; ``COGNICORE_USE_SEMANTIC=0`` also means off.
    Nothing is downloaded here: a provider whose model is missing, not installed or
    broken is skipped, and search falls back to keywords instead of failing.
    """
    for name in _candidates():
        try:
            return load(name)
        except ImportError as exc:
            logger.debug("%s embeddings not installed: %s", name, exc)
        except ModelMissing as exc:
            logger.info("%s: %s; run `cognicore models download`", name, exc)
        except Exception as exc:  # noqa: BLE001 - a broken install or model must not break search
            logger.warning("%s embeddings failed to load, using keyword search: %s", name, exc)
    return None


def missing_model() -> str | None:
    """The first installed provider (in the configured order) whose model is not downloaded."""
    for name in _candidates():
        try:
            load(name)
            return None  # an earlier provider works: nothing to download
        except ModelMissing:
            return name
        except Exception:  # noqa: BLE001, S112 - not installed or broken: try the next one
            continue
    return None


def download(name: str | None = None):
    """Download the model for *name* (default: the first installed light provider) and load it."""
    name = name or missing_model()
    if name is None:
        return default_provider()
    return load(name, download=True)


USAGE = """usage: cognicore models [status | download [fastembed | model2vec]]

  status     which embedding provider search uses, and whether its model is downloaded
  download   fetch the model now (otherwise the MCP server fetches it in the background)

COGNICORE_EMBEDDINGS = auto | sentence-transformers | fastembed | model2vec | off"""


def main(argv=None) -> int:
    """`cognicore models`: show or download the embedding model."""
    argv = list(argv or [])
    action = argv[0] if argv else "status"
    if action in ("-h", "--help", "help") or action not in ("status", "download"):
        print(USAGE)
        return 0 if action in ("-h", "--help", "help") else 2
    if action == "download":
        name = argv[1] if len(argv) > 1 else None
        if name not in (None, "fastembed", "model2vec"):
            print(USAGE)
            return 2
        try:
            provider = download(name)
        except Exception as exc:  # noqa: BLE001 - network, disk or Hub errors: report them
            print(f"Download failed: {exc}")
            return 1
        if provider is None:
            print('No embedding package is installed. Install one: pip install "cognicore-env[semantic]"')
            return 1
        print(f"Ready: {type(provider).__name__} ({getattr(provider, 'model_name', '')}, {provider.dimension} dims)")
        return 0
    provider = default_provider()
    if provider is not None:
        print(f"Search uses {type(provider).__name__}: {getattr(provider, 'model_name', '')}"
              f" ({provider.dimension} dims), fused with keyword search.")
        return 0
    missing = missing_model()
    if _choice() == "off":
        print("Embeddings are off (COGNICORE_EMBEDDINGS=off or COGNICORE_USE_SEMANTIC=0): keyword search only.")
    elif missing:
        print(f"The {missing} model is not downloaded yet: keyword search only for now. "
              "Run `cognicore models download`.")
    else:
        print('No embedding package is installed: keyword search only. pip install "cognicore-env[semantic]"')
    return 0
