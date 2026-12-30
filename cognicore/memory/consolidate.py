"""Merge or update facts when they are saved, instead of piling up near-copies.

``remember(backend, entry)`` compares a new fact with the closest saved ones (same scope,
not documents, not already replaced):

- **duplicate**: the same words (case, punctuation and spacing aside). Nothing new is
  stored; the existing id is returned.
- **update**: the same sentence with only *values* changed: numbers and number words,
  weekdays, months, dates, times, versions, or on/off-style states ("Staging deploys on
  Fridays" -> "... on Mondays"). The new fact is stored with ``supersedes`` = old id, and
  the old one gets ``invalidated_by`` = new id. It is not deleted: recall shows the new
  one in its place, or the old one labelled outdated when only it matches.

Anything else is stored as a new fact. Names never count as values, so "the staging key
is in Vault" and "the prod key is in Vault" stay two facts, and neither do identifiers
("ticket 4127", "note number 5", "ENG-4127"). Rules only, no model call.
``COGNICORE_CONSOLIDATE=0`` turns this off.
"""

from __future__ import annotations

import os
import re

from cognicore.memory.base import MemoryEntry

CANDIDATES = 5
MAX_CHANGED_TOKENS = 3

_TOKEN = re.compile(r"[a-z0-9]+(?:[.:/\-][a-z0-9]+)*")
_NUMBER_WORDS = {
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
    "twelve", "twenty", "thirty", "forty", "fifty", "hundred", "thousand", "million", "once", "twice",
    "first", "second", "third", "fourth", "fifth", "half", "double", "single", "no", "none", "all",
}
_TIME_WORDS = {
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "mondays", "tuesdays", "wednesdays", "thursdays", "fridays", "saturdays", "sundays",
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
    "november", "december", "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov",
    "dec", "daily", "weekly", "monthly", "yearly", "hourly", "nightly", "morning", "afternoon", "evening",
    "night", "noon", "midnight", "am", "pm", "today", "tomorrow", "yesterday",
    "second", "seconds", "minute", "minutes", "hour", "hours", "day", "days", "week", "weeks", "month",
    "months", "year", "years", "ms", "sec", "secs", "min", "mins",
}
_STATE_WORDS = {
    "on", "off", "true", "false", "yes", "enabled", "disabled", "enable", "disable", "active", "inactive",
    "open", "closed", "allowed", "blocked", "required", "optional", "public", "private", "up", "down",
    "always", "never", "sometimes", "high", "low", "medium", "more", "less", "before", "after",
}


# A number right after one of these names a different thing ("ticket 4127", "note number 5"),
# so it is an identifier, not a value that changed.
_ID_NOUNS = {
    "number", "no", "id", "ticket", "issue", "pr", "item", "step", "task", "case", "bug", "order", "room",
    "phase", "part", "chapter", "section", "page", "line", "row", "column", "table", "build", "run", "job",
    "sprint", "milestone", "epic", "story", "commit", "invoice", "account", "customer", "user", "test",
}
_IDENTIFIER = re.compile(r"[a-z]+-\d+")  # ENG-4127, PROJ-12


def enabled() -> bool:
    return os.environ.get("COGNICORE_CONSOLIDATE", "1").strip() != "0"


def tokens(text: str) -> list:
    return _TOKEN.findall((text or "").lower())


def _is_value(token: str) -> bool:
    if any(ch.isdigit() for ch in token):  # 3, 15ms, v1.2, 2026-12-01, 9:30
        return True
    return token in _NUMBER_WORDS or token in _TIME_WORDS or token in _STATE_WORDS


def classify(new_text: str, old_text: str) -> str | None:
    """"duplicate", "update" or None for a new fact compared with a saved one."""
    new, old = tokens(new_text), tokens(old_text)
    if not new or not old:
        return None
    if new == old:
        return "duplicate"
    # Align the shared start and end; what remains in the middle on each side is the change.
    start = 0
    while start < min(len(new), len(old)) and new[start] == old[start]:
        start += 1
    end = 0
    while end < min(len(new), len(old)) - start and new[-1 - end] == old[-1 - end]:
        end += 1
    changed_new, changed_old = new[start:len(new) - end], old[start:len(old) - end]
    shared = start + end
    if not changed_new or not changed_old:  # one side only adds or drops words: a different fact
        return None
    if len(changed_new) > MAX_CHANGED_TOKENS or len(changed_old) > MAX_CHANGED_TOKENS:
        return None
    if shared < 2 or shared < (len(changed_new) + len(changed_old)):  # too little in common
        return None
    before = new[start - 1] if start else ""
    if before in _ID_NOUNS or any(_IDENTIFIER.fullmatch(t) for t in changed_new + changed_old):
        return None  # a different ticket, note or item, not a new value for the same one
    if all(_is_value(t) for t in changed_new + changed_old):
        return "update"
    return None


def _eligible(candidate: MemoryEntry, entry: MemoryEntry) -> bool:
    if candidate.invalidated_by:
        return False  # already replaced: compare with its replacement instead
    if str(candidate.category or "").startswith("document:") or str(candidate.session_id or "").startswith("doc:"):
        return False  # document sections are not facts
    return candidate.scope == entry.scope and (candidate.scope_id or "") == (entry.scope_id or "")


def remember(backend, entry: MemoryEntry) -> tuple[str, str, str | None]:
    """Store *entry* unless it repeats or updates a saved fact.

    Returns ``(entry_id, action, other_id)``: action is "stored", "duplicate" (entry_id is
    the existing fact; nothing was written) or "updated" (other_id is the fact it replaces).
    """
    if enabled() and (entry.text or "").strip():
        try:
            # Repeats and updates share almost every word, so keywords find them; no model call.
            find = getattr(backend, "search_keywords", None) or backend.search
            candidates = find(entry.text, top_k=CANDIDATES, scope=entry.scope)
        except Exception:  # noqa: BLE001 - a failed lookup must never stop a save
            candidates = []
        for result in candidates:
            old = result.entry
            if not _eligible(old, entry):
                continue
            verdict = classify(entry.text, old.text)
            if verdict == "duplicate":
                return str(old.entry_id), "duplicate", None
            if verdict == "update":
                entry.supersedes = str(old.entry_id)
                new_id = str(backend.store(entry))
                backend.update(str(old.entry_id), invalidated_by=new_id, invalidated_reason="updated")
                return new_id, "updated", str(old.entry_id)
    return str(backend.store(entry)), "stored", None
