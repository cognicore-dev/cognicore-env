"""The base of team memory on the hosted server: shared facts stay current, members see what
teammates shared since their last look, and a team can be searched on its own."""

import contextlib
import json
import sqlite3
import time
from types import SimpleNamespace

import jwt
import pytest

from cognicore.connectors import remote, teams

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
    monkeypatch.delenv("COGNICORE_DB_PATH", raising=False)
    monkeypatch.setattr(remote, "_team_registry", None)


@pytest.fixture
def team_tools(monkeypatch):
    """This server offers the team tools (COGNICORE_TOOLSETS includes teams)."""
    tools = remote.mcp._tool_manager._tools
    if "cognicore_team" not in tools:
        monkeypatch.setitem(tools, "cognicore_team", remote.ALL_TOOLS["cognicore_team"])


def team(action, user, **kw):
    return remote.cognicore_team(action, _ctx(user), **kw)


def _code(out):
    return out.split(": ", 1)[1].split()[0]


def _rows(team_id):
    with contextlib.closing(sqlite3.connect(remote._teams()._db_path(team_id))) as conn:
        return conn.execute("SELECT entry_id, text, invalidated_by FROM memory_entries ORDER BY entry_id").fetchall()


@pytest.fixture
def acme():
    """Alice owns Acme; Bob is an editor, Carol a viewer; Dan is not a member."""
    team("create", ALICE, name="Acme", your_name="Alice")
    team("join", BOB, code=_code(team("invite", ALICE, team="Acme", role="editor")), your_name="Bob")
    team("join", CAROL, code=_code(team("invite", ALICE, team="Acme", role="viewer")), your_name="Carol")
    return remote._teams().teams_for(ALICE)[0]["team_id"]


@pytest.fixture
def beta(acme):
    """Alice also owns Beta, with Dan as an editor; Bob and Carol are not in it."""
    team("create", ALICE, name="Beta", your_name="Alice")
    team("join", DAN, code=_code(team("invite", ALICE, team="Beta", role="editor")), your_name="Dan")
    return remote._teams().resolve(ALICE, "Beta")["team_id"]


# --- 1. shared facts stay current -----------------------------------------------------------------

def test_a_teammates_changed_value_replaces_the_old_fact_for_everyone(acme):
    team("share", BOB, team="Acme", text="Staging runs on port 8000")
    out = team("share", ALICE, team="Acme", text="Staging runs on port 8100")
    old, new = _rows(acme)
    assert f"team:{acme}:{new[0]} replaces team:{acme}:{old[0]}" in out
    assert old[2] == str(new[0]) and new[2] is None  # kept, but marked as replaced

    found = team("recall", CAROL, team="Acme", text="staging port")
    assert "port 8100" in found and "port 8000" not in found
    everywhere = remote.cognicore_recall("staging port", _ctx(CAROL))
    assert "port 8100" in everywhere and "port 8000" not in everywhere


def test_a_replaced_fact_found_alone_is_labelled_outdated_with_its_team_id(acme):
    team("share", BOB, team="Acme", text="The nightly build starts at 2am")
    team("share", ALICE, team="Acme", text="The nightly build starts at 4am")
    old, new = _rows(acme)
    hits = remote._teams().search_team(CAROL, "Acme", "2am")[1]
    labelled = [r.entry.text for _, r in hits if str(r.entry.entry_id) == str(old[0])]
    assert labelled == [f"[outdated: replaced by id=team:{acme}:{new[0]}] The nightly build starts at 2am"]


def test_sharing_a_fact_again_stores_nothing_and_logs_nothing(acme):
    first = team("share", BOB, team="Acme", text="Release on Friday")
    audit = team("audit", ALICE, team="Acme")
    again = team("share", ALICE, team="Acme", text="release on friday.")
    (row,) = _rows(acme)
    assert f"ids=team:{acme}:{row[0]}" in first and f"team:{acme}:{row[0]} was already in team memory" in again
    assert team("audit", ALICE, team="Acme") == audit


def test_different_facts_and_identifiers_are_not_merged(acme):
    team("share", BOB, team="Acme", text="Ticket ENG-4127 blocks the release")
    out = team("share", BOB, team="Acme", text="Ticket ENG-4128 blocks the release. The staging key is in Vault")
    assert len(_rows(acme)) == 3 and "replaces" not in out and "already" not in out


def test_secrets_are_redacted_before_facts_are_compared(acme):
    team("share", BOB, team="Acme", text="The deploy token is ghp_" + "a" * 36)
    out = team("share", ALICE, team="Acme", text="The deploy token is ghp_" + "b" * 36)
    assert "was already in team memory" in out and len(_rows(acme)) == 1
    assert "ghp_" not in json.dumps([r[1] for r in _rows(acme)])


# --- 3. one team on its own -------------------------------------------------------------------------

def test_recall_on_one_team_leaves_out_your_other_teams_and_your_own_memory(acme, beta):
    team("share", BOB, team="Acme", text="Acme deploys from the main branch")
    team("share", DAN, team="Beta", text="Beta deploys from the release branch")
    remote.cognicore_remember("I deploy from my laptop", _ctx(ALICE))
    out = team("recall", ALICE, team="Acme", text="deploys branch")
    assert "Acme deploys" in out and "Beta deploys" not in out and "laptop" not in out
    assert "shared by Bob" in out and f"#team:{acme}:" in out
    assert "Beta deploys" in team("recall", ALICE, team="Beta", text="deploys branch")


def test_recall_on_a_team_you_are_not_in_reveals_nothing(acme, beta):
    team("share", DAN, team="Beta", text="Beta deploys from the release branch")
    for who, which in ((BOB, "Beta"), (BOB, beta), (DAN, "Acme"), (DAN, acme)):
        assert team("recall", who, team=which, text="deploys") == f"Error: {teams.NOT_FOUND}"
    assert team("recall", BOB, team="Acme", text="  ") == "Error: give the text to search for."
    assert team("recall", BOB, team="Acme", text="nothing like this") == "(none in Acme)"


# --- 2. what teammates shared since your last look -----------------------------------------------

def test_news_lists_teammates_updates_once_and_never_your_own(acme):
    team("share", BOB, team="Acme", text="Release on Friday")
    first = team("news", CAROL, team="Acme")
    assert "Release on Friday (Bob," in first and "Bob joined the team" in first
    assert "Carol joined" not in first  # her own
    assert team("news", CAROL, team="Acme").startswith("Team Acme: nothing new since ")
    assert "Release on Friday" not in team("news", BOB, team="Acme")

    team("share", ALICE, team="Acme", text="The design review is on Tuesday")
    later = team("news", CAROL, team="Acme")
    assert later.startswith("Team Acme: 1 update(s) since ") and "design review is on Tuesday (Alice," in later


def test_news_shows_an_updated_fact_once_in_its_new_version(acme):
    team("share", BOB, team="Acme", text="Staging runs on port 8000")
    team("news", CAROL, team="Acme")
    team("share", ALICE, team="Acme", text="Staging runs on port 8100")
    out = team("news", CAROL, team="Acme")
    # Once, in its new version, with the value it replaced.
    assert '[updated, was "Staging runs on port 8000"] Staging runs on port 8100 (Alice,' in out
    assert out.count("8000") == 1


def test_news_lists_shared_handoffs_and_people_who_left(acme):
    save = remote.cognicore_save_session(_ctx(BOB), agent="codex", handoff_json=json.dumps({
        "goal": "Ship the checkout redesign", "current_state": "Cart done", "open_tasks": ["Payment step"]}))
    team("news", BOB, team="Acme")
    team("handoff", BOB, team="Acme", text=json.loads(save)["session_id"])
    remote.cognicore_team_remove("Acme", _ctx(ALICE), member=CAROL)
    alice = team("news", ALICE, team="Acme")
    assert "New handoff '" in alice and "from codex (Bob," in alice
    assert "removed" not in alice  # her own action
    bob = team("news", BOB, team="Acme")
    assert "Alice removed github:3" in bob and "handoff" not in bob  # Carol has left, so her id is shown


def test_news_caps_each_team_and_counts_the_rest(acme):
    for n in range(14):
        team("share", BOB, team="Acme", text=f"Service {n} owns queue q{n}x")
    out = team("news", CAROL, team="Acme")
    listed = [line for line in out.splitlines() if line.startswith("  - ")]
    assert len(listed) == teams.MAX_NEWS and out.endswith(f"... and {15 - teams.MAX_NEWS} more")


def test_news_covers_every_team_you_are_in_and_no_other(acme, beta):
    team("share", BOB, team="Acme", text="Acme ships on Friday")
    team("share", DAN, team="Beta", text="Beta ships on Monday")
    alice = team("news", ALICE)
    assert "Acme ships on Friday" in alice and "Beta ships on Monday" in alice
    bob = team("news", BOB)
    assert "Beta" not in bob
    assert team("news", "github:99") == "No teams."
    assert team("news", BOB, team="Beta") == f"Error: {teams.NOT_FOUND}"


def test_leaving_and_deleting_forget_when_you_last_looked(acme):
    team("news", CAROL, team="Acme")
    registry = remote._teams()
    with registry._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM seen WHERE team_id = ?", (acme,)).fetchone()[0] == 1
    remote.cognicore_team_remove("Acme", _ctx(CAROL))
    team("news", BOB, team="Acme")
    with registry._conn() as conn:
        assert [tuple(r) for r in conn.execute("SELECT user_id FROM seen WHERE team_id = ?", (acme,))] == [(BOB,)]
    remote.cognicore_team_remove("Acme", _ctx(ALICE), delete_team=True)
    with registry._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 0


# --- the line on resume ---------------------------------------------------------------------------

def test_resume_names_teams_with_updates_without_marking_them_seen(acme, team_tools):
    remote.cognicore_save_session(_ctx(CAROL), agent="claude", handoff_json=json.dumps({"goal": "Write docs"}))
    assert "Team updates since your last look: Acme (1)." in remote.cognicore_resume_session(_ctx(CAROL))  # Bob joined
    team("news", CAROL, team="Acme")
    team("news", BOB, team="Acme")
    assert "Team updates" not in remote.cognicore_resume_session(_ctx(CAROL))
    team("share", BOB, team="Acme", text="Release on Friday")
    note = "Team updates since your last look: Acme (1)."
    assert note in remote.cognicore_resume_session(_ctx(CAROL))
    assert note in remote.cognicore_resume_session(_ctx(CAROL))  # still unread
    assert "Team updates" not in remote.cognicore_resume_session(_ctx(BOB))  # his own share
    team("news", CAROL, team="Acme")
    assert "Team updates" not in remote.cognicore_resume_session(_ctx(CAROL))
    assert "Team updates" not in remote.cognicore_resume_session(_ctx(CAROL), format="json")
    assert "Team updates" not in remote.cognicore_resume_session(_ctx(DAN))


def test_resume_says_nothing_about_teams_where_team_tools_are_not_offered(acme, monkeypatch):
    monkeypatch.delitem(remote.mcp._tool_manager._tools, "cognicore_team", raising=False)
    team("share", BOB, team="Acme", text="Release on Friday")
    assert "Team updates" not in remote.cognicore_resume_session(_ctx(CAROL))
