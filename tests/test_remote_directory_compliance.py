"""The hosted server meets the Claude directory's data and tool-design rules.

The hosted server stores only what a tool call explicitly passes it: no tool
takes the conversation transcript, so nothing is collected beyond what the
user asked to save.
"""
import asyncio
import json
import time
from types import SimpleNamespace

import jwt
import pytest

from cognicore.connectors import remote

TOOLS = {t.name: t for t in asyncio.run(remote.mcp.list_tools())}


def test_no_hosted_tool_accepts_a_conversation():
    takes_conversation = [
        name for name, t in TOOLS.items()
        if "conversation" in (t.inputSchema.get("properties") or {})
    ]
    assert not takes_conversation, f"tools that accept a conversation: {takes_conversation}"


def test_conversation_compression_is_gone():
    assert "cognicore_compress_context" not in TOOLS
    assert not hasattr(remote, "apply_auto_compression")


def _ctx(user_id):
    token = jwt.encode({"sub": user_id, "typ": "access", "exp": int(time.time()) + 600},
                       remote.JWT_SECRET, algorithm=remote.JWT_ALGORITHM)
    request = SimpleNamespace(headers={"Authorization": f"Bearer {token}"}, query_params={})
    return SimpleNamespace(request_context=SimpleNamespace(request=request, meta=None))


@pytest.fixture
def hosted_data(tmp_path, monkeypatch):
    monkeypatch.setenv("COGNICORE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNICORE_USE_SEMANTIC", "0")
    monkeypatch.delenv("COGNICORE_DB_PATH", raising=False)


def test_save_session_with_nothing_to_save_says_what_to_pass(hosted_data):
    result = remote.cognicore_save_session(_ctx("github:3003"))
    assert result.startswith("Error:") and "handoff_json" in result


def test_save_session_stores_the_supplied_handoff(hosted_data):
    ctx = _ctx("github:3003")
    handoff = {"goal": "Ship the directory fixes", "open_tasks": ["Deploy to the hosted server"]}
    saved = json.loads(remote.cognicore_save_session(ctx, handoff_json=json.dumps(handoff)))
    assert "error" not in saved and saved["session_id"]
    assert "Ship the directory fixes" in remote.cognicore_resume_session(ctx)
