"""POST /webhooks/figma stores nothing unless the operator set a passcode and the event carries it.

The endpoint takes no sign-in, so without a shared secret anyone could write to the server.
"""
import pytest
from fastapi.testclient import TestClient

from cognicore.connectors import remote

EVENT = {"event_type": "FILE_UPDATE", "file_key": "abc", "file_name": "Brand kit", "triggered_at": "2026-12-05"}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COGNICORE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNICORE_USE_SEMANTIC", "0")
    monkeypatch.delenv("COGNICORE_FIGMA_WEBHOOK_PASSCODE", raising=False)
    return tmp_path


@pytest.fixture
def client():
    return TestClient(remote.app)


def _stored(tmp_path):
    return list(tmp_path.rglob("figma_webhooks.db"))


def test_endpoint_is_off_without_a_configured_passcode(client, isolated):
    resp = client.post("/webhooks/figma", json={**EVENT, "passcode": "anything"})
    assert resp.status_code == 404
    assert not _stored(isolated)


@pytest.mark.parametrize("body", [EVENT, {**EVENT, "passcode": "wrong"}, {**EVENT, "passcode": 123}])
def test_missing_or_wrong_passcode_is_refused(client, isolated, monkeypatch, body):
    monkeypatch.setenv("COGNICORE_FIGMA_WEBHOOK_PASSCODE", "s3cret-pass")
    resp = client.post("/webhooks/figma", json=body)
    assert resp.status_code == 403
    assert not _stored(isolated)


def test_non_object_body_is_rejected(client, monkeypatch):
    monkeypatch.setenv("COGNICORE_FIGMA_WEBHOOK_PASSCODE", "s3cret-pass")
    assert client.post("/webhooks/figma", json=["not", "an", "event"]).status_code == 400


def test_matching_passcode_is_stored_without_the_passcode(client, isolated, monkeypatch):
    monkeypatch.setenv("COGNICORE_FIGMA_WEBHOOK_PASSCODE", "s3cret-pass")
    resp = client.post("/webhooks/figma", json={**EVENT, "passcode": "s3cret-pass"})
    assert resp.status_code == 200 and resp.json()["entry_id"]
    assert _stored(isolated)
    assert not any(b"s3cret-pass" in f.read_bytes() for f in isolated.rglob("figma_webhooks.db*"))
