"""The brief keeps the plan the user gave for the next session.

A user often ends a session with "next session we do X, with these values". The handoff used to
classify each sentence on its own: the plan's sentences had no task keyword, so they were filed as
facts (and left out of a budgeted brief) or, when one mentioned an error code, as the current state,
worded as if done. Meanwhile an assistant's hedges ("I'd need to confirm ...") matched "need to" and
became open tasks. Now:

- a user's plan for later becomes open tasks, each with its values, and is never state or done;
- an assistant's hedges are not tasks;
- tasks the user stated come before tasks taken from the assistant.
"""
import hashlib
import itertools

import pytest

from cognicore.memory import SQLiteMemoryBackend
from cognicore.memory import context_preservation as cp
from cognicore.memory.handoff import MAX_TASKS, build_handoff

THUMBS = [
    {"role": "user", "content": "The thumbnail job crashes on PNG files with an alpha channel. Fix it."},
    {"role": "assistant", "content": (
        "Fixed it in thumbs/resize.py: images with an alpha channel are converted to RGBA before scaling. "
        "All 14 tests pass.")},
    {"role": "user", "content": (
        "Next session we add WebP output. Don't build it yet. The quality setting is WEBP_QUALITY = 82 in "
        "thumbs/settings.py, and the env var THUMBS_WEBP_QUALITY overrides it. A failed WebP encode falls back "
        "to JPEG and is logged with the error code E_WEBP_FALLBACK.")},
    {"role": "assistant", "content": (
        "Understood, nothing is changed for WebP yet. The alpha fix is committed as `4be19c2`.")},
]
LETTERS = str.maketrans("0123456789", "ghijklmnop")
PLAN_VALUES = ("WEBP_QUALITY = 82", "thumbs/settings.py", "THUMBS_WEBP_QUALITY", "E_WEBP_FALLBACK")


def _handoff(conversation):
    return build_handoff(conversation, "s1", "thumbs", 0.0)


def _open_tasks_section(brief):
    """The brief's "Open tasks:" lines, up to the next section."""
    if "Open tasks:" not in brief:
        return ""
    lines = []
    for line in brief.split("Open tasks:", 1)[1].splitlines()[1:]:
        if not line.startswith("- "):
            break
        lines.append(line)
    return "\n".join(lines)


def _tasks(doc):
    return [t["task"] for t in doc["open_tasks"] if t["status"] == "open"]


@pytest.fixture
def backend(tmp_path, monkeypatch):
    clock = itertools.count(1_794_500_000, 3600)
    monkeypatch.setattr(cp.time, "time", lambda: float(next(clock)))
    return SQLiteMemoryBackend(str(tmp_path / "mem.db"))


def test_the_users_plan_for_next_session_becomes_open_tasks_with_its_values():
    doc = _handoff(THUMBS)
    tasks = " ".join(_tasks(doc))
    assert "WebP output" in tasks
    for value in PLAN_VALUES:
        assert value in tasks, value


def test_the_plan_is_neither_the_current_state_nor_done():
    doc = _handoff(THUMBS)
    done = " ".join(doc["completed"])
    for value in ("E_WEBP_FALLBACK", "THUMBS_WEBP_QUALITY", "WEBP_QUALITY"):
        assert value not in doc["current_state"], value
        assert value not in done, value


def test_an_instruction_not_to_start_yet_is_not_a_task():
    assert not any("yet" in t.lower() for t in _tasks(_handoff(THUMBS)))


def test_the_brief_shows_the_plan_and_its_values(backend):
    cp.save_session(backend, THUMBS, session_name="thumbs")
    brief = cp.resume_session(backend, max_tokens=700)
    tasks = _open_tasks_section(brief)
    for value in PLAN_VALUES:
        assert value in tasks, (value, brief)


def test_the_brief_still_shows_what_was_done(backend):
    cp.save_session(backend, THUMBS, session_name="thumbs")
    brief = cp.resume_session(backend, max_tokens=700)
    assert "4be19c2" in brief


@pytest.mark.parametrize("plan", [
    "Next time we switch the export to UTF-8 with a BOM, behind the flag EXPORT_BOM.",
    "For the next session: the batch size goes from 500 to BATCH_SIZE = 2000.",
    "Tomorrow we move the cron schedule to 02:30 UTC in deploy/cron.yaml.",
    "Also part of next session: retries come from the env var MAILER_RETRIES when it is set.",
    "In the next session, rename the table invoices_v2 to invoices.",
])
def test_ways_of_saying_next_session(plan):
    doc = _handoff([
        {"role": "user", "content": "The mailer drops messages with long subjects."},
        {"role": "assistant", "content": "Fixed: subjects over 998 characters are now folded. Tests pass."},
        {"role": "user", "content": plan},
    ])
    assert plan in _tasks(doc)


def test_the_plan_ends_where_the_user_asks_for_something_now():
    doc = _handoff([
        {"role": "user", "content": "The mailer drops messages with long subjects."},
        {"role": "assistant", "content": "Fixed: subjects over 998 characters are now folded. Tests pass."},
        {"role": "user", "content": (
            "Also part of next session: retries come from the env var MAILER_RETRIES when it is set. "
            "That's all for today. Summarize where we are.")},
    ])
    tasks = _tasks(doc)
    assert any("MAILER_RETRIES" in t for t in tasks)
    assert not any(t.startswith("Summarize") for t in tasks)


def test_a_question_inside_a_plan_is_not_a_task():
    doc = _handoff([
        {"role": "user", "content": "Next session we add CSV export to the report page. Should it include archived rows?"},
    ])
    tasks = _tasks(doc)
    assert any("CSV export" in t for t in tasks)
    assert not any(t.endswith("?") for t in tasks)


@pytest.mark.parametrize("statement", [
    "The next session token expires after 30 minutes.",
    "The default page size is 50.",
])
def test_statements_that_are_not_plans_are_not_tasks(statement):
    doc = _handoff([{"role": "user", "content": statement}])
    assert statement not in _tasks(doc)


@pytest.mark.parametrize("hedge", [
    "I'd need to confirm the bucket name with the storage team.",
    "The importer may need to skip blank rows.",
    "Before I start, I need to know which region the bucket is in.",
    "If the cache is cold, we might need to warm it first.",
])
def test_an_assistants_hedges_are_not_tasks(hedge):
    doc = _handoff([
        {"role": "user", "content": "Uploads to the archive bucket fail with a 403."},
        {"role": "assistant", "content": hedge},
    ])
    assert hedge not in _tasks(doc)


@pytest.mark.parametrize("task", [
    "Next step: rotate the signing key for the archive bucket.",
    "TODO: add a test for empty CSV files.",
    "I still need to update the upload docs in docs/archive.md.",
])
def test_an_assistants_real_tasks_are_still_tasks(task):
    doc = _handoff([
        {"role": "user", "content": "Uploads to the archive bucket fail with a 403."},
        {"role": "assistant", "content": task},
    ])
    assert task in _tasks(doc)


def test_tasks_the_user_stated_come_before_the_assistants():
    doc = _handoff([
        {"role": "user", "content": "Uploads to the archive bucket fail with a 403."},
        {"role": "assistant", "content": "Next step: rotate the signing key for the archive bucket."},
        {"role": "user", "content": "Next session we move uploads to the bucket archive-eu-2 with the prefix up/."},
    ])
    tasks = _tasks(doc)
    user = next(i for i, t in enumerate(tasks) if "archive-eu-2" in t)
    assistant = next(i for i, t in enumerate(tasks) if "signing key" in t)
    assert user < assistant


def test_the_users_task_wins_over_the_assistants_guess_in_the_brief(backend):
    cp.save_session(backend, [
        {"role": "user", "content": "The feed client gets 401s from the partner API."},
        {"role": "assistant", "content": (
            "Fixed: the token is now refreshed before it expires. "
            "I'd need to confirm the header name the partner expects (commonly `Authorization`).")},
        {"role": "user", "content": (
            "Next session we sign every request. The signature goes in the header X-Feed-Signature, "
            "computed with HMAC-SHA256 over the body.")},
    ], session_name="feed")
    brief = cp.resume_session(backend, max_tokens=700)
    tasks = _open_tasks_section(brief)
    assert "X-Feed-Signature" in tasks
    assert "commonly" not in tasks


@pytest.mark.parametrize("by_user, by_assistant", [(0, 1), (0, MAX_TASKS - 5), (2, MAX_TASKS - 5), (0, MAX_TASKS), (3, MAX_TASKS + 4)])
def test_tasks_are_dropped_only_above_the_cap(by_user, by_assistant):
    # Distinct wording: near-identical statements are merged as duplicates before the cap.
    def words(i):
        return " ".join(hashlib.sha256(f"{i}-{n}".encode()).hexdigest()[:8].translate(LETTERS) for n in range(6))

    mine = [f"Next session we add {words(i)}." for i in range(by_user)]
    theirs = [f"Next step: rotate {words(100 + i)}." for i in range(by_assistant)]
    overflow = []
    doc = build_handoff([{"role": "user", "content": m} for m in mine]
                        + [{"role": "assistant", "content": t} for t in theirs], "s1", "keys", 0.0, overflow=overflow)
    kept = theirs[-(MAX_TASKS - by_user):]
    assert _tasks(doc) == mine + kept
    assert [t for t in theirs if t in overflow] == theirs[:len(theirs) - len(kept)]


# A plan message can also report things. Those sentences keep their own type.
AFTER_PLAN = "Tomorrow we move uploads to the bucket media-eu."


def _with_plan(sentence, plan=AFTER_PLAN):
    return _handoff([
        {"role": "user", "content": "The uploader is slow on large files."},
        {"role": "assistant", "content": "The chunk size was the cause, so uploads now stream."},
        {"role": "user", "content": f"{plan} {sentence}"},
    ])


@pytest.mark.parametrize("sentence", [
    "We decided to use Postgres instead of MySQL.",
    "We agreed to keep the old endpoint until March.",
    "Decision: thumbnails stay on local disk.",
])
def test_a_decision_after_a_plan_stays_a_decision(sentence):
    doc = _with_plan(sentence)
    assert _tasks(doc) == [AFTER_PLAN]
    assert [d["status"] for d in doc["decisions"]] == ["made"]


@pytest.mark.parametrize("sentence", [
    "We tried gzip and it didn't work.",
    "We ruled out a second queue.",
])
def test_a_rejected_option_after_a_plan_stays_rejected(sentence):
    doc = _with_plan(sentence)
    assert _tasks(doc) == [AFTER_PLAN]
    assert {"what": sentence, "why": "", "status": "rejected"} in doc["decisions"]


@pytest.mark.parametrize("sentence", [
    "Fixed: the login bug is done.",
    "I merged the logging change as #212.",
    "The avatar fix has been deployed.",
    "Added the missing index on orders.",
    "The signup form is fixed.",
])
def test_finished_work_after_a_plan_is_not_an_open_task(sentence):
    doc = _with_plan(sentence, "Next time we add retries. Don't build it yet.")
    assert _tasks(doc) == ["Next time we add retries."]
    assert sentence in doc["completed"] or sentence in doc["current_state"]


@pytest.mark.parametrize("sentence", [
    "The checkout test is failing with error E42.",
    "The staging deploy is currently blocked by the firewall.",
    "The nightly job is still broken.",
])
def test_the_current_state_after_a_plan_stays_the_state(sentence):
    plan = "Next session we add rate limiting at 100 requests per minute."
    doc = _with_plan(sentence, plan)
    assert _tasks(doc) == [plan]
    assert sentence in doc["current_state"]


@pytest.mark.parametrize("sentence", [
    "Later you told me the port was 5432.",
    "Later we moved the port to 5433.",
    "Later on I found the config in deploy/app.toml.",
])
def test_later_about_the_past_is_not_a_plan(sentence):
    assert _tasks(_handoff([{"role": "user", "content": sentence}])) == []


@pytest.mark.parametrize("sentence", [
    "Later we need to rotate the key in deploy/app.toml.",
    "Later we move the port to 5433.",
    "Later on I'll add the metric upload_seconds.",
])
def test_later_about_the_future_is_a_plan(sentence):
    assert _tasks(_handoff([{"role": "user", "content": sentence}])) == [sentence]


@pytest.mark.parametrize("sentence", [
    "The limit is LIMIT_PER_MIN = 100 in api/limits.py.",
    "A rejected upload is logged with the error code E_TOO_BIG.",
    "If the upload is failing with E_NET, retry it 3 times.",
    "When a part was sent twice, keep the first one.",
    "Expired files are deleted by the job media_sweep.",
    "Validation is done in api/validate.py.",
    "Fixed window of 60 seconds, set by RATE_WINDOW.",
    "It will use the header X-Upload-Id.",
    "Uploads over 50 MB are rejected with a 413.",
])
def test_details_of_the_plan_are_still_tasks(sentence):
    assert _tasks(_with_plan(sentence)) == [AFTER_PLAN, sentence]


def test_the_plan_goes_on_after_a_sentence_that_reports_something():
    doc = _with_plan("The nightly job is still broken. The new prefix is media/v2.")
    assert _tasks(doc) == [AFTER_PLAN, "The new prefix is media/v2."]
