"""Team memory on the hosted server: a shared memory a team's agents read and write.

A team has its own memory database (never mixed with anyone's personal one) and a row in the
team registry (``teams.db``) listing its members and their roles:

    owner    manages members and invites, deletes any team memory, deletes the team
    editor   shares memories to the team, deletes the ones they shared
    viewer   reads only

People join with a single-use invite code that expires (an owner creates it and passes it on
however they like), so nobody needs another person's account id. Codes are stored hashed.

Every operation takes the signed-in user from the request, never from an argument, and checks
membership first; a team the user is not in is reported as not found, so its existence is not
revealed. Every share, deletion, invite, join and membership change is written to the team's
audit log. Text shared to a team has secrets redacted first.

Members can also share a saved session handoff (goal, state, decisions, open tasks, exact values),
so a teammate's agent, in any app, continues the work where the sharer's agent left it.

Shared facts are merged like personal ones (cognicore.memory.consolidate): a repeat is not
stored again, and a changed value replaces the old fact, so the team sees one current version
whoever shared each. Each member's last look at a team is recorded, so they can be shown what
teammates shared since (``news``); a team can also be searched on its own (``search_team``).
A share that replaces a value a teammate set after the sharer's last look is reported as such
(``over`` in share_facts), so a stale agent does not quietly undo a teammate's change.

A team can link the tools its project lives in (cognicore.connectors.team_links): GitHub, Figma,
Slack, Linear and Jira; the meaningful events from there are stored as facts shared by
``link:<id>``. Members can share one of their documents with a team (``share_document``); its
sections are copied into the team's memory, so the team's recall finds them.

Ids of team memories in recall look like ``team:<team_id>:<entry_id>``.
"""

import contextlib
import copy
import hashlib
import json
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROLES = ("owner", "editor", "viewer")
INVITE_TTL = 7 * 24 * 3600
MAX_OWNED_TEAMS = 20
MAX_MEMBERS = 50
MAX_OPEN_INVITES = 20
MAX_HANDOFFS = 500
MAX_NEWS = 10  # updates listed per team; the rest are counted
MEMBER_ACTIONS = {"join": "joined", "leave": "left", "remove": "removed"}
NAME_CHARS = 60
SESSION_ID = re.compile(r"sess_[0-9]{8}_[0-9]{6}_[0-9a-f]{8}")
DOC_ID = re.compile(r"[0-9a-f]{12}")
MAX_TEAM_DOCUMENTS = 200
# Tools a team can link (cognicore.connectors.team_links), by the kind stored with a link.
LINK_KINDS = {"github": "GitHub", "figma": "Figma", "slack": "Slack", "linear": "Linear", "jira": "Jira"}


class TeamError(ValueError):
    """A team operation that is not allowed or not possible; the message is safe to show."""


NOT_FOUND = "No team by that name or id among your teams."


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Teams:
    """The team registry and team memories under *data_dir* (the hosted server's data folder)."""

    def __init__(self, data_dir: Path, provider=None):
        self.data_dir = Path(data_dir)
        self.provider = provider
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS teams (
                    team_id TEXT PRIMARY KEY, name TEXT NOT NULL, created_by TEXT NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS members (
                    team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, name TEXT DEFAULT '',
                    added REAL NOT NULL, PRIMARY KEY (team_id, user_id));
                CREATE INDEX IF NOT EXISTS idx_members_user ON members(user_id);
                CREATE TABLE IF NOT EXISTS invites (
                    code_hash TEXT PRIMARY KEY, team_id TEXT NOT NULL, role TEXT NOT NULL, created_by TEXT NOT NULL,
                    expires REAL NOT NULL, used_by TEXT);
                CREATE TABLE IF NOT EXISTS audit (
                    team_id TEXT NOT NULL, ts REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
                    detail TEXT DEFAULT '');
                CREATE INDEX IF NOT EXISTS idx_audit_team ON audit(team_id, ts);
                CREATE TABLE IF NOT EXISTS seen (
                    team_id TEXT NOT NULL, user_id TEXT NOT NULL, ts REAL NOT NULL, PRIMARY KEY (team_id, user_id));
                CREATE TABLE IF NOT EXISTS links (
                    link_id TEXT PRIMARY KEY, team_id TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
                    name TEXT NOT NULL, secret TEXT NOT NULL, created_by TEXT NOT NULL, created REAL NOT NULL,
                    last_event REAL);
                CREATE INDEX IF NOT EXISTS idx_links_team ON links(team_id);
                CREATE TABLE IF NOT EXISTS link_deliveries (
                    link_id TEXT NOT NULL, team_id TEXT NOT NULL, delivery_id TEXT NOT NULL, ts REAL NOT NULL,
                    PRIMARY KEY (link_id, delivery_id));
            """)

    @contextlib.contextmanager
    def _conn(self):
        """A registry connection that commits on success, rolls back on error and is always closed."""
        conn = sqlite3.connect(self.data_dir / "teams.db", timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _db_path(self, team_id: str) -> Path:
        return self.data_dir / f"team_{_hash('team:' + team_id)}.db"

    def backend(self, team_id: str):
        from cognicore.memory import SQLiteMemoryBackend

        return SQLiteMemoryBackend(str(self._db_path(team_id)), provider=self.provider, embed_in_background=True)

    def _audit(self, conn, team_id: str, actor: str, action: str, detail: str = "") -> None:
        conn.execute("INSERT INTO audit (team_id, ts, actor, action, detail) VALUES (?, ?, ?, ?, ?)",
                     (team_id, time.time(), actor, action, detail[:300]))

    # --- membership ------------------------------------------------------------------------

    def teams_for(self, user: str) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT t.team_id, t.name, m.role FROM members m JOIN teams t USING (team_id) "
                                "WHERE m.user_id = ? ORDER BY t.name", (user,)).fetchall()
        return [dict(r) for r in rows]

    def resolve(self, user: str, team: str) -> Dict[str, Any]:
        """The user's team named or identified by *team*; TeamError if they are not in one."""
        team = (team or "").strip()
        if not team:
            raise TeamError("Name a team.")
        mine = self.teams_for(user)
        exact = [t for t in mine if t["team_id"] == team]
        named = [t for t in mine if t["name"].lower() == team.lower()]
        if exact:
            return exact[0]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            raise TeamError(f"You are in several teams named {team!r}; use the team id: "
                            + ", ".join(t["team_id"] for t in named))
        raise TeamError(NOT_FOUND)

    def _require(self, user: str, team: str, *roles: str) -> Dict[str, Any]:
        t = self.resolve(user, team)
        if roles and t["role"] not in roles:
            raise TeamError(f"This needs the {' or '.join(roles)} role in {t['name']}; you are {t['role']}.")
        return t

    def create(self, user: str, name: str, display: str = "") -> Dict[str, Any]:
        name = " ".join((name or "").split())[:NAME_CHARS]
        if not name:
            raise TeamError("Give the team a name.")
        with self._conn() as conn:
            owned = conn.execute("SELECT COUNT(*) FROM teams WHERE created_by = ?", (user,)).fetchone()[0]
            if owned >= MAX_OWNED_TEAMS:
                raise TeamError(f"You already created {MAX_OWNED_TEAMS} teams.")
            team_id = secrets.token_hex(6)
            now = time.time()
            conn.execute("INSERT INTO teams (team_id, name, created_by, created) VALUES (?, ?, ?, ?)",
                         (team_id, name, user, now))
            conn.execute("INSERT INTO members (team_id, user_id, role, name, added) VALUES (?, ?, 'owner', ?, ?)",
                         (team_id, user, display[:NAME_CHARS], now))
            self._audit(conn, team_id, user, "create", name)
        return {"team_id": team_id, "name": name, "role": "owner"}

    def invite(self, user: str, team: str, role: str = "editor") -> Tuple[str, Dict[str, Any]]:
        """A single-use invite code for *team*, valid INVITE_TTL seconds. Owners only."""
        role = (role or "editor").strip().lower()
        if role not in ROLES:
            raise TeamError("Role must be owner, editor or viewer.")
        t = self._require(user, team, "owner")
        code = "cct-" + secrets.token_urlsafe(12)
        now = time.time()
        with self._conn() as conn:
            conn.execute("DELETE FROM invites WHERE expires < ? AND used_by IS NULL", (now,))
            open_invites = conn.execute("SELECT COUNT(*) FROM invites WHERE team_id = ? AND used_by IS NULL",
                                        (t["team_id"],)).fetchone()[0]
            if open_invites >= MAX_OPEN_INVITES:
                raise TeamError(f"{t['name']} already has {MAX_OPEN_INVITES} unused invites.")
            conn.execute("INSERT INTO invites (code_hash, team_id, role, created_by, expires) VALUES (?, ?, ?, ?, ?)",
                         (_hash(code), t["team_id"], role, user, now + INVITE_TTL))
            self._audit(conn, t["team_id"], user, "invite", role)
        return code, t

    def join(self, user: str, code: str, display: str = "") -> Dict[str, Any]:
        code = (code or "").strip()
        now = time.time()
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM invites WHERE code_hash = ?", (_hash(code),)).fetchone()
            if not row or row["used_by"] or row["expires"] < now:
                raise TeamError("That invite code is not valid: it may be mistyped, used or expired.")
            team = conn.execute("SELECT * FROM teams WHERE team_id = ?", (row["team_id"],)).fetchone()
            if not team:
                raise TeamError("That invite code is not valid: it may be mistyped, used or expired.")
            existing = conn.execute("SELECT role FROM members WHERE team_id = ? AND user_id = ?",
                                    (team["team_id"], user)).fetchone()
            if existing:
                return {"team_id": team["team_id"], "name": team["name"], "role": existing["role"]}
            count = conn.execute("SELECT COUNT(*) FROM members WHERE team_id = ?", (team["team_id"],)).fetchone()[0]
            if count >= MAX_MEMBERS:
                raise TeamError(f"{team['name']} already has {MAX_MEMBERS} members.")
            claimed = conn.execute("UPDATE invites SET used_by = ? WHERE code_hash = ? AND used_by IS NULL",
                                   (user, row["code_hash"])).rowcount
            if not claimed:
                raise TeamError("That invite code is not valid: it may be mistyped, used or expired.")
            conn.execute("INSERT INTO members (team_id, user_id, role, name, added) VALUES (?, ?, ?, ?, ?)",
                         (team["team_id"], user, row["role"], display[:NAME_CHARS], now))
            self._audit(conn, team["team_id"], user, "join", row["role"])
        return {"team_id": team["team_id"], "name": team["name"], "role": row["role"]}

    def members(self, user: str, team: str) -> List[Dict[str, Any]]:
        t = self._require(user, team)
        with self._conn() as conn:
            rows = conn.execute("SELECT user_id, role, name, added FROM members WHERE team_id = ? "
                                "ORDER BY added", (t["team_id"],)).fetchall()
        return [dict(r) for r in rows]

    def _owners(self, conn, team_id: str) -> int:
        return conn.execute("SELECT COUNT(*) FROM members WHERE team_id = ? AND role = 'owner'",
                            (team_id,)).fetchone()[0]

    def set_role(self, user: str, team: str, member: str, role: str) -> str:
        role = (role or "").strip().lower()
        if role not in ROLES:
            raise TeamError("Role must be owner, editor or viewer.")
        t = self._require(user, team, "owner")
        with self._conn() as conn:
            row = conn.execute("SELECT role FROM members WHERE team_id = ? AND user_id = ?",
                               (t["team_id"], member)).fetchone()
            if not row:
                raise TeamError(f"{member} is not a member of {t['name']}.")
            if row["role"] == "owner" and role != "owner" and self._owners(conn, t["team_id"]) == 1:
                raise TeamError("A team needs at least one owner; make someone else owner first.")
            conn.execute("UPDATE members SET role = ? WHERE team_id = ? AND user_id = ?", (role, t["team_id"], member))
            self._audit(conn, t["team_id"], user, "set_role", f"{member} -> {role}")
        return role

    def remove(self, user: str, team: str, member: str = "") -> str:
        """Remove *member* (owners only), or leave the team when *member* is empty or the caller."""
        member = (member or "").strip() or user
        t = self._require(user, team) if member == user else self._require(user, team, "owner")
        with self._conn() as conn:
            row = conn.execute("SELECT role FROM members WHERE team_id = ? AND user_id = ?",
                               (t["team_id"], member)).fetchone()
            if not row:
                raise TeamError(f"{member} is not a member of {t['name']}.")
            if row["role"] == "owner" and self._owners(conn, t["team_id"]) == 1:
                raise TeamError("The last owner cannot leave; make someone else owner, or delete the team.")
            conn.execute("DELETE FROM members WHERE team_id = ? AND user_id = ?", (t["team_id"], member))
            conn.execute("DELETE FROM seen WHERE team_id = ? AND user_id = ?", (t["team_id"], member))
            self._audit(conn, t["team_id"], user, "leave" if member == user else "remove", member)
        return t["name"]

    def delete(self, user: str, team: str) -> str:
        """Delete the team, its members, invites, audit log and shared memory. Owners only."""
        t = self._require(user, team, "owner")
        with self._conn() as conn:
            for table in ("members", "invites", "audit", "seen", "links", "link_deliveries", "teams"):
                conn.execute(f"DELETE FROM {table} WHERE team_id = ?", (t["team_id"],))  # nosec B608 - fixed names
        _erase(self._db_path(t["team_id"]))
        return t["name"]

    def audit_log(self, user: str, team: str, limit: int = 50) -> List[Dict[str, Any]]:
        t = self._require(user, team)
        with self._conn() as conn:
            rows = conn.execute("SELECT ts, actor, action, detail FROM audit WHERE team_id = ? "
                                "ORDER BY ts DESC LIMIT ?", (t["team_id"], max(1, min(limit, 500)))).fetchall()
        return [dict(r) for r in rows]

    # --- shared memory ---------------------------------------------------------------------

    def share(self, user: str, team: str, facts: List[Tuple[str, str]]) -> Tuple[Dict[str, Any], List[str], int]:
        """Store (text, category) facts in the team's memory. Editors and owners.

        Returns (team, entry ids, secrets redacted); see share_facts for what each id is."""
        t, results, redacted = self.share_facts(user, team, facts)
        return t, [r["id"] for r in results], redacted

    def share_facts(self, user: str, team: str,
                    facts: list[tuple[str, str]]) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
        """Store (text, category) facts in the team's memory, merged like personal facts. Editors and owners.

        Returns (team, [{"id", "action", "replaces"}], secrets redacted). action is "stored",
        "duplicate" (id is the fact already in team memory; nothing was written) or "updated"
        (the fact replaces "replaces", which may be a teammate's: a team holds one current version).
        An update that replaces a value a teammate shared after the user's last look at the team
        also has "over": {"by", "text", "ts"} of that value, which the user's agent may not have seen."""
        from cognicore.memory import MemoryEntry, MemoryScope
        from cognicore.memory.consolidate import remember as store_fact
        from cognicore.memory.redact import redact_secrets

        t = self._require(user, team, "owner", "editor")
        backend = self.backend(t["team_id"])
        last_look = self._last_look(t["team_id"], user)
        results, redacted = [], 0
        for text, category in facts:
            clean, n = redact_secrets(text)
            redacted += n
            entry_id, action, replaced = store_fact(backend, MemoryEntry(
                text=clean, category=category, scope=MemoryScope.GLOBAL, memory_type="semantic",
                metadata={"shared_by": user, "team_id": t["team_id"]}, source_agent=user))
            result = {"id": entry_id, "action": action, "replaces": replaced}
            old = backend.get_by_id(str(replaced)) if action == "updated" and replaced else None
            if old is not None and old.source_agent != user and (old.timestamp or 0) > last_look:
                result["over"] = {"by": old.source_agent, "text": old.text, "ts": old.timestamp}
            results.append(result)
        written = [r for r in results if r["action"] != "duplicate"]
        if written:
            replaced = [f"{r['id']} replaces {r['replaces']}" for r in written if r["action"] == "updated"]
            detail = f"{len(written)} memories: ids {','.join(r['id'] for r in written)}"
            with self._conn() as conn:
                self._audit(conn, t["team_id"], user, "share", detail + ("; " + ", ".join(replaced) if replaced else ""))
        return t, results, redacted

    def _last_look(self, team_id: str, user: str) -> float:
        """When the user last looked at the team's news (0.0 if never)."""
        with self._conn() as conn:
            row = conn.execute("SELECT ts FROM seen WHERE team_id = ? AND user_id = ?", (team_id, user)).fetchone()
        return row["ts"] if row else 0.0

    def _search_one(self, t: dict[str, Any], query: str, top_k: int, category: str | None) -> list:
        """[(team, SearchResult)] from one team, an updated fact shown in its current version."""
        from cognicore.memory.compact_recall import prefer_current

        backend = self.backend(t["team_id"])
        out = []
        for r in prefer_current(backend.search(query=query, top_k=top_k, category=category), None, backend):
            if r.entry.invalidated_by:  # its label names the replacement by a team id, as recall shows ids
                entry = copy.copy(r.entry)
                entry.text = entry.text.replace("[outdated: replaced by id=",
                                                f"[outdated: replaced by id=team:{t['team_id']}:", 1)
                r = type(r)(entry=entry, score=r.score, source=r.source)
            out.append((t, r))
        return out

    def search(self, user: str, query: str, top_k: int = 5, category: Optional[str] = None):
        """[(team, SearchResult)] from every team the user is in, best first."""
        found = []
        for t in self.teams_for(user):
            try:
                found += self._search_one(t, query, top_k, category)
            except Exception:
                continue
        found.sort(key=lambda tr: tr[1].score, reverse=True)
        return found[:top_k]

    def search_team(self, user: str, team: str, query: str, top_k: int = 5,
                    category: str | None = None) -> tuple[dict[str, Any], list]:
        """(team, [(team, SearchResult)]) from that one team's memory only. Any member."""
        t = self._require(user, team)
        return t, self._search_one(t, query, max(1, min(int(top_k or 5), 20)), category)

    def forget(self, user: str, team_id: str, entry_id: str) -> bool:
        """Delete a team memory: owners any, editors only those they shared."""
        t = self._require(user, team_id, "owner", "editor")
        backend = self.backend(t["team_id"])
        entry = backend.get_by_id(str(entry_id))
        if entry is None:
            return False
        if t["role"] != "owner" and (entry.metadata or {}).get("shared_by") != user:
            raise TeamError("Editors can delete only the memories they shared.")
        ok = backend.delete(str(entry_id))
        if ok:
            with self._conn() as conn:
                self._audit(conn, t["team_id"], user, "forget", f"id {entry_id}")
        return ok

    # --- shared session handoffs --------------------------------------------------------------

    def share_handoff(self, user: str, team: str,
                      load: Callable[[], tuple[dict[str, Any], float] | None]) -> tuple[dict[str, Any], dict]:
        """Copy one of the user's saved session handoffs into the team's memory. Editors and owners.

        *load* returns ``(handoff, saved at)`` from the user's own memory, or None; it runs only
        after the role check, so a non-member learns nothing. Sharing the same session again
        updates the team's copy when the session changed since, and is a no-op otherwise.
        Returns (team, {"session_id", "status", "name"})."""
        from cognicore.memory.context_preservation import import_handoff

        t = self._require(user, team, "owner", "editor")
        found = load()
        if found is None:
            raise TeamError("No saved session to share; save one first, or name one by its id or topic.")
        doc, saved_at = json.loads(json.dumps(found[0], default=str)), found[1]  # our own copy
        prov = doc.setdefault("provenance", {})
        source = str(prov.get("session_id") or "")
        # Local sessions are keyed by their folder's full path, which names the sharer's home folder.
        prov["project"] = re.split(r"[\\/]", str(prov.get("project") or "").rstrip("\\/"))[-1]
        external_id = f"shared:{user}:{source}"
        backend = self.backend(t["team_id"])
        with contextlib.closing(backend._get_conn()) as conn:
            known = conn.execute("SELECT 1 FROM sessions WHERE external_id = ?", (external_id,)).fetchone()
            count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        if not known and count >= MAX_HANDOFFS:
            raise TeamError(f"{t['name']} already has {MAX_HANDOFFS} shared handoffs; unshare some first.")
        res = import_handoff(backend, doc, external_id, revision=saved_at)
        if "error" in res:
            raise TeamError(f"That session could not be shared: {res['error']}")
        # The handoff's searchable rows carry who shared them, like shared facts do.
        with contextlib.closing(backend._get_conn()) as handle, handle as conn:
            rows = conn.execute("SELECT entry_id, metadata_json FROM memory_entries WHERE session_id = ?",
                                (res["session_id"],)).fetchall()
            updates = []
            for row in rows:
                try:
                    meta = json.loads(row["metadata_json"] or "{}")
                except ValueError:
                    meta = {}
                meta = meta if isinstance(meta, dict) else {}
                if meta.get("shared_by") != user:
                    updates.append((json.dumps({**meta, "shared_by": user, "team_id": t["team_id"]}), row["entry_id"]))
            conn.executemany("UPDATE memory_entries SET metadata_json = ? WHERE entry_id = ?", updates)
        if res["status"] != "unchanged":
            with self._conn() as conn:
                self._audit(conn, t["team_id"], user, "handoff", f"{res['status']} {res['session_id']}")
        return t, {**res, "name": str(prov.get("session_name") or res["session_id"])}

    def _handoff_rows(self, team_id: str) -> list[dict[str, Any]]:
        """The team's shared handoffs, newest first, with who shared each."""
        backend = self.backend(team_id)
        with contextlib.closing(backend._get_conn()) as conn:
            rows = conn.execute("SELECT session_id, name, timestamp, agent, external_id FROM sessions "
                                "ORDER BY timestamp DESC").fetchall()
        out = []
        for r in rows:
            sharer = (r["external_id"] or "").split(":", 1)[-1].rsplit(":", 1)[0]  # "shared:<user>:<session>"
            out.append({"session_id": r["session_id"], "name": r["name"] or "", "saved": r["timestamp"] or 0.0,
                        "agent": r["agent"] or "", "shared_by": sharer})
        return out

    def handoffs(self, user: str, team: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        t = self._require(user, team)
        return t, self._handoff_rows(t["team_id"])

    def resume_handoff(self, user: str, team: str, query: str = "") -> str:
        """A teammate's shared handoff to continue from: the one with id *query*, else the best
        match for it, else the newest. Any member."""
        from cognicore.memory.context_preservation import resume_session

        t = self._require(user, team)
        shared = {h["session_id"]: h for h in self._handoff_rows(t["team_id"])}
        if not shared:
            return f"No handoffs shared with {t['name']} yet."
        query = (query or "").strip()
        session_id = query if SESSION_ID.fullmatch(query) else None
        if session_id and session_id not in shared:
            raise TeamError(f"No handoff {session_id} in {t['name']}.")
        backend = self.backend(t["team_id"])
        picked = resume_session(backend, query=None if session_id else query or None, session_id=session_id,
                                last_n_sessions=1, section="provenance")
        try:
            primary = shared.get(json.loads(picked)["session_id"])
        except (ValueError, KeyError, TypeError):
            primary = None
        brief = resume_session(backend, query=None if session_id else query or None, session_id=session_id)
        if primary is None:
            return f"Team {t['name']}:\n{brief}"
        names = self.display_names(t["team_id"])
        who = names.get(primary["shared_by"], primary["shared_by"])
        return (f"Team {t['name']}: handoff {primary['session_id']} shared by {who}"
                f"{' from ' + primary['agent'] if primary['agent'] else ''}\n{brief}")

    def unshare_handoff(self, user: str, team: str, session_id: str) -> str:
        """Remove a shared handoff from the team: owners any, editors only those they shared."""
        t = self._require(user, team, "owner", "editor")
        session_id = (session_id or "").strip()
        handoff = next((h for h in self._handoff_rows(t["team_id"]) if h["session_id"] == session_id), None)
        if handoff is None:
            raise TeamError(f"No handoff {session_id or '(no id given)'} in {t['name']}.")
        if t["role"] != "owner" and handoff["shared_by"] != user:
            raise TeamError("Editors can unshare only the handoffs they shared.")
        backend = self.backend(t["team_id"])
        with contextlib.closing(backend._get_conn()) as handle, handle as conn:
            # Its own rows only: statements it linked to that were already in team memory stay.
            conn.execute("DELETE FROM memory_entries WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM session_memories WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        with self._conn() as conn:
            self._audit(conn, t["team_id"], user, "unshare", session_id)
        return handoff["name"] or session_id

    # --- documents ---------------------------------------------------------------------------

    def share_document(self, user: str, team: str, own_backend, doc_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Copy one of the user's documents (from *own_backend*, their own memory) into the team's memory.

        Editors and owners. Secrets are redacted from each section. Returns (team, {"doc_id", "name",
        "sections", "status": "shared" | "already", "redacted"})."""
        from cognicore.memory import MemoryEntry, MemoryScope
        from cognicore.memory import documents as docs
        from cognicore.memory.redact import redact_secrets

        t = self._require(user, team, "owner", "editor")
        doc_id = (doc_id or "").strip().lower()
        if not DOC_ID.fullmatch(doc_id):
            raise TeamError("Give the id of one of your documents, as the document list shows it.")
        with contextlib.closing(own_backend._get_conn()) as conn:
            rows = conn.execute(
                "SELECT text, category, metadata_json, sequence_id FROM memory_entries WHERE session_id = ? "
                "AND source_component = ? AND state NOT IN ('archived', 'deleted') ORDER BY sequence_id",
                (f"doc:{doc_id}", docs.SOURCE)).fetchall()
        if not rows:
            raise TeamError(f"No document {doc_id} in your memory.")
        meta = json.loads(rows[0][2] or "{}")
        name = str(meta.get("document") or doc_id)
        team_backend = self.backend(t["team_id"])
        if docs._existing_sections(team_backend, doc_id):
            return t, {"doc_id": doc_id, "name": name, "sections": len(rows), "status": "already", "redacted": 0}
        if len(docs.list_documents(team_backend)) >= MAX_TEAM_DOCUMENTS:
            raise TeamError(f"{t['name']} already has {MAX_TEAM_DOCUMENTS} documents.")
        entries, redacted = [], 0
        for text, category, meta_json, seq in rows:
            clean, n = redact_secrets(text)
            redacted += n
            section_meta = json.loads(meta_json or "{}")
            section_meta.update({"shared_by": user, "team_id": t["team_id"]})
            entries.append(MemoryEntry(
                text=clean, category=category, scope=MemoryScope.GLOBAL, session_id=f"doc:{doc_id}",
                sequence_id=seq, metadata=section_meta, source_component=docs.SOURCE, source_agent=user,
                creation_reason="document shared with the team"))
        team_backend.store_many(entries)
        with self._conn() as conn:
            self._audit(conn, t["team_id"], user, "document", f"{doc_id} {name}")
        return t, {"doc_id": doc_id, "name": name, "sections": len(entries), "status": "shared",
                   "redacted": redacted}

    def documents(self, user: str, team: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The team's documents: doc_id, name, sections, pages, added, shared_by. Any member."""
        from cognicore.memory import documents as docs

        t = self._require(user, team)
        backend = self.backend(t["team_id"])
        rows = docs.list_documents(backend)
        with contextlib.closing(backend._get_conn()) as conn:
            for r in rows:
                by = conn.execute("SELECT source_agent FROM memory_entries WHERE session_id = ? LIMIT 1",
                                  (f"doc:{r['doc_id']}",)).fetchone()
                r["shared_by"] = by[0] if by else ""
        return t, rows

    def unshare_document(self, user: str, team: str, doc_id: str) -> str:
        """Remove a document from the team's memory: owners any, editors those they shared. Returns its name."""
        from cognicore.memory import documents as docs

        t = self._require(user, team, "owner", "editor")
        doc_id = (doc_id or "").strip().lower()
        _, rows = self.documents(user, t["team_id"])
        doc = next((r for r in rows if r["doc_id"] == doc_id), None)
        if doc is None:
            raise TeamError(f"No document {doc_id or '(no id given)'} in {t['name']}.")
        if t["role"] != "owner" and doc["shared_by"] != user:
            raise TeamError("Editors can remove only the documents they shared.")
        docs.remove_document(self.backend(t["team_id"]), doc_id)
        with self._conn() as conn:
            self._audit(conn, t["team_id"], user, "unshare_document", f"{doc_id} {doc['name']}")
        return doc["name"]

    def display_names(self, team_id: str) -> Dict[str, str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT user_id, name FROM members WHERE team_id = ?", (team_id,)).fetchall()
            links = conn.execute("SELECT link_id, kind, name FROM links WHERE team_id = ?", (team_id,)).fetchall()
        names = {r["user_id"]: (r["name"] or r["user_id"]) for r in rows}
        # Facts a linked tool added (cognicore.connectors.team_links) are shared by "link:<id>".
        names.update({f"link:{r['link_id']}": f"{LINK_KINDS.get(r['kind'], r['kind'])} {r['name']}"
                      for r in links})
        return names

    # --- what teammates shared since your last look ------------------------------------------

    def _updates(self, t: dict[str, Any], user: str, since: float, limit: int) -> tuple[list[dict[str, Any]], int]:
        """Teammates' updates to team *t* after *since*, newest first: (at most *limit*, how many in all).

        Facts in their current version (a fact replaced since is left out for its replacement),
        handoffs shared or updated, and people joining or leaving. The user's own are left out."""
        items: list[dict[str, Any]] = []
        backend = self.backend(t["team_id"])
        # Shared facts only: a handoff's own rows carry the id of a session in this memory.
        # Documents' sections are listed once per document, from the audit log, not one by one.
        facts = ("FROM memory_entries WHERE timestamp > ? AND invalidated_by IS NULL AND source_agent != ? "
                 "AND session_id NOT IN (SELECT session_id FROM sessions) AND session_id NOT LIKE 'doc:%'")
        with contextlib.closing(backend._get_conn()) as conn:
            total = conn.execute(f"SELECT COUNT(*) {facts}", (since, user)).fetchone()[0]  # nosec B608 - fixed SQL
            rows = conn.execute(f"SELECT entry_id, text, timestamp, source_agent, supersedes {facts} "  # nosec B608
                                "ORDER BY timestamp DESC LIMIT ?", (since, user, limit)).fetchall()
            old_ids = [r["supersedes"] for r in rows if r["supersedes"]]
            marks = ",".join("?" * len(old_ids))  # only placeholders are interpolated
            sql = f"SELECT entry_id, text FROM memory_entries WHERE entry_id IN ({marks})"  # nosec B608 - placeholders
            was = dict(conn.execute(sql, old_ids).fetchall()) if old_ids else {}
        items += [{"kind": "fact", "ts": r["timestamp"], "by": r["source_agent"], "text": r["text"],
                   "ref": f"team:{t['team_id']}:{r['entry_id']}", "updated": bool(r["supersedes"]),
                   "was": was.get(_as_id(r["supersedes"]), "") if r["supersedes"] else ""} for r in rows]
        with self._conn() as conn:
            events = conn.execute("SELECT ts, actor, action, detail FROM audit WHERE team_id = ? AND ts > ? "
                                  "AND actor != ? AND action IN ('handoff', 'document', 'join', 'leave', 'remove') "
                                  "ORDER BY ts DESC", (t["team_id"], since, user)).fetchall()
        shared = {h["session_id"]: h for h in self._handoff_rows(t["team_id"])} if events else {}
        from cognicore.memory import documents as docs
        team_docs = {d["doc_id"] for d in docs.list_documents(backend)} if events else set()
        listed = set()
        for e in events:
            if e["action"] == "document":  # detail: "<doc id> <name>"
                doc_id, _, doc_name = (e["detail"] or "").partition(" ")
                if doc_id in team_docs and doc_id not in listed:  # not removed since
                    listed.add(doc_id)
                    items.append({"kind": "document", "ts": e["ts"], "by": e["actor"], "text": doc_name,
                                  "ref": doc_id, "updated": False})
                continue
            if e["action"] == "handoff":  # detail: "<stored|updated> <session id>"
                status, _, session_id = (e["detail"] or "").partition(" ")
                h = shared.get(session_id)
                if h is None or session_id in listed:  # unshared since, or an older update of one listed
                    continue
                listed.add(session_id)
                items.append({"kind": "handoff", "ts": e["ts"], "by": e["actor"], "text": h["name"] or session_id,
                              "ref": session_id, "updated": status == "updated", "agent": h["agent"]})
            else:
                items.append({"kind": "member", "ts": e["ts"], "by": e["actor"], "action": e["action"],
                              "text": e["detail"] if e["action"] == "remove" else ""})
        total += len(items) - len(rows)
        items.sort(key=lambda i: i["ts"], reverse=True)
        return items[:limit], total

    def news(self, user: str, team: str = "", mark: bool = True,
             listed: bool | None = None) -> list[tuple[dict[str, Any], float, list, int]]:
        """What teammates shared since the user last looked: [(team, since, updates, how many)].

        One team when *team* is given, else every team the user is in. Since is 0.0 the first time,
        when the newest are listed. With *mark*, this counts as a look, so they are not listed again.
        Updates are listed (up to MAX_NEWS) when *listed*, which defaults to *mark*; else only counted."""
        targets = [self._require(user, team)] if (team or "").strip() else self.teams_for(user)
        now = time.time()  # before reading, so nothing shared meanwhile is marked seen unread
        with self._conn() as conn:
            seen = {r["team_id"]: r["ts"] for r in conn.execute(
                "SELECT team_id, ts FROM seen WHERE user_id = ?", (user,))}
        out = []
        for t in targets:
            since = seen.get(t["team_id"], 0.0)
            try:
                items, total = self._updates(t, user, since, MAX_NEWS if (mark if listed is None else listed) else 0)
            except sqlite3.Error:
                continue
            out.append((t, since, items, total))
        if mark and out:
            with self._conn() as conn:
                conn.executemany("INSERT OR REPLACE INTO seen (team_id, user_id, ts) VALUES (?, ?, ?)",
                                 [(t["team_id"], user, now) for t, *_ in out])
        return out


def _as_id(value: Any) -> Any:
    """A supersedes value as the entry_id column holds it (an integer when it is one)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _erase(db: Path) -> None:
    """Delete a team's memory database. Where an open handle prevents deleting the file (Windows),
    empty every table instead, so the memories are gone either way."""
    import gc

    gc.collect()  # memory backends close their connections when collected
    files = [Path(str(db) + s) for s in ("", "-wal", "-shm", "-journal")]
    try:
        for f in files:
            f.unlink(missing_ok=True)
        return
    except PermissionError:
        pass
    with contextlib.closing(sqlite3.connect(db, timeout=10)) as handle, handle as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                              "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'memory_fts%'")]
        for table in tables:  # memory_entries' delete trigger empties its search index too
            conn.execute(f'DELETE FROM "{table}"')  # nosec B608 - names from sqlite_master
    from cognicore.utils.sqlite import vacuum_and_wipe

    vacuum_and_wipe(db)  # so deleted text is not left in free pages or past the end of the file


def blend_scores(query: str, items: List[Any], texts: List[str], scores: List[float]) -> List[float]:
    """Scores for results that came from different memories (personal and teams), made comparable.

    Each memory scores its own results on its own scale, so their raw scores cannot be ranked
    against each other. This scores all of them with one BM25 over just these texts and averages
    that with each result's own (0..1) score."""
    import math
    import re
    from collections import Counter

    def words(text):
        return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 1]

    docs = [words(t) for t in texts]
    query_words = set(words(query))
    n = len(docs) or 1
    df = Counter(w for d in docs for w in set(d))
    avg = (sum(len(d) for d in docs) / n) or 1.0
    bm25 = []
    for d in docs:
        tf = Counter(d)
        bm25.append(sum(math.log((n - df[w] + 0.5) / (df[w] + 0.5) + 1) * tf[w] * 2.5
                        / (tf[w] + 1.5 * (0.25 + 0.75 * len(d) / avg)) for w in query_words if w in tf))
    top = max(bm25, default=0.0) or 1.0
    return [0.5 * max(0.0, min(1.0, s)) + 0.5 * b / top for s, b in zip(scores, bm25)]


def parse_team_entry_id(entry_id: str) -> Optional[Tuple[str, str]]:
    """("team id", "entry id") for an id like "team:<team_id>:<entry_id>", else None."""
    parts = str(entry_id).split(":")
    if len(parts) == 3 and parts[0] == "team" and parts[1] and parts[2]:
        return parts[1], parts[2]
    return None
