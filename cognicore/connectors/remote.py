from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Union
import os
import re
import hashlib
import sqlite3
import sys
import threading
from pathlib import Path
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
try:
    from mcp.server.fastmcp import FastMCP, Context
except ImportError:
    from fastmcp import FastMCP, Context  # standalone fastmcp package (mcp>=1.27)
import uvicorn
import jwt

try:
    from mcp.server.transport_security import TransportSecuritySettings
    _transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
except (ImportError, Exception):
    _transport_security = None

if not hasattr(FastMCP, "sse_app"):
    def sse_app(self):
        from starlette.applications import Starlette
        from starlette.routing import Mount, Route
        from mcp.server.sse import SseServerTransport

        sse = SseServerTransport("/messages/")

        async def handle_sse(request):
            async with sse.connect_sse(
                request.scope, request.receive, request._send
            ) as streams:
                await self._mcp_server.run(
                    streams[0],
                    streams[1],
                    self._mcp_server.create_initialization_options(),
                )

        return Starlette(
            debug=getattr(self.settings, "debug", False),
            routes=[
                Route("/sse", endpoint=handle_sse),
                Mount("/messages/", app=sse.handle_post_message),
            ],
        )
    FastMCP.sse_app = sse_app

# The hosted server's own instructions. The local server's MEMORY_INSTRUCTIONS tell the agent to resume
# and save on its own at the start and end of every task; on the hosted server (Claude directory, ChatGPT)
# memory is read when the work calls for it and written only with the user's agreement.
HOSTED_INSTRUCTIONS = (
    "CogniCore keeps the signed-in user's memories: remembered notes, saved session handoffs and "
    "documents, in a database of their own. cognicore_recall searches them and cognicore_resume_session "
    "returns a saved handoff of earlier work; use them when the user asks about earlier work or the "
    "request depends on it. cognicore_remember and cognicore_save_session store only what they are "
    "given; store something when the user asks to, or after they agree to an offer to save it."
)

if _transport_security is not None:
    mcp = FastMCP("cognicore-remote", instructions=HOSTED_INSTRUCTIONS, transport_security=_transport_security)
else:
    mcp = FastMCP("cognicore-remote", instructions=HOSTED_INSTRUCTIONS)
security = HTTPBearer()

# ── Tool annotations ──────────────────────────────────────────────────────
# Every tool declares a human title and behaviour hints (MCP ToolAnnotations).
# Clients use them to decide when to ask the user before a call, and the
# Claude connector directory requires them. Keep them accurate: a tool that
# writes must not be marked read-only.
import inspect as _inspect
import math

try:
    from mcp.types import ToolAnnotations as _ToolAnnotations
except ImportError:  # very old mcp releases
    _ToolAnnotations = None

_READ = dict(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
_WRITE = dict(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
_DELETE = dict(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)
_EXTERNAL_WRITE = dict(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
_TOOL_ACCEPTS_ANNOTATIONS = {"title", "annotations"} <= set(_inspect.signature(mcp.tool).parameters)


_TOOL_ACCEPTS_META = "meta" in set(_inspect.signature(mcp.tool).parameters)


def _tool(title: str, hints: dict, meta: Optional[dict] = None, **extra):
    """``@mcp.tool()`` with a title and annotations (and _meta, when given), on any supported mcp version."""
    if not _TOOL_ACCEPTS_ANNOTATIONS or _ToolAnnotations is None:
        return mcp.tool()
    kwargs = {"title": title, "annotations": _ToolAnnotations(title=title, **hints, **extra)}
    if meta and _TOOL_ACCEPTS_META:
        kwargs["meta"] = meta
    return mcp.tool(**kwargs)






# The legacy OAuth stubs and x-anthropic-client shortcut do not verify identity.
# They remain available only for explicit local compatibility testing.
INSECURE_AUTH_ENABLED = os.environ.get("COGNICORE_ALLOW_INSECURE_AUTH", "").lower() in {
    "1",
    "true",
    "yes",
}
IS_PRODUCTION = (
    os.environ.get("COGNICORE_ENV", "").lower() in {"prod", "production"}
    or bool(os.environ.get("RAILWAY_ENVIRONMENT"))
)

# Production must use a stable operator-provided key. Local development remains
# zero-config with a fresh process-scoped key instead of a hardcoded credential.
JWT_SECRET = os.environ.get("COGNICORE_JWT_SECRET")
if IS_PRODUCTION and not JWT_SECRET:
    raise RuntimeError("COGNICORE_JWT_SECRET must be set to a strong secret in production")
if not JWT_SECRET:
    import secrets
    JWT_SECRET = secrets.token_urlsafe(32)

JWT_ALGORITHM = "HS256"

from cognicore.connectors import oauth as _oauth

# Real per-user sign-in for Claude and ChatGPT connectors, with Google and/or
# GitHub. Active when GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET or
# GITHUB_CLIENT_ID/GITHUB_CLIENT_SECRET are set; see cognicore/connectors/oauth.py.
oauth_server = _oauth.OAuthServer(JWT_SECRET, JWT_ALGORITHM)


def _data_dir() -> Path:
    """Where per-user databases live. COGNICORE_DATA_DIR points at a persistent volume in deployments."""
    configured = os.environ.get("COGNICORE_DATA_DIR")
    base_dir = Path(configured) / "remote" if configured else Path.home() / ".cognicore" / "remote"
    base_dir.mkdir(parents=True, exist_ok=True)
    return base_dir

def get_user_id(request_obj) -> str:
    """Extract and validate user_id from the Authorization JWT or x-anthropic-client header.
    request_obj can be a Starlette Request or an MCP RequestContext.
    """
    token = None
    anthropic_client = None
    debug_logs = []
    
    # If it's a Starlette Request
    if hasattr(request_obj, "headers"):
        debug_logs.append("Has headers attribute")
        auth = request_obj.headers.get("Authorization", "")
        anthropic_client = request_obj.headers.get("x-anthropic-client", "")
        if auth and auth.lower().startswith("bearer "):
            token = auth[7:].strip()

    # If it's an MCP RequestContext
    else:
        debug_logs.append("No headers attribute (MCP context)")
        starlette_req = getattr(request_obj, "request", None)
        if starlette_req:
            debug_logs.append("Has starlette_req")
            if hasattr(starlette_req, "headers"):
                debug_logs.append(f"Starlette headers keys: {list(starlette_req.headers.keys())}")
                auth = starlette_req.headers.get("Authorization", "")
                anthropic_client = starlette_req.headers.get("x-anthropic-client", "")
                if auth and auth.lower().startswith("bearer "):
                    token = auth[7:].strip()
        else:
            debug_logs.append("No starlette_req")
        
        if not token and hasattr(request_obj, "meta") and request_obj.meta:
            # Meta may be a Pydantic model, dataclass, or dict — normalize to dict
            meta = request_obj.meta
            if hasattr(meta, "model_dump"):
                meta_dict = meta.model_dump()
            elif hasattr(meta, "__dict__"):
                meta_dict = vars(meta)
            elif isinstance(meta, dict):
                meta_dict = meta
            else:
                meta_dict = {}
            debug_logs.append(f"Has meta: {list(meta_dict.keys())}")
            auth = meta_dict.get("Authorization", "")
            if auth and auth.lower().startswith("bearer "):
                token = auth[7:].strip()

    # This unsigned header is only supported for explicitly enabled local
    # development. It must never be trusted as production authentication.
    if not token and anthropic_client and INSECURE_AUTH_ENABLED:
        print(f"[AUTH] Accepting x-anthropic-client header: {anthropic_client[:40]}")
        return f"claude_client_{hashlib.sha256(anthropic_client.encode()).hexdigest()[:16]}"

    if not token:
        print(f"[DEBUG] get_user_id failed to find token. Logs: {' | '.join(debug_logs)}")
        raise HTTPException(
            status_code=401,
            detail="Authentication required.",
        )
        
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if not _oauth.is_access_token_payload(payload):
            raise HTTPException(status_code=401, detail="Invalid JWT")
        user_id = payload.get("sub")
        if not user_id:
            raise HTTPException(status_code=401, detail="JWT missing 'sub' claim")
        return user_id
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid JWT")

def get_db_path_for_user(user_id: str) -> str:
    """Creates a secure, sanitized path for a user's memory database."""
    base_dir = _data_dir()
    # Prevent path traversal by hashing the user ID
    safe_id = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
    return str(base_dir / f"memory_{safe_id}.db")

_shared_provider = None
_provider_checked = False

def _get_shared_provider():
    global _shared_provider, _provider_checked
    if not _provider_checked:
        _provider_checked = True
        from cognicore.memory import providers

        _shared_provider = providers.default_provider()  # COGNICORE_EMBEDDINGS; None = keyword search
        if _shared_provider is not None:
            print(f"[SEMANTIC] Enabled {type(_shared_provider).__name__}", file=sys.stderr)
        else:
            print("[SEMANTIC] No embedding provider, using BM25 FTS5 only", file=sys.stderr)
            _download_model_in_background(providers)
    return _shared_provider


def _download_model_in_background(providers) -> None:
    """An installed light provider whose model is missing: fetch it once, off the request path.

    Searches use keywords meanwhile; backends opened after the download get embeddings,
    and older memories are embedded a batch per search. COGNICORE_EMBEDDINGS_DOWNLOAD=0
    turns this off (then run `cognicore models download`).
    """
    if os.environ.get("COGNICORE_EMBEDDINGS_DOWNLOAD", "1").strip() == "0" or "pytest" in sys.modules:
        return
    name = providers.missing_model()
    if name is None:
        return

    def fetch():
        global _shared_provider
        try:
            _shared_provider = providers.download(name)
            print(f"[SEMANTIC] Downloaded the {name} model; embeddings are on", file=sys.stderr)
        except Exception as exc:  # offline or blocked: keyword search keeps working
            print(f"[SEMANTIC] Could not download the {name} model: {exc}", file=sys.stderr)

    threading.Thread(target=fetch, name="cognicore-model-download", daemon=True).start()

def get_backend(ctx: Optional[Context] = None):
    """Dynamically resolve the backend for the current request context or local stdio."""
    db_env = os.environ.get("COGNICORE_DB_PATH")
    if db_env:
        from cognicore.memory import SQLiteMemoryBackend
        return SQLiteMemoryBackend(db_env, provider=_get_shared_provider(), embed_in_background=True)

    if ctx is None or not getattr(ctx, "request_context", None):
        db_path = get_db_path_for_user("local_claude_code")
        from cognicore.memory import SQLiteMemoryBackend
        return SQLiteMemoryBackend(db_path, provider=_get_shared_provider(), embed_in_background=True)

    try:
        user_id = get_user_id(ctx.request_context)
        db_path = get_db_path_for_user(user_id)
    except Exception:
        db_path = get_db_path_for_user("local_claude_code")

    from cognicore.memory import SQLiteMemoryBackend
    return SQLiteMemoryBackend(db_path, provider=_get_shared_provider(), embed_in_background=True)

from cognicore.memory import MemoryEntry, MemoryScope
from cognicore.memory.decompose import decompose
from cognicore.memory.categorize import auto_categorize
from cognicore.memory.brief_filters import agent_in_query, iso_day
from cognicore.memory.compact_recall import compact_search
from cognicore.memory.recall_extras import agent_sessions, literal_hits, memory_counts
from cognicore.memory.context_preservation import save_session, resume_session
from cognicore.commerce.marketplace import (
    AgentRegistry,
    TransactionLedger,
    ReputationEngine,
    PricingEngine,
)
from cognicore.commerce.transfer import MemoryTransfer
from typing import Optional, List, Dict, Any
import json

# --- Commerce infrastructure (shared across all agents) ---
_commerce_db_path = None
_agent_registry = None
_transaction_ledger = None
_reputation_engine = None
_pricing_engine = PricingEngine()

def _get_commerce_db_path() -> str:
    """Returns the shared commerce database path."""
    global _commerce_db_path
    if _commerce_db_path is None:
        commerce_dir = _data_dir()
        _commerce_db_path = str(commerce_dir / "commerce.db")
    return _commerce_db_path

def _get_registry() -> AgentRegistry:
    global _agent_registry
    if _agent_registry is None:
        _agent_registry = AgentRegistry(_get_commerce_db_path())
    return _agent_registry

def _get_ledger() -> TransactionLedger:
    global _transaction_ledger
    if _transaction_ledger is None:
        _transaction_ledger = TransactionLedger(_get_commerce_db_path())
    return _transaction_ledger

def _get_reputation() -> ReputationEngine:
    global _reputation_engine
    if _reputation_engine is None:
        _reputation_engine = ReputationEngine(_get_commerce_db_path())
    return _reputation_engine

def _client_name(ctx: Optional[Context] = None) -> str:
    """MCP client name from the initialize handshake (e.g. "claude-ai", "cursor"), or ""."""
    try:
        params = ctx.session.client_params
        return params.clientInfo.name if params and params.clientInfo else ""
    except Exception:
        return ""


def _get_agent_id(ctx: Optional[Context] = None) -> str:
    """Extract a stable agent_id from the request context or local environment."""
    if ctx is None or not getattr(ctx, "request_context", None):
        return os.environ.get("COGNICORE_AGENT_ID", "claude_code_agent")
    try:
        user_id = get_user_id(ctx.request_context)
        return user_id
    except Exception:
        return os.environ.get("COGNICORE_AGENT_ID", "claude_code_agent")

def _authenticated_user(ctx: Optional[Context] = None) -> Optional[str]:
    """The signed-in user's id on the hosted server, or None for local/stdio use.

    On the hosted server every user's memory is private: tools must never read
    or write another user's database without that user's explicit consent.
    """
    if os.environ.get("COGNICORE_DB_PATH"):
        return None
    if ctx is None or not getattr(ctx, "request_context", None):
        return None
    try:
        return get_user_id(ctx.request_context)
    except Exception:
        return None


_PROVIDER_NAMES = {"google": "Google", "github": "GitHub"}


def _empty_account_note(ctx: Context | None, backend) -> str:
    """A note for an empty account that names which sign-in it belongs to.

    Google and GitHub sign-ins are separate accounts that are never linked, so
    someone who reconnects with the other provider finds an empty one, which
    looks exactly like lost memories. Shown only on the hosted server, only when
    the account holds nothing at all, and only when the other provider is
    actually offered.
    """
    user = _authenticated_user(ctx)
    if not user or ":" not in user:
        return ""
    here = user.split(":", 1)[0]
    others = [name for key, name in _PROVIDER_NAMES.items()
              if key != here and getattr(_oauth, f"{key}_enabled")()]
    if here not in _PROVIDER_NAMES or not others:
        return ""
    try:
        if backend.count():
            return ""
    except (sqlite3.Error, OSError):  # a note is never worth failing the tool call over
        return ""
    other = others[0]
    return (
        f"\n\nThis CogniCore account has no memories yet. It belongs to your {_PROVIDER_NAMES[here]} sign-in. "
        f"Memories saved while signed in with {other} are kept in a separate account; to reach them, "
        f"reconnect CogniCore and choose {other}."
    )


import time as _time

_server_start_time = _time.time()


def _normalize_score(score: float, max_score: float) -> float:
    """Normalize raw BM25/similarity score to 0.0-1.0 range."""
    if max_score <= 0:
        return 0.0
    return round(min(score / max_score, 1.0), 3)


_team_registry = None


def _teams():
    """The team registry and team memories (cognicore.connectors.teams), in the hosted data folder."""
    global _team_registry
    if _team_registry is None or _team_registry.data_dir != _data_dir():
        from cognicore.connectors.teams import Teams

        _team_registry = Teams(_data_dir(), provider=_get_shared_provider())
    return _team_registry


@_tool("Remember a fact", _WRITE)
def cognicore_remember(text: str, ctx: Context, category: str = "", scope: str = "user") -> str:
    """Store a fact, preference or decision in the signed-in user's memory.

    Text with several statements is stored as separate facts, each categorised automatically unless
    category is given. scope: "user" (default, applies everywhere) or "project"."""
    backend = get_backend(ctx)
    try:
        mem_scope = MemoryScope(scope.lower())
    except ValueError:
        return "Error: scope must be 'user' or 'project'."

    from cognicore.memory.consolidate import remember as store_fact

    facts = decompose(text)
    ids = []
    notes = []  # facts that repeated or updated a saved one
    cats_detected = set()
    for fact in facts:
        # Auto-categorize if no category provided
        if category:
            fact_cat = category
        else:
            fact_cat, _ = auto_categorize(fact)
        cats_detected.add(fact_cat)

        entry = MemoryEntry(
            text=fact,
            category=fact_cat,
            scope=mem_scope,
            scope_id="",
            memory_type="semantic"
        )
        entry_id, action, replaced = store_fact(backend, entry)
        ids.append(entry_id)
        if action == "duplicate":
            notes.append(f"id={entry_id} was already saved")
        elif action == "updated":
            notes.append(f"id={entry_id} replaces id={replaced}")

    cat_str = ",".join(sorted(cats_detected))
    if len(ids) == 1:
        res = f"Stored 1 fact (id={ids[0]}, cat={cat_str})"
    else:
        res = f"Stored {len(ids)} facts (ids={','.join(ids)}, cats={cat_str})"
    if notes:
        res += ". " + "; ".join(notes) + "."
    return res


@_tool("Search memory", _READ)
def cognicore_recall(query: str, ctx: Context, category: str = "", scope: str = "all", top_k: int = 5,
                     mode: str = "") -> str:
    """Search memory, including facts from saved sessions. Returns scored results sorted by relevance.

    mode: "standard" (default) returns the best matching memories, with text repeated across
    them shown once. "lean" returns only the matching passages with the turn before each,
    using fewer tokens. "rich" returns twice as many whole memories, using more tokens.
    """
    backend = get_backend(ctx)
    # Each user has their own database, so "all" only spans that user's memories:
    # remembered notes (scope user) and facts from saved or synced sessions
    # (scope global), which a "user"-only search never found.
    if scope.strip().lower() in ("", "all"):
        mem_scope = None
    else:
        try:
            mem_scope = MemoryScope(scope.lower())
        except ValueError:
            return "Error: scope must be 'all', 'user' or 'project'."

    if mode and mode.strip().lower() not in ("lean", "standard", "rich"):
        return "Error: mode must be 'lean', 'standard' or 'rich'."
    # Search results in the chosen recall mode (see compact_recall); standard is never worse than search.
    results = compact_search(
        backend,
        query,
        top_k=top_k,
        mode=mode or None,
        category=category if category else None,
        scope=mem_scope
    )
    # Teams the user belongs to are searched too (whole-account searches only). Personal and team
    # results share one top_k, so recall returns no more results than before.
    user = _authenticated_user(ctx) if mem_scope is None else None
    # No team has ever been created on this server: skip opening the registry on every recall.
    has_teams = user and (_team_registry is not None or (_data_dir() / "teams.db").exists())
    team_hits = _teams().search(user, query, top_k=top_k, category=category or None) if has_teams else []
    max_score = max(max((r.score for r in results), default=0.0), 0.001)
    ranked = [(None, r, _normalize_score(r.score, max_score)) for r in results]
    if team_hits:  # scores from different memories are on different scales: rank them on one
        from cognicore.connectors.teams import blend_scores

        ranked += [(t, r, max(0.0, min(1.0, r.score))) for t, r in team_hits]
        blended = blend_scores(query, ranked, [r.entry.text for _, r, _ in ranked], [s for _, _, s in ranked])
        ranked = [(t, r, b) for (t, r, _), b in zip(ranked, blended)]
        ranked = sorted(ranked, key=lambda item: item[2], reverse=True)[:top_k]
    head: list = []
    agent = agent_in_query(query)
    if agent:
        n, session_lines = agent_sessions(backend, agent)
        head += ([f"Sessions saved by {agent}: {n}"] + session_lines) if n else [f"No sessions saved by {agent}."]
    exact = [] if category else literal_hits(backend, query, limit=top_k)
    if exact:
        head.append(f"Exact matches ({len(exact)}):")
        head += [f"  - {text} ({where}, {day})" for text, where, day in exact]
    if not ranked and not head:
        return "(none)" + _empty_account_note(ctx, backend)

    shown = {text.strip().lower() for text, _, _ in exact}
    names: dict = {}
    lines = head + [f"Found {len(ranked)} memories:"]
    for t, r, norm in ranked:
        if r.entry.text.strip().lower() in shown:
            continue
        day = iso_day(r.entry.timestamp) if getattr(r.entry, "timestamp", None) else ""
        if t is None:
            by = f", by {r.entry.source_agent}" if getattr(r.entry, "source_agent", "") else ""
            where, ref = r.entry.category + by, r.entry.entry_id
        else:
            if t["team_id"] not in names:
                names[t["team_id"]] = _teams().display_names(t["team_id"])
            sharer = (r.entry.metadata or {}).get("shared_by", "")
            where = f"team {t['name']}, shared by {names[t['team_id']].get(sharer, sharer)}, {r.entry.category}"
            ref = f"team:{t['team_id']}:{r.entry.entry_id}"
        lines.append(f"  [{norm:.2f}] {r.entry.text} ({where}{', ' + day if day else ''}) #{ref}")
    res = "\n".join(lines)
    return res


@_tool("Delete a memory", _DELETE)
def cognicore_forget(entry_id: Union[int, str], ctx: Context) -> str:
    """Delete a memory by ID."""
    from cognicore.connectors.teams import TeamError, parse_team_entry_id

    team_ref = parse_team_entry_id(str(entry_id))
    if team_ref:
        user = _authenticated_user(ctx)
        if not user:
            return "Error: team memory is only available on the hosted server (mcp.cognicoree.tech)."
        try:
            res = "OK" if _teams().forget(user, *team_ref) else f"Not found: no team memory {entry_id} that you can delete."
        except TeamError as e:
            res = f"Error: {e}"
        return res
    backend = get_backend(ctx)
    success = backend.delete(str(entry_id))
    return "OK" if success else f"Not found: no memory with id {entry_id} in this account."


@_tool("Manage a team", _WRITE)
def cognicore_team(action: str, ctx: Context, team: str = "", text: str = "", category: str = "", name: str = "",
                   code: str = "", role: str = "editor", member: str = "", your_name: str = "") -> str:
    """Team memory shared across members' AI apps. action: share (team, text; secrets redacted; a repeated fact
    is kept once, a changed value replaces the old one), create (name), invite (team, role: owner|editor|viewer;
    single-use code, 7 days), join (code), list, members (team), set_role (team, member, role), audit (team).
    your_name: shown to teammates. Memory search includes your teams; recall (team, text: query) searches one team.
    news (team, else all your teams): what teammates and linked tools shared since your last look. A share that
    replaces a value a teammate set after your last look says so. share_document (team, text: id of one of your
    documents) copies it to the team's memory; documents (team); unshare_document (team, text: document id).
    link (team, text: a GitHub repo, Figma file, Slack channel, Linear team or Jira project URL; owners): returns
    a webhook URL with setup steps; merged pull requests, releases, named Figma versions, library publishes, Dev
    Mode statuses, pinned or "Decision:" Slack messages and finished Linear or Jira issues become team memory.
    Slack, Linear and Jira secrets are entered on a single-use page: secret (team, text: link id; owners) gives
    a new one. links (team), unlink (team, text: link id; owners).
    Session handoffs: handoff (team, text: id or topic of your saved session, else the latest; copies its
    handoff to the team, secrets redacted), handoffs (team), resume (team, text: a handoff's id or topic, else
    the newest; a teammate's handoff to continue from), unshare (team, text: handoff id)."""
    from cognicore.connectors.teams import SESSION_ID, TeamError
    from cognicore.memory.context_preservation import saved_handoff

    user = _authenticated_user(ctx)
    if not user:
        return "Error: team memory is only available on the hosted server (mcp.cognicoree.tech)."
    teams = _teams()
    action = (action or "").strip().lower()
    try:
        if action == "handoff":
            which = text.strip()

            def mine():  # the signed-in user's own session, from their own memory
                sid = which if SESSION_ID.fullmatch(which) else None
                return saved_handoff(get_backend(ctx), query=None if sid else which or None, session_id=sid)

            t, res = teams.share_handoff(user, team, mine)
            if res["status"] == "unchanged":
                return f"{t['name']} already has the latest version of '{res['name']}' ({res['session_id']})."
            verb = "Updated" if res["status"] == "updated" else "Shared"
            return f"{verb} handoff '{res['name']}' with {t['name']} (id {res['session_id']})."
        if action == "handoffs":
            t, rows = teams.handoffs(user, team)
            names = teams.display_names(t["team_id"])
            return "\n".join(f"{h['session_id']}  {iso_day(h['saved'])}  {h['name']}  "
                             f"(shared by {names.get(h['shared_by'], h['shared_by'])})"
                             for h in rows) or f"No handoffs shared with {t['name']} yet."
        if action == "resume":
            return teams.resume_handoff(user, team, text)
        if action == "unshare":
            return f"Unshared '{teams.unshare_handoff(user, team, text)}'."
        if action == "share":
            if not text.strip():
                return "Error: give the text to share."
            facts = [(fact, category or auto_categorize(fact)[0]) for fact in decompose(text)]
            t, results, redacted = teams.share_facts(user, team, facts)
            note = f"; {redacted} secret(s) redacted" if redacted else ""
            ref = f"team:{t['team_id']}:"
            refs = ",".join(ref + r["id"] for r in results)
            merged = [f"{ref}{r['id']} was already in team memory" if r["action"] == "duplicate"
                      else f"{ref}{r['id']} replaces {ref}{r['replaces']}"
                      for r in results if r["action"] != "stored"]
            res = f"Shared {len(results)} fact(s) with {t['name']} (ids={refs}{note})"
            res += ". " + "; ".join(merged) + "." if merged else ""
            names = teams.display_names(t["team_id"]) if any("over" in r for r in results) else {}
            for r in results:
                if "over" in r:
                    o = r["over"]
                    res += (f"\nNote: {ref}{r['id']} replaced a value {names.get(o['by'], o['by'])} shared on "
                            f"{iso_day(o['ts'])}, after your last look at the team's news: \"{_short(o['text'])}\".")
            return res
        if action == "recall":
            if not text.strip():
                return "Error: give the text to search for."
            t, hits = teams.search_team(user, team, text, category=category or None)
            return _team_hits_text(t, hits, teams) or f"(none in {t['name']})"
        if action == "news":
            return _news_text(teams, teams.news(user, team))
        if action == "share_document":
            t, doc = teams.share_document(user, team, get_backend(ctx), text)
            if doc["status"] == "already":
                return f"{t['name']} already has {doc['name']} (id {doc['doc_id']})."
            note = f"; {doc['redacted']} secret(s) redacted" if doc["redacted"] else ""
            return (f"Shared {doc['name']} with {t['name']}: {doc['sections']} section(s) (id {doc['doc_id']}{note}). "
                    "The team's recall now finds it.")
        if action == "documents":
            t, rows = teams.documents(user, team)
            names = teams.display_names(t["team_id"])
            return "\n".join(f"{d['doc_id']}  {d['name']}  {d['sections']} section(s)  shared by "
                             f"{names.get(d['shared_by'], d['shared_by'])}, {iso_day(d['added'])}"
                             for d in rows) or f"No documents shared with {t['name']} yet."
        if action == "unshare_document":
            return f"Removed {teams.unshare_document(user, team, text)} from the team's memory."
        if action in ("link", "links", "unlink", "secret"):
            from cognicore.connectors import team_links as tl

            links = tl.TeamLinks(teams)
            base = _public_base(ctx)
            if action in ("link", "secret") and not base:
                return "Error: this server cannot tell its public address; set COGNICORE_PUBLIC_URL."
            if action == "link":
                if not text.strip():
                    return "Error: give the repository, file, channel or project to link."
                t, link = links.link(user, team, text)
            elif action == "secret":
                t, link = links.owned(user, team, text)
                if link["kind"] not in tl.OWN_SECRET:
                    return f"Error: {tl.KINDS[link['kind']]} links use the secret shown when linking."
            if action in ("link", "secret"):
                url = tl.hook_url(base, link["link_id"])
                if link["kind"] in tl.OWN_SECRET:
                    page = tl.secret_page_url(base, tl.secret_link_token(oauth_server, user, link["link_id"]))
                    steps = tl.setup_steps(link, url, page)
                else:
                    steps = (tl.setup_steps(link, url)
                             + "\nThe secret is shown only now; unlink and link again for a new one.")
                head = "Linked" if action == "link" else "Secret page for"
                what = f"{tl.KINDS[link['kind']]} {link['name']}"
                return f"{head} {what} in {t['name']} (link id {link['link_id']}).\n{steps}"
            if action == "links":
                t, rows = links.links(user, team)
                return "\n".join(f"{r['link_id']}  {tl.KINDS[r['kind']]} {r['name']}  "
                                 + ("last event " + (iso_day(r["last_event"]) if r["last_event"] else "none yet")
                                    if r["ready"] else "waiting for its signing secret")
                                 for r in rows) or f"Nothing is linked to {t['name']} yet."
            return f"Unlinked {links.unlink(user, team, text)}."
        if action == "create":
            t = teams.create(user, name, your_name)
            return f"Created team {t['name']} (id {t['team_id']}). You are its owner."
        if action == "invite":
            code_, t = teams.invite(user, team, role)
            return (f"Invite code for {t['name']} as {role}: {code_}\n"
                    "It works once and expires in 7 days. Whoever receives it joins with action=join.")
        if action == "join":
            t = teams.join(user, code, your_name)
            return f"You are in {t['name']} (id {t['team_id']}) as {t['role']}."
        if action == "list":
            rows = teams.teams_for(user)
            return "\n".join(f"{r['team_id']}  {r['name']}  ({r['role']})" for r in rows) if rows else "No teams."
        if action == "members":
            return "\n".join(f"{m['user_id']}  {m['name'] or '-'}  ({m['role']})" for m in teams.members(user, team))
        if action == "set_role":
            return f"{member} is now {teams.set_role(user, team, member, role)}."
        if action == "audit":
            rows = teams.audit_log(user, team)
            return "\n".join(f"{iso_day(r['ts'])}  {r['actor']}  {r['action']}  {r['detail']}"
                             for r in rows) or "Empty."
    except TeamError as e:
        return f"Error: {e}"
    return ("Error: action must be share, recall, news, create, invite, join, list, members, set_role, audit, "
            "share_document, documents, unshare_document, link, links, unlink, secret, handoff, handoffs, resume "
            "or unshare.")


def _short(text: str, limit: int = 120) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _team_hits_text(t: dict, hits: list, teams) -> str:
    """Results from one team's memory, in recall's layout."""
    if not hits:
        return ""
    names = teams.display_names(t["team_id"])
    lines = [f"Found {len(hits)} memories in team {t['name']}:"]
    for _, r in hits:
        sharer = (r.entry.metadata or {}).get("shared_by", "")
        day = iso_day(r.entry.timestamp) if getattr(r.entry, "timestamp", None) else ""
        lines.append(f"  [{max(0.0, min(1.0, r.score)):.2f}] {r.entry.text} (shared by {names.get(sharer, sharer)}, "
                     f"{r.entry.category}{', ' + day if day else ''}) #team:{t['team_id']}:{r.entry.entry_id}")
    return "\n".join(lines)


def _news_text(teams, found: list) -> str:
    """Teams.news results as text: per team, the newest updates from teammates and how many more."""
    from cognicore.connectors.teams import MEMBER_ACTIONS

    blocks = []
    for t, since, items, total in found:
        if not total:
            blocks.append(f"Team {t['name']}: nothing new since {iso_day(since)}." if since
                          else f"Team {t['name']}: nothing shared by teammates yet.")
            continue
        names = teams.display_names(t["team_id"])
        lines = [f"Team {t['name']}: {total} update(s) since {iso_day(since)}" if since
                 else f"Team {t['name']}: the newest of {total} update(s)"]
        for i in items:
            who, day = names.get(i["by"], i["by"]), iso_day(i["ts"])
            if who.startswith("link:"):  # a tool that has been unlinked since
                who = "an unlinked tool"
            if i["kind"] == "fact":
                text = i["text"] if len(i["text"]) <= 300 else i["text"][:297] + "..."
                was = "[updated] " if i["updated"] else ""
                if i.get("was"):
                    was = f'[updated, was "{_short(i["was"], 80)}"] '
                lines.append(f"  - {was}{text} ({who}, {day}) #{i['ref']}")
            elif i["kind"] == "document":
                lines.append(f"  - Document {i['text']} shared ({who}, {day}) id {i['ref']}")
            elif i["kind"] == "handoff":
                origin = f" from {i['agent']}" if i.get("agent") else ""
                lines.append(f"  - {'Updated' if i['updated'] else 'New'} handoff '{i['text']}'{origin} "
                             f"({who}, {day}) id {i['ref']}")
            elif i["action"] == "remove":
                lines.append(f"  - {who} removed {names.get(i['text'], i['text'])} ({day})")
            else:
                lines.append(f"  - {who} {MEMBER_ACTIONS.get(i['action'], i['action'])} the team ({day})")
        if total > len(items):
            lines.append(f"  ... and {total - len(items)} more")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) or "No teams."


def _team_news_note(ctx: Context | None) -> str:
    """A line naming the user's teams that have updates from teammates since their last look.

    Only where this server offers team tools and the user is in a team; it reads counts and
    marks nothing seen."""
    tools = getattr(getattr(mcp, "_tool_manager", None), "_tools", {})
    if "cognicore_team" not in tools:
        return ""
    user = _authenticated_user(ctx)
    if not user or not (_team_registry is not None or (_data_dir() / "teams.db").exists()):
        return ""
    try:
        counts = [(t["name"], total) for t, _, _, total in _teams().news(user, mark=False) if total]
    except Exception:  # noqa: BLE001 - a team problem must never break a resume
        return ""
    if not counts:
        return ""
    listed = ", ".join(f"{name} ({n})" for name, n in counts)
    return f"\n\nTeam updates since your last look: {listed}. The team news action lists them."


@_tool("Leave or remove from a team", _DELETE)
def cognicore_team_remove(team: str, ctx: Context, member: str = "", delete_team: bool = False) -> str:
    """Leave a team, remove a member (owners), or delete the team and its shared memory (owners)."""
    from cognicore.connectors.teams import TeamError

    user = _authenticated_user(ctx)
    if not user:
        return "Error: team memory is only available on the hosted server (mcp.cognicoree.tech)."
    try:
        if delete_team:
            return f"Deleted team {_teams().delete(user, team)} and its shared memory."
        name = _teams().remove(user, team, member)
        return f"Left {name}." if not member or member == user else f"Removed {member} from {name}."
    except TeamError as e:
        return f"Error: {e}"


# --- documents ---------------------------------------------------------------------------------

MAX_DOCUMENTS = int(os.environ.get("COGNICORE_MAX_DOCUMENTS", "100"))


def _add_document_to(backend, data: bytes, name: str):
    """Add a document to *backend* within the per-account document limit; returns AddedDocument."""
    from cognicore.memory import documents as _docs

    if len(_docs.list_documents(backend)) >= MAX_DOCUMENTS:
        raise _docs.DocumentError(f"This account already has {MAX_DOCUMENTS} documents; remove one first.")
    return _docs.add_document(backend, data, name)


def _describe_added(d) -> str:
    if d.already_present:
        return f"{d.name} was already in memory ({d.sections} sections, id {d.doc_id})."
    pages = f" from {d.pages} pages" if d.pages > 1 else ""
    return f"Added {d.name}: {d.sections} sections{pages}, id {d.doc_id}."


# Documents whose OCR would take long (scanned PDFs) are read in the background, one at a time
# by default, so a tool call or upload returns at once and OCR cannot take over the server's CPU.
INLINE_OCR_PAGES = int(os.environ.get("COGNICORE_INLINE_OCR_PAGES", "2"))
MAX_PENDING_DOCUMENTS = 3
_document_workers = None


def _document_pool():
    global _document_workers
    if _document_workers is None:
        from concurrent.futures import ThreadPoolExecutor

        _document_workers = ThreadPoolExecutor(max_workers=max(1, int(os.environ.get("COGNICORE_OCR_WORKERS", "1"))),
                                               thread_name_prefix="cognicore-ocr")
    return _document_workers


def _add_or_queue(backend, data: bytes, name: str) -> dict:
    """Add the document now, or, when it needs OCR on more than INLINE_OCR_PAGES pages, queue it.

    Returns {"message", "queued"} plus, when added now, the AddedDocument's fields."""
    from cognicore.memory import documents as _docs

    pages = _docs.ocr_pages_needed(data, name)
    if pages <= INLINE_OCR_PAGES:
        d = _add_document_to(backend, data, name)
        return {"message": _describe_added(d), "queued": False, "doc_id": d.doc_id, "name": d.name,
                "sections": d.sections, "pages": d.pages, "already_present": d.already_present}
    if sum(1 for j in _docs.list_jobs(backend) if j["status"] == "processing") >= MAX_PENDING_DOCUMENTS:
        raise _docs.DocumentError(f"{MAX_PENDING_DOCUMENTS} documents are already being read; "
                                  "add this one when one of them is done.")
    if len(_docs.list_documents(backend)) >= MAX_DOCUMENTS:
        raise _docs.DocumentError(f"This account already has {MAX_DOCUMENTS} documents; remove one first.")
    job = _docs.start_job(backend, name)

    def work():
        try:
            d = _add_document_to(backend, data, name)
            _docs.finish_job(backend, job, "done", _describe_added(d))
        except _docs.DocumentError as e:
            _docs.finish_job(backend, job, "failed", str(e))
        except Exception as e:  # never leave a job "processing" forever
            _docs.finish_job(backend, job, "failed", f"unexpected error ({type(e).__name__})")

    _document_pool().submit(work)
    minutes = max(1, round(pages * _docs.OCR_SECONDS_PER_PAGE / 60))
    return {"message": f"Reading {pages} scanned pages of {os.path.basename(name)} in the background "
                       f"(about {minutes} min). It appears in the document list when it is ready.",
            "queued": True, "name": os.path.basename(name)}


def _public_base(ctx) -> str:
    configured = os.environ.get("COGNICORE_PUBLIC_URL", "").strip().rstrip("/")
    if configured:
        return configured
    request = getattr(getattr(ctx, "request_context", None), "request", None)
    try:
        return _oauth.base_url(request)
    except Exception:
        return ""


@_tool("Add a document", _WRITE, meta={"openai/fileParams": ["file"]})
def cognicore_add_document(ctx: Context, file: Optional[dict] = None) -> str:
    """Add a document (PDF, image, .txt or .md, up to 25 MB) to memory, split into sections that memory search returns.

    With a file attached, that file is added. Without one, returns a single-use link, valid for
    15 minutes, to a page where the file can be uploaded from a browser.
    """
    from cognicore.connectors import document_upload as _up
    from cognicore.memory.documents import DocumentError

    user = _authenticated_user(ctx)
    if file:
        try:
            data, name = _up.fetch_attached_file(file)
            return _add_or_queue(get_backend(ctx), data, name)["message"]
        except DocumentError as e:
            return f"Error: {e}"
    if not user:
        return "Upload links are available on the hosted server. Locally, add files with: cognicore docs add <file>"
    base = _public_base(ctx)
    if not base:
        return "Error: this server cannot tell its public address; set COGNICORE_PUBLIC_URL."
    link = _up.link_for(base, _up.make_link_token(oauth_server, user))
    return (f"Upload link (works once, expires in 15 minutes): {link}\n"
            "Open it in a browser and choose the file. It adds the document to this account only.")


@_tool("List documents", _READ)
def cognicore_list_documents(ctx: Context) -> str:
    """List the documents in memory (id, name, sections and pages) and any still being read or that failed."""
    from cognicore.memory import documents as _docs

    backend = get_backend(ctx)
    lines = [f"Being read: {j['name']}" if j["status"] == "processing" else f"Failed: {j['name']}: {j['detail']}"
             for j in _docs.list_jobs(backend) if j["status"] != "done"]
    lines += [f"{r['doc_id']}  {r['name']}  ({r['sections']} sections"
              + (f", {r['pages']} pages)" if r["pages"] else ")") for r in _docs.list_documents(backend)]
    return "\n".join(lines) if lines else "No documents in memory."


@_tool("Remove a document", _DELETE)
def cognicore_remove_document(doc_id: str, ctx: Context) -> str:
    """Remove a document and all of its sections from memory, by its id."""
    from cognicore.memory import documents as _docs

    removed = _docs.remove_document(get_backend(ctx), (doc_id or "").strip())
    return f"Removed {removed} sections." if removed else f"Not found: no document with id {doc_id!r} in this account."


@_tool("List memories", _READ)
def cognicore_list(ctx: Context, limit: int = 10, category: str = "", scope: str = "user") -> str:
    """List stored memories with their ids and categories, up to limit (default 10). scope: "user" (default) or "project"."""
    backend = get_backend(ctx)
    try:
        mem_scope = MemoryScope(scope.lower())
    except ValueError:
        return "Error: scope must be 'user' or 'project'."

    results = backend.search(
        query="",
        top_k=limit,
        category=category if category else None,
        scope=mem_scope
    )
    if not results:
        return "(empty)" + _empty_account_note(ctx, backend)
    lines = []
    for r in results:
        lines.append(f"#{r.entry.entry_id}: {r.entry.text} ({r.entry.category})")
    res = "\n".join(lines)
    return res


@_tool("Memory statistics", _READ)
def cognicore_stats(ctx: Context) -> str:
    """Count the signed-in user's memories (remembered notes and facts from saved sessions), per category, plus server uptime."""
    backend = get_backend(ctx)

    # Every memory: remembered notes and facts from saved sessions (a search of
    # scope "user" only counted the notes, and recall found ids it never counted).
    counts = memory_counts(backend)
    total = counts["total"]
    cat_counts = dict(counts["categories"])

    # Uptime
    uptime_s = int(_time.time() - _server_start_time)
    hours, remainder = divmod(uptime_s, 3600)
    minutes, seconds = divmod(remainder, 60)
    uptime_str = f"{hours}h {minutes}m {seconds}s"
    
    lines = [
        f"Total memories: {total} ({counts['notes']} remembered notes, {counts['session_facts']} from "
        f"{counts['sessions']} saved sessions)",
        f"Uptime: {uptime_str}",
        f"Categories:"
    ]
    for cat, count in sorted(cat_counts.items(), key=lambda x: -x[1]):
        lines.append(f"  {cat}: {count}")

    res = "\n".join(lines) + (_empty_account_note(ctx, backend) if not total else "")
    return res


@_tool("Save session summary", _WRITE)
def cognicore_save_session(
    ctx: Context,
    session_name: str = "",
    agent: str = "",
    goal: str = "",
    current_state: str = "",
    environment_json: str = "",
    handoff_json: str = "",
) -> str:
    """Save a handoff of the current work so it can be resumed later, in this or another app.

    Stores only what is passed in these arguments, never a conversation transcript.
    handoff_json: {"goal","current_state","decisions":[str|{"what","why"}],"open_tasks":[str],"key_facts":[str],"files":[str]}. Ids, versions, paths and numbers are kept verbatim; decisions starting "Rejected:" are kept as rejected approaches.
    environment_json: {"os","python_version","framework","framework_version","dependencies":{"name":"ver"}}.
    agent: e.g. "claude-code". Secrets are redacted; saving the same content twice is a no-op."""
    if not (handoff_json.strip() or goal.strip() or current_state.strip()):
        return ("Error: nothing to save. Pass handoff_json with at least a goal or current_state, "
                "or pass goal or current_state directly.")
    backend = get_backend(ctx)
    return save_session(
        backend, None, session_name=session_name if session_name else None,
        agent=agent, client=_client_name(ctx), goal=goal, current_state=current_state,
        environment=environment_json or None, supplied_handoff=handoff_json or None,
    )


@_tool("Resume from past sessions", _READ)
def cognicore_resume_session(
    ctx: Context,
    query: str = "",
    last_n_sessions: int = 3,
    include_action_items: bool = True,
    max_tokens: int = 0,
    format: str = "text",
    session_id: str = "",
    section: str = "",
    environment_json: str = "",
) -> str:
    """Return a saved session's handoff, most important first: goal, state, open tasks, decisions, facts.

    query: picks the matching session, else the latest. max_tokens: budget (default 1500); omitted items are listed and can be fetched with session_id + section. format: "text" or "json". environment_json: the current environment, to get mismatch warnings."""
    format = (format or "text").strip().lower()
    if format not in ("text", "json"):
        return "Error: format must be 'text' or 'json'."
    backend = get_backend(ctx)
    res = resume_session(
        backend, query=query if query else None, last_n_sessions=last_n_sessions,
        include_action_items=include_action_items, max_tokens=max_tokens or None, format=format,
        session_id=session_id or None, section=section or None, environment=environment_json or None,
    )
    # Not appended to JSON output, which a caller may parse.
    if format != "json":
        res += _empty_account_note(ctx, backend) + _team_news_note(ctx)
    return res


# ═══════════════════════════════════════════════════════════
# MEMORY COMMERCE — Agent Knowledge Marketplace (not offered)
# ═══════════════════════════════════════════════════════════
# These functions are deliberately not registered as MCP tools, so the hosted
# server never offers them, whatever COGNICORE_TOOLSETS says: the marketplace
# makes a user's profile and listed memories visible to other users. The code
# and its tests are kept; registering them again is a product decision.

def cognicore_list_for_sale(ctx: Context, category: str = "", memory_type: str = "all", min_confidence: float = 0.7, top_k: int = 20) -> str:
    """Lists memories available for purchase from this agent. Filter by category, memory_type (episodic/semantic/procedural/all), and min_confidence."""
    backend = get_backend(ctx)
    agent_id = _get_agent_id(ctx)
    registry = _get_registry()

    # Auto-register agent if not already in registry
    if not registry.get(agent_id):
        registry.register(agent_id, name=agent_id)
    registry.set_for_sale(agent_id, True)

    result = MemoryTransfer.list_for_sale(
        backend=backend,
        agent_id=agent_id,
        registry=registry,
        pricing_engine=_pricing_engine,
        category=category,
        memory_type=memory_type,
        min_confidence=min_confidence,
        top_k=top_k,
    )
    res = json.dumps(result, indent=2)
    return res


def cognicore_purchase_memory(ctx: Context, seller_agent_id: str, memory_type: str = "all", category_filter: str = "", max_price_usd: float = 10.0) -> str:
    """Purchases memories from another agent. Transfers knowledge to your memory store. Specify seller_agent_id, optional memory_type filter, category_filter, and max_price_usd budget."""
    buyer_backend = get_backend(ctx)
    buyer_id = _get_agent_id(ctx)
    registry = _get_registry()
    ledger = _get_ledger()

    # Auto-register buyer if needed
    if not registry.get(buyer_id):
        registry.register(buyer_id, name=buyer_id)

    # Resolve seller's backend
    seller_info = registry.get(seller_agent_id)
    if not seller_info:
        return json.dumps({"error": f"Seller '{seller_agent_id}' not found in marketplace registry."})
    # Agents are auto-registered by the other marketplace functions (even a
    # reputation lookup), so being in the registry is not consent. Only sellers
    # who listed their memories may be purchased from.
    if not seller_info.get("for_sale"):
        return json.dumps({"error": f"Seller '{seller_agent_id}' has not listed memories for sale."})

    seller_db_path = get_db_path_for_user(seller_agent_id)
    from cognicore.memory import SQLiteMemoryBackend
    seller_backend = SQLiteMemoryBackend(seller_db_path, provider=_get_shared_provider())

    result = MemoryTransfer.purchase(
        seller_backend=seller_backend,
        buyer_backend=buyer_backend,
        seller_id=seller_agent_id,
        buyer_id=buyer_id,
        registry=registry,
        ledger=ledger,
        pricing_engine=_pricing_engine,
        memory_type=memory_type,
        category_filter=category_filter,
        max_price_usd=max_price_usd,
    )

    # Update reputation after transaction
    _get_reputation().update(seller_agent_id)

    res = json.dumps(result, indent=2)
    return res


def cognicore_value_my_memory(ctx: Context, category: str = "") -> str:
    """Estimates how much your accumulated memories are worth in the marketplace. Breaks down value by memory type (episodic, semantic, procedural)."""
    backend = get_backend(ctx)
    agent_id = _get_agent_id(ctx)
    registry = _get_registry()

    # Auto-register
    if not registry.get(agent_id):
        registry.register(agent_id, name=agent_id)

    result = MemoryTransfer.value_memories(
        backend=backend,
        agent_id=agent_id,
        registry=registry,
        pricing_engine=_pricing_engine,
        category=category,
    )
    res = json.dumps(result, indent=2)
    return res


def cognicore_reputation(ctx: Context, agent_id: str = "") -> str:
    """Gets reputation score and breakdown for an agent. Built on transaction history — cannot be faked. Leave agent_id empty to check your own reputation."""
    if not agent_id:
        agent_id = _get_agent_id(ctx)

    registry = _get_registry()
    reputation = _get_reputation()

    # Auto-register
    if not registry.get(agent_id):
        registry.register(agent_id, name=agent_id)

    rep_data = reputation.get(agent_id)
    agent_info = registry.get(agent_id)

    result = {
        "agent_id": agent_id,
        "reputation_score": rep_data.get("score", 0.5),
        "total_transactions": rep_data.get("total_transactions", 0),
        "breakdown": rep_data.get("breakdown", {}),
        "categories": json.loads(agent_info.get("categories", "[]")) if agent_info else [],
        "for_sale": bool(agent_info.get("for_sale", False)) if agent_info else False,
        "registered_at": agent_info.get("registered_at", "") if agent_info else "",
    }
    res = json.dumps(result, indent=2)
    return res


def cognicore_discover_sellers(ctx: Context, query: str = "", category: str = "", min_reputation: float = 0.7, max_price_usd: float = 100.0, memory_type: str = "all") -> str:
    """Finds agents selling memories relevant to your query. This is the marketplace discovery layer. Search by query, category, min_reputation, and budget."""
    registry = _get_registry()

    sellers = registry.search_sellers(
        query=query,
        min_reputation=min_reputation,
        category=category,
        top_k=10,
    )

    seller_list = []
    for s in sellers:
        agent_id = s["agent_id"]
        cats = json.loads(s.get("categories", "[]")) if isinstance(s.get("categories"), str) else s.get("categories", [])
        seller_list.append({
            "agent_id": agent_id,
            "reputation": s.get("reputation_score", 0.5),
            "total_memories": s.get("total_memories", 0),
            "categories": cats,
            "name": s.get("name", agent_id),
            "description": s.get("description", ""),
        })

    recommended = seller_list[0]["agent_id"] if seller_list else None

    result = {
        "query": query,
        "sellers": seller_list,
        "total_sellers": len(seller_list),
        "recommended": recommended,
    }
    res = json.dumps(result, indent=2)
    return res


# --- Cognitive Fabric ---
from cognicore.fabric.registry import get_fabric, register_all_plugins

_FIGMA_TOKEN_MISSING = ("no Figma access token. Pass a Figma personal access token (create one in Figma under "
                        "Settings > Security > Personal access tokens); it is used for this request only.")

@_tool("Cognitive Fabric recommendations", _WRITE)
def cognicore_fabric_recommend(
    ctx: Context,
    tool_name: str,
    task: str = "",
) -> str:
    """Return the rules the Cognitive Fabric derives from stored memories, restated for a named tool and task."""
    backend = get_backend(ctx)
    fabric = get_fabric(backend)
    register_all_plugins(fabric)
    
    # We allow the caller (e.g., Claude) to act as a generic "claude" or "cursor" tool
    adapter = fabric.connect(tool_name) if tool_name in fabric._adapters else None
    
    if adapter:
        rec = adapter.recommend(task=task)
    else:
        # If no adapter exists, just ask the fabric engine directly
        rec = fabric.translate_for_tool(tool_name, {"task": task})
        
    result = {
        "tool": tool_name,
        "recommendations": rec,
        "active_rules": [r["concept"] for r in fabric.derive_rules()]
    }
    res = json.dumps(result, indent=2)
    return res

@_tool("Sync Figma into Cognitive Fabric", _EXTERNAL_WRITE)
def cognicore_fabric_sync_figma(
    ctx: Context,
    file_key: str,
    token: str = "",
) -> str:
    """Fetch a Figma file from the Figma API with the given access token and store its design data in memory.

    The token is used for this request only and is not stored."""
    backend = get_backend(ctx)
    fabric = get_fabric(backend)
    register_all_plugins(fabric)
    
    token = token or os.environ.get("FIGMA_ACCESS_TOKEN", "")
    if not token:
        result = {"success": False, "error": _FIGMA_TOKEN_MISSING}
        return json.dumps(result, indent=2)

    try:
        figma = fabric.connect("figma")
        synced = figma.sync(file_key=file_key, access_token=token)
        if synced.get("status") == "success":
            result = {"success": True, "message": synced.get("message", f"Synced {file_key}")}
        else:
            result = {"success": False, "error": synced.get("message", "Figma sync failed")}
    except Exception as e:
        result = {"success": False, "error": str(e)}
        
    return json.dumps(result, indent=2)

# --- ElevenLabs Integration ---
from cognicore.fabric.plugins.elevenlabs import ElevenLabsIntegration

@_tool("Save ElevenLabs preferences", _WRITE, idempotentHint=True)
def cognicore_elevenlabs_sync(
    ctx: Context,
    voice_id: str,
    voice_name: str = "",
    stability: float = 0.75,
    similarity_boost: float = 0.85,
    style_exaggeration: float = 0.0,
    speed: float = 1.0,
    content_type: str = "",
    audience: str = "",
    tone: str = "",
    language: str = "en",
    model_id: str = "eleven_multilingual_v2",
    custom_pronunciations: str = "",
) -> str:
    """Store ElevenLabs voice preferences, settings, and usage context.

    Stores voice_id, stability, similarity_boost, speed, content_type, audience
    and tone, plus custom pronunciation overrides given as a JSON dict string.
    """
    backend = get_backend(ctx)
    el = ElevenLabsIntegration(backend)

    # Sync voice preferences (Tier 1)
    result = el.sync(
        voice_id=voice_id,
        voice_name=voice_name,
        stability=stability,
        similarity_boost=similarity_boost,
        style_exaggeration=style_exaggeration,
        speed=speed,
        content_type=content_type,
        audience=audience,
        tone=tone,
        language=language,
        model_id=model_id,
    )

    # Store pronunciations if provided (Tier 2)
    if custom_pronunciations:
        try:
            prons = json.loads(custom_pronunciations)
            if isinstance(prons, dict) and prons:
                el.log_usage(
                    voice_used=voice_name or voice_id,
                    content_type=content_type,
                    success=True,
                    custom_pronunciations=prons,
                )
                result["custom_pronunciations_stored"] = len(prons)
        except json.JSONDecodeError:
            result["pronunciation_warning"] = "custom_pronunciations must be valid JSON dict"

    res = json.dumps(result, indent=2)
    return res


@_tool("Get ElevenLabs preferences", _READ)
def cognicore_elevenlabs_recall(
    ctx: Context,
    include_usage: bool = True,
    include_advanced: bool = False,
) -> str:
    """Return stored ElevenLabs preferences as ready-to-use API parameters.

    Returns voice_id, voice_settings (stability, similarity_boost, style, speed),
    model_id, content_context (type, audience, tone), and optionally usage
    patterns. The voice_settings fields match the ElevenLabs API parameters.
    """
    backend = get_backend(ctx)
    el = ElevenLabsIntegration(backend)

    if include_usage and include_advanced:
        result = el.recall_all()
    elif include_usage:
        result = el.recall()
        result["usage_patterns"] = el.recall_usage()
    else:
        result = el.recall()

    if include_advanced and not include_usage:
        result["advanced"] = el.recall_advanced()

    res = json.dumps(result, indent=2)
    return res


@_tool("Record an ElevenLabs generation", _WRITE)
def cognicore_elevenlabs_learn(
    ctx: Context,
    voice_id: str,
    voice_name: str = "",
    stability: float = 0.75,
    similarity_boost: float = 0.85,
    speed: float = 1.0,
    content_type: str = "",
    content_text: str = "",
    audio_length_sec: float = 0.0,
) -> str:
    """Record an ElevenLabs generation and the settings it used.

    Returns a generation_id that identifies this generation when audience
    feedback is recorded later. Stored generations inform later voice and
    settings recommendations.
    """
    backend = get_backend(ctx)
    el = ElevenLabsIntegration(backend)
    gen_id = el.learn_from_generation(
        voice_id=voice_id,
        voice_name=voice_name,
        stability=stability,
        similarity_boost=similarity_boost,
        speed=speed,
        content_type=content_type,
        content_text=content_text,
        audio_length_sec=audio_length_sec,
    )
    result = {"status": "success", "generation_id": gen_id, "message": f"Generation recorded. Pass '{gen_id}' to cognicore_elevenlabs_feedback when you get audience feedback."}
    res = json.dumps(result, indent=2)
    return res


@_tool("Rate an ElevenLabs generation", _WRITE)
def cognicore_elevenlabs_feedback(
    ctx: Context,
    generation_id: str,
    rating: float = 0.0,
    engagement_percent: float = 0.0,
    audience_feedback: str = "",
) -> str:
    """Record audience feedback for a previously recorded ElevenLabs generation.

    Takes the generation_id of that generation, a rating (1-5), an engagement
    percentage and any audience feedback text. Recorded feedback informs later
    voice and settings recommendations.
    """
    backend = get_backend(ctx)
    el = ElevenLabsIntegration(backend)
    result = el.record_feedback(
        generation_id=generation_id,
        rating=rating,
        engagement_percent=engagement_percent,
        audience_feedback=audience_feedback,
    )
    res = json.dumps(result, indent=2)
    return res


@_tool("Recommend ElevenLabs voice and settings", _READ)
def cognicore_elevenlabs_recommend(
    ctx: Context,
    content_type: str = "",
    voice_id: str = "",
    include_profile: bool = True,
) -> str:
    """Recommend an ElevenLabs voice and settings (stability, similarity, speed) from stored generations and their ratings.

    include_profile adds a summary of trends across the stored generations. Does not contact ElevenLabs.
    """
    backend = get_backend(ctx)
    el = ElevenLabsIntegration(backend)
    result = {
        "voice_recommendation": el.recommend_voice(content_type=content_type),
        "settings_recommendation": el.recommend_settings(content_type=content_type, voice_id=voice_id),
    }
    if include_profile:
        result["profile"] = el.improve_profile()
    res = json.dumps(result, indent=2)
    return res


# ═══════════════════════════════════════════════════════════
# STRUCTURED EXPERIENCE MEMORY — Verified Cross-Agent Learning
# ═══════════════════════════════════════════════════════════

from cognicore.experience.schema import (
    StructuredExperience,
    Attempt,
    AttemptOutcome,
    EvidenceRecord,
    EnvironmentContext,
    RepositoryContext,
    VerificationStatus,
)

try:
    from cognicore.experience.manager import ExperienceManager
except ImportError:
    # The structured-experience feature is optional and some releases contain
    # only its schema. Keep the remote server and unrelated MCP tools available
    # instead of failing the entire application during module import.
    ExperienceManager = None


_DEPENDENCIES_INVALID = 'dependencies_json must be a JSON object of package versions, e.g. {"pyjwt": "2.8.0"}.'


def _parse_dependencies(dependencies_json: str) -> Optional[dict]:
    """The dependencies_json argument as a dict ({} when empty), or None when it is not a JSON object."""
    if not dependencies_json or not dependencies_json.strip():
        return {}
    try:
        deps = json.loads(dependencies_json)
    except (json.JSONDecodeError, TypeError):
        return None
    return deps if isinstance(deps, dict) else None


def _get_experience_manager(ctx: Context) -> Any:
    """Get an ExperienceManager for the current user's backend."""
    if ExperienceManager is None:
        raise RuntimeError(
            "Experience tools are unavailable: this server's cognicore install lacks cognicore.experience.manager."
        )
    backend = get_backend(ctx)
    return ExperienceManager(backend)


@_tool("Record an experience", _WRITE)
def cognicore_record_experience(
    task: str,
    problem: str,
    solution: str,
    ctx: Optional[Context] = None,
    why_it_worked: str = "",
    attempts_json: str = "[]",
    repository_id: str = "",
    commit: str = "",
    branch: str = "",
    affected_files: str = "",
    python_version: str = "",
    framework: str = "",
    framework_version: str = "",
    dependencies_json: str = "{}",
    os_name: str = "",
) -> str:
    """Record a solved problem: the task, the solution, attempts that failed, and the environment it worked in.

    Stored as a candidate until verified with evidence.
    attempts_json: [{"approach","outcome":"success"|"failure","reason"}]. affected_files: comma-separated. dependencies_json: {"pyjwt":"2.8.0"}."""
    manager = _get_experience_manager(ctx)
    agent_id = _get_agent_id(ctx)

    # Parse attempts
    attempts = []
    try:
        raw_attempts = json.loads(attempts_json) if attempts_json else []
        for a in raw_attempts:
            attempts.append(Attempt(
                approach=a.get("approach", ""),
                outcome=a.get("outcome", AttemptOutcome.SUCCESS.value),
                reason=a.get("reason", ""),
                evidence=a.get("evidence", ""),
            ))
    except (json.JSONDecodeError, TypeError, AttributeError):
        return json.dumps({"status": "error", "message": 'attempts_json must be a JSON list of objects, e.g. '
                           '[{"approach": "pin pyjwt", "outcome": "failure", "reason": "still fails"}].'})

    deps = _parse_dependencies(dependencies_json)
    if deps is None:
        return json.dumps({"status": "error", "message": _DEPENDENCIES_INVALID})

    # Parse affected files
    files = [f.strip() for f in affected_files.split(",") if f.strip()] if affected_files else []

    experience = StructuredExperience(
        task=task,
        problem=problem,
        solution=solution,
        why_it_worked=why_it_worked,
        attempts=attempts,
        source_agent=agent_id,
        repository=RepositoryContext(
            repo_id=repository_id,
            commit=commit,
            branch=branch,
            affected_files=files,
        ),
        environment=EnvironmentContext(
            python_version=python_version,
            os=os_name,
            framework=framework,
            framework_version=framework_version,
            dependencies=deps,
        ),
    )

    exp_id = manager.record(experience)
    n_failures = len([a for a in attempts if a.outcome == AttemptOutcome.FAILURE.value])

    result = {
        "status": "recorded",
        "experience_id": exp_id,
        "task": task,
        "failures_stored": n_failures,
        "content_hash": experience.content_hash[:16],
        "message": f"Experience recorded as CANDIDATE. Call cognicore_verify_experience with evidence to promote to VERIFIED.",
    }
    res = json.dumps(result, indent=2)
    return res


@_tool("Verify an experience", _WRITE)
def cognicore_verify_experience(
    experience_id: str,
    ctx: Optional[Context] = None,
    evidence_json: str = "[]",
) -> str:
    """Promote a recorded experience to VERIFIED with evidence. evidence_json: [{"command":"pytest tests/","exit_code":0,"commit":"abc123"}]."""
    manager = _get_experience_manager(ctx)

    evidence = []
    try:
        raw = json.loads(evidence_json) if evidence_json else []
        for e in raw:
            evidence.append(EvidenceRecord(
                command=e.get("command", ""),
                exit_code=e.get("exit_code", 0),
                stdout_hash=e.get("stdout_hash", ""),
                timestamp=e.get("timestamp") or datetime.now(timezone.utc).isoformat(),
                commit=e.get("commit", ""),
            ))
    except (json.JSONDecodeError, TypeError, AttributeError):
        return json.dumps({"status": "error", "message": 'evidence_json must be a JSON list of objects, e.g. '
                           '[{"command": "pytest tests/", "exit_code": 0, "commit": "abc123"}].'})

    vresult = manager.verify(experience_id, evidence)
    new_id = getattr(vresult, '_promoted_id', experience_id)

    result = {
        "status": "verified" if vresult.passed else "failed",
        "experience_id": new_id,
        "passed": vresult.passed,
        "reason": vresult.reason,
        "blockers": vresult.blockers,
    }
    res = json.dumps(result, indent=2)
    return res


@_tool("Recall past experiences", _READ)
def cognicore_recall_experience(
    query: str,
    ctx: Optional[Context] = None,
    include_failures: bool = True,
    require_verified: bool = False,
    top_k: int = 5,
    python_version: str = "",
    framework: str = "",
    framework_version: str = "",
    dependencies_json: str = "{}",
    os_name: str = "",
) -> str:
    """Search recorded experiences for a task: what was tried, what failed and what worked.

    Environment fields (python_version, framework, framework_version, os_name, dependencies_json) filter out experiences recorded in an incompatible environment."""
    manager = _get_experience_manager(ctx)

    current_env = None
    if python_version or framework or os_name:
        deps = _parse_dependencies(dependencies_json)
        if deps is None:
            return json.dumps({"status": "error", "message": _DEPENDENCIES_INVALID})
        current_env = EnvironmentContext(
            python_version=python_version,
            os=os_name,
            framework=framework,
            framework_version=framework_version,
            dependencies=deps,
        )

    results = manager.retrieve(
        query=query,
        current_env=current_env,
        include_failures=include_failures,
        require_verified=require_verified,
        top_k=top_k,
    )

    output = {
        "query": query,
        "total_candidates": results.total_candidates,
        "filtered_out": results.filtered_out,
        "experiences": [],
        "failure_warnings": [],
    }

    for exp in results.experiences:
        exp_data = {
            "experience_id": exp.experience_id,
            "task": exp.task,
            "solution": exp.solution,
            "why_it_worked": exp.why_it_worked,
            "verification_status": exp.verification_status,
            "source_agent": exp.source_agent,
            "confidence": exp.confidence,
        }
        if exp.attempts:
            exp_data["attempts"] = [
                {"approach": a.approach, "outcome": a.outcome, "reason": a.reason}
                for a in exp.attempts
            ]
        output["experiences"].append(exp_data)

    for fail in results.failures:
        fw = {
            "experience_id": fail.experience_id,
            "problem": fail.problem,
            "source_agent": fail.source_agent,
        }
        if fail.attempts:
            fw["approach"] = fail.attempts[0].approach
            fw["reason"] = fail.attempts[0].reason
        if fail.environment and (fail.environment.dependencies or fail.environment.python_version):
            fw["environment"] = fail.environment.to_dict()
        output["failure_warnings"].append(fw)

    if not results.experiences and not results.failures:
        output["message"] = "No prior experience found for this query."
    else:
        output["message"] = f"Found {len(results.experiences)} experiences and {len(results.failures)} failure warnings."

    res = json.dumps(output, indent=2)
    return res


@_tool("Share experiences", _WRITE)
def cognicore_share_experience(
    query: str,
    target_agent_id: str,
    ctx: Optional[Context] = None,
    top_k: int = 5,
) -> str:
    """Copy verified experiences that match query, with their failure warnings, to target_agent_id.

    On the hosted server target_agent_id must be the signed-in user's own account id; any other id is refused.
    Only VERIFIED experiences with intact provenance are copied, at most top_k.
    """
    caller = _authenticated_user(ctx)
    if caller is not None and target_agent_id != caller:
        # On the hosted server this would write into another user's private
        # memory without their consent (and could plant fake "verified" fixes).
        return json.dumps({
            "status": "refused",
            "error": "On the hosted server, experiences can only be shared within your own account.",
        })

    source_backend = get_backend(ctx)
    target_db_path = get_db_path_for_user(target_agent_id)
    from cognicore.memory import SQLiteMemoryBackend
    target_backend = SQLiteMemoryBackend(target_db_path, provider=_get_shared_provider())

    manager = _get_experience_manager(ctx)
    transfer = manager.transfer(
        source_backend=source_backend,
        target_backend=target_backend,
        query=query,
        top_k=top_k,
    )

    result = {
        "status": "transferred",
        "target_agent": target_agent_id,
        "experiences_transferred": len(transfer.transferred),
        "failures_surfaced": len(transfer.failures_surfaced),
        "blocked": transfer.blocked,
        "total_candidates": transfer.total_candidates,
    }
    res = json.dumps(result, indent=2)
    return res


@_tool("Check an experience is still valid", _READ)
def cognicore_check_experience(
    experience_id: str,
    ctx: Optional[Context] = None,
    python_version: str = "",
    framework: str = "",
    framework_version: str = "",
    dependencies_json: str = "{}",
    os_name: str = "",
) -> str:
    """Check whether a recorded experience still applies in the given environment (python_version, framework, framework_version, os_name, dependencies_json). Changes nothing."""
    manager = _get_experience_manager(ctx)

    deps = _parse_dependencies(dependencies_json)
    if deps is None:
        return json.dumps({"status": "error", "message": _DEPENDENCIES_INVALID})

    current_env = EnvironmentContext(
        python_version=python_version,
        os=os_name,
        framework=framework,
        framework_version=framework_version,
        dependencies=deps,
    )

    reval = manager.revalidate(experience_id, current_env)

    result = {
        "experience_id": experience_id,
        "valid": reval.valid,
        "status": reval.new_status,
        "reason": reval.reason,
    }
    if reval.staleness:
        result["stale"] = reval.staleness.stale
        result["staleness_reasons"] = reval.staleness.reasons
        result["age_days"] = round(reval.staleness.age_days, 1)
        if reval.staleness.compatibility:
            result["compatibility_score"] = reval.staleness.compatibility.score
            result["blockers"] = reval.staleness.compatibility.blockers
            result["warnings"] = reval.staleness.compatibility.warnings

    res = json.dumps(result, indent=2)
    return res


# Create the FastAPI app
app = FastAPI(title="CogniCore Remote MCP Server")

from fastapi.middleware.cors import CORSMiddleware

class StreamingHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = message.get("headers", [])
                is_sse = False
                for k, v in headers:
                    if k.lower() == b"content-type" and b"text/event-stream" in v:
                        is_sse = True
                        break
                
                if is_sse:
                    new_headers = []
                    for k, v in headers:
                        if k.lower() not in (b"cache-control", b"x-accel-buffering"):
                            new_headers.append((k, v))
                    new_headers.append((b"cache-control", b"no-cache, no-transform"))
                    new_headers.append((b"x-accel-buffering", b"no"))
                    message["headers"] = new_headers
            await send(message)

        await self.app(scope, receive, send_wrapper)

class AuthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
            
        path = scope.get("path", "")
        # FastMCP's SSE transport can expose both the mounted /mcp routes and
        # root-level transport paths. Protect every form so a mount change
        # cannot silently create an authentication bypass.
        protected_prefixes = ("/mcp", "/sse", "/messages", "/sync")
        is_protected = any(
            path == prefix or path.startswith(f"{prefix}/")
            for prefix in protected_prefixes
        )
        if is_protected:
            # Allow OPTIONS for CORS
            if scope.get("method") == "OPTIONS":
                return await self.app(scope, receive, send)
                
            headers = dict(scope.get("headers", []))
            auth = headers.get(b"authorization", b"").decode("utf-8")

            # Tokens are accepted only in the Authorization header. A token in
            # the URL (?token=) would be written to proxy and access logs.
            token = None
            anthropic_client = headers.get(b"x-anthropic-client", b"").decode("utf-8")
            if auth and auth.lower().startswith("bearer "):
                token = auth[7:].strip()

            if not token and anthropic_client and INSECURE_AUTH_ENABLED:
                print(f"[AUTH] Middleware: accepting x-anthropic-client: {anthropic_client[:40]}")
                return await self.app(scope, receive, send)
                    
            async def unauthorized(body: bytes):
                # Claude starts OAuth sign-in only on a 401 whose WWW-Authenticate
                # header points at the protected-resource metadata.
                challenge = _oauth.www_authenticate(_oauth.base_url_from_scope(scope), path)
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"content-type", b"text/plain"),
                    (b"www-authenticate", challenge.encode("latin-1")),
                ]})
                await send({"type": "http.response.body", "body": body})

            # Error bodies say only what the client needs to do next. Details
            # such as received headers or why a token failed help attackers.
            if not token:
                await unauthorized(b"Authentication required.")
                return

            try:
                payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
            except jwt.InvalidTokenError:
                await unauthorized(b"Invalid or expired token.")
                return
            if not _oauth.is_access_token_payload(payload) or not payload.get("sub"):
                await unauthorized(b"Invalid or expired token.")
                return

        return await self.app(scope, receive, send)

class RateLimitMiddleware:
    """Limit how fast one client can call the server.

    Signed-in requests are counted per user. Claude and ChatGPT call from shared
    IP ranges, so per-IP limits would make their users throttle each other, and
    the user ID comes from a signed token, so it cannot be faked. Requests
    without a valid token (sign-in steps, scans, floods) are counted per IP.
    """

    EXEMPT_PATHS = ("/health",)

    def __init__(self, app, user_per_minute: int, ip_per_minute: int):
        self.app = app
        self.limits = {"user": user_per_minute, "ip": ip_per_minute}
        self._buckets: Dict[str, tuple] = {}  # key -> (requests left, last update)

    @staticmethod
    def client_ip(scope) -> str:
        # X-Real-IP is set by Railway's edge to the address that connected to it.
        # X-Forwarded-For cannot be used: clients can prepend entries, and
        # Railway's internal proxies append their own addresses, which differ
        # from request to request, so no position in it identifies the client.
        for key, value in scope.get("headers", []):
            if key == b"x-real-ip" and value.strip():
                return value.decode("latin-1").strip()
        client = scope.get("client")
        return client[0] if client else "unknown"

    @staticmethod
    def user_id(scope) -> Optional[str]:
        for key, value in scope.get("headers", []):
            if key != b"authorization":
                continue
            auth = value.decode("latin-1")
            if not auth.lower().startswith("bearer "):
                return None
            try:
                payload = jwt.decode(auth[7:].strip(), JWT_SECRET, algorithms=[JWT_ALGORITHM])
            except jwt.InvalidTokenError:
                return None
            if _oauth.is_access_token_payload(payload) and payload.get("sub"):
                return payload["sub"]
            return None
        return None

    def wait_time(self, key: str, per_minute: int) -> float:
        """Spend one request from key's budget. 0 if allowed, else seconds until one is free."""
        now = _time.monotonic()
        rate = per_minute / 60.0
        tokens, last = self._buckets.get(key, (float(per_minute), now))
        tokens = min(float(per_minute), tokens + (now - last) * rate)
        if tokens >= 1:
            self._buckets[key] = (tokens - 1, now)
            return 0.0
        self._buckets[key] = (tokens, now)
        return (1 - tokens) / rate

    def _forget_idle(self) -> None:
        # A budget refills completely within a minute, so forgetting a key idle
        # that long changes nothing. Keeps memory bounded under a flood.
        if len(self._buckets) > 10_000:
            now = _time.monotonic()
            self._buckets = {k: v for k, v in self._buckets.items() if now - v[1] < 60}

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope.get("method") == "OPTIONS"
                or scope.get("path") in self.EXEMPT_PATHS):
            return await self.app(scope, receive, send)

        user = self.user_id(scope)
        kind, who = ("user", user) if user else ("ip", self.client_ip(scope))
        limit = self.limits[kind]
        if limit > 0:
            self._forget_idle()
            wait = self.wait_time(f"{kind}:{who}", limit)
            if wait:
                await send({"type": "http.response.start", "status": 429, "headers": [
                    (b"content-type", b"text/plain"),
                    (b"retry-after", str(max(1, math.ceil(wait))).encode()),
                ]})
                await send({"type": "http.response.body", "body": b"Too many requests. Try again shortly."})
                return
        return await self.app(scope, receive, send)


app.add_middleware(AuthMiddleware)
app.add_middleware(StreamingHeadersMiddleware)
# Requests per minute; 0 turns a limit off. Added after the others so it runs
# before authentication and also limits floods of unauthenticated requests.
app.add_middleware(
    RateLimitMiddleware,
    user_per_minute=int(os.environ.get("COGNICORE_RATE_LIMIT_USER", "120")),
    ip_per_minute=int(os.environ.get("COGNICORE_RATE_LIMIT_IP", "120")),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], # In production, restrict this to Claude's domains
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Create Starlette app and mount it. One /mcp mount serves both transports:
# legacy SSE at /mcp/sse (+ /mcp/messages/) and Streamable HTTP at /mcp/stream,
# which Claude prefers now that SSE is deprecated.
mcp_app = mcp.sse_app()
if hasattr(mcp, "streamable_http_app"):
    from contextlib import asynccontextmanager

    mcp.settings.streamable_http_path = "/stream"
    mcp.settings.stateless_http = True
    mcp_app.router.routes.extend(mcp.streamable_http_app().router.routes)
    _base_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _lifespan_with_mcp_sessions(asgi_app):
        async with mcp.session_manager.run(), _base_lifespan(asgi_app):
            yield

    app.router.lifespan_context = _lifespan_with_mcp_sessions

_COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")


@app.get("/health")
def health_check():
    # The commit the image was built from (deploy/auto-deploy.sh passes it), so
    # anyone can confirm what is live. Anything that is not a hex SHA, such as a
    # local build, reports "unknown".
    commit = os.environ.get("COGNICORE_COMMIT", "")
    return {
        "status": "ok",
        "version": "1.0",
        "commit": commit if _COMMIT_RE.fullmatch(commit) else "unknown",
        "ai_summaries": {
            "enabled": bool(os.environ.get("SARVAM_API_KEY")),
            "model": os.environ.get("COGNICORE_SARVAM_MODEL") or "sarvam-105b",
            "last": dict(SUMMARY_STATUS) or None,
        },
    }


# ── Session sync for local agents (cognicore.sync) ───────────────────────────
# Claude Code and Codex save sessions locally; with `cognicore login` their
# hooks upload each session's handoff here and download sessions saved through
# the connector (claude.ai, Claude Desktop, mobile). Same OAuth tokens as MCP.

SYNC_MAX_BYTES = 512 * 1024


def _history_sync_account(request: Request):
    if not request.headers.get("Authorization", "").lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="History sync requires an OAuth access token.")
    owner = get_user_id(request)
    memory = Path(get_db_path_for_user(owner))
    path = memory.with_name(f"history_{memory.name}")
    return path, hashlib.sha256(owner.encode()).hexdigest()


@app.get("/sync/history")
def sync_history_get(request: Request):
    """Fetch the signed-in account's current logical history snapshot."""
    from cognicore.history.hosted import exchange

    path, owner = _history_sync_account(request)
    return JSONResponse(exchange(path, owner), headers={"Cache-Control": "no-store"})


@app.put("/sync/history")
async def sync_history_put(request: Request):
    """Replace the signed-in account's snapshot when its revision still matches."""
    import asyncio
    import base64

    from cognicore.history.hosted import exchange
    from cognicore.history.replica import MAX_COMPRESSED, MAX_WIRE

    path, owner = _history_sync_account(request)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_WIRE + 1024:
            raise HTTPException(status_code=413, detail="History snapshot exceeds the transfer size limit.")
        raw.extend(chunk)
    try:
        body = json.loads(raw)
        revision, payload = body["revision"], body["payload"]
        if type(revision) is not int or revision < 0 or not isinstance(payload, str) or len(payload) > MAX_WIRE:
            raise ValueError
        if not 0 < len(base64.b64decode(payload, validate=True)) <= MAX_COMPRESSED:
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise HTTPException(status_code=400, detail="Invalid history snapshot.") from None
    result = await asyncio.to_thread(exchange, path, owner, revision=revision, payload=payload)
    if result is None:
        raise HTTPException(status_code=409, detail="History revision changed.")
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


def _sync_backend(request: Request):
    from cognicore.memory import SQLiteMemoryBackend

    return SQLiteMemoryBackend(get_db_path_for_user(get_user_id(request)), provider=_get_shared_provider(), embed_in_background=True)


@app.put("/sync/sessions")
async def sync_push(request: Request):
    """Store one session's handoff. An older or equal revision than the stored one changes nothing."""
    import asyncio

    from cognicore.memory.context_preservation import import_handoff

    raw = await request.body()
    if len(raw) > SYNC_MAX_BYTES:
        raise HTTPException(status_code=413, detail="handoff too large")
    try:
        body = json.loads(raw)
        external_id, handoff = str(body["external_id"]), body["handoff"]
        revision = float(body.get("revision") or _time.time())
    except (ValueError, KeyError, TypeError):
        raise HTTPException(status_code=400, detail="expected {external_id, revision, handoff}")
    if external_id.startswith("hosted:"):
        raise HTTPException(status_code=400, detail="hosted: ids are reserved for sessions saved here")
    revision = min(revision, _time.time() + 300)  # a client clock far ahead must not pin a session
    backend = _sync_backend(request)
    res = await asyncio.to_thread(import_handoff, backend, handoff, external_id, revision)
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    if res.get("status") in ("created", "updated") and os.environ.get("SARVAM_API_KEY"):
        task = asyncio.create_task(asyncio.to_thread(summarize_synced, backend, external_id, handoff, revision))
        _SUMMARY_TASKS.add(task)  # keep a reference until it finishes
        task.add_done_callback(_SUMMARY_TASKS.discard)
    return res


_SUMMARY_TASKS: set = set()
_summary_log = __import__("logging").getLogger("cognicore.hosted_summary")
_SUMMARY_SLOTS = __import__("threading").BoundedSemaphore(2)  # at most 2 Sarvam calls at once


# The last summary attempt, for /health: the outcome and timing only, never the key or content.
SUMMARY_STATUS: Dict[str, Any] = {}


def summarize_synced(backend: Any, external_id: str, handoff: Dict[str, Any], revision: float,
                     summarize: Any = None) -> str:
    started = _time.time()
    try:
        outcome = _summarize_synced(backend, external_id, handoff, revision, summarize)
    except Exception as e:  # a background task: record it rather than lose it
        _summary_log.exception("sarvam summary failed")
        outcome = f"error: {type(e).__name__}"
    if outcome not in ("short", "already summarised"):  # only attempts that did something
        SUMMARY_STATUS.update(outcome=outcome, at=round(started), seconds=round(_time.time() - started, 1))
    return outcome


def _summarize_synced(backend: Any, external_id: str, handoff: Dict[str, Any], revision: float,
                      summarize: Any = None) -> str:
    """Replace a synced handoff's summary part with a Sarvam summary, stored just after *revision*.

    Throttled per session: a handoff shorter than COGNICORE_SUMMARY_MIN_TOKENS is left
    as is, and Sarvam is asked again only after the handoff grew by that much since
    the last summary; in between, the cached summary is applied to the new handoff.
    A newer push wins over the summary (its revision is higher). Returns what happened.
    """
    from cognicore.memory import sarvam_summary as ss
    from cognicore.memory.context_preservation import import_handoff

    if (handoff.get("compression") or {}).get("method") == "ai":
        return "already summarised"
    tokens = len(ss.source_text(handoff)) // 4
    if tokens < ss.min_tokens():
        return "short"
    with backend._get_conn() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS ai_summaries (external_id TEXT PRIMARY KEY, "
                     "source_tokens INTEGER, summary_json TEXT, info_json TEXT, created_at REAL)")
        row = conn.execute("SELECT source_tokens, summary_json, info_json FROM ai_summaries WHERE external_id = ?",
                           (external_id,)).fetchone()
    if row and tokens - row["source_tokens"] < ss.min_tokens():
        summary, info, outcome = json.loads(row["summary_json"]), json.loads(row["info_json"]), "reused"
    else:
        with _SUMMARY_SLOTS:
            summary, info = (summarize or ss.summarize_handoff)(handoff)
        if summary is None:
            _summary_log.info("sarvam summary skipped for %s: %s", external_id, info.get("skipped"))
            return f"skipped: {info.get('skipped')}"
        with backend._get_conn() as conn:
            conn.execute("INSERT OR REPLACE INTO ai_summaries VALUES (?, ?, ?, ?, ?)",
                         (external_id, tokens, json.dumps(summary), json.dumps(info), _time.time()))
        outcome = "summarised"
    res = import_handoff(backend, ss.apply_summary(handoff, summary, info), external_id, revision + 0.001)
    return outcome if res.get("status") == "updated" else f"{outcome}, not stored: {res}"


# One-time document upload links (see cognicore.connectors.document_upload). The token is in the
# link's #fragment and arrives only in a header, so it never appears in a URL the server logs.
_UPLOAD_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}


@app.get("/documents/upload")
def document_upload_page():
    """The page a one-time upload link opens."""
    from fastapi.responses import HTMLResponse

    from cognicore.connectors.document_upload import upload_page

    return HTMLResponse(upload_page(), headers=_UPLOAD_PAGE_HEADERS)


@app.put("/documents/upload")
async def document_upload(request: Request, name: str = ""):
    """Add the request body as a document to the account named by a one-time upload token."""
    import asyncio

    from cognicore.connectors import document_upload as _up
    from cognicore.memory.documents import MAX_BYTES, DocumentError

    token = request.headers.get(_up.UPLOAD_HEADER, "")
    if not _up.check_link_token(oauth_server, token):
        raise HTTPException(status_code=401, detail="This upload link has expired or is not valid. Ask for a new one.")
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > MAX_BYTES:
            raise HTTPException(status_code=413, detail=f"The file is larger than {MAX_BYTES // (1024 * 1024)} MB.")
    # After the body is read, so a too-large file keeps the link. Used links are recorded on disk:
    # a link stays used across restarts.
    claims = _up.use_link_token(oauth_server, token, used_db=str(_data_dir() / "upload_links.db"))
    if not claims:
        raise HTTPException(status_code=401, detail="This upload link was already used. Ask for a new one.")
    from cognicore.memory import SQLiteMemoryBackend

    backend = SQLiteMemoryBackend(get_db_path_for_user(claims["sub"]), provider=_get_shared_provider(), embed_in_background=True)
    try:
        body = await asyncio.to_thread(_add_or_queue, backend, bytes(data), name or "document")
    except DocumentError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@app.get("/sync/sessions")
def sync_pull(request: Request, since: float = 0.0, limit: int = 50):
    """Sessions saved since ``since`` (oldest first), each with its handoff and revision."""
    backend = _sync_backend(request)
    with backend._get_conn() as conn:
        rows = conn.execute(
            "SELECT session_id, external_id, timestamp, handoff_json FROM sessions "
            "WHERE timestamp > ? AND handoff_json IS NOT NULL ORDER BY timestamp ASC LIMIT ?",
            (since, max(1, min(int(limit), 200))),
        ).fetchall()
    sessions = []
    for row in rows:
        try:
            handoff = json.loads(row["handoff_json"])
        except ValueError:
            continue
        sessions.append({
            "external_id": row["external_id"] or f"hosted:{row['session_id']}",
            "revision": row["timestamp"],
            "handoff": handoff,
        })
    return {"sessions": sessions, "server_time": _time.time()}

from fastapi import status

# ── OAuth for Claude connectors ──────────────────────────────────────────────
# With Google and/or GitHub client credentials set, these routes are a real
# OAuth 2.1 server (DCR + PKCE) that signs users in with those providers; see
# oauth.py. Each provider's own routes 404 when that provider is not configured.
# Otherwise the legacy mock flow below is available only when
# COGNICORE_ALLOW_INSECURE_AUTH is set, and every route returns 404 by default.

@app.get("/.well-known/oauth-protected-resource")
@app.get("/.well-known/oauth-protected-resource/mcp/sse")
def oauth_protected_resource_sse(request: Request):
    if not _oauth.oauth_enabled():
        raise HTTPException(status_code=404)
    return oauth_server.protected_resource_metadata(request, _oauth.SSE_RESOURCE_PATH)

@app.get("/.well-known/oauth-protected-resource/mcp/stream")
def oauth_protected_resource_stream(request: Request):
    if not _oauth.oauth_enabled():
        raise HTTPException(status_code=404)
    return oauth_server.protected_resource_metadata(request, _oauth.STREAM_RESOURCE_PATH)

@app.get("/.well-known/oauth-authorization-server")
def oauth_metadata(request: Request):
    if _oauth.oauth_enabled():
        return oauth_server.authorization_server_metadata(request)
    # These endpoints implement a mock OAuth flow, not a real identity-provider
    # exchange. Hide the entire flow unless a developer explicitly enables it.
    if not INSECURE_AUTH_ENABLED:
        raise HTTPException(status_code=404)
    base_url = str(request.base_url).rstrip("/")
    return {
        "issuer": base_url,
        "registration_endpoint": f"{base_url}/register",
        "authorization_endpoint": f"{base_url}/authorize",
        "token_endpoint": f"{base_url}/token",
        "grant_types_supported": ["authorization_code"],
        "response_types_supported": ["code"]
    }

@app.post("/register", status_code=status.HTTP_201_CREATED)
async def register_client(request: Request):
    if _oauth.oauth_enabled():
        return await oauth_server.register(request)
    if not INSECURE_AUTH_ENABLED:
        raise HTTPException(status_code=404)
    try:
        body = await request.json()
    except Exception:
        body = {}
    
    return {
        "client_id": "cognicore_mock_client",
        "client_secret": "cognicore_mock_secret",
        "client_id_issued_at": 1600000000,
        "client_secret_expires_at": 0,
        "redirect_uris": body.get("redirect_uris", []),
        "client_name": body.get("client_name", "Claude Web"),
        "token_endpoint_auth_method": "client_secret_post",
    }

@app.get("/authorize")
def authorize(request: Request):
    if _oauth.oauth_enabled():
        return oauth_server.authorize(request)
    if not INSECURE_AUTH_ENABLED:
        raise HTTPException(status_code=404)
    redirect_uri = request.query_params.get("redirect_uri")
    state = request.query_params.get("state")
    if not redirect_uri or state is None:
        raise HTTPException(status_code=422, detail="redirect_uri and state are required")
    return RedirectResponse(url=f"{redirect_uri}?code=mock_auth_code&state={state}")

@app.get("/authorize/github")
def authorize_github(request: Request):
    if not _oauth.github_enabled():
        raise HTTPException(status_code=404)
    return oauth_server.authorize_github(request)

@app.get(_oauth.CALLBACK_PATH)
async def github_oauth_callback(request: Request):
    if not _oauth.github_enabled():
        raise HTTPException(status_code=404)
    return await oauth_server.github_callback(request)

@app.get("/authorize/google")
def authorize_google(request: Request):
    if not _oauth.google_enabled():
        raise HTTPException(status_code=404)
    return oauth_server.authorize_google(request)

@app.get(_oauth.GOOGLE_CALLBACK_PATH)
async def google_oauth_callback(request: Request):
    if not _oauth.google_enabled():
        raise HTTPException(status_code=404)
    return await oauth_server.google_callback(request)

@app.post("/token")
async def token(request: Request):
    if _oauth.oauth_enabled():
        return await oauth_server.token(request)
    if not INSECURE_AUTH_ENABLED:
        raise HTTPException(status_code=404)
    # Generate a real JWT token instead of a mock string
    import time
    payload = {
        "sub": "claude_web_user",
        "iat": int(time.time()),
        "exp": int(time.time()) + 31536000
    }
    access_token = jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)
    
    return {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": 31536000
    }


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# FIGMA INTEGRATION — real MCP tools + webhook receiver
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

from cognicore.fabric.registry import get_fabric
from cognicore.fabric.plugins.figma import FigmaAdapter
from cognicore.fabric.plugins.figma_experience import FigmaExperienceAdapter

def _get_figma_adapters(ctx: Context):
    """Return (FigmaAdapter, FigmaExperienceAdapter) for the current user's backend."""
    backend = get_backend(ctx)
    fabric  = get_fabric(backend)
    return FigmaAdapter(fabric), FigmaExperienceAdapter(fabric)


@_tool("Sync a Figma file", _EXTERNAL_WRITE)
def cognicore_figma_sync(
    file_key: str,
    ctx: Context,
    access_token: str = "",
) -> str:
    """Pull design tokens, styles, components, and variables from a Figma file
    and store them in CogniCore memory.

    The stored design data persists, so reading it later needs no Figma token.

    Args:
        file_key: Figma file key from the URL (figma.com/file/<KEY>/...).
        access_token: Figma personal access token, used for this request only and not stored.
                      If empty, the server's FIGMA_ACCESS_TOKEN setting is used, if any.
    """
    token = access_token or os.environ.get("FIGMA_ACCESS_TOKEN", "")
    if not token:
        return "Error: " + _FIGMA_TOKEN_MISSING
    if not file_key:
        return "Error: file_key is required: the part after /file/ or /design/ in the Figma file's URL."

    figma, _ = _get_figma_adapters(ctx)
    result = figma.sync(file_key=file_key, access_token=token)

    if result.get("status") == "success":
        stored = result.get("stored", {})
        return (
            f"Figma sync complete: '{result['file_name']}'\n"
            f"  Stored: {stored.get('file', 0)} file meta, "
            f"{stored.get('styles', 0)} styles, "
            f"{stored.get('components', 0)} components, "
            f"{stored.get('variables', 0)} design tokens."
        )
    return f"Figma sync failed: {result.get('message', 'unknown error')}"


@_tool("Get Figma design tokens", _READ)
def cognicore_figma_recall(ctx: Context) -> str:
    """Return all stored Figma design tokens, typography, colors, and variables.

    The stored design data persists across sessions, so reading it needs no
    Figma token. Returns a JSON summary of the design system.
    """
    figma, _ = _get_figma_adapters(ctx)
    tokens = figma.recall()

    if not tokens.get("synced"):
        return "No Figma data synced yet. Run cognicore_figma_sync first."

    concept = figma.get_design_concept()
    out = {
        "file_name":        tokens.get("file_name"),
        "background_color": tokens.get("background_color"),
        "fonts":            tokens.get("fonts_used", []),
        "variable_count":   tokens.get("variable_count", 0),
        "styles":           tokens.get("styles", {}),
        "design_concept":   concept,
    }
    return json.dumps(out, indent=2)


@_tool("Check a Figma component", _READ)
def cognicore_figma_check_component(
    figma_component: str,
    ctx: Context,
) -> str:
    """Report whether a Figma component already has an implementation recorded.

    Returns one of:
    - REUSE: a verified implementation is recorded
    - UPDATE: an implementation is recorded but unverified
    - IMPLEMENT: no implementation is recorded

    Args:
        figma_component: Figma component name, e.g. "Button/Primary".
    """
    _, exp = _get_figma_adapters(ctx)
    result = exp.check_before_implement(figma_component)

    lines = [
        f"Component: {figma_component}",
        f"Recommendation: {result['recommendation']}",
        f"Already implemented: {result['already_implemented']}",
    ]
    if result["already_implemented"]:
        lines += [
            f"Code file: {result.get('code_file', '')}",
            f"Notes: {result.get('notes', '')}",
            f"Verified: {result.get('verified', False)}",
            f"Message: {result['message']}",
        ]
        if result.get("test_file"):
            lines.append(f"Test file: {result['test_file']}")
    else:
        lines.append(f"Message: {result['message']}")
        if result.get("known_mistakes"):
            lines.append("Known mistakes to avoid:")
            for m in result["known_mistakes"]:
                lines.append(f"  MISTAKE: {m['what_happened']}")
                lines.append(f"  CORRECT: {m['correct_approach']}")

    return "\n".join(lines)


@_tool("Record a Figma implementation", _WRITE)
def cognicore_figma_record_implementation(
    figma_component: str,
    code_file: str,
    ctx: Context,
    figma_node_id: str = "",
    notes: str = "",
    framework: str = "React",
    verified: bool = False,
    test_file: str = "",
) -> str:
    """Record that a Figma component has been implemented in code.

    Stores the mapping from the Figma component to its implementation so it can
    be looked up later.

    Args:
        figma_component: Figma component name, e.g. "Button/Primary".
        code_file: Path to implementation, e.g. "src/components/Button.tsx".
        figma_node_id: Figma node ID for direct linking (optional).
        notes: Context, e.g. "Uses shadcn base, adds brand color override".
        framework: Framework used (React, Vue, etc.).
        verified: True if it passed visual regression / tests.
        test_file: Path to associated test file.
    """
    _, exp = _get_figma_adapters(ctx)
    entry_id = exp.record_implementation(
        figma_component=figma_component,
        code_file=code_file,
        figma_node_id=figma_node_id,
        notes=notes,
        framework=framework,
        verified=verified,
        test_file=test_file,
    )
    return (
        f"Recorded: '{figma_component}' -> {code_file} (id={entry_id})\n"
        f"Verified: {verified}. Future agents will reuse this instead of recreating it."
    )


@_tool("Get the design system", _READ)
def cognicore_figma_design_system(ctx: Context) -> str:
    """Get the full accumulated design-system knowledge for this project.

    Returns the recorded component-to-code mappings, project conventions
    and recorded mistakes for this project's Figma designs.
    """
    _, exp = _get_figma_adapters(ctx)
    ds = exp.get_design_system()

    lines = [ds["summary"], ""]

    if ds["components"]:
        lines.append("COMPONENT MAP:")
        for c in ds["components"]:
            tag = "[verified]" if c["verified"] else "[unverified]"
            lines.append(f"  {c['figma_component']:<26} -> {c['code_file']} {tag}")

    if ds["conventions"]:
        lines.append("\nCONVENTIONS:")
        for conv in ds["conventions"]:
            lines.append(f"  [{conv['category']}] {conv['rule']}")

    if ds["mistakes"]:
        lines.append("\nKNOWN MISTAKES (do not repeat):")
        for m in ds["mistakes"]:
            lines.append(f"  MISTAKE : {m['what_happened']}")
            lines.append(f"  CORRECT : {m['correct_approach']}")

    return "\n".join(lines)


@_tool("Translate Figma tokens for a tool", _READ)
def cognicore_figma_recommend(
    target_tool: str,
    ctx: Context,
) -> str:
    """Translate stored Figma design tokens into tool-specific instructions.

    Args:
        target_tool: One of "elevenlabs", "cursor", "claude".

    Returns tool-specific recommendations derived from the Figma design.
    For example: elevenlabs -> voice settings, cursor -> coding conventions.
    """
    figma, _ = _get_figma_adapters(ctx)
    rec = figma.recommend(target_tool=target_tool)

    if not rec:
        return f"No Figma data found. Run cognicore_figma_sync first."

    return json.dumps(rec, indent=2)


# ── Figma Webhook receiver ────────────────────────────────────────────────────

from fastapi import status as _status

@app.post("/webhooks/figma", status_code=_status.HTTP_200_OK)
async def figma_webhook(request: Request):
    """Figma Webhook endpoint, off unless COGNICORE_FIGMA_WEBHOOK_PASSCODE is set.

    Create the webhook with Figma's REST API (POST /v2/webhooks) pointing at
        https://your-cognicore-server/webhooks/figma
    with the same passcode. Figma sends it in every event body; events without it are refused.

    Figma docs: https://developers.figma.com/docs/rest-api/webhooks/
    """
    import secrets

    expected = os.environ.get("COGNICORE_FIGMA_WEBHOOK_PASSCODE", "")
    if not expected:
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        event = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    if not isinstance(event, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    passcode = event.pop("passcode", None)
    if not isinstance(passcode, str) or not secrets.compare_digest(passcode, expected):
        raise HTTPException(status_code=403, detail="Wrong or missing webhook passcode")

    event_type = event.get("event_type", "UNKNOWN")
    file_key   = event.get("file_key", "")
    file_name  = event.get("file_name", "")

    # Store in the shared backend (user = figma_webhook)
    from cognicore.memory import SQLiteMemoryBackend, MemoryEntry, MemoryScope
    db_dir = _data_dir()
    webhook_backend = SQLiteMemoryBackend(str(db_dir / "figma_webhooks.db"))
    webhook_backend._init_db()

    fabric = get_fabric(webhook_backend)
    exp    = FigmaExperienceAdapter(fabric)
    entry_id = exp.ingest_webhook_event(event)

    print(f"[FigmaWebhook] {event_type} | file='{file_name}' ({file_key}) | id={entry_id}")

    return {
        "status":   "ok",
        "event":    event_type,
        "file":     file_name,
        "entry_id": entry_id,
    }


@app.post("/hooks/teams/{link_id}")
async def team_link_webhook(link_id: str, request: Request):
    """Webhook deliveries for a team's linked tool (cognicore/connectors/team_links.py).

    No sign-in: each delivery is checked against its link's own secret, and must name the linked
    target. Only events worth telling the team are kept, in that team's memory only."""
    from starlette.concurrency import run_in_threadpool

    from cognicore.connectors.team_links import MAX_BODY, LinkRejected, TeamLinks

    size = request.headers.get("content-length", "")
    if size.isdigit() and int(size) > MAX_BODY:
        raise HTTPException(status_code=413, detail="Delivery too large.")
    body = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    try:
        return await run_in_threadpool(TeamLinks(_teams()).receive, link_id, headers, body)
    except LinkRejected as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from None


@app.get("/hooks/teams/secret")
def team_link_secret_page():
    """The page a link's single-use secret link opens: paste the tool's signing secret."""
    from fastapi.responses import HTMLResponse

    from cognicore.connectors.team_links import secret_page

    return HTMLResponse(secret_page(), headers=_UPLOAD_PAGE_HEADERS)


@app.put("/hooks/teams/secret")
async def team_link_secret(request: Request):
    """Store the signing secret for the link named by a single-use token; only its team's owners get one."""
    from starlette.concurrency import run_in_threadpool

    from cognicore.connectors import team_links as tl
    from cognicore.connectors.teams import TeamError

    token = request.headers.get(tl.SECRET_HEADER, "")
    if not tl.check_secret_token(oauth_server, token):
        raise HTTPException(status_code=401, detail="This link has expired or is not valid. Ask for a new one.")
    raw = await request.body()
    if len(raw) > tl.MAX_SECRET_CHARS * 4:
        raise HTTPException(status_code=413, detail="That is longer than any signing secret.")
    claims = tl.use_secret_token(oauth_server, token, str(_data_dir() / "upload_links.db"))
    if not claims:
        raise HTTPException(status_code=401, detail="This link was already used. Ask for a new one.")
    try:
        link = await run_in_threadpool(tl.TeamLinks(_teams()).set_secret, claims["sub"], claims["link"],
                                       raw.decode("utf-8", "replace"))
    except TeamError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    return JSONResponse({"status": "saved", "message": f"Saved. {tl.KINDS[link['kind']]} {link['name']} in "
                         f"{link['team']} now accepts deliveries."}, headers={"Cache-Control": "no-store"})


@app.get("/sync/team-news")
def sync_team_news(request: Request, mark: bool = False):
    """What teammates shared since the signed-in user's last look, for a local agent's session start.

    The team news action's text, for the teams with updates. mark=true counts it as a look.
    Empty where this server offers no team tools or the user is in no team."""
    if not request.headers.get("Authorization", "").lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Team news requires an OAuth access token.")
    user = get_user_id(request)
    offered = "cognicore_team" in getattr(getattr(mcp, "_tool_manager", None), "_tools", {})
    if not offered or not (_team_registry is not None or (_data_dir() / "teams.db").exists()):
        return JSONResponse({"teams": [], "text": ""}, headers={"Cache-Control": "no-store"})
    teams = _teams()
    found = teams.news(user, mark=mark, listed=True)
    counts = [{"team": t["name"], "team_id": t["team_id"], "updates": total} for t, _, _, total in found]
    fresh = [f for f in found if f[3]]  # only teams with something new
    text = _news_text(teams, fresh) if fresh else ""
    return JSONResponse({"teams": counts, "text": text}, headers={"Cache-Control": "no-store"})


# All tools are registered by now. Optionally keep only some groups (every listed tool
# costs context tokens on every turn), then trim the listed schemas.
from cognicore.mcp.server import limit_toolsets, strip_schema_titles  # noqa: E402

TOOLSETS = {
    "memory": ["cognicore_remember", "cognicore_recall", "cognicore_forget", "cognicore_list", "cognicore_stats"],
    "session": ["cognicore_save_session", "cognicore_resume_session"],
    "documents": ["cognicore_add_document", "cognicore_list_documents", "cognicore_remove_document"],
    "teams": ["cognicore_team", "cognicore_team_remove"],
    "experience": ["cognicore_record_experience", "cognicore_verify_experience", "cognicore_recall_experience",
                   "cognicore_share_experience", "cognicore_check_experience"],
    "figma": ["cognicore_figma_sync", "cognicore_figma_recall", "cognicore_figma_check_component",
              "cognicore_figma_record_implementation", "cognicore_figma_design_system", "cognicore_figma_recommend",
              "cognicore_fabric_recommend", "cognicore_fabric_sync_figma"],
    "elevenlabs": ["cognicore_elevenlabs_sync", "cognicore_elevenlabs_recall", "cognicore_elevenlabs_learn",
                   "cognicore_elevenlabs_feedback", "cognicore_elevenlabs_recommend"],
}
# Opt-in groups: left out unless COGNICORE_TOOLSETS names them (or says "all"). Every tool definition
# costs every user tokens on every turn, and the default set is what the Claude directory listing
# describes: memory, sessions and documents.
OPT_IN_TOOLSETS = {"teams", "experience", "figma", "elevenlabs"}
DEFAULT_TOOLSETS = sorted(set(TOOLSETS) - OPT_IN_TOOLSETS)
strip_schema_titles(mcp)
# Every tool this server defines, including opt-in groups this deployment may not offer (tests check them all).
ALL_TOOLS = dict(getattr(getattr(mcp, "_tool_manager", None), "_tools", {}))
# e.g. COGNICORE_TOOLSETS=memory,session,experience. Default: DEFAULT_TOOLSETS.
_toolsets_spec = os.environ.get("COGNICORE_TOOLSETS", "").strip() or ",".join(DEFAULT_TOOLSETS)
limit_toolsets(mcp, _toolsets_spec, TOOLSETS)

# Expose one canonical, authenticated MCP surface. Mounting the same app at "/"
# previously made /sse and /messages reachable outside the /mcp-only auth check.
app.mount("/mcp", mcp_app)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("cognicore.connectors.remote:app", host="0.0.0.0", port=port)  # nosec B104
