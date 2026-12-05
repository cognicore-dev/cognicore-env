"""The MCP tools for session transfer keep their old parameters; new ones are optional.

The hosted server takes no conversation transcript, so its session tools have no
``conversation`` parameter and it has no compress tool; the local server keeps both.
"""
import pytest

OLD_PARAMS = {
    "local": {
        "cognicore_save_session": {"conversation", "session_name"},
        "cognicore_resume_session": {"query", "last_n_sessions", "include_action_items"},
        "cognicore_compress_context": {"conversation", "keep_last_n"},
    },
    "remote": {
        "cognicore_save_session": {"session_name"},
        "cognicore_resume_session": {"query", "last_n_sessions", "include_action_items"},
    },
}
NEW_OPTIONAL = {
    "local": {
        "cognicore_save_session": {"agent", "goal", "current_state", "environment_json", "handoff_json", "conversation"},
        "cognicore_resume_session": {"max_tokens", "format", "session_id", "section", "environment_json"},
    },
    "remote": {
        "cognicore_save_session": {"agent", "goal", "current_state", "environment_json", "handoff_json"},
        "cognicore_resume_session": {"max_tokens", "format", "session_id", "section", "environment_json"},
    },
}


def _schemas(tools):
    return {t.name: t.inputSchema for t in tools}


@pytest.mark.parametrize("server", ["local", "remote"])
def test_mcp_tools_keep_old_parameters_and_new_ones_are_optional(server, monkeypatch, tmp_path):
    import asyncio

    if server == "remote":
        pytest.importorskip("cognicore.connectors.remote")
        from hosted_tools import all_tools

        schemas = _schemas(all_tools().values())  # experience tools are opt-in
        exp = schemas["cognicore_record_experience"]
        assert "os_name" in exp["properties"] and "os_name" not in exp.get("required", [])
        for name in ("cognicore_recall_experience", "cognicore_check_experience"):
            assert "os_name" not in schemas[name].get("required", [])
    else:
        pytest.importorskip("mcp")
        from cognicore.mcp import server as mcp_server

        monkeypatch.setenv("COGNICORE_DATA_DIR", str(tmp_path))
        schemas = _schemas(asyncio.run(mcp_server.create_mcp_server().list_tools()))
    for name, params in OLD_PARAMS[server].items():
        assert params <= set(schemas[name]["properties"]), name
    for name, params in NEW_OPTIONAL[server].items():
        props, required = set(schemas[name]["properties"]), set(schemas[name].get("required", []))
        assert params <= props and not (params & required), name


def test_local_server_fills_in_os():
    pytest.importorskip("mcp")
    import platform

    from cognicore.mcp.server import _with_local_os

    assert _with_local_os("") == {"os": platform.system()}
    assert _with_local_os('{"os": "Linux", "python_version": "3.12"}') == {"os": "Linux", "python_version": "3.12"}
    assert _with_local_os("not json") == {"os": platform.system()}


def _has_title(node):
    if isinstance(node, dict):
        return isinstance(node.get("title"), str) or any(_has_title(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_title(v) for v in node)
    return False


@pytest.mark.parametrize("server", ["local", "remote"])
def test_tool_schemas_have_no_auto_titles(server, monkeypatch, tmp_path):
    import asyncio

    if server == "remote":
        remote = pytest.importorskip("cognicore.connectors.remote")
        tools = asyncio.run(remote.mcp.list_tools())
    else:
        pytest.importorskip("mcp")
        from cognicore.mcp import server as mcp_server

        monkeypatch.setenv("COGNICORE_DATA_DIR", str(tmp_path))
        tools = asyncio.run(mcp_server.create_mcp_server().list_tools())
    assert tools and not any(_has_title(t.inputSchema) for t in tools)
    if server == "remote":  # user-facing tool titles are separate and stay
        assert all(t.title for t in tools)


def test_strip_schema_titles_keeps_a_parameter_named_title():
    pytest.importorskip("mcp")
    import asyncio

    from mcp.server.fastmcp import FastMCP

    from cognicore.mcp.server import strip_schema_titles

    server = FastMCP("t")

    @server.tool()
    def make_doc(title: str, body: str = "") -> str:
        """Make a doc."""
        return f"{title}:{body}"

    strip_schema_titles(server)
    schema = asyncio.run(server.list_tools())[0].inputSchema
    assert set(schema["properties"]) == {"title", "body"} and schema["required"] == ["title"]
    assert not _has_title(schema)
    result = asyncio.run(server.call_tool("make_doc", {"title": "a", "body": "b"}))
    assert "a:b" in str(result)


def test_toolsets_groups_cover_every_hosted_tool():
    import asyncio

    remote = pytest.importorskip("cognicore.connectors.remote")
    listed = {t.name for t in asyncio.run(remote.mcp.list_tools())}
    grouped = {name for names in remote.TOOLSETS.values() for name in names}
    opt_in = {name for group in remote.OPT_IN_TOOLSETS for name in remote.TOOLSETS[group]}
    assert listed == grouped - opt_in  # a new tool must be put in a group; opt-in groups are off by default
    assert opt_in and not opt_in & listed
    assert set(remote.ALL_TOOLS) == grouped  # every defined tool, opt-in or not, is in a group


@pytest.mark.parametrize("spec,kept", [
    ("", {"a1", "a2", "b1", "loose"}),
    ("all", {"a1", "a2", "b1", "loose"}),
    ("a", {"a1", "a2", "loose"}),
    (" A , nope ", {"a1", "a2", "loose"}),
])
def test_limit_toolsets(spec, kept):
    pytest.importorskip("mcp")
    import asyncio

    from mcp.server.fastmcp import FastMCP

    from cognicore.mcp.server import limit_toolsets

    server = FastMCP("t")
    for name in ("a1", "a2", "b1", "loose"):
        server.tool(name=name)(lambda: "ok")
    limit_toolsets(server, spec, {"a": ["a1", "a2"], "b": ["b1"]})
    assert {t.name for t in asyncio.run(server.list_tools())} == kept


def test_hosted_toolset_token_cost(monkeypatch):
    """Report what a memory-only hosted server costs per turn (kept as a regression bound)."""
    import json

    remote = pytest.importorskip("cognicore.connectors.remote")
    from hosted_tools import all_tools

    tools = all_tools().values()
    keep = set(remote.TOOLSETS["memory"] + remote.TOOLSETS["session"] + remote.TOOLSETS["experience"])
    cost = sum(len(json.dumps({"name": t.name, "description": t.description, "input_schema": t.inputSchema}))
               for t in tools if t.name in keep) // 4
    assert cost < 2200


def test_local_toolsets_cover_every_tool_and_trim(monkeypatch, tmp_path):
    pytest.importorskip("mcp")
    import asyncio
    import json

    from cognicore.mcp import server as mcp_server

    monkeypatch.setenv("COGNICORE_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COGNICORE_TOOLSETS", raising=False)
    all_tools = asyncio.run(mcp_server.create_mcp_server().list_tools())
    grouped = {n for names in mcp_server.LOCAL_TOOLSETS.values() for n in names}
    assert {t.name for t in all_tools} == grouped  # a new tool must be put in a group

    monkeypatch.setenv("COGNICORE_TOOLSETS", "memory,session")
    lean = asyncio.run(mcp_server.create_mcp_server().list_tools())
    assert {t.name for t in lean} == set(mcp_server.LOCAL_TOOLSETS["memory"] + mcp_server.LOCAL_TOOLSETS["session"])
    cost = lambda ts: sum(len(json.dumps({"n": t.name, "d": t.description, "s": t.inputSchema})) for t in ts) // 4
    assert cost(lean) < 0.75 * cost(all_tools)
