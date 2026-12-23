"""cognicore_remember on the hosted server stores statements that make sense on their own."""
import time
from types import SimpleNamespace

import jwt
import pytest

from cognicore.connectors import remote


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("COGNICORE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNICORE_USE_SEMANTIC", "0")
    monkeypatch.delenv("COGNICORE_DB_PATH", raising=False)
    token = jwt.encode({"sub": "github:1001", "typ": "access", "exp": int(time.time()) + 600},
                       remote.JWT_SECRET, algorithm=remote.JWT_ALGORITHM)
    request = SimpleNamespace(headers={"Authorization": f"Bearer {token}"}, query_params={})
    return SimpleNamespace(request_context=SimpleNamespace(request=request, meta=None))


@pytest.mark.parametrize("text, query", [
    ("The search page was slow because the recipe title had no index. Adding one fixed it.", "recipe index"),
    ("The beta has 25 testers, and most of them use Android phones.", "beta testers"),
])
def test_a_dependent_statement_is_stored_with_its_subject(ctx, text, query):
    assert remote.cognicore_remember(text, ctx).startswith("Stored 1 fact ")
    assert text.rstrip(".") in remote.cognicore_recall(query, ctx)


def test_separate_statements_are_still_stored_separately(ctx):
    assert remote.cognicore_remember("The office is in Pune. Parking is free on weekends.", ctx).startswith(
        "Stored 2 facts ")
