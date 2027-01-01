"""Linking a team to its GitHub repository and Figma file: only meaningful, verified events from
the linked repository or file become that team's memory."""

import hashlib
import hmac
import json
import re
import time
from types import SimpleNamespace

import jwt
import pytest
from fastapi.testclient import TestClient

from cognicore.connectors import remote, team_links, teams

ALICE, BOB, CAROL, DAN = "github:1", "google:2", "github:3", "google:4"


def _ctx(user_id):
    token = jwt.encode({"sub": user_id, "typ": "access", "exp": int(time.time()) + 600},
                       remote.JWT_SECRET, algorithm=remote.JWT_ALGORITHM)
    request = SimpleNamespace(headers={"Authorization": f"Bearer {token}"}, query_params={})
    return SimpleNamespace(request_context=SimpleNamespace(request=request, meta=None))


@pytest.fixture(autouse=True)
def hosted(tmp_path, monkeypatch):
    monkeypatch.setenv("COGNICORE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNICORE_USE_SEMANTIC", "0")
    monkeypatch.setenv("COGNICORE_PUBLIC_URL", "https://mcp.example.com")
    monkeypatch.setenv("COGNICORE_RATE_LIMIT_IP", "0")
    monkeypatch.delenv("COGNICORE_DB_PATH", raising=False)
    monkeypatch.setattr(remote, "_team_registry", None)


def team(action, user, **kw):
    return remote.cognicore_team(action, _ctx(user), **kw)


def _code(out):
    return out.split(": ", 1)[1].split()[0]


@pytest.fixture
def acme():
    """Alice owns Acme; Bob is an editor, Carol a viewer; Dan owns Beta and is not in Acme."""
    team("create", ALICE, name="Acme", your_name="Alice")
    team("join", BOB, code=_code(team("invite", ALICE, team="Acme", role="editor")), your_name="Bob")
    team("join", CAROL, code=_code(team("invite", ALICE, team="Acme", role="viewer")), your_name="Carol")
    team("create", DAN, name="Beta", your_name="Dan")
    for who in (ALICE, BOB, CAROL, DAN):
        team("news", who)  # everyone has looked once, so news shows only what follows
    return remote._teams().teams_for(ALICE)[0]["team_id"]


def _link(out):
    """(link id, webhook url, secret) from a link reply."""
    link_id = out.split("(link id ")[1].split(")")[0]
    url = re.search(r"https://mcp\.example\.com/hooks/teams/lnk_[0-9a-f]+", out).group(0)
    secret = out.split("Secret: ")[1].split()[0] if "Secret: " in out else out.split('"passcode": "')[1].split('"')[0]
    return link_id, url, secret


def _github(client, link_id, secret, event, payload, delivery="d-1", sign=True):
    body = json.dumps(payload).encode()
    headers = {"X-GitHub-Event": event, "X-GitHub-Delivery": delivery, "Content-Type": "application/json"}
    if sign:
        headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post(f"/hooks/teams/{link_id}", content=body, headers=headers)


def _merged(number=12, title="Move billing to the invoices API", repo="Acme-Co/Billing"):
    return {"action": "closed", "repository": {"full_name": repo}, "sender": {"login": "bobdev"},
            "pull_request": {"number": number, "title": title, "merged": True, "merged_by": {"login": "bobdev"},
                             "base": {"ref": "main"}, "html_url": f"https://github.com/{repo}/pull/{number}"}}


@pytest.fixture
def github(acme):
    return _link(team("link", ALICE, team="Acme", text="https://github.com/Acme-Co/Billing"))


@pytest.fixture
def client():
    return TestClient(remote.app)


# --- linking --------------------------------------------------------------------------------------

def test_only_owners_link_and_unlink_and_members_see_links_without_secrets(acme, github):
    link_id, url, secret = github
    assert url == f"https://mcp.example.com/hooks/teams/{link_id}"
    listed = team("links", CAROL, team="Acme")
    assert link_id in listed and "GitHub Acme-Co/Billing" in listed and secret not in listed
    assert "needs the owner role" in team("link", BOB, team="Acme", text="github acme-co/web")
    assert "needs the owner role" in team("unlink", BOB, team="Acme", text=link_id)
    for action, text in (("link", "github acme-co/web"), ("links", ""), ("unlink", link_id)):
        assert team(action, DAN, team="Acme", text=text) == f"Error: {teams.NOT_FOUND}"
    assert "already linked" in team("link", ALICE, team="Acme", text="github acme-co/billing")
    assert f"link  github acme-co/billing ({link_id})" in team("audit", ALICE, team="Acme")


@pytest.mark.parametrize("spec, kind, target, name", [
    ("github owner/repo", "github", "owner/repo", "owner/repo"),
    ("https://github.com/Owner/Repo.git", "github", "owner/repo", "Owner/Repo"),
    ("https://www.figma.com/design/AbCdEf123456/Checkout-Flow?node-id=1-2", "figma", "AbCdEf123456", "Checkout Flow"),
    ("figma AbCdEf123456", "figma", "AbCdEf123456", "AbCdEf123456"),
])
def test_link_targets_are_read_from_names_and_urls(spec, kind, target, name):
    assert team_links.parse_target(spec) == (kind, target, name)


@pytest.mark.parametrize("spec", ["github not a repo", "https://gitlab.com/a/b", "figma short", "github ../x"])
def test_link_targets_that_are_not_a_repo_or_file_are_refused(spec):
    with pytest.raises(teams.TeamError):
        team_links.parse_target(spec)


# --- GitHub deliveries ------------------------------------------------------------------------------

def test_a_merged_pull_request_reaches_only_the_linked_team(acme, github, client):
    link_id, _, secret = github
    r = _github(client, link_id, secret, "pull_request", _merged())
    assert r.status_code == 200 and r.json()["status"] == "stored"
    news = team("news", CAROL, team="Acme")
    assert ('Pull request #12 "Move billing to the invoices API" was merged into main in Acme-Co/Billing by bobdev.'
            in news and "(GitHub Acme-Co/Billing," in news)
    assert "invoices API" in team("recall", BOB, team="Acme", text="invoices billing")
    assert "invoices" not in team("news", DAN) and "invoices" not in remote.cognicore_recall("invoices", _ctx(DAN))


def test_noise_and_other_repositories_are_not_kept(acme, github, client):
    link_id, _, secret = github
    unmerged = _merged()
    unmerged["pull_request"]["merged"] = False
    opened = {**_merged(), "action": "opened"}
    push = {"ref": "refs/heads/main", "repository": {"full_name": "Acme-Co/Billing"}, "sender": {"login": "x"}}
    for i, (event, payload) in enumerate((("pull_request", unmerged), ("pull_request", opened), ("push", push),
                                          ("issue_comment", push))):
        assert _github(client, link_id, secret, event, payload, delivery=f"n{i}").json() == {"status": "ignored"}
    assert _github(client, link_id, secret, "ping", {}).json() == {"status": "pong"}
    other = _github(client, link_id, secret, "pull_request", _merged(repo="Evil/Other"), delivery="o")
    assert other.status_code == 403
    assert "nothing new" in team("news", CAROL, team="Acme")


def test_unsigned_wrongly_signed_or_unknown_deliveries_are_refused(acme, github, client):
    link_id, _, secret = github
    assert _github(client, link_id, secret, "pull_request", _merged(), sign=False).status_code == 401
    assert _github(client, link_id, "not-the-secret", "pull_request", _merged()).status_code == 401
    assert _github(client, "lnk_" + "0" * 24, secret, "pull_request", _merged()).status_code == 404
    assert _github(client, "../../teams", secret, "pull_request", _merged()).status_code == 404
    assert "nothing new" in team("news", CAROL, team="Acme")


def test_a_redelivered_event_is_kept_once_and_a_release_is_kept(acme, github, client):
    link_id, _, secret = github
    assert _github(client, link_id, secret, "pull_request", _merged()).json()["status"] == "stored"
    assert _github(client, link_id, secret, "pull_request", _merged()).json() == {"status": "duplicate"}
    release = {"action": "published", "repository": {"full_name": "Acme-Co/Billing"}, "sender": {"login": "al"},
               "release": {"tag_name": "v2.0.0", "name": "Invoices", "body": "New invoices API",
                           "draft": False, "html_url": "https://github.com/Acme-Co/Billing/releases/v2.0.0"}}
    assert _github(client, link_id, secret, "release", release, delivery="r1").json()["status"] == "stored"
    news = team("news", CAROL, team="Acme")
    assert news.count("Pull request #12") == 1 and "Release v2.0.0 (Invoices) was published" in news


def test_secrets_in_event_text_are_redacted(acme, github, client):
    link_id, _, secret = github
    leaked = "Rotate key ghp_" + "c" * 36
    _github(client, link_id, secret, "pull_request", _merged(title=leaked))
    assert "ghp_" not in team("news", CAROL, team="Acme")


def test_each_link_keeps_a_limited_number_of_events_a_day(acme, github, client, monkeypatch):
    link_id, _, secret = github
    monkeypatch.setattr(team_links, "MAX_EVENTS_PER_DAY", 2)
    codes = [_github(client, link_id, secret, "pull_request", _merged(number=n), delivery=f"c{n}").status_code
             for n in range(3)]
    assert codes == [200, 200, 429]


def test_unlinking_or_deleting_the_team_stops_deliveries(acme, github, client):
    link_id, _, secret = github
    _github(client, link_id, secret, "pull_request", _merged())
    assert team("unlink", ALICE, team="Acme", text=link_id) == "Unlinked GitHub Acme-Co/Billing."
    assert _github(client, link_id, secret, "pull_request", _merged(number=13), delivery="x").status_code == 404
    assert "an unlinked tool" in team("news", CAROL, team="Acme")  # what it added stays, attributed plainly
    again, _, secret2 = _link(team("link", ALICE, team="Acme", text="github acme-co/billing"))
    remote.cognicore_team_remove("Acme", _ctx(ALICE), delete_team=True)
    assert _github(client, again, secret2, "pull_request", _merged(number=14), delivery="y").status_code == 404
    with remote._teams()._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM links").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM link_deliveries").fetchone()[0] == 0


# --- Figma deliveries -------------------------------------------------------------------------------

def _figma(client, link_id, passcode, **event):
    body = {"passcode": passcode, "file_key": "AbCdEf123456", "file_name": "Checkout",
            "triggered_by": {"handle": "Sara"}, "webhook_id": "w1", "timestamp": "2027-01-01T10:00:00Z", **event}
    return client.post(f"/hooks/teams/{link_id}", json=body)


def test_named_figma_versions_library_publishes_and_dev_status_are_kept(acme, client):
    link_id, _, passcode = _link(team("link", ALICE, team="Acme",
                                      text="https://www.figma.com/design/AbCdEf123456/Checkout"))
    assert _figma(client, link_id, passcode, event_type="PING").json() == {"status": "pong"}
    assert _figma(client, link_id, passcode, event_type="FILE_UPDATE").json() == {"status": "ignored"}
    assert _figma(client, link_id, passcode, event_type="FILE_COMMENT").json() == {"status": "ignored"}
    assert _figma(client, link_id, passcode, event_type="FILE_VERSION_UPDATE", label="",
                  version_id="1").json() == {"status": "ignored"}  # an autosave
    stored = [_figma(client, link_id, passcode, **e).json()["status"] for e in (
        {"event_type": "FILE_VERSION_UPDATE", "label": "Checkout v3", "description": "New payment step",
         "version_id": "2"},
        {"event_type": "LIBRARY_PUBLISH", "created_components": [{}, {}], "timestamp": "t2"},
        {"event_type": "DEV_MODE_STATUS_UPDATE", "status": "READY_FOR_DEV", "node_id": "1:2", "timestamp": "t3"})]
    assert stored == ["stored"] * 3
    news = team("news", BOB, team="Acme")
    assert 'Figma file "Checkout": version "Checkout v3" was saved by Sara. New payment step' in news
    assert 'Figma library "Checkout" was published by Sara (2 components added).' in news
    assert "node 1:2 was marked ready for development by Sara" in news and "(Figma Checkout," in news


def test_figma_deliveries_need_the_passcode_and_the_linked_file(acme, client):
    link_id, _, passcode = _link(team("link", ALICE, team="Acme", text="figma AbCdEf123456"))
    assert _figma(client, link_id, "wrong", event_type="FILE_DELETE").status_code == 401
    assert client.post(f"/hooks/teams/{link_id}", json={"event_type": "FILE_DELETE"}).status_code == 401
    other = _figma(client, link_id, passcode, event_type="FILE_DELETE", file_key="ZzZzZz999999")
    assert other.status_code == 403
    assert "nothing new" in team("news", BOB, team="Acme")


def test_a_github_secret_does_not_work_for_another_teams_link(acme, github, client):
    """A link's secret is its own: Dan's link for the same repository cannot be fed with Acme's secret."""
    _, _, acme_secret = github
    dans, _, _ = _link(team("link", DAN, team="Beta", text="github acme-co/billing"))
    assert _github(client, dans, acme_secret, "pull_request", _merged()).status_code == 401
    assert "invoices" not in team("news", DAN, team="Beta")
