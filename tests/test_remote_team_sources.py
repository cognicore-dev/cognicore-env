"""More of what a team shares: Slack, Linear and Jira links (their signing secret entered on a
single-use page), documents shared with a team, a warning when a share undoes a teammate's newer
value, and team news for a local agent's session start."""

import hashlib
import hmac
import json
import re
import time
from types import SimpleNamespace

import jwt
import pytest
from fastapi.testclient import TestClient

from cognicore.connectors import remote, team_links
from cognicore.memory import documents

ALICE, BOB, CAROL, DAN = "github:1", "google:2", "github:3", "google:4"
SLACK_SECRET, LINEAR_SECRET = "8f742231b10e8888abcd99yyyzzz85a5", "lin_wh_s3cr3t"
JIRA_SECRET = "It's a Secret to Everybody"  # Jira's own example: spaces are allowed


def _token(user_id):
    return jwt.encode({"sub": user_id, "typ": "access", "exp": int(time.time()) + 600},
                      remote.JWT_SECRET, algorithm=remote.JWT_ALGORITHM)


def _ctx(user_id):
    request = SimpleNamespace(headers={"Authorization": f"Bearer {_token(user_id)}"}, query_params={})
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
        team("news", who)
    return remote._teams().teams_for(ALICE)[0]["team_id"]


@pytest.fixture
def client():
    return TestClient(remote.app)


def _linked(out):
    """(link id, webhook url, secret page token) from a link reply for a tool that makes its own secret."""
    link_id = out.split("(link id ")[1].split(")")[0]
    url = re.search(r"https://mcp\.example\.com/hooks/teams/lnk_[0-9a-f]+", out).group(0)
    page = re.search(r"https://mcp\.example\.com/hooks/teams/secret#t=(\S+)", out)
    return link_id, url, page.group(1)


def _save_secret(client, token, secret):
    return client.put("/hooks/teams/secret", content=secret.encode(), headers={team_links.SECRET_HEADER: token})


def _link_with_secret(client, spec, secret, user=ALICE, team_name="Acme"):
    link_id, _, token = _linked(team("link", user, team=team_name, text=spec))
    assert _save_secret(client, token, secret).status_code == 200
    return link_id


def _recall(user, query, team_name="Acme"):
    return team("recall", user, team=team_name, text=query)


# --- Slack ----------------------------------------------------------------------------------------

def _slack(client, link_id, payload, secret=SLACK_SECRET, ts=None):
    body = json.dumps(payload).encode()
    ts = str(int(time.time()) if ts is None else ts)
    sig = "v0=" + hmac.new(secret.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()
    return client.post(f"/hooks/teams/{link_id}", content=body, headers={
        "X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig, "Content-Type": "application/json"})


def _message(text, channel="C0123ABCD", event_id="Ev1", **extra):
    return {"type": "event_callback", "team_id": "T1", "event_id": event_id,
            "event": {"type": "message", "channel": channel, "user": "U42", "text": text, "ts": "1.2", **extra}}


def test_a_slack_link_waits_for_its_secret_entered_on_a_single_use_page(acme, client):
    out = team("link", ALICE, team="Acme", text="https://acme.slack.com/archives/C0123ABCD design")
    link_id, url, token = _linked(out)
    assert "Signing Secret" in out and url in out and "Secret: " not in out  # nothing secret in the chat
    assert "waiting for its signing secret" in team("links", CAROL, team="Acme")
    assert _slack(client, link_id, _message("Decision: ship it")).status_code == 409

    page = client.get("/hooks/teams/secret")
    assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
    assert _save_secret(client, token, SLACK_SECRET).status_code == 200
    assert _save_secret(client, token, "another").status_code == 401  # single use
    assert "last event none yet" in team("links", CAROL, team="Acme")
    assert _save_secret(client, "forged", SLACK_SECRET).status_code == 401


def test_slack_url_verification_is_answered_only_when_signed(acme, client):
    link_id = _link_with_secret(client, "slack C0123ABCD", SLACK_SECRET)
    check = {"type": "url_verification", "challenge": "3eZbrw1aBm2rZgRNFdxV2595E9CY3gmdALWMmHkvFXO7tYXAYM8P"}
    res = _slack(client, link_id, check)
    assert res.status_code == 200 and res.json()["challenge"] == check["challenge"]
    assert _slack(client, link_id, check, secret="wrong").status_code == 401


def test_slack_keeps_decisions_and_pins_in_the_linked_channel_only(acme, client):
    link_id = _link_with_secret(client, "slack https://acme.slack.com/archives/C0123ABCD design", SLACK_SECRET)
    assert _slack(client, link_id, _message("Decision: checkout ships without PayPal in v1")).json()["status"] == "stored"
    pin = {"type": "event_callback", "event_id": "Ev2", "event": {
        "type": "pin_added", "user": "U7", "channel_id": "C0123ABCD",
        "item": {"type": "message", "channel": "C0123ABCD", "message": {"text": "Launch date is May 4"}}}}
    assert _slack(client, link_id, pin).json()["status"] == "stored"
    for noise in (_message("lunch?", event_id="Ev3"),
                  _message("Decision: from a bot", event_id="Ev4", bot_id="B1"),
                  _message("Decision: edited", event_id="Ev5", subtype="message_changed"),
                  _message("Decision: elsewhere", event_id="Ev6", channel="C9999ZZZZ"),
                  {**pin, "event_id": "Ev7", "event": {**pin["event"], "channel_id": "C9999ZZZZ", "item": {
                      "type": "message", "channel": "C9999ZZZZ", "message": {"text": "Pinned elsewhere"}}}}):
        assert _slack(client, link_id, noise).json()["status"] == "ignored"
    assert _slack(client, link_id, _message("Decision: checkout ships without PayPal in v1")).json()["status"] \
        == "duplicate"  # Slack retries the same event id

    found = _recall(CAROL, "checkout PayPal launch date")
    assert "Decision in Slack C0123ABCD by U42: checkout ships without PayPal in v1" in found
    assert "Pinned in Slack C0123ABCD by U7: Launch date is May 4" in found
    assert "lunch" not in found and "elsewhere" not in found
    news = team("news", BOB, team="Acme")
    assert "(Slack #design," in news
    assert "(none" in _recall(DAN, "PayPal", team_name="Beta")


def test_old_or_wrongly_signed_slack_deliveries_are_refused(acme, client):
    link_id = _link_with_secret(client, "slack C0123ABCD", SLACK_SECRET)
    assert _slack(client, link_id, _message("Decision: x"), ts=int(time.time()) - 600).status_code == 401
    assert _slack(client, link_id, _message("Decision: x"), secret="guess").status_code == 401


# --- Linear ---------------------------------------------------------------------------------------

def _linear(client, link_id, payload, secret=LINEAR_SECRET, delivery="9f1c-1"):
    body = json.dumps(payload).encode()
    return client.post(f"/hooks/teams/{link_id}", content=body, headers={
        "Linear-Signature": hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
        "Linear-Delivery": delivery, "Content-Type": "application/json"})


def _issue(state_type="completed", ident="ENG-12", changed=True, age=0):
    return {"action": "update", "type": "Issue", "actor": {"name": "Maya"}, "webhookId": "wh1",
            "webhookTimestamp": int((time.time() - age) * 1000), "url": f"https://linear.app/acme/issue/{ident}",
            "updatedFrom": {"stateId": "s-old"} if changed else {"title": "old"},
            "data": {"identifier": ident, "title": "Retry failed card payments",
                     "description": "Retry a declined card twice, 10 minutes apart, then email the customer.",
                     "state": {"name": "Done" if state_type == "completed" else "Started", "type": state_type}}}


def test_linear_keeps_finished_issues_of_the_linked_team_with_what_done_means(acme, client):
    link_id = _link_with_secret(client, "https://linear.app/acme/team/ENG/active", LINEAR_SECRET)
    assert _linear(client, link_id, _issue()).json()["status"] == "stored"
    assert _linear(client, link_id, _issue()).json()["status"] == "duplicate"
    for i, noise in enumerate((_issue("started"), _issue(changed=False), _issue(ident="OPS-3"))):
        assert _linear(client, link_id, noise, delivery=f"n{i}").json()["status"] == "ignored"
    found = _recall(BOB, "card payments retry")
    assert 'Linear issue ENG-12 "Retry failed card payments" was completed (Done) by Maya.' in found
    assert "It asked for: Retry a declined card twice" in found


def test_linear_deliveries_must_be_signed_and_recent(acme, client):
    link_id = _link_with_secret(client, "linear ENG", LINEAR_SECRET)
    assert _linear(client, link_id, _issue(), secret="nope").status_code == 401
    assert _linear(client, link_id, _issue(age=600)).status_code == 401


# --- Jira -----------------------------------------------------------------------------------------

def _jira(client, link_id, payload, secret=JIRA_SECRET, delivery="jira-1"):
    body = json.dumps(payload).encode()
    return client.post(f"/hooks/teams/{link_id}", content=body, headers={
        "X-Hub-Signature": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
        "X-Atlassian-Webhook-Identifier": delivery, "Content-Type": "application/json"})


def _jira_done(key="PAY-7", category="done", site="acme.atlassian.net", field="status"):
    return {"webhookEvent": "jira:issue_updated", "timestamp": int(time.time() * 1000),
            "user": {"displayName": "Sara"},
            "changelog": {"items": [{"field": field, "fromString": "In Progress", "toString": "Done"}]},
            "issue": {"key": key, "self": f"https://{site}/rest/api/2/issue/10001", "fields": {
                "summary": "Refunds over $500 need a second approver", "description": "Two approvers above $500.",
                "status": {"name": "Done", "statusCategory": {"key": category}}}}}


def test_jira_keeps_issues_of_the_linked_project_that_reach_done(acme, client):
    link_id = _link_with_secret(client, "https://acme.atlassian.net/jira/software/projects/PAY/boards/1", JIRA_SECRET)
    assert _jira(client, link_id, _jira_done()).json()["status"] == "stored"
    assert _jira(client, link_id, _jira_done(category="indeterminate"), delivery="j2").json()["status"] == "ignored"
    assert _jira(client, link_id, _jira_done(field="assignee"), delivery="j3").json()["status"] == "ignored"
    assert _jira(client, link_id, _jira_done(key="HR-1"), delivery="j4").status_code == 403
    assert _jira(client, link_id, _jira_done(site="evil.atlassian.net"), delivery="j5").status_code == 403
    assert _jira(client, link_id, _jira_done(), secret="nope", delivery="j6").status_code == 401
    found = _recall(CAROL, "refunds approver")
    assert 'Jira issue PAY-7 "Refunds over $500 need a second approver" moved to Done by Sara.' in found


def test_the_secret_action_gives_owners_a_new_page_and_refuses_others(acme, client):
    link_id, _, _ = _linked(team("link", ALICE, team="Acme", text="linear ENG"))
    out = team("secret", ALICE, team="Acme", text=link_id)
    _, _, token = _linked(out)
    assert _save_secret(client, token, LINEAR_SECRET).status_code == 200
    assert team("secret", BOB, team="Acme", text=link_id).startswith("Error:")
    github = team("link", ALICE, team="Acme", text="acme-co/billing").split("(link id ")[1].split(")")[0]
    assert "use the secret shown when linking" in team("secret", ALICE, team="Acme", text=github)


def test_a_secret_page_stops_working_for_someone_no_longer_an_owner(acme, client):
    team("set_role", ALICE, team="Acme", member=BOB, role="owner")
    _, _, token = _linked(team("link", BOB, team="Acme", text="slack C0123ABCD"))
    team("set_role", ALICE, team="Acme", member=BOB, role="editor")
    assert _save_secret(client, token, SLACK_SECRET).status_code == 400


# --- documents ------------------------------------------------------------------------------------

def _doc(user, text, name="checkout-spec.md"):
    return documents.add_document(remote.get_backend(_ctx(user)), text.encode(), name).doc_id


FAKE_KEY = "sk_" + "live_" + "abcdefghijklmnop1234567890"  # built here so secret scanners see no key literal
SPEC = ("# Checkout spec\n\nThe payment step accepts cards and Apple Pay. Orders over 500 dollars need a second "
        f"approver before refunding. The API key for staging is {FAKE_KEY}.")


def test_a_shared_document_is_found_by_the_teams_recall_and_listed_once_in_news(acme):
    doc_id = _doc(BOB, SPEC)
    out = team("share_document", BOB, team="Acme", text=doc_id)
    assert "Shared checkout-spec.md with Acme" in out and "secret(s) redacted" in out
    assert "already has checkout-spec.md" in team("share_document", BOB, team="Acme", text=doc_id)
    found = _recall(CAROL, "second approver refunding")
    assert "second approver" in found and "document:checkout-spec.md" in found
    assert FAKE_KEY not in found and "abcdefghijklmnop1234567890" not in found
    news = team("news", CAROL, team="Acme")
    assert "Document checkout-spec.md shared (Bob," in news and news.count("approver") == 0
    listed = team("documents", CAROL, team="Acme")
    assert doc_id in listed and "shared by Bob" in listed
    assert "(none" in _recall(DAN, "second approver", team_name="Beta")


def test_viewers_cannot_share_and_editors_remove_only_their_own_documents(acme):
    doc_id = _doc(BOB, SPEC)
    assert team("share_document", CAROL, team="Acme", text=_doc(CAROL, "Carol's notes on refunds")).startswith("Error")
    team("share_document", BOB, team="Acme", text=doc_id)
    alices = _doc(ALICE, "Release freeze starts March 10 for the checkout team.", name="freeze.md")
    team("share_document", ALICE, team="Acme", text=alices)
    assert team("unshare_document", BOB, team="Acme", text=alices).startswith("Error: Editors")
    assert team("unshare_document", BOB, team="Acme", text=doc_id) == "Removed checkout-spec.md from the team's memory."
    assert "(none" in _recall(CAROL, "second approver refunding")
    assert team("unshare_document", ALICE, team="Acme", text=alices).startswith("Removed freeze.md")


def test_only_your_own_documents_can_be_shared(acme):
    dans = _doc(DAN, "Dan's private salary notes for Beta.")
    assert team("share_document", BOB, team="Acme", text=dans) == f"Error: No document {dans} in your memory."
    assert team("share_document", BOB, team="Acme", text="../../etc").startswith("Error: Give the id")


# --- a share that undoes a teammate's newer value --------------------------------------------------

def test_a_stale_share_over_a_teammates_newer_value_is_pointed_out(acme):
    team("share", BOB, team="Acme", text="Staging runs on port 8000")
    team("news", BOB, team="Acme")
    team("share", ALICE, team="Acme", text="Staging runs on port 8100")
    out = team("share", BOB, team="Acme", text="Staging runs on port 8000")  # Bob has not looked since
    assert "replaced a value Alice shared on" in out and '"Staging runs on port 8100"' in out
    news = team("news", ALICE, team="Acme")
    assert '[updated, was "Staging runs on port 8100"] Staging runs on port 8000 (Bob,' in news

    team("news", BOB, team="Acme")  # seen now: changing it again is deliberate
    team("share", ALICE, team="Acme", text="Staging runs on port 8200")
    team("news", BOB, team="Acme")
    assert "Note:" not in team("share", BOB, team="Acme", text="Staging runs on port 8300")


def test_replacing_your_own_value_is_not_pointed_out(acme):
    team("share", BOB, team="Acme", text="The checkout API timeout is 30 seconds")
    assert "Note:" not in team("share", BOB, team="Acme", text="The checkout API timeout is 45 seconds")


# --- team news for a local agent's session start ---------------------------------------------------

@pytest.fixture
def team_tools(monkeypatch):
    tools = remote.mcp._tool_manager._tools
    if "cognicore_team" not in tools:
        monkeypatch.setitem(tools, "cognicore_team", remote.ALL_TOOLS["cognicore_team"])


def _news(client, user, mark=False):
    return client.get("/sync/team-news", params={"mark": str(mark).lower()},
                      headers={"Authorization": f"Bearer {_token(user)}"})


def test_team_news_for_local_agents_needs_sign_in_and_marks_only_when_asked(acme, client, team_tools):
    assert client.get("/sync/team-news").status_code == 401
    team("share", BOB, team="Acme", text="The release freeze starts on March 10")
    first = _news(client, CAROL).json()
    assert {"team": "Acme", "team_id": acme, "updates": 1} in first["teams"]
    assert "The release freeze starts on March 10 (Bob," in first["text"]
    assert _news(client, CAROL).json()["text"] == first["text"]  # not marked: still new
    assert "freeze" in _news(client, CAROL, mark=True).json()["text"]
    assert _news(client, CAROL).json() == {"teams": [{"team": "Acme", "team_id": acme, "updates": 0}], "text": ""}
    dan = _news(client, DAN).json()
    assert "freeze" not in json.dumps(dan) and all(t["team"] == "Beta" for t in dan["teams"])


def test_team_news_for_local_agents_is_empty_where_team_tools_are_off(acme, client, monkeypatch):
    monkeypatch.delitem(remote.mcp._tool_manager._tools, "cognicore_team", raising=False)
    team("share", BOB, team="Acme", text="The release freeze starts on March 10")
    assert _news(client, CAROL).json() == {"teams": [], "text": ""}
