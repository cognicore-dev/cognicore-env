"""Team session handoffs on the hosted server: one member's agent shares where its work stands,
and a teammate's agent, in any app, continues from it."""

import json
import sqlite3
import time
from types import SimpleNamespace

import jwt
import pytest

from cognicore.connectors import remote, teams
from cognicore.memory.context_preservation import save_session

ALICE, BOB, CAROL, DAN = "github:1", "google:2", "github:3", "google:4"
SECRET = "sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6"
HANDOFF = {
    "goal": "Move billing to the new invoices API",
    "current_state": "Invoices endpoint migrated; refunds still call the old API",
    "decisions": [{"what": "Round amounts with ROUND_HALF_UP", "why": "finance requires it"}],
    "open_tasks": ["Migrate refunds in billing/refunds.py to /v2/invoices"],
    "key_facts": [f"Staging uses API key {SECRET}", "The invoices API runs on port 8443"],
    "files": ["billing/refunds.py"],
}


def _ctx(user_id):
    token = jwt.encode({"sub": user_id, "typ": "access", "exp": int(time.time()) + 600},
                       remote.JWT_SECRET, algorithm=remote.JWT_ALGORITHM)
    request = SimpleNamespace(headers={"Authorization": f"Bearer {token}"}, query_params={})
    return SimpleNamespace(request_context=SimpleNamespace(request=request, meta=None))


@pytest.fixture(autouse=True)
def hosted(tmp_path, monkeypatch):
    monkeypatch.setenv("COGNICORE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNICORE_USE_SEMANTIC", "0")
    monkeypatch.delenv("COGNICORE_DB_PATH", raising=False)
    monkeypatch.setattr(remote, "_team_registry", None)


def team(action, user, **kw):
    return remote.cognicore_team(action, _ctx(user), **kw)


def _code(out):
    return out.split(": ", 1)[1].split()[0]


def _save(user, handoff=HANDOFF, **kw):
    return json.loads(remote.cognicore_save_session(_ctx(user), agent="claude-code",
                                                    handoff_json=json.dumps(handoff), **kw))["session_id"]


def _team_session_id(out):
    return out.rsplit("(id ", 1)[1].rstrip(").")


@pytest.fixture
def acme():
    """Alice owns Acme; Bob is an editor, Carol a viewer; Dan is not a member."""
    team("create", ALICE, name="Acme", your_name="Alice")
    team("join", BOB, code=_code(team("invite", ALICE, team="Acme", role="editor")), your_name="Bob")
    team("join", CAROL, code=_code(team("invite", ALICE, team="Acme", role="viewer")), your_name="Carol")
    return remote._teams().teams_for(ALICE)[0]["team_id"]


def test_a_teammate_continues_from_a_shared_handoff_with_its_exact_values(acme):
    _save(ALICE)
    out = team("handoff", ALICE, team="Acme")
    assert out.startswith("Shared handoff") and "with Acme" in out, out
    brief = team("resume", BOB, team="Acme")
    assert brief.startswith(f"Team Acme: handoff {_team_session_id(out)} shared by Alice from claude-code")
    for value in ("invoices API", "refunds", "ROUND_HALF_UP", "billing/refunds.py", "8443"):
        assert value in brief, value
    assert SECRET not in brief  # redacted when saved, and again when shared
    assert "No handoffs" not in team("resume", CAROL, team="Acme")  # viewers read too


def test_sharing_again_is_a_no_op_until_the_session_changes(acme):
    backend = remote.get_backend(_ctx(ALICE))
    save_session(backend, supplied_handoff=HANDOFF, agent="codex", session_key="k1")
    first = team("handoff", ALICE, team="Acme")
    assert team("handoff", ALICE, team="Acme").startswith("Acme already has the latest version")
    time.sleep(0.01)
    save_session(backend, supplied_handoff={**HANDOFF, "current_state": "Refunds migrated too; ready for review"},
                 agent="codex", session_key="k1")
    again = team("handoff", ALICE, team="Acme")
    assert again.startswith("Updated handoff") and _team_session_id(again) == _team_session_id(first)
    assert "ready for review" in team("resume", BOB, team="Acme")
    assert len(team("handoffs", CAROL, team="Acme").splitlines()) == 1


def test_a_session_is_picked_by_id_or_topic_and_listed_with_who_shared_it(acme):
    billing = _save(ALICE)
    _save(ALICE, {"goal": "Fix the flaky login test", "current_state": "Retry added around the OAuth mock"})
    by_id = team("handoff", ALICE, team="Acme", text=billing)
    assert "billing" in team("resume", BOB, team="Acme", text=_team_session_id(by_id)).lower()
    team("handoff", ALICE, team="Acme", text="flaky login")
    _save(BOB, {"goal": "Write the refunds runbook", "current_state": "Outline done"})
    team("handoff", BOB, team="Acme")
    listing = team("handoffs", CAROL, team="Acme").splitlines()
    assert len(listing) == 3
    assert sum("(shared by Alice)" in line for line in listing) == 2 and "(shared by Bob)" in listing[0]
    assert "OAuth mock" in team("resume", CAROL, team="Acme", text="flaky login")
    assert "runbook" in team("resume", CAROL, team="Acme")  # newest by default
    assert team("resume", CAROL, team="Acme", text="sess_20990101_000000_deadbeef") == \
        "Error: No handoff sess_20990101_000000_deadbeef in Acme."


def test_roles_decide_who_shares_and_unshares(acme):
    _save(CAROL)
    assert "needs the owner or editor role" in team("handoff", CAROL, team="Acme")
    _save(ALICE)
    alice_copy = _team_session_id(team("handoff", ALICE, team="Acme"))
    assert "needs the owner or editor role" in team("unshare", CAROL, team="Acme", text=alice_copy)
    assert team("unshare", BOB, team="Acme", text=alice_copy) == \
        "Error: Editors can unshare only the handoffs they shared."
    _save(BOB, {"goal": "Write the refunds runbook"})
    bob_copy = _team_session_id(team("handoff", BOB, team="Acme"))
    assert team("unshare", BOB, team="Acme", text=bob_copy).startswith("Unshared")
    assert team("unshare", ALICE, team="Acme", text=alice_copy).startswith("Unshared")
    assert team("resume", BOB, team="Acme") == "No handoffs shared with Acme yet."
    assert team("unshare", ALICE, team="Acme", text=alice_copy) == f"Error: No handoff {alice_copy} in Acme."
    actions = [line.split()[2] for line in team("audit", ALICE, team="Acme").splitlines()]
    assert actions.count("handoff") == 2 and actions.count("unshare") == 2


def test_recall_finds_handoff_facts_labelled_with_the_sharer_and_unsharing_removes_them(acme):
    _save(ALICE)
    copy = _team_session_id(team("handoff", ALICE, team="Acme"))
    hit = [line for line in remote.cognicore_recall("invoices API port 8443", _ctx(BOB)).splitlines()
           if "8443" in line]
    assert hit and "team Acme, shared by Alice" in hit[0], hit
    team("unshare", ALICE, team="Acme", text=copy)
    assert "8443" not in remote.cognicore_recall("invoices API port 8443", _ctx(BOB))
    assert "8443" in remote.cognicore_recall("invoices API port 8443", _ctx(ALICE))  # her own copy stays


def test_the_team_copy_names_the_project_folder_not_the_sharers_home_path(acme, tmp_path):
    save_session(remote.get_backend(_ctx(ALICE)), supplied_handoff=HANDOFF,
                 project=str(tmp_path / "Users" / "alice" / "work" / "acme-api"))
    copy = _team_session_id(team("handoff", ALICE, team="Acme"))
    db = remote._teams()._db_path(acme)
    with sqlite3.connect(db) as conn:
        project, doc = conn.execute("SELECT project, handoff_json FROM sessions WHERE session_id = ?",
                                    (copy,)).fetchone()
    assert project == "acme-api" and json.loads(doc)["provenance"]["project"] == "acme-api"
    assert "alice" not in doc.lower().replace("alice's", "")


def test_a_team_holds_a_bounded_number_of_handoffs(acme, monkeypatch):
    monkeypatch.setattr(teams, "MAX_HANDOFFS", 1)
    _save(ALICE)
    team("handoff", ALICE, team="Acme")
    assert team("handoff", ALICE, team="Acme").startswith("Acme already has")  # updating never counts
    _save(ALICE, {"goal": "Fix the flaky login test"})
    assert team("handoff", ALICE, team="Acme") == \
        "Error: Acme already has 1 shared handoffs; unshare some first."


def test_handoffs_are_part_of_the_opt_in_teams_toolset_only():
    assert remote.TOOLSETS["teams"] == ["cognicore_team", "cognicore_team_remove"]
    assert "teams" in remote.OPT_IN_TOOLSETS
