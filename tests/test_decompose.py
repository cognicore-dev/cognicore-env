"""decompose(): each stored fact must make sense without the text around it."""

import pytest

from cognicore.memory.decompose import decompose


@pytest.mark.parametrize("text", [
    "The search page was slow because the recipe title had no index. Adding one fixed it.",
    "The lobby clock was slow. Changing the battery fixed it.",
    "The nightly export fails on Sundays. It runs before the backup ends.",
    "We moved the images to a CDN. This cut the page weight in half.",
    "The old invoices are in a zip file. These must stay for seven years.",
    "Two printers are on the second floor. One is out of ink.",
    "The garden sensor reports every hour. Doing that drains the battery.",
    "Lunch orders close at eleven. But Fridays are different.",
    "The shop closes in August. So orders wait until September.",
    "The choir has 40 singers. Most of them live nearby.",
    "The van needs new tyres. Because of that, deliveries start late.",
    "The label printer jams often. Fixed by cleaning the roller.",
    "The booking form is in Flask. Uses Redis for its queue.",
    "Priya runs the bakery. She prefers email.",
])
def test_dependent_sentence_stays_with_the_one_before(text):
    assert decompose(text) == [text.rstrip(".")]


@pytest.mark.parametrize("text", [
    "The beta has 25 testers, and most of them use Android phones.",
    "The parser is fast, but it leaks memory on large files.",
    "The kettle is broken, so we use the one upstairs.",
    "The report service runs nightly, and writes to the shared drive.",
    "The museum app has two languages, which are Hindi and English.",
    "The bot answers tickets; it was written by Priya.",
    "When the cache is cold, the first page takes four seconds.",
])
def test_dependent_clause_stays_in_its_sentence(text):
    assert decompose(text) == [text.rstrip(".")]


def test_run_of_dependent_sentences_is_one_fact():
    text = "The boiler was replaced in May. It is quieter. That pleased the neighbours."
    assert decompose(text) == [text.rstrip(".")]


def test_dependent_sentence_keeps_the_whole_sentence_before_it():
    text = "The backend uses FastAPI, the frontend uses React. It was rewritten in June."
    assert decompose(text) == [text.rstrip(".")]


def test_only_the_dependent_sentence_is_attached():
    assert decompose("The office is in Pune. The lift was slow. Replacing it helped. Parking is free.") == [
        "The office is in Pune", "The lift was slow. Replacing it helped", "Parking is free"]


@pytest.mark.parametrize("text, facts", [
    ("The office is in Pune. Parking is free on weekends.",
     ["The office is in Pune", "Parking is free on weekends"]),
    ("The backend uses FastAPI, and the frontend uses React.",
     ["The backend uses FastAPI", "the frontend uses React"]),
    ("The office is in Pune. This project uses tabs.",
     ["The office is in Pune", "This project uses tabs"]),
    # Words that only begin like a connective, a pronoun or a participle.
    ("The office is in Pune. Italy is the next market.",
     ["The office is in Pune", "Italy is the next market"]),
    ("The office is in Pune. Android builds are signed by hand.",
     ["The office is in Pune", "Android builds are signed by hand"]),
    ("The office is in Pune. Red labels mean urgent orders.",
     ["The office is in Pune", "Red labels mean urgent orders"]),
    ("The office is in Pune. Use tabs in the Makefile.",
     ["The office is in Pune", "Use tabs in the Makefile"]),
    ("The office is in Pune. If the build fails, rerun the failed job.",
     ["The office is in Pune", "If the build fails, rerun the failed job"]),
])
def test_independent_statements_are_still_split(text, facts):
    assert decompose(text) == facts


def test_a_word_starting_with_and_is_not_cut():
    assert decompose("We support iOS phones, Android phones too") == ["We support iOS phones", "Android phones too"]


def test_short_and_empty_text():
    assert decompose("User prefers dark mode") == ["User prefers dark mode"]
    assert decompose("  ") == []


def test_a_first_sentence_with_a_pronoun_has_nothing_to_attach_to():
    assert decompose("It runs on port 8080. The office is in Pune.") == ["It runs on port 8080", "The office is in Pune"]
