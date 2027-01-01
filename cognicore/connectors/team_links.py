"""Links from a team to the tools its project lives in: GitHub repositories and Figma files.

A team owner links a repository or file and sets up the webhook the link prints, once. Every
delivery must carry that link's own secret (GitHub signs the body with it; Figma sends it as the
passcode) and must name the linked repository or file. Only events that change what a teammate
should know become team memory:

    GitHub  a pull request merged, a release published
    Figma   a version saved with a name, a library published, a part marked ready for
            development (or another Dev Mode status), the file deleted

Everything else (pushes, comments, every edit) is acknowledged and dropped, so a team's news is
not flooded. Kept events are stored in that team's memory only, as facts shared by the link, so
they show in that team's news and recall and nowhere else. A delivery seen before is dropped,
and each link keeps at most MAX_EVENTS_PER_DAY events a day.

Links live in the team registry (``teams.db``): ``links`` and ``link_deliveries``. The secret is
kept there as given to the owner, because checking a GitHub signature needs it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs

from cognicore.connectors.teams import TeamError, Teams

MAX_LINKS = 20  # per team
MAX_EVENTS_PER_DAY = 200  # kept per link per day (UTC)
MAX_BODY = 2 * 1024 * 1024
DELIVERIES_KEPT = 7 * 24 * 3600
TEXT_CHARS = 600
HOOK_PATH = "/hooks/teams/"

_GITHUB_REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
_GITHUB_URL = re.compile(r"(?:https?://)?(?:www\.)?github\.com/([^/\s]+/[^/\s#?]+?)(?:\.git)?/?(?:[#?].*)?")
_FIGMA_URL = re.compile(r"(?:https?://)?(?:www\.)?figma\.com/(?:file|design|proto|board)/([A-Za-z0-9]{10,64})"
                        r"(?:/([^/?#\s]+))?")
_FIGMA_KEY = re.compile(r"[A-Za-z0-9]{10,64}")
_LINK_ID = re.compile(r"lnk_[0-9a-f]{24}")
_DEV_STATUS = {"READY_FOR_DEV": "ready for development", "COMPLETED": "completed", "NONE": "not ready"}
KINDS = {"github": "GitHub", "figma": "Figma"}


class LinkRejected(Exception):
    """A delivery that is refused; *status* is the HTTP status to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def parse_target(spec: str) -> tuple[str, str, str]:
    """(kind, target, display name) for "github owner/repo", "figma <file url or key>" or a URL."""
    spec = " ".join((spec or "").split())
    kind, _, rest = spec.partition(" ")
    if kind.lower() not in KINDS:
        kind, rest = ("figma" if "figma.com" in spec else "github"), spec
    kind, rest = kind.lower(), rest.strip()
    if kind == "github":
        m = _GITHUB_URL.fullmatch(rest)
        repo = m.group(1) if m else rest
        if not _GITHUB_REPO.fullmatch(repo):
            raise TeamError("Name a GitHub repository as owner/repo or its github.com URL.")
        return kind, repo.lower(), repo
    m = _FIGMA_URL.fullmatch(rest) or _FIGMA_URL.match(rest)
    if m:
        key, slug = m.group(1), m.group(2) or ""
    elif _FIGMA_KEY.fullmatch(rest):
        key, slug = rest, ""
    else:
        raise TeamError("Name a Figma file by its figma.com URL or file key.")
    name = " ".join(slug.replace("-", " ").split())[:60] or key
    return kind, key, name


def _clip(text: Any, limit: int = 200) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def github_event(event: str, payload: dict, repo: str) -> tuple[str, str] | None:
    """(fact text, url) for a GitHub event worth telling the team, else None. *repo* is the linked one."""
    name = ((payload.get("repository") or {}).get("full_name") or "")
    if name.lower() != repo:
        raise LinkRejected(403, "This delivery is for another repository than the linked one.")
    who = ((payload.get("sender") or {}).get("login") or "someone")
    if event == "pull_request":
        pr = payload.get("pull_request") or {}
        if payload.get("action") != "closed" or not pr.get("merged"):
            return None
        who = (pr.get("merged_by") or {}).get("login") or who
        base = (pr.get("base") or {}).get("ref") or "the base branch"
        text = f'Pull request #{pr.get("number")} "{_clip(pr.get("title"))}" was merged into {base} in {name} by {who}.'
        return text, str(pr.get("html_url") or "")
    if event == "release":
        rel = payload.get("release") or {}
        if payload.get("action") != "published" or rel.get("draft"):
            return None
        tag, title = str(rel.get("tag_name") or ""), _clip(rel.get("name"), 120)
        notes = _clip(rel.get("body"), 300)
        text = f"Release {tag}{f' ({title})' if title and title != tag else ''} was published in {name} by {who}."
        return text + (f" Notes: {notes}" if notes else ""), str(rel.get("html_url") or "")
    return None


def figma_event(payload: dict, file_key: str) -> tuple[str, str] | None:
    """(fact text, url) for a Figma event worth telling the team, else None. *file_key* is the linked file."""
    if str(payload.get("file_key") or "") != file_key:
        raise LinkRejected(403, "This delivery is for another file than the linked one.")
    kind = payload.get("event_type")
    file = _clip(payload.get("file_name") or file_key, 120)
    who = (payload.get("triggered_by") or {}).get("handle") or "someone"
    url = f"https://www.figma.com/design/{file_key}"
    about = _clip(payload.get("description"), 300)
    if kind == "FILE_VERSION_UPDATE":
        label = _clip(payload.get("label"), 120)
        if not label:  # unnamed versions are Figma's autosaves
            return None
        return f'Figma file "{file}": version "{label}" was saved by {who}.' + (f" {about}" if about else ""), url
    if kind == "LIBRARY_PUBLISH":
        counts = [f"{len(payload.get(key) or [])} {what}" for key, what in (
            ("created_components", "components added"), ("modified_components", "components changed"),
            ("deleted_components", "components removed")) if payload.get(key)]
        detail = f" ({', '.join(counts)})" if counts else ""
        return f'Figma library "{file}" was published by {who}{detail}.' + (f" {about}" if about else ""), url
    if kind == "DEV_MODE_STATUS_UPDATE":
        status = _DEV_STATUS.get(str(payload.get("status") or ""), _clip(payload.get("status"), 40).lower())
        note = _clip(payload.get("change_message"), 200)
        node = payload.get("node_id") or "a frame"
        return (f'In Figma file "{file}", node {node} was marked {status} by {who}.' + (f" {note}" if note else ""),
                f"{url}?node-id={node}" if payload.get("node_id") else url)
    if kind == "FILE_DELETE":
        return f'Figma file "{file}" was deleted by {who}.', ""
    return None


class TeamLinks:
    """Links between teams and GitHub repositories or Figma files, and their webhook deliveries."""

    def __init__(self, teams: Teams):
        self.teams = teams

    def link(self, user: str, team: str, spec: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Link a repository or file to the team. Owners only. The result holds the secret, shown once."""
        t = self.teams._require(user, team, "owner")
        kind, target, name = parse_target(spec)
        with self.teams._conn() as conn:
            rows = conn.execute("SELECT kind, target FROM links WHERE team_id = ?", (t["team_id"],)).fetchall()
            if any(r["kind"] == kind and r["target"] == target for r in rows):
                raise TeamError(f"{KINDS[kind]} {name} is already linked to {t['name']}; unlink it to get a new secret.")
            if len(rows) >= MAX_LINKS:
                raise TeamError(f"{t['name']} already has {MAX_LINKS} links.")
            link = {"link_id": "lnk_" + secrets.token_hex(12), "kind": kind, "target": target, "name": name,
                    "secret": secrets.token_urlsafe(24)}
            conn.execute("INSERT INTO links (link_id, team_id, kind, target, name, secret, created_by, created) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (link["link_id"], t["team_id"], kind, target, name, link["secret"], user, time.time()))
            self.teams._audit(conn, t["team_id"], user, "link", f"{kind} {target} ({link['link_id']})")
        return t, link

    def links(self, user: str, team: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The team's links, without their secrets. Any member."""
        t = self.teams._require(user, team)
        with self.teams._conn() as conn:
            rows = conn.execute("SELECT link_id, kind, target, name, created, last_event FROM links "
                                "WHERE team_id = ? ORDER BY created", (t["team_id"],)).fetchall()
        return t, [dict(r) for r in rows]

    def unlink(self, user: str, team: str, link_id: str) -> str:
        """Remove a link; its webhook stops working. Memories it added stay. Owners only."""
        t = self.teams._require(user, team, "owner")
        link_id = (link_id or "").strip()
        with self.teams._conn() as conn:
            row = conn.execute("SELECT kind, name FROM links WHERE link_id = ? AND team_id = ?",
                               (link_id, t["team_id"])).fetchone()
            if not row:
                raise TeamError(f"No link {link_id or '(no id given)'} in {t['name']}.")
            conn.execute("DELETE FROM links WHERE link_id = ?", (link_id,))
            conn.execute("DELETE FROM link_deliveries WHERE link_id = ?", (link_id,))
            self.teams._audit(conn, t["team_id"], user, "unlink", link_id)
        return f"{KINDS[row['kind']]} {row['name']}"

    # --- deliveries ------------------------------------------------------------------------------

    def receive(self, link_id: str, headers: dict[str, str], body: bytes) -> dict[str, Any]:
        """Handle one webhook delivery. *headers* have lower-case names. Raises LinkRejected to refuse it.

        Returns {"status": "stored" | "ignored" | "duplicate" | "pong", ...}."""
        if not _LINK_ID.fullmatch(link_id or ""):
            raise LinkRejected(404, "Not Found")
        with self.teams._conn() as conn:
            link = conn.execute("SELECT * FROM links WHERE link_id = ?", (link_id,)).fetchone()
        if link is None:
            raise LinkRejected(404, "Not Found")
        if len(body) > MAX_BODY:
            raise LinkRejected(413, "Delivery too large.")
        if link["kind"] == "github":
            delivery, found = self._github(link, headers, body)
        else:
            delivery, found = self._figma(link, body)
        if found == "pong":
            return {"status": "pong"}
        if found is None:
            return {"status": "ignored"}
        return self._store(link, delivery, *found)

    @staticmethod
    def _github(link, headers: dict[str, str], body: bytes) -> tuple[str, Any]:
        signature = headers.get("x-hub-signature-256", "")
        expected = "sha256=" + hmac.new(link["secret"].encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            raise LinkRejected(401, "Missing or wrong signature.")
        event = headers.get("x-github-event", "")
        if event == "ping":
            return "", "pong"
        try:
            if body.startswith(b"payload="):  # the form content type
                payload = json.loads(parse_qs(body.decode("utf-8"))["payload"][0])
            else:
                payload = json.loads(body)
        except (ValueError, KeyError, UnicodeDecodeError):
            raise LinkRejected(400, "The body is not a GitHub event.") from None
        if not isinstance(payload, dict):
            raise LinkRejected(400, "The body is not a GitHub event.")
        return headers.get("x-github-delivery", ""), github_event(event, payload, link["target"])

    @staticmethod
    def _figma(link, body: bytes) -> tuple[str, Any]:
        try:
            payload = json.loads(body)
        except ValueError:
            raise LinkRejected(400, "The body is not a Figma event.") from None
        passcode = payload.get("passcode") if isinstance(payload, dict) else None
        if not isinstance(passcode, str) or not hmac.compare_digest(passcode.encode(), link["secret"].encode()):
            raise LinkRejected(401, "Missing or wrong passcode.")
        if payload.get("event_type") == "PING":
            return "", "pong"
        found = figma_event(payload, link["target"])
        ident = payload.get("version_id") or payload.get("node_id") or ""
        delivery = f"{payload.get('webhook_id', '')}:{payload.get('event_type')}:{payload.get('timestamp', '')}:{ident}"
        return delivery, found

    def _store(self, link, delivery: str, text: str, url: str) -> dict[str, Any]:
        from cognicore.memory import MemoryEntry, MemoryScope
        from cognicore.memory.redact import redact_secrets

        now = time.time()
        day_start = now - now % 86400
        with self.teams._conn() as conn:
            conn.execute("DELETE FROM link_deliveries WHERE ts < ?", (now - DELIVERIES_KEPT,))
            today = conn.execute("SELECT COUNT(*) FROM link_deliveries WHERE link_id = ? AND ts >= ?",
                                 (link["link_id"], day_start)).fetchone()[0]
            if today >= MAX_EVENTS_PER_DAY:
                raise LinkRejected(429, f"This link already kept {MAX_EVENTS_PER_DAY} events today.")
            # Claimed before storing, in one statement, so a delivery sent twice at once is stored once.
            claimed = conn.execute("INSERT OR IGNORE INTO link_deliveries (link_id, team_id, delivery_id, ts) "
                                   "VALUES (?, ?, ?, ?)",
                                   (link["link_id"], link["team_id"], delivery or secrets.token_hex(8), now)).rowcount
            if not claimed:
                return {"status": "duplicate"}
            conn.execute("UPDATE links SET last_event = ? WHERE link_id = ?", (now, link["link_id"]))
        clean, _ = redact_secrets(_clip(f"{text} {url}".strip(), TEXT_CHARS))
        who = f"link:{link['link_id']}"
        entry_id = self.teams.backend(link["team_id"]).store(MemoryEntry(
            text=clean, category="project-update", scope=MemoryScope.GLOBAL, memory_type="episodic",
            metadata={"shared_by": who, "team_id": link["team_id"], "source": link["kind"]}, source_agent=who))
        return {"status": "stored", "entry_id": str(entry_id)}


def hook_url(base: str, link_id: str) -> str:
    return f"{base.rstrip('/')}{HOOK_PATH}{link_id}"


def setup_steps(link: dict[str, Any], url: str) -> str:
    """How to point the linked tool at *url*, with the link's secret."""
    if link["kind"] == "github":
        return ("Add a webhook in the repository's Settings > Webhooks > Add webhook:\n"
                f"  Payload URL: {url}\n  Content type: application/json\n  Secret: {link['secret']}\n"
                "  Events: choose 'Let me select individual events', then Pull requests and Releases.")
    events = ("FILE_VERSION_UPDATE", "LIBRARY_PUBLISH", "DEV_MODE_STATUS_UPDATE", "FILE_DELETE")
    return ("Create a Figma webhook for each event you want (POST https://api.figma.com/v2/webhooks, with a "
            "personal access token that can read the file):\n"
            f'  {{"event_type": "<one of {", ".join(events)}>", "context": "file", '
            f'"context_id": "{link["target"]}", "endpoint": "{url}", "passcode": "{link["secret"]}"}}')
