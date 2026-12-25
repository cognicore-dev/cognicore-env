"""The brief puts what the user said before the agent's chatter, and leaves out what was dropped later.

A saved session kept every fact, but the budgeted brief filled up in the order things were said: the
agent's early findings ("Python 3.11 has pytest") used the space, and the user's later instructions and
values were left out. A choice the user reversed was still listed as a decision.
"""
import hashlib
import itertools
import time

import pytest

from cognicore.memory import SQLiteMemoryBackend
from cognicore.memory import context_preservation as cp
from cognicore.memory.handoff import build_handoff


def user(text):
    return {"role": "user", "content": text}


def agent(text):
    return {"role": "assistant", "content": text}


def _handoff(*messages):
    return build_handoff(list(messages), "s1", "shop", 0.0)


def _decided(doc):
    return [d["what"] for d in doc["decisions"] if d["status"] == "made"]


@pytest.fixture
def brief(tmp_path, monkeypatch):
    clock = itertools.count(1_794_500_000, 3600)
    monkeypatch.setattr(cp.time, "time", lambda: float(next(clock)))
    backend = SQLiteMemoryBackend(str(tmp_path / "mem.db"))

    def make(*messages, max_tokens=700):
        cp.save_session(backend, list(messages), session_name="shop")
        return cp.resume_session(backend, max_tokens=max_tokens)
    return make


def words(i, n=7):
    """Distinct made-up words: near-identical sentences would be merged as duplicates."""
    letters = str.maketrans("0123456789", "ghijklmnop")
    return " ".join(hashlib.sha256(f"{i}-{k}".encode()).hexdigest()[:8].translate(letters) for k in range(n))


def report(start, count=20):
    return " ".join(f"The {words(i)} lives in lib/{words(i, 1)}.py." for i in range(start, start + count))


# --- the user's words first ------------------------------------------------

def test_the_users_values_survive_a_long_agent_report(brief):
    out = brief(
        user("Parcel labels print twice for some orders."),
        agent(report(0)),
        user("The printer queue name is LABEL_QUEUE_EU and it lives in shop/labels.py. "
             "The carrier accepts at most 30 characters in the street line."),
        agent(report(100)),
    )
    assert "LABEL_QUEUE_EU" in out
    assert "at most 30 characters" in out


def test_facts_are_ordered_user_first_then_newest_message():
    doc = _handoff(
        user("Parcel labels print twice for some orders."),
        agent("The label cache holds 500 entries in shop/cache.py."),
        user("The old printer is in the Pune office."),
        agent("The spooler listens on port 9100 in shop/spool.py."),
        user("The new printer is in the Delhi office."),
    )
    facts = doc["key_facts"]
    order = [next(i for i, f in enumerate(facts) if word in f) for word in ("Delhi", "Pune", "9100", "500")]
    assert order == sorted(order)


def test_sentences_of_one_message_keep_their_order():
    doc = _handoff(
        user("Parcel labels print twice for some orders."),
        agent("The label cache holds 500 entries."),
        user("The street line holds 30 characters. The city line holds 20 characters."),
    )
    facts = doc["key_facts"]
    assert facts.index("The street line holds 30 characters.") < facts.index("The city line holds 20 characters.")


def test_requests_for_that_session_and_agent_proposals_come_last():
    doc = _handoff(
        user("Parcel labels print twice for some orders."),
        agent("I'd retry the print job when it gets a 429 as well. The spooler listens on port 9100."),
        user("The street line holds 30 characters. Run the tests in tests/test_labels.py."),
    )
    facts = doc["key_facts"]
    assert facts[0] == "The street line holds 30 characters."
    assert facts[1] == "The spooler listens on port 9100."
    assert {"Run the tests in tests/test_labels.py.", "I'd retry the print job when it gets a 429 as well."} == set(facts[2:])


def test_a_long_done_list_leaves_room_for_the_open_tasks(brief):
    done = " ".join(f"I added the {words(i, 14)} report." for i in range(25))
    out = brief(user("The shop needs reports."), agent(done),
                user("Next session we add the export button behind the flag SHOP_EXPORT."))
    assert "SHOP_EXPORT" in out


# --- the user's decisions and limits ---------------------------------------

@pytest.mark.parametrize("statement", [
    "One more decision: the retry code goes in shop/retry.py, not in client.py.",
    "Final decision: orders keep their string ids.",
    "Change of plan: the labels are rendered on the server.",
    "Don't switch the ids to integers.",
    "Keep the price in cents, and never use floats for money.",
    "We're not doing the nightly rebuild.",
])
def test_a_users_decision_or_limit_is_a_decision(statement):
    assert statement in _decided(_handoff(user("Orders fail to print."), agent("I read the code."), user(statement)))


@pytest.mark.parametrize("statement", [
    "Don't change anything yet.",
    "Don't write code for now, just explain.",
    "I don't know which printer it was.",
    "Don't worry about the old labels.",
    "They never use the second printer.",
])
def test_these_are_not_decisions(statement):
    assert _handoff(user("Orders fail to print."), agent("I read the code."), user(statement))["decisions"] == []


# --- choices dropped later -------------------------------------------------

@pytest.mark.parametrize("choice, reversal", [
    ("Let's use Redis for the cart.", "Change of plan: drop Redis."),
    ("Let's use Redis for the cart.", "We'll keep carts in Postgres, and don't bring Redis back."),
    ("We decided to use the polling worker.", "We're not using the polling worker any more."),
    ("Let's use MySQL.", "We decided to use Postgres instead of MySQL."),
])
def test_a_choice_the_user_dropped_is_not_a_current_decision(choice, reversal, brief):
    messages = (user("The cart is lost on restart."), user(choice), agent("The first version is written."), user(reversal))
    doc = _handoff(*messages)
    assert choice not in _decided(doc)
    assert {"what": choice, "why": "", "status": "rejected"} in doc["decisions"]
    shown = [line for line in brief(*messages).splitlines() if choice.rstrip(".") in line]
    assert all(line.startswith("- Rejected: ") for line in shown)


@pytest.mark.parametrize("choice, later", [
    ("Let's use Redis for the cart.", "Don't use Redis in the unit tests."),   # a limit, not a reversal
    ("Let's use Redis for the cart.", "If the cart is empty, drop the row."),
    ("Let's use Redis for the cart.", "Drop the old coupons table."),
    ("We decided to store carts in Postgres, not in Redis.", "Don't bring Redis back."),
])
def test_a_choice_that_still_holds_stays(choice, later):
    assert any(choice.startswith(d) or d == choice for d in _decided(
        _handoff(user("The cart is lost on restart."), user(choice), agent("The first version is written."), user(later))))


def test_a_choice_taken_up_again_is_current():
    doc = _handoff(user("The cart is lost on restart."), user("Let's use Redis."), user("Change of plan: drop Redis."),
                   agent("Redis is gone from the code."), user("We decided to use Redis after all."))
    assert "We decided to use Redis after all." in _decided(doc)


def test_an_agent_cannot_reverse_the_users_choice():
    doc = _handoff(user("The cart is lost on restart."), user("Let's use Redis."), agent("We could drop Redis."))
    assert "Let's use Redis." in _decided(doc)


def test_a_dropped_choice_is_marked_rejected_in_memory(tmp_path):
    backend = SQLiteMemoryBackend(str(tmp_path / "mem.db"))
    cp.save_session(backend, [user("The cart is lost on restart."), user("Let's use Redis."),
                              user("Change of plan: drop Redis.")], session_name="shop")
    with backend._get_conn() as conn:
        texts = [r["text"] for r in conn.execute("SELECT text FROM memory_entries").fetchall()]
    assert "Rejected: Let's use Redis." in texts and "Let's use Redis." not in texts


# --- curly apostrophes, and specs read as finished work --------------------

def test_curly_apostrophes_are_read_like_straight_ones():
    doc = _handoff(user("Orders fail to print."),
                   agent("I’ll inspect the failing printer queue. I haven’t implemented the retry in shop/retry.py."))
    text = " ".join([doc["current_state"], *doc["completed"], *doc["key_facts"]])
    assert "inspect" not in text
    assert not any("implemented" in c for c in doc["completed"])


def test_a_setting_is_not_finished_work_and_does_not_close_the_plan(brief):
    out = brief(
        user("Orders fail to print."),
        agent("Fixed: the queue is flushed after each order."),
        user("Next session we add a print timeout. The default print timeout is 20 seconds, kept as PRINT_TIMEOUT_S in "
             "shop/config.py, and the env var SHOP_PRINT_TIMEOUT overrides it."),
        agent("Default: the print timeout is 20 seconds, configured as `PRINT_TIMEOUT_S` in `shop/config.py`."),
    )
    assert "SHOP_PRINT_TIMEOUT" in out.split("Open tasks:")[1].split("Facts:")[0]


# --- the user's plan is shown whole ----------------------------------------

@pytest.mark.parametrize("detail", [
    "Some codes are reserved and must never be given out: put RESERVED_CODES in shop/reserved.py.",  # worded as a rule
    "It will use the header X-Shop-Code.",  # short, and refers to the task before it
])
def test_the_brief_shows_every_detail_of_the_users_plan(detail, brief):
    out = brief(user("Orders fail to print."), agent("The queue is flushed after each order."),
                user(f"Next session we add coupon codes. {detail}"))
    assert detail in out.split("Open tasks:")[1].split("Facts:")[0]


def test_a_planned_task_that_was_finished_is_still_left_out(brief):
    out = brief(user("Orders fail to print."), user("Next session we add the coupon export in shop/coupons.py."),
                agent("I added the coupon export in shop/coupons.py. I fixed the printer queue."))
    assert "Next session we add the coupon export" not in out


def test_closing_words_come_after_what_was_said():
    facts = _handoff(user("Orders fail to print."), user("The new printer is in the Delhi office."),
                     user("Right, that's it from me."))["key_facts"]
    assert facts[0] == "The new printer is in the Delhi office."


def test_a_synced_session_keeps_the_plan_whole(tmp_path):
    """Sessions sync between machines as handoff documents: the plan must survive the trip."""
    detail = "Some codes are reserved and must never be given out: put RESERVED_CODES in shop/reserved.py."
    doc = _handoff(user("Orders fail to print."), agent("The queue is flushed after each order."),
                   user(f"Next session we add coupon codes. {detail}"))
    backend = SQLiteMemoryBackend(str(tmp_path / "mem.db"))
    cp.import_handoff(backend, doc, "claude-code:abc")
    assert detail in cp.resume_session(backend, max_tokens=700).split("Open tasks:")[1]


# --- a summary the agent (or the AI compression) supplied -------------------

def _busy_chat():
    return [user(f"Note {i}: the kiosk K-{i} runs release 1.{i}.0 and was checked today.") for i in range(40)]


def test_supplied_facts_come_before_extracted_ones():
    doc = build_handoff(_busy_chat(), "s1", "shop", 0.0, compact=True,
                        supplied={"key_facts": ["Contact for printers: Meera", "The new printer is in Delhi"]})
    assert doc["key_facts"][:2] == ["Contact for printers: Meera", "The new printer is in Delhi"]


def test_a_short_decision_with_a_reason_is_shown(tmp_path):
    backend = SQLiteMemoryBackend(str(tmp_path / "mem.db"))
    doc = build_handoff(_busy_chat(), "s1", "shop", 0.0, compact=True, supplied={
        "goal": "Print orders", "decisions": [{"what": "Queue with FIFO_ONLY", "why": "the kitchen cooks in order"}]})
    cp.import_handoff(backend, doc, "claude-code:abc")
    out = cp.resume_session(backend, max_tokens=700)
    assert "FIFO_ONLY" in out.split("Decisions:")[1].split("Facts:")[0]


def test_repeated_opening_words_are_matched_quickly():
    from cognicore.memory.handoff import _REQUEST
    for opening in ("quick experiment: ", "ok, ", "please ", "now then "):
        start = time.perf_counter()
        assert not _REQUEST.match(opening * 2000 + "!")
        assert time.perf_counter() - start < 1
