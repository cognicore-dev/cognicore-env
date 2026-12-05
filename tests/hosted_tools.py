"""Tool listings of the hosted MCP server, for tests.

``remote.mcp`` lists only the toolsets this deployment offers (COGNICORE_TOOLSETS,
by default memory, session and documents). Rules about titles, hints and
descriptions apply to every tool the server can offer, so tests check
``all_tools()``, which includes the opt-in groups.
"""
import asyncio

from cognicore.connectors import remote


def offered_tools():
    """name -> mcp.types.Tool for the tools this deployment lists."""
    return {t.name: t for t in asyncio.run(remote.mcp.list_tools())}


def all_tools():
    """name -> mcp.types.Tool for every tool the hosted server defines, opt-in groups included."""
    registry = remote.mcp._tool_manager._tools
    offered = dict(registry)
    registry.clear()
    registry.update(remote.ALL_TOOLS)
    try:
        return {t.name: t for t in asyncio.run(remote.mcp.list_tools())}
    finally:
        registry.clear()
        registry.update(offered)
