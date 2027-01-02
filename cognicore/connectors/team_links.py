"""Links from a team to the tools its project lives in: GitHub, Figma, Slack, Linear and Jira.

A team owner links a repository, file, channel or project and sets up the webhook the link
prints, once. Every delivery must carry that link's own secret and must name the linked target.
Only events that change what a teammate should know become team memory:

    GitHub  a pull request merged, a release published
    Figma   a version saved with a name, a library published, a part marked ready for
            development (or another Dev Mode status), the file deleted
    Slack   in the linked channel: a message pinned, a message that starts with "Decision:"
    Linear  an issue of the linked team completed or canceled, with what it asked for
    Jira    an issue of the linked project moved to a done status, with what it asked for

GitHub and Figma are given a secret this server makes (GitHub signs each body with it; Figma
sends it as the passcode), shown once. Slack, Linear and Jira make their own signing secret;
the owner enters it on a single-use page (``secret_link_token``), never in a chat, and until
then the link refuses deliveries. Slack and Linear deliveries older than MAX_AGE are refused.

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

from cognicore.connectors.teams import LINK_KINDS, TeamError, Teams

MAX_LINKS = 20  # per team
MAX_EVENTS_PER_DAY = 200  # kept per link per day (UTC)
MAX_BODY = 2 * 1024 * 1024
DELIVERIES_KEPT = 7 * 24 * 3600
TEXT_CHARS = 600
HOOK_PATH = "/hooks/teams/"
SECRET_PATH = "/hooks/teams/secret"
SECRET_TOKEN_TYPE = "linksecret"
SECRET_HEADER = "X-CogniCore-Link-Token"
SECRET_LINK_TTL = 30 * 60
MAX_SECRET_CHARS = 200
MAX_AGE = 5 * 60  # seconds a signed Slack or Linear delivery stays acceptable
DECISION_PREFIXES = ("decision:", "decided:")

_GITHUB_REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
_GITHUB_URL = re.compile(r"(?:https?://)?(?:www\.)?github\.com/([^/\s]+/[^/\s#?]+?)(?:\.git)?/?(?:[#?].*)?")
_FIGMA_URL = re.compile(r"(?:https?://)?(?:www\.)?figma\.com/(?:file|design|proto|board)/([A-Za-z0-9]{10,64})"
                        r"(?:/([^/?#\s]+))?")
_FIGMA_KEY = re.compile(r"[A-Za-z0-9]{10,64}")
_LINK_ID = re.compile(r"lnk_[0-9a-f]{24}")
_SLACK_URL = re.compile(r"(?:https?://)?[A-Za-z0-9-]+\.slack\.com/(?:archives|client/[A-Z0-9]+)/([CG][A-Z0-9]{6,})"
                        r"(?:[/?#].*)?")
_SLACK_CHANNEL = re.compile(r"[CG][A-Z0-9]{6,}")
_LINEAR_URL = re.compile(r"(?:https?://)?linear\.app/[^/\s]+/team/([A-Za-z0-9]{1,10})(?:[/?#].*)?")
_PROJECT_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,9}")
_JIRA_URL = re.compile(r"(?:https?://)?([A-Za-z0-9-]+\.atlassian\.net)/(?:browse/([A-Za-z][A-Za-z0-9_]*)-\d+|"
                       r"(?:jira/(?:software/(?:c/)?)?)?projects/([A-Za-z][A-Za-z0-9_]*))(?:[/?#].*)?")
_DEV_STATUS = {"READY_FOR_DEV": "ready for development", "COMPLETED": "completed", "NONE": "not ready"}
KINDS = LINK_KINDS
OWN_SECRET = ("slack", "linear", "jira")  # the tool makes the signing secret, entered on a page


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
        kind, rest = next((k for k, host in (("figma", "figma.com"), ("slack", "slack.com"), ("linear", "linear.app"),
                                              ("jira", "atlassian.net")) if host in spec), "github"), spec
    kind, rest = kind.lower(), rest.strip()
    if kind == "slack":
        channel, _, label = rest.partition(" ")
        m = _SLACK_URL.fullmatch(channel)
        channel = m.group(1) if m else channel.upper()
        if not _SLACK_CHANNEL.fullmatch(channel):
            raise TeamError("Name a Slack channel by its link (Copy link on the channel) or its id, like C0123ABCD.")
        label = " ".join(label.lstrip("#").split())[:60]
        return kind, channel, f"#{label}" if label else channel
    if kind == "linear":
        m = _LINEAR_URL.fullmatch(rest)
        key = (m.group(1) if m else rest).upper()
        if not _PROJECT_KEY.fullmatch(key):
            raise TeamError("Name a Linear team by its key (like ENG) or its linear.app team URL.")
        return kind, key, key
    if kind == "jira":
        m = _JIRA_URL.fullmatch(rest)
        if not m:
            raise TeamError("Name a Jira project by a URL on its site, like https://acme.atlassian.net/browse/PAY-1 "
                            "or https://acme.atlassian.net/jira/software/projects/PAY.")
        site, key = m.group(1).lower(), (m.group(2) or m.group(3)).upper()
        return kind, f"{site}/{key}", f"{key} on {site}"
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


def slack_event(payload: dict, channel: str) -> tuple[str, str] | None:
    """(fact text, url) for a Slack event worth telling the team, else None. *channel* is the linked one."""
    event = payload.get("event") or {}
    kind = event.get("type")
    if kind == "pin_added":
        item = event.get("item") or {}
        where = event.get("channel_id") or item.get("channel")
        message = item.get("message") or {}
        text = message.get("text")
        # One Slack app serves every channel it is in, so other channels' events are normal: dropped.
        # So are a pinned file and a pin that carries no text.
        if where != channel or item.get("type") != "message" or not text:
            return None
        return (f"Pinned in Slack {channel} by {event.get('user') or 'someone'}: {_clip(text, 400)}",
                str(message.get("permalink") or ""))
    if kind == "message":
        if event.get("channel") != channel:
            return None
        text = str(event.get("text") or "").strip()
        # People's own messages only: edits, joins, bots and other subtypes are not decisions.
        if event.get("subtype") or event.get("bot_id") or not text.lower().startswith(DECISION_PREFIXES):
            return None
        decision = text.split(":", 1)[1].strip()
        if not decision:
            return None
        return f"Decision in Slack {channel} by {event.get('user') or 'someone'}: {_clip(decision, 400)}", ""
    return None


def linear_event(payload: dict, team_key: str) -> tuple[str, str] | None:
    """(fact text, url) for a Linear event worth telling the team, else None. *team_key* is the linked team."""
    if payload.get("type") != "Issue":
        return None
    data = payload.get("data") or {}
    ident = str(data.get("identifier") or "")
    if not ident.upper().startswith(f"{team_key}-"):  # a webhook for all public teams sends the others too
        return None
    state = data.get("state") or {}
    changed = "stateId" in (payload.get("updatedFrom") or {})
    if payload.get("action") != "update" or not changed or state.get("type") not in ("completed", "canceled"):
        return None
    who = (payload.get("actor") or {}).get("name") or "someone"
    verb = "was completed" if state["type"] == "completed" else "was canceled"
    asked = _clip(data.get("description"), 300)
    text = (f'Linear issue {ident} "{_clip(data.get("title"))}" {verb} ({_clip(state.get("name"), 40)}) '
            f"by {who}.") + (f" It asked for: {asked}" if asked else "")
    return text, str(payload.get("url") or data.get("url") or "")


def jira_event(payload: dict, target: str) -> tuple[str, str] | None:
    """(fact text, url) for a Jira event worth telling the team, else None. *target* is "<site>/<project key>"."""
    site, _, key = target.partition("/")
    issue = payload.get("issue") or {}
    issue_key = str(issue.get("key") or "")
    home = re.match(r"https?://([^/]+)/", str(issue.get("self") or ""))
    if not issue_key.upper().startswith(f"{key}-") or (home and home.group(1).lower() != site):
        raise LinkRejected(403, "This delivery is for another project than the linked one.")
    if payload.get("webhookEvent") != "jira:issue_updated":
        return None
    moved = any(i.get("field") == "status" for i in ((payload.get("changelog") or {}).get("items") or []))
    fields = issue.get("fields") or {}
    status = fields.get("status") or {}
    if not moved or (status.get("statusCategory") or {}).get("key") != "done":
        return None
    who = (payload.get("user") or {}).get("displayName") or "someone"
    asked = _clip(fields.get("description") if isinstance(fields.get("description"), str) else "", 300)
    text = (f'Jira issue {issue_key} "{_clip(fields.get("summary"))}" moved to {_clip(status.get("name"), 40)} '
            f"by {who}.") + (f" It asked for: {asked}" if asked else "")
    return text, f"https://{site}/browse/{issue_key}"


def _fresh(ts: float, now: float | None = None) -> bool:
    return abs((now or time.time()) - ts) <= MAX_AGE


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
                    "secret": "" if kind in OWN_SECRET else secrets.token_urlsafe(24)}
            conn.execute("INSERT INTO links (link_id, team_id, kind, target, name, secret, created_by, created) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (link["link_id"], t["team_id"], kind, target, name, link["secret"], user, time.time()))
            self.teams._audit(conn, t["team_id"], user, "link", f"{kind} {target} ({link['link_id']})")
        return t, link

    def links(self, user: str, team: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The team's links, without their secrets. Any member."""
        t = self.teams._require(user, team)
        with self.teams._conn() as conn:
            rows = conn.execute("SELECT link_id, kind, target, name, created, last_event, secret != '' AS ready "
                                "FROM links "
                                "WHERE team_id = ? ORDER BY created", (t["team_id"],)).fetchall()
        return t, [dict(r) for r in rows]

    def owned(self, user: str, team: str, link_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """(team, link) for a link of the team, which the user owns. Raises TeamError otherwise."""
        t = self.teams._require(user, team, "owner")
        link_id = (link_id or "").strip()
        with self.teams._conn() as conn:
            row = conn.execute("SELECT link_id, kind, target, name FROM links WHERE link_id = ? AND team_id = ?",
                               (link_id, t["team_id"])).fetchone()
        if not row:
            raise TeamError(f"No link {link_id or '(no id given)'} in {t['name']}.")
        return t, dict(row)

    def set_secret(self, user: str, link_id: str, secret: str) -> dict[str, Any]:
        """Store the signing secret Slack, Linear or Jira made for a link. The user must own its team."""
        secret = (secret or "").strip()
        if not secret or len(secret) > MAX_SECRET_CHARS or not secret.isprintable():  # one line, as shown
            raise TeamError("Paste the signing secret exactly as the tool shows it.")
        with self.teams._conn() as conn:
            row = conn.execute("SELECT team_id, kind FROM links WHERE link_id = ?", (link_id,)).fetchone()
        if row is None or row["kind"] not in OWN_SECRET:
            raise TeamError("This link no longer exists.")
        t, link = self.owned(user, row["team_id"], link_id)  # still an owner of its team
        with self.teams._conn() as conn:
            conn.execute("UPDATE links SET secret = ? WHERE link_id = ?", (secret, link_id))
            self.teams._audit(conn, t["team_id"], user, "link_secret", link_id)
        return {**link, "team": t["name"]}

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
        if link["kind"] in OWN_SECRET and not link["secret"]:
            raise LinkRejected(409, "This link is waiting for its signing secret.")
        reader = {"github": self._github, "figma": self._figma, "slack": self._slack, "linear": self._linear,
                  "jira": self._jira}[link["kind"]]
        delivery, found = reader(link, headers, body)
        if isinstance(found, dict):  # a handshake: answered, nothing stored
            return found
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
    def _figma(link, headers: dict[str, str], body: bytes) -> tuple[str, Any]:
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

    @staticmethod
    def _json(body: bytes, what: str) -> dict:
        try:
            payload = json.loads(body)
        except ValueError:
            raise LinkRejected(400, f"The body is not a {what} event.") from None
        if not isinstance(payload, dict):
            raise LinkRejected(400, f"The body is not a {what} event.")
        return payload

    @staticmethod
    def _signed(secret: str, message: bytes, signature: str, prefix: str = "") -> bool:
        expected = prefix + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature.strip().encode(), expected.encode())

    def _slack(self, link, headers: dict[str, str], body: bytes) -> tuple[str, Any]:
        stamp = headers.get("x-slack-request-timestamp", "")
        try:
            fresh = _fresh(float(stamp))
        except ValueError:
            fresh = False
        if not fresh or not self._signed(link["secret"], b"v0:" + stamp.encode() + b":" + body,
                                         headers.get("x-slack-signature", ""), "v0="):
            raise LinkRejected(401, "Missing, old or wrong signature.")
        payload = self._json(body, "Slack")
        if payload.get("type") == "url_verification":
            return "", {"challenge": str(payload.get("challenge") or "")}
        if payload.get("type") != "event_callback":
            return "", None
        return str(payload.get("event_id") or ""), slack_event(payload, link["target"])

    def _linear(self, link, headers: dict[str, str], body: bytes) -> tuple[str, Any]:
        if not self._signed(link["secret"], body, headers.get("linear-signature", "")):
            raise LinkRejected(401, "Missing or wrong signature.")
        payload = self._json(body, "Linear")
        try:
            fresh = _fresh(float(payload.get("webhookTimestamp")) / 1000)
        except (TypeError, ValueError):
            fresh = False
        if not fresh:
            raise LinkRejected(401, "This delivery is too old.")
        delivery = headers.get("linear-delivery") or f"{payload.get('webhookId', '')}:{payload.get('webhookTimestamp')}"
        return delivery, linear_event(payload, link["target"])

    def _jira(self, link, headers: dict[str, str], body: bytes) -> tuple[str, Any]:
        if not self._signed(link["secret"], body, headers.get("x-hub-signature", ""), "sha256="):
            raise LinkRejected(401, "Missing or wrong signature.")
        payload = self._json(body, "Jira")
        delivery = headers.get("x-atlassian-webhook-identifier") or f"{payload.get('timestamp')}"
        return delivery, jira_event(payload, link["target"])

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


def secret_link_token(oauth_server, user_id: str, link_id: str) -> str:
    """A single-use token for the page where the owner enters a tool's signing secret."""
    return oauth_server._sign(SECRET_TOKEN_TYPE, SECRET_LINK_TTL, sub=user_id, link=link_id,
                              jti=secrets.token_urlsafe(16))


def check_secret_token(oauth_server, token: str) -> dict[str, Any] | None:
    claims = oauth_server._verify(token, SECRET_TOKEN_TYPE)
    if not claims or not isinstance(claims.get("sub"), str) or not _LINK_ID.fullmatch(str(claims.get("link", ""))):
        return None
    return claims


def use_secret_token(oauth_server, token: str, used_db: str) -> dict[str, Any] | None:
    """Like check_secret_token, and marks the token used (in the SQLite file *used_db*): a second use is None."""
    import contextlib
    import sqlite3

    claims = check_secret_token(oauth_server, token)
    if not claims or not claims.get("jti"):
        return None
    with contextlib.closing(sqlite3.connect(used_db, timeout=10)) as db, db as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS used_secret_links (jti TEXT PRIMARY KEY, exp REAL NOT NULL)")
        conn.execute("DELETE FROM used_secret_links WHERE exp < ?", (time.time(),))
        try:
            conn.execute("INSERT INTO used_secret_links (jti, exp) VALUES (?, ?)", (claims["jti"], claims["exp"]))
        except sqlite3.IntegrityError:
            return None
    return claims


def secret_page_url(base: str, token: str) -> str:
    return f"{base.rstrip('/')}{SECRET_PATH}#t={token}"


def secret_page() -> str:
    """The page behind a secret link: paste a signing secret, save it, see the result.

    The token comes from the link's fragment and goes to the server only in a header, like the secret."""
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect a tool to your CogniCore team</title>
<style>
:root { --bg:#f6f7f8; --fg:#16191d; --muted:#5b636d; --card:#fff; --line:#dde1e6; --accent:#0b6e72; --bad:#b3261e; }
@media (prefers-color-scheme: dark) { :root { --bg:#111417; --fg:#e8ebee; --muted:#9aa3ad; --card:#181c20;
  --line:#2b3137; --accent:#4fc1c4; --bad:#f28b82; } }
body { background:var(--bg); color:var(--fg); font:16px/1.5 system-ui, sans-serif; margin:0; padding:48px 16px; }
main { max-width:520px; margin:0 auto; background:var(--card); border:1px solid var(--line); border-radius:12px;
  padding:28px; }
h1 { font-size:20px; margin:0 0 8px; } p { color:var(--muted); margin:0 0 18px; }
input { width:100%; box-sizing:border-box; padding:10px 12px; font:inherit; border:1px solid var(--line);
  border-radius:8px; background:var(--bg); color:var(--fg); }
button { margin-top:14px; padding:10px 18px; font:inherit; border:0; border-radius:8px; background:var(--accent);
  color:#fff; cursor:pointer; } button:disabled { opacity:.5; cursor:default; }
#out { margin-top:16px; } .bad { color:var(--bad); }
</style></head><body><main>
<h1>Paste the signing secret</h1>
<p>Copy it from Slack, Linear or Jira as the setup steps said. It is saved for this one link and is not shown
again. This page works once.</p>
<label for="s" style="display:block;margin-bottom:6px">Signing secret</label>
<input id="s" type="password" autocomplete="off" spellcheck="false">
<button id="go" type="button">Save</button>
<div id="out" role="status"></div>
<script>
const token = new URLSearchParams(location.hash.slice(1)).get("t") || "";
history.replaceState(null, "", location.pathname);
const out = document.getElementById("out"), go = document.getElementById("go"), s = document.getElementById("s");
if (!token) {
  out.textContent = "This link is incomplete. Ask for a new one."; out.className = "bad"; go.disabled = true;
}
go.onclick = async () => {
  if (!s.value.trim()) { s.focus(); return; }
  go.disabled = true; out.className = ""; out.textContent = "Saving...";
  try {
    const r = await fetch(location.pathname, { method: "PUT", headers: { "X-CogniCore-Link-Token": token,
      "Content-Type": "text/plain" }, body: s.value.trim() });
    const body = await r.json().catch(() => ({}));
    out.textContent = r.ok ? body.message : (body.detail || "Not saved.");
    out.className = r.ok ? "" : "bad";
    if (r.ok) { s.value = ""; } else { go.disabled = false; }
  } catch (e) { out.textContent = "Not saved: the server could not be reached."; out.className = "bad";
    go.disabled = false; }
};
</script></main></body></html>"""


def setup_steps(link: dict[str, Any], url: str, secret_page: str = "") -> str:
    """How to point the linked tool at *url*: with the link's secret, or the page to enter the tool's own."""
    enter = (f"paste its signing secret on this page (works once, for 30 minutes; the secret never goes "
             f"through the chat): {secret_page}\n  Until then the link refuses deliveries.")
    if link["kind"] == "slack":
        return ("Use a Slack app in your workspace (api.slack.com/apps; create one if needed):\n"
                f"  1. Copy the Signing Secret from Basic Information, and {enter}\n"
                f"  2. In Event Subscriptions, turn events on and set the Request URL to {url}\n"
                "  3. Subscribe to the bot events message.channels (message.groups for a private channel) "
                "and pin_added, with the scopes channels:history (groups:history) and pins:read.\n"
                f"  4. Reinstall the app and add it to channel {link['target']}.\n"
                'Pinned messages, and messages that start with "Decision:", then become team memory.')
    if link["kind"] == "linear":
        return ("In Linear, Settings > API > Webhooks > New webhook:\n"
                f"  URL: {url}\n  Team: {link['target']}\n  Data change events: Issues\n"
                f"  Save it, copy the signing secret it shows, and {enter}")
    if link["kind"] == "jira":
        site, _, key = link["target"].partition("/")
        return (f"In Jira ({site}), Settings > System > WebHooks > Create a WebHook:\n"
                f"  URL: {url}\n  Events: Issue updated, with the JQL filter: project = {key}\n"
                f"  Generate a secret, copy it, and {enter}")
    if link["kind"] == "github":
        return ("Add a webhook in the repository's Settings > Webhooks > Add webhook:\n"
                f"  Payload URL: {url}\n  Content type: application/json\n  Secret: {link['secret']}\n"
                "  Events: choose 'Let me select individual events', then Pull requests and Releases.")
    events = ("FILE_VERSION_UPDATE", "LIBRARY_PUBLISH", "DEV_MODE_STATUS_UPDATE", "FILE_DELETE")
    return ("Create a Figma webhook for each event you want (POST https://api.figma.com/v2/webhooks, with a "
            "personal access token that can read the file):\n"
            f'  {{"event_type": "<one of {", ".join(events)}>", "context": "file", '
            f'"context_id": "{link["target"]}", "endpoint": "{url}", "passcode": "{link["secret"]}"}}')
