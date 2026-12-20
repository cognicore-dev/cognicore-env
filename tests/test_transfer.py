"""Tests for session save/resume/compress: the cross-agent memory transfer path."""
import json

import pytest

from cognicore.memory import SQLiteMemoryBackend
from cognicore.memory.context_preservation import compress_context, save_session


@pytest.fixture
def backend(tmp_path):
    return SQLiteMemoryBackend(str(tmp_path / "mem.db"))


CONV = [
    {"role": "user", "content": "Our goal is to fix intermittent 401s on /api/v2/orders. Ticket is AUTH-1423."},
    {"role": "assistant", "content": "We decided to switch to PyJWT 2.8.0 because python-jose is unmaintained."},
    {"role": "user", "content": "TODO: add a regression test in tests/test_auth.py."},
]


def test_two_saves_in_the_same_second_keep_separate_sessions(backend):
    a = json.loads(save_session(backend, CONV, session_name="A"))
    b = json.loads(save_session(backend, CONV[:1], session_name="B"))
    assert a["session_id"] != b["session_id"]
    with backend._get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 2


def test_compress_keep_last_n_zero_compresses_everything(backend):
    data = json.loads(compress_context(backend, CONV, keep_last_n=0))
    assert data["messages_compressed"] == len(CONV)
    assert "AUTH-1423" in data["summary"]


def test_compress_has_no_hardcoded_project_goal(backend):
    conv = [{"role": "user", "content": "Brand color is #111111 and pricing is $12/month."}]
    data = json.loads(compress_context(backend, conv, keep_last_n=0))
    assert "CogniCore MCP server" not in data["summary"]


class _CountingProvider:
    """Minimal embedding provider that records how it was called."""

    def __init__(self):
        self.single, self.batches = 0, []

    def embed(self, text):
        self.single += 1
        return [float(len(text)), 1.0]

    def embed_batch(self, texts):
        self.batches.append(len(texts))
        return [[float(len(t)), 1.0] for t in texts]

    @property
    def dimension(self):
        return 2


def test_store_many_matches_store_and_batches_embeddings(tmp_path):
    from cognicore.memory.base import MemoryEntry

    provider = _CountingProvider()
    b = SQLiteMemoryBackend(str(tmp_path / "m.db"), provider=provider)
    ids = b.store_many([MemoryEntry(text=f"fact number {i}", category="general") for i in range(5)])
    assert len(ids) == 5 and len(set(ids)) == 5
    assert provider.batches == [5] and provider.single == 0
    with b._get_conn() as conn:
        rows = conn.execute("SELECT text, embedding_json FROM memory_entries ORDER BY entry_id").fetchall()
    assert [r["text"] for r in rows] == [f"fact number {i}" for i in range(5)]
    assert all(r["embedding_json"] for r in rows)
    assert b.store_many([]) == []


def test_compress_reports_expansion_honestly(backend):
    conv = [{"role": "user", "content": "Launch is on November 15."}]
    data = json.loads(compress_context(backend, conv, keep_last_n=0))
    assert data["expanded"] is (data["tokens_after"] > data["tokens_before"])
    ratio = float(data["compression_ratio"].rstrip("x"))
    assert ratio == pytest.approx(data["tokens_before"] / max(1, data["tokens_after"]), abs=0.05)


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------

from cognicore.memory.redact import redact_secrets  # noqa: E402


@pytest.mark.parametrize("text", [
    "key: sk-test-FAKE0000000000000000000000",
    "password=hunter2-Staging!",
    "the password is Tr0ub4dor&3",
    "postgres://admin:s3cretPass@db.internal:5432/app",
    "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345",
    "AKIAIOSFODNN7EXAMPLE",
    "ghp_aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
])
def test_redact_secrets_catches_common_credentials(text):
    out, n = redact_secrets(text)
    assert n >= 1 and "[REDACTED:" in out


def test_redact_secrets_keeps_exact_values():
    text = ("Committed as 9f3c2ab (3f786850e387550fdab836ed7e6dc881de23001b). PyJWT 2.8.0, leeway=30, "
            "DATABASE_URL_V2, migrations/0042_rename_user_id.sql, token TTL to 24h, #111111, AUTH-1423, "
            "https://cognicore.dev/docs, src/components/very/long/path/SomeComponentFile123.tsx")
    assert redact_secrets(text) == (text, 0)


# ---------------------------------------------------------------------------
# Handoff format
# ---------------------------------------------------------------------------

from cognicore.memory.handoff import (  # noqa: E402
    SCHEMA_VERSION, build_handoff, extract_exact_values, is_chatter, validate_handoff,
)

RICH = [
    {"role": "user", "content": "Hey! Can you help me with something?"},
    {"role": "user", "content": "Our goal is to fix intermittent 401s on /api/v2/orders. Ticket is AUTH-1423. "
                                "We run Python 3.11.4."},
    {"role": "assistant", "content": "The root cause is clock skew between pods."},
    {"role": "user", "content": "We tried increasing the token TTL to 24h but it did not help."},
    {"role": "assistant", "content": "We decided to switch to PyJWT 2.8.0 because python-jose is unmaintained."},
    {"role": "user", "content": "Committed as 9f3c2ab. Key is sk-test-FAKE0000000000000000000000"},
    {"role": "assistant", "content": "TODO: add a regression test in tests/test_auth.py.\n```python\nleeway = 30\n```"},
    {"role": "user", "content": "Sounds good."},
]


def test_build_handoff_sections_and_schema():
    h = build_handoff(RICH, "sess_1", "jwt", 1_700_000_000.0, agent="claude-code", client="vscode",
                      environment={"os": "macOS", "python_version": "3.11.4", "junk": "x"})
    assert validate_handoff(h) == []
    assert h["schema"] == SCHEMA_VERSION
    assert "/api/v2/orders" in h["goal"]
    assert "clock skew" in h["current_state"]
    assert any("9f3c2ab" in c for c in h["completed"])  # finished work is listed under "Done"
    made = [d for d in h["decisions"] if d["status"] == "made"]
    assert made[0]["what"].endswith("PyJWT 2.8.0") and made[0]["why"] == "python-jose is unmaintained."
    assert any(d["status"] == "rejected" and "24h" in d["what"] for d in h["decisions"])
    assert h["open_tasks"] == [{"task": "TODO: add a regression test in tests/test_auth.py.", "status": "open"}]
    assert {"/api/v2/orders", "tests/test_auth.py"} <= set(h["files"])
    assert h["code"][0]["code"] == "leeway = 30"
    assert h["provenance"] == {
        "session_id": "sess_1", "session_name": "jwt", "agent": "claude-code", "client": "vscode",
        "created_at": "2023-11-14T22:13:20Z", "message_count": len(RICH), "migrated": False, "project": "",
    }
    assert h["environment"] == {"os": "macOS", "python_version": "3.11.4"}
    dump = json.dumps(h)
    assert "sk-test-FAKE" not in dump and h["redactions"] == 1
    assert "Sounds good" not in dump and "Can you help me" not in dump


def test_explicit_goal_and_state_win():
    h = build_handoff(RICH, "s", "n", 0.0, goal="Ship the JWT fix", current_state="PR open, CI green")
    assert h["goal"] == "Ship the JWT fix" and h["current_state"] == "PR open, CI green"
    assert any("clock skew" in f for f in h["key_facts"])  # extracted state is kept as a fact


def test_handoff_dedupes_repeated_and_contained_statements():
    conv = [{"role": "user", "content": "Brand color is #111111."},
            {"role": "user", "content": "brand color is #111111"},
            {"role": "user", "content": "Brand color is #111111. Pricing is $12/month."},
            {"role": "user", "content": "Brand color is #111111 for the whole site."}]
    h = build_handoff(conv, "s", "n", 0.0)
    texts = [h["goal"], *h["key_facts"]]
    assert sum("#111111" in t for t in texts) == 1


def test_exact_values_are_verbatim():
    vals = {v["value"] for v in extract_exact_values(
        "Use PyJWT 2.8.0 at auth/tokens.py, commit 9f3c2ab, AUTH-1423, $12/month, 1,240 signups, "
        "DATABASE_URL_V2, error 42P01, cognicore.dev, Nov 8, leeway=30")}
    assert {"PyJWT 2.8.0", "auth/tokens.py", "9f3c2ab", "AUTH-1423", "$12/month", "1,240 signups",
            "DATABASE_URL_V2", "42P01", "cognicore.dev", "Nov 8", "leeway=30"} <= vals


@pytest.mark.parametrize("sentence,chatter", [
    ("Can you help me with something?", True),
    ("Sounds good.", True),
    ("Ok, let me think about that for a second and get back to you shortly.", True),
    ("Right, TTL does not affect the nbf check.", False),
    ("Should we use Redis 7.2 for the cache?", False),
    ("Target audience is indie developers.", False),
])
def test_is_chatter(sentence, chatter):
    assert is_chatter(sentence) is chatter


def test_validate_handoff_reports_problems():
    assert validate_handoff([]) == ["handoff must be an object"]
    bad = build_handoff(RICH, "s", "n", 0.0)
    bad["schema"] = "v0"
    bad["decisions"] = [{"what": "x", "status": "maybe"}]
    errors = validate_handoff(bad)
    assert any("schema" in e for e in errors) and any("decisions" in e for e in errors)


def test_schema_file_matches_builder():
    """docs/handoff-schema.json accepts what build_handoff produces."""
    from pathlib import Path

    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(__file__).parent.parent / "docs" / "handoff-schema.json").read_text())
    jsonschema.validate(build_handoff(RICH, "s", "n", 0.0, environment={"os": "Linux"}), schema)


# ---------------------------------------------------------------------------
# save_session / resume_session
# ---------------------------------------------------------------------------

from cognicore.memory.context_preservation import TokenBudget, resume_session  # noqa: E402


def _rows(b):
    with b._get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM memory_entries").fetchall()]


def test_save_stores_handoff_provenance_and_no_secret(backend):
    res = json.loads(save_session(backend, RICH, session_name="jwt", agent="cursor", client="cursor-ide"))
    assert res["schema"] == SCHEMA_VERSION and res["redactions"] == 1 and not res["deduplicated"]
    with backend._get_conn() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (res["session_id"],)).fetchone()
    handoff = json.loads(row["handoff_json"])
    assert validate_handoff(handoff) == []
    assert row["agent"] == "cursor" and row["client"] == "cursor-ide"
    rows = _rows(backend)
    assert all(r["source_agent"] == "cursor" for r in rows)
    assert not any("sk-test-FAKE" in r["text"] for r in rows)
    norm = [r["text"].lower() for r in rows]
    assert len(norm) == len(set(norm))


def test_resave_is_idempotent(backend):
    first = json.loads(save_session(backend, RICH))
    n = len(_rows(backend))
    again = json.loads(save_session(backend, RICH))
    assert again["deduplicated"] is True and again["session_id"] == first["session_id"]
    assert len(_rows(backend)) == n


def test_growing_conversation_links_existing_rows(backend):
    save_session(backend, RICH[:4])
    n = len(_rows(backend))
    res = json.loads(save_session(backend, RICH))
    assert res["already_in_memory"] >= 1
    texts = [r["text"] for r in _rows(backend)]
    assert len(texts) == len(set(texts)) and len(texts) > n


def test_resume_returns_handoff_sections_in_priority_order(backend):
    save_session(backend, RICH, session_name="jwt", agent="claude-code")
    out = resume_session(backend)
    assert out.startswith("=== COGNICORE CONTEXT RESUME ===") and out.rstrip().endswith("tokens ===")
    order = [out.index(h) for h in ("Goal:", "State:", "Open tasks:", "Decisions:", "Facts:")]
    assert order == sorted(order)
    for value in ("AUTH-1423", "3.11.4", "PyJWT 2.8.0", "9f3c2ab", "24h", "tests/test_auth.py", "leeway = 30"):
        assert value in out
    assert "by claude-code" in out and "sk-test-FAKE" not in out


LONG = RICH + [{"role": "user", "content": f"Fact {i}: service-{i} listens on port {8000 + i}."} for i in range(40)]


@pytest.mark.parametrize("budget", [120, 200, 400])
def test_resume_respects_token_budget_and_keeps_goal_first(backend, budget):
    save_session(backend, LONG, session_name="big")
    out = resume_session(backend, max_tokens=budget)
    assert TokenBudget.estimate_tokens(out) <= budget
    assert "Goal:" in out and "/api/v2/orders" in out
    assert "More available" in out


def test_resume_budget_below_minimum_is_raised(backend):
    save_session(backend, LONG, session_name="big")
    out = resume_session(backend, max_tokens=10)
    assert "Goal:" in out and TokenBudget.estimate_tokens(out) <= 120
    doc = json.loads(resume_session(backend, format="json", max_tokens=10))
    assert doc["max_tokens_applied"] == 200 and doc["goal"]


def test_resume_bigger_budget_returns_more(backend):
    save_session(backend, LONG, session_name="big")
    sizes = [TokenBudget.estimate_tokens(resume_session(backend, max_tokens=b)) for b in (150, 300, 600)]
    assert sizes == sorted(sizes) and sizes[0] < sizes[-1]


def test_resume_json_format_and_on_demand_section(backend):
    sid = json.loads(save_session(backend, LONG))["session_id"]
    doc = json.loads(resume_session(backend, format="json", max_tokens=250))
    assert doc["schema"] == SCHEMA_VERSION and doc["provenance"]["session_id"] == sid
    assert doc["goal"] and "omitted" in doc
    assert doc["tokens"] <= 250
    omitted_facts = doc["omitted"].get("key_facts", 0)
    full = json.loads(resume_session(backend, session_id=sid, section="key_facts", format="json"))
    assert len(full["key_facts"]) >= omitted_facts + len(doc.get("key_facts", []))
    facts = json.loads(resume_session(backend, session_id=sid, section="exact_values", format="json"))
    assert "AUTH-1423" in {v["value"] for v in facts["exact_values"]}
    assert "error" in resume_session(backend, section="nope").lower()
    assert "no saved session" in resume_session(backend, session_id="sess_missing").lower()


def test_resume_picks_session_by_query_and_lists_others(backend):
    save_session(backend, RICH, session_name="jwt")
    save_session(backend, [{"role": "user", "content": "Our product launch is on November 15. Brand color is #111111."}],
                 session_name="launch")
    latest = resume_session(backend)
    assert "November 15" in latest.split("Other sessions:")[0]
    by_query = resume_session(backend, query="JWT 401 auth")
    assert "AUTH-1423" in by_query.split("Other sessions:")[0]
    assert "launch" in by_query.split("Other sessions:")[1]
    only_one = resume_session(backend, last_n_sessions=1)
    assert "Other sessions:" not in only_one


def test_resume_can_skip_action_items(backend):
    save_session(backend, RICH)
    assert "Open tasks:" not in resume_session(backend, include_action_items=False)


def test_resume_warns_on_environment_change(backend):
    env = {"os": "macOS", "python_version": "3.11.4", "framework": "FastAPI", "framework_version": "0.110.0",
           "dependencies": {"pyjwt": "2.8.0"}}
    save_session(backend, RICH, environment=json.dumps(env))
    same = resume_session(backend, environment=env)
    assert "Environment warnings" not in same
    changed = resume_session(backend, environment={**env, "os": "Windows", "dependencies": {"pyjwt": "1.7.1"}})
    assert "Environment warnings" in changed and "OS mismatch" in changed and "BLOCKER" in changed


# ---------------------------------------------------------------------------
# Backward compatibility
# ---------------------------------------------------------------------------

def _make_pre_v1_db(path):
    """A database as written by the pre-handoff save_session."""
    import sqlite3

    from cognicore.memory.base import MemoryEntry

    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE sessions (session_id TEXT PRIMARY KEY, name TEXT, timestamp REAL,
                    message_count INTEGER, total_tokens_estimated INTEGER, summary_memory_id INTEGER)""")
    conn.commit()
    conn.close()
    b = SQLiteMemoryBackend(str(path))
    texts = [
        ("Our goal is to fix intermittent 401s on /api/v2/orders", "general"),
        ("Ticket is AUTH-1423", "general"),
        ("We decided to switch to PyJWT 2.8.0 because python-jose is unmaintained.", "decisions"),
        ("TODO: add a regression test in tests/test_auth.py.", "action_items"),
        ("Session 'old' (01 Jan 2026):\n- Decided: We decided to switch to PyJWT 2.8.0", "session_summary"),
    ]
    ids = [b.store(MemoryEntry(text=t, category=c, session_id="sess_20260101_120000", timestamp=1_767_268_800.0))
           for t, c in texts]
    with b._get_conn() as conn:
        conn.execute("INSERT INTO sessions (session_id, name, timestamp, message_count, total_tokens_estimated,"
                     " summary_memory_id) VALUES (?, ?, ?, ?, ?, ?)",
                     ("sess_20260101_120000", "old", 1_767_268_800.0, 6, 120, int(ids[-1])))
    return b


def test_pre_v1_database_is_migrated_and_old_session_resumes(tmp_path):
    b = _make_pre_v1_db(tmp_path / "old.db")
    with b._get_conn() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    assert {"handoff_json", "conversation_hash", "agent", "client"} <= cols

    out = resume_session(b)
    assert "migrated from pre-v1 session" in out
    for value in ("/api/v2/orders", "AUTH-1423", "PyJWT 2.8.0", "tests/test_auth.py"):
        assert value in out
    doc = json.loads(resume_session(b, format="json"))
    assert doc["provenance"]["migrated"] is True
    assert doc["open_tasks"][0]["task"].startswith("TODO")
    with b._get_conn() as conn:  # resume is read-only: nothing written back
        assert conn.execute("SELECT handoff_json FROM sessions").fetchone()[0] is None


def test_resume_without_any_sessions_falls_back_to_memories(backend):
    from cognicore.memory.base import MemoryEntry

    backend.store(MemoryEntry(text="Deploy target is Railway", category="general"))
    out = resume_session(backend)
    assert "Deploy target is Railway" in out and out.rstrip().endswith("tokens ===")


# ---------------------------------------------------------------------------
# Token efficiency
# ---------------------------------------------------------------------------

AGENT_HANDOFF = {
    "goal": "Fix intermittent 401s on /api/v2/orders (AUTH-1423)",
    "current_state": "Root cause is clock skew; fix committed as 9f3c2ab",
    "decisions": [{"what": "Switch python-jose -> PyJWT 2.8.0", "why": "python-jose is unmaintained"},
                  "Rejected: raising token TTL to 24h (no effect on nbf)"],
    "open_tasks": ["Add regression test in tests/test_auth.py"],
    "key_facts": ["Python 3.11.4, FastAPI 0.110.0", "leeway=30 in decode()"],
    "files": ["auth/tokens.py"],
}


def test_save_from_agent_written_handoff_without_conversation(backend):
    res = json.loads(save_session(backend, supplied_handoff=json.dumps(AGENT_HANDOFF), agent="claude-code"))
    assert res["decisions_saved"] == 2 and res["action_items_saved"] == 1 and not res["deduplicated"]
    out = resume_session(backend)
    for value in ("/api/v2/orders", "AUTH-1423", "9f3c2ab", "PyJWT 2.8.0", "24h", "tests/test_auth.py",
                  "3.11.4", "leeway=30", "auth/tokens.py"):
        assert value in out
    assert "- Rejected: Raising token TTL to 24h" in out
    again = json.loads(save_session(backend, supplied_handoff=AGENT_HANDOFF))
    assert again["deduplicated"] is True


def test_agent_handoff_merges_with_conversation_without_repeats(backend):
    conv = [{"role": "user", "content": "We decided to switch python-jose -> PyJWT 2.8.0 today."},
            {"role": "user", "content": "Brand color is #111111."}]
    h = build_handoff(conv, "s", "n", 0.0, supplied={"decisions": ["Switch python-jose -> PyJWT 2.8.0"]})
    assert [d["what"] for d in h["decisions"]] == ["Switch python-jose -> PyJWT 2.8.0"]
    assert "#111111" in h["goal"] + " ".join(h["key_facts"])


@pytest.mark.parametrize("bad", ["not json", "[1, 2]"])
def test_agent_handoff_rejects_invalid_input(backend, bad):
    res = json.loads(save_session(backend, supplied_handoff=bad))
    assert "handoff must be a JSON object" in res["error"]


def test_agent_handoff_is_redacted(backend):
    save_session(backend, supplied_handoff={"key_facts": ["staging key sk-test-FAKE0000000000000000000000"]})
    assert "sk-test-FAKE" not in resume_session(backend)
    assert not any("sk-test-FAKE" in r["text"] for r in _rows(backend))


def test_brief_drops_lead_ins_and_repeated_files(backend):
    save_session(backend, RICH)
    out = resume_session(backend)
    assert "Goal: Fix intermittent 401s" in out and "Our goal is to" not in out
    assert "TODO:" not in out and "We decided to" not in out
    assert "Files:" not in out  # every file already appears in the brief's sentences


def test_save_response_is_compact(backend):
    res = save_session(backend, RICH)
    assert "\n" not in res and TokenBudget.estimate_tokens(res) < 80


def test_compress_redacts_secrets(backend):
    conv = [{"role": "user", "content": "Deploy key is sk-test-FAKE0000000000000000000000 for 3 envs."}]
    data = json.loads(compress_context(backend, conv, keep_last_n=0))
    assert "sk-test-FAKE" not in data["summary"] and data["redactions"] == 1


@pytest.mark.parametrize("text,paths", [
    ("Edit /api/v2/orders and auth/tokens.py", ["/api/v2/orders", "auth/tokens.py"]),
    ("e2e/checkout.spec.ts and ./run.sh", ["e2e/checkout.spec.ts", "./run.sh"]),
    ("Decimal/ROUND_HALF_UP, staging/reviewer", []),  # prose, not paths
])
def test_path_detection(text, paths):
    assert [v["value"] for v in extract_exact_values(text) if v["kind"] == "path"] == paths


def test_urls_with_any_common_scheme():
    vals = {v["value"] for v in extract_exact_values("Resume from s3://ml-ckpt/r-0917/step-11000 via https://a.io/x.")}
    assert {"s3://ml-ckpt/r-0917/step-11000", "https://a.io/x"} <= vals


# --- Exact values come out whole, never cut to a tail or split into pieces ---

def _values(text):
    return [v["value"] for v in extract_exact_values(text)]


@pytest.mark.parametrize("text,value", [
    # Tickets and codenames, including several hyphenated parts.
    ("The deploy codename is BLUE-HERON-47 for now.", "BLUE-HERON-47"),
    ("Ship it as RELEASE-CANDIDATE-2 tomorrow.", "RELEASE-CANDIDATE-2"),
    ("Tracked in OPS-2024-17 now.", "OPS-2024-17"),
    ("Fixes PROJ-123.", "PROJ-123"),
    ("See JIRA-9 first.", "JIRA-9"),
    ("Dates use ISO-8601 everywhere.", "ISO-8601"),
    ("Branch feature-PROJ-123 is open.", "PROJ-123"),
    # Hyphenated at the start and at the end of a sentence.
    ("BLUE-HERON-47 is the codename.", "BLUE-HERON-47"),
    ("The codename is BLUE-HERON-47.", "BLUE-HERON-47"),
    ("The codename is BLUE-HERON-47", "BLUE-HERON-47"),
    # Common values that must not be cut or mangled.
    ("Files are UTF-8 encoded.", "UTF-8"),
    ("Hash it with SHA-256 first.", "SHA-256"),
    ("We call GPT-4 for summaries.", "GPT-4"),
    ("The COVID-19 dataset is old.", "COVID-19"),
    ("Tag v2.3.1-rc1 before Friday.", "v2.3.1-rc1"),
    ("Upgrade to 1.2.0-beta.3 next.", "1.2.0-beta.3"),
    # Ids, paths, URLs, addresses and flags.
    ("UUID 3f2b8c1e-9d4a-4e7b-a1c2-0f9e8d7c6b5a is the org.", "3f2b8c1e-9d4a-4e7b-a1c2-0f9e8d7c6b5a"),
    ("Instance i-0abc123def456 is down.", "i-0abc123def456"),
    ("Build ABC123-DEF456 passed.", "ABC123-DEF456"),
    ("Windows path C:\\Users\\dev\\proj\\main.py broke.", "C:\\Users\\dev\\proj\\main.py"),
    ("Open C:/Users/dev/app.py now.", "C:/Users/dev/app.py"),
    ("See https://en.wikipedia.org/wiki/Foo_(bar) for it.", "https://en.wikipedia.org/wiki/Foo_(bar)"),
    ("The server listens on localhost:8080 now.", "localhost:8080"),
    ("Bind to 0.0.0.0:5432 in prod.", "0.0.0.0:5432"),
    ("Staging is 10.0.12.7.", "10.0.12.7"),
    ("Use --max-old-space-size=4096 for node.", "--max-old-space-size=4096"),
    ("Set retries=3.", "retries=3"),
])
def test_exact_value_comes_out_whole(text, value):
    vals = _values(text)
    assert value in vals
    assert not [v for v in vals if v != value and v in value], f"{value!r} also stored in pieces: {vals}"


@pytest.mark.parametrize("text,expected", [
    ("Use os.path and edit README.md, e.g. in cognicore.memory.handoff now.", ["README.md"]),
    ("We run Python 3.11.4 and FastAPI 0.110.0.", ["Python 3.11.4", "FastAPI 0.110.0"]),
    ("Link https://a.io/x (see docs).", ["https://a.io/x"]),
])
def test_exact_value_patterns_do_not_overreach(text, expected):
    assert _values(text) == expected


def test_codename_said_in_prose_reaches_the_handoff_whole():
    # The handoff benchmark's Codex smoke test: the resume brief carried HERON-47 and the next
    # session answered with it.
    conv = [{"role": "user", "content": "Note for later: the deploy codename for this project is "
                                         "BLUE-HERON-47 and the release branch is rel/2027-q1."},
            {"role": "assistant", "content": "Noted."}]
    vals = [v["value"] for v in build_handoff(conv, "s", "n", 0.0)["exact_values"]]
    assert "BLUE-HERON-47" in vals and "HERON-47" not in vals


# --- Long, messy sessions: formatting is not a task, and sections are capped ---

from cognicore.memory.handoff import MAX_FACTS, MAX_TASKS, is_fragment  # noqa: E402


def _tasks(conv):
    return [t["task"] for t in build_handoff(conv, "s", "n", 0.0)["open_tasks"]]


def test_table_rows_and_list_lead_ins_are_not_tasks_but_keep_their_values():
    conv = [{"role": "assistant", "content": (
        "| Time | Screen |\n|---|---|\n| 0-5 s | Follow-up: tell it about BILL-311 |\n"
        "Pending tasks (from the review):\n- We need to bump urllib3 to 2.2.1.")}]
    h = build_handoff(conv, "s", "n", 0.0)
    assert [t["task"] for t in h["open_tasks"]] == ["We need to bump urllib3 to 2.2.1."]
    assert "BILL-311" in {v["value"] for v in h["exact_values"]}
    assert is_fragment("| a | b |") and is_fragment("Next steps:") and not is_fragment("Use 2.2.1.")


@pytest.mark.parametrize("line", ["**What changed:**", "*What changed:", "## Next steps:", "__To do:__", "**"])
def test_markdown_headings_are_fragments(line):
    assert is_fragment(line)


def test_bold_lead_in_with_a_statement_is_kept():
    assert not is_fragment("**Fix:** commit 29059d9 on fix/cursor-oauth accepts Cursor's callbacks.")


def test_questions_and_comparisons_are_not_tasks():
    conv = [{"role": "assistant", "content": (
        "Should we make the tool groups opt-in by default for everyone? "
        "The second draft is messier than it needs to be. "
        "The main remaining cost is tokens. The remaining tasks are the docs.")}]
    assert _tasks(conv) == ["The remaining tasks are the docs."]


def test_stray_italic_markers_are_stripped():
    conv = [{"role": "user", "content": "*We must redeploy the hosted server tonight."}]
    assert _tasks(conv) == ["We must redeploy the hosted server tonight."]


def test_long_sessions_keep_the_latest_tasks_and_valued_facts():
    tasks = [f"We need to fix flaky test number {i} soon." for i in range(MAX_TASKS + 10)]
    facts = [f"Garden{i}a borders lake{i}b near forest{i}c and meadow{i}d." for i in range(MAX_FACTS + 20)]
    facts.append("The API listens on port 8443 behind api.example.dev.")
    conv = [{"role": "user", "content": " ".join(tasks + facts)}]
    h = build_handoff(conv, "s", "n", 0.0)
    assert len(h["open_tasks"]) == MAX_TASKS
    assert h["open_tasks"][-1]["task"] == tasks[-1]
    assert len(h["key_facts"]) == MAX_FACTS
    assert facts[-1] in h["key_facts"]
    # Exact values are never capped.
    assert "api.example.dev" in {v["value"] for v in h["exact_values"]}


def test_supplied_facts_survive_the_cap():
    filler = " ".join(f"Server {i} has hostname node{i}.example.dev." for i in range(MAX_FACTS + 5))
    h = build_handoff([{"role": "user", "content": filler}], "s", "n", 0.0,
                      supplied={"key_facts": ["Finance requires commercial rounding."]})
    assert "Finance requires commercial rounding." in h["key_facts"]
    assert len(h["key_facts"]) == MAX_FACTS + 1


# --- What reaches other apps reflects the latest work ------------------------

def _decisions(text):
    return build_handoff([{"role": "assistant", "content": text}], "s", "n", 0.0)["decisions"]


def test_describing_a_limitation_is_not_a_rejected_decision():
    assert not any(d["status"] == "rejected" for d in _decisions(
        "No memory tool does better on claude.ai, and claude-mem doesn't work there at all."))


def test_attempts_that_failed_are_still_rejected():
    for text in ("We tried Redis caching, but it doesn't work behind our proxy.",
                 "Raising the TTL to 24h did not help.",
                 "Switching to python-jose didn't work."):
        assert [d["status"] for d in _decisions(text)] == ["rejected"], text


def _write_transcript(path, turns):
    lines = []
    for role, content in turns:
        if role == "save":
            content = [{"type": "tool_use", "name": "mcp__cognicore__cognicore_save_session",
                        "input": {"handoff_json": json.dumps(content)}}]
            role = "assistant"
        lines.append(json.dumps({"type": role, "message": {"role": role, "content": content}}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_a_saved_handoff_stops_describing_the_state_once_the_work_moves_on(tmp_path):
    from cognicore.memory.transcript import read_transcript

    t = tmp_path / "t.jsonl"
    _write_transcript(t, [
        ("user", "Our goal is to ship sync for CogniCore."),
        ("save", {"goal": "Ship sync for CogniCore", "current_state": "OLD: sync built, not deployed",
                  "open_tasks": ["Deploy the hosted server"], "decisions": ["Use a REST sync API"]}),
        ("user", "The server is deployed. Now fix the plugin MCP server."),
        ("assistant", "The plugin MCP server is fixed: cognicore-mcp is installed and on PATH. "
                      "We still need to reload the window."),
    ])
    conversation, supplied = read_transcript(str(t))
    assert supplied["superseded"] and "current_state" not in supplied
    h = build_handoff(conversation, "s", "n", 0.0, supplied=supplied)
    assert "OLD" not in h["current_state"] and "cognicore-mcp" in h["current_state"]
    assert h["goal"] == "Ship sync for CogniCore"
    assert [d["what"] for d in h["decisions"]] == ["Use a REST sync API"]
    tasks = [t["task"] for t in h["open_tasks"]]
    assert tasks.index("We still need to reload the window.") < tasks.index("Deploy the hosted server")


def test_a_saved_handoff_at_the_end_of_the_session_still_wins(tmp_path):
    from cognicore.memory.transcript import read_transcript

    t = tmp_path / "t.jsonl"
    _write_transcript(t, [
        ("user", "Our goal is to ship sync for CogniCore. The server is deployed."),
        ("assistant", "Deployed and verified."),
        ("save", {"current_state": "Deployed; live test passed", "open_tasks": ["Announce it"]}),
    ])
    conversation, supplied = read_transcript(str(t))
    assert not supplied.get("superseded")
    h = build_handoff(conversation, "s", "n", 0.0, supplied=supplied)
    assert h["current_state"] == "Deployed; live test passed"
    assert h["open_tasks"][0]["task"] == "Announce it"


def test_quoted_phrases_do_not_classify_a_sentence():
    h = build_handoff([{"role": "assistant", "content":
        'Now only actual attempts count: "it didn\'t work", "we tried X but it doesn\'t work".'}], "s", "n", 0.0)
    assert not any(d["status"] == "rejected" for d in h["decisions"])


def test_follow_up_is_a_task_only_in_task_form():
    def tasks(text):
        return [t["task"] for t in build_handoff([{"role": "user", "content": text}], "s", "n", 0.0)["open_tasks"]]

    assert tasks("Benchmark against claude-mem 15.7.0: both completed every follow-up.") == []
    assert tasks("Follow-up: format_eur must return '12,34 €'.") == ["Follow-up: format_eur must return '12,34 €'."]
    assert tasks("As a follow-up, add a regression test for BILL-311.") != []


def test_state_reads_as_a_status_line_from_the_newest_statements():
    from cognicore.memory.handoff import MAX_STATE_CHARS

    long = [f"Step {i} is deployed and the health check on node{i}.example.dev is passing now." for i in range(8)]
    h = build_handoff([{"role": "assistant", "content": " ".join(long)}], "s", "n", 0.0)
    assert h["current_state"].endswith(long[-1])
    assert len(h["current_state"]) <= MAX_STATE_CHARS + len(long[-1])
    assert long[0] in h["completed"]  # older finished steps move to "Done", they aren't lost
    assert long[-1] not in h["completed"]  # what the state line says is not repeated


def test_harness_events_are_not_saved_as_conversation(tmp_path):
    from cognicore.memory.transcript import read_transcript

    t = tmp_path / "t.jsonl"
    _write_transcript(t, [
        ("user", "This session is being continued from a previous conversation that ran out of context. "
                 "Pending Tasks: old stuff."),
        ("user", "<task-notification>\n<task-id>bjd3y7vcy</task-id>\n<tool-use-id>toolu_013JQEv2</tool-use-id>\n"
                 "<output-file>C:\Temp\tasks\bjd3y7vcy.output</output-file>\n<status>completed</status>\n"
                 "</task-notification>"),
        ("user", "<ide_opened_file>The user opened plugins/cognicore/README.md in the IDE.</ide_opened_file>"
                 "Fix the BILL-311 rounding."),
        ("user", '<pasted_content id="b457">claude.ai says the server is back up.</pasted_content id="b457">'),
    ])
    conversation, _ = read_transcript(str(t))
    text = " ".join(m["content"] for m in conversation)
    for leaked in ("bjd3y7vcy", "toolu_", "output-file", "ide_opened_file", "Pending Tasks", "pasted_content"):
        assert leaked not in text, leaked
    assert "Fix the BILL-311 rounding." in text and "claude.ai says the server is back up." in text


def test_phrases_that_state_no_task_are_not_tasks():
    conv = [{"role": "assistant", "content": (
        "Right, you don't need to do anything. "
        "It would need to find the Store version's folder. "
        "Compaction must never hide an error Claude needs. "
        "The difference must be in the hosted recall tool itself. "
        "Only two endpoints exist, so the Cursor URL must be one of those. "
        "I'll check the server, since both apps must point at the same memory. "
        "Any agent that lands on the old session still sees it as pending. "
        "That is the most useful next step. "
        "It opens with a block telling the agent how to use its to-do tool. "
        # still tasks:
        "Next step: rotate the Sarvam key. "
        "The DeepSeek key must be rotated today. "
        "You need to trust the hooks once in Codex.")}]
    assert _tasks(conv) == [
        "Next step: rotate the Sarvam key.",
        "The DeepSeek key must be rotated today.",
        "You need to trust the hooks once in Codex.",
    ]


def test_brief_skips_misread_tasks_saved_earlier_and_keeps_room_for_decisions(backend):
    from cognicore.memory.handoff import is_misread_task

    assert is_misread_task("Right, you don't need to do anything.")
    assert not is_misread_task("Publish release 0.12.0 to PyPI")  # no keyword: agent-written
    tasks = [{"task": f"Ship feature number {i} to the beta users", "status": "open"} for i in range(30)]
    tasks.append({"task": "Right, you don't need to do anything.", "status": "open"})
    decisions = [{"what": "Use SQLite for the local store", "why": "it needs no server", "status": "made"}]
    save_session(backend, [{"role": "user", "content": "Our goal is to ship the beta."}],
                 session_name="beta", supplied_handoff=json.dumps({"open_tasks": tasks, "decisions": decisions}))
    out = resume_session(backend, max_tokens=700)
    assert "don't need to do anything" not in out
    assert out.count("Ship feature number") == 10
    assert "Use SQLite for the local store" in out
    assert "open_tasks" in out.split("More available", 1)[1]
    assert resume_session(backend, section="open_tasks").count("Ship feature number") == 30
