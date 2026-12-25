"""
Atomic memory decomposition — zero LLM calls.

Splits paragraphs and compound sentences into atomic facts
so each fact is independently searchable. This is the key
advantage Mem0 has over raw-text storage, implemented here
without any API calls.

A sentence or clause that only makes sense after the one before it ("Adding one
fixed it", "most of them use Android phones") is not a fact of its own, so it
stays with the text it depends on. The rules are word lists, not a parser; when
they join too much, two statements share a memory and no meaning is lost.
"""

import re
from typing import List


# Sentence boundary regex: period/exclamation/question followed by space+capital
_SENT_SPLIT = re.compile(r'(?<=[.!?])\s+(?=[A-Z])')

# Common conjunctions / list separators that indicate compound facts
_COMPOUND = re.compile(
    r'\s*(?:,\s*(?:and|but|also|plus|as well as)\b|;\s*|,\s+)\s*',
    re.IGNORECASE
)

_PRONOUN = r"(?:it|this|that|these|those|them|they|one|ones|so|which|him|her)"

# How a sentence starts when it needs the one before it. Matched against text whose first letter
# is lowercased, and case-sensitive after that, so "IT approved it" is not read as "it".
_DEPENDENT = re.compile(
    r"\W*(?:"
    # "this project", "that week": says which one by itself.
    r"(?:this|that|these|those)\b(?!\s+(?:project|repo|repository|codebase|account|machine|laptop|week|month|year)\b)"
    r"|(?:it|its|they|their|theirs|them|he|him|his|she|her|hers|one|ones|both|neither|either|others)\b"
    r"|the\s+(?:latter|former|other|others|same|rest)\b"
    r"|(?:and|but|or|nor|so|because|which|who|whose|whom|where|then|also|yet|still|instead|otherwise"
    r"|however|therefore|thus|hence|afterwards|meanwhile|besides|though)\b"
    r"|\w+\s+of\s+(?:them|these|those|it|this|which|whom)\b"  # "most of them", "because of that"
    r"|(?:after|before|since|despite|without|due\s+to)\s+" + _PRONOUN + r"\b"
    r"|(?!(?:no|some|any|every)thing\b)\w+ing\s+(?:" + _PRONOUN + r"\b"  # "adding one", "doing that"
    r"|.*\b(?:it|them|this|that)\W*$)"  # "adding an index fixed it"
    # No subject: starts with the verb. Imperatives ("Use tabs") have an understood subject.
    r"|(?:is|are|was|were|has|had|does|did|will|would|can|could|should|must|might|cannot"
    r"|uses|runs|needs|keeps|makes|takes|gets|gives|goes|comes|stores|returns|writes|reads|sends|saves"
    r"|requires|supports|contains|includes|depends|allows|lets|means|works|fails|causes|prevents)\b"
    r"|(?:\w+[^\We]ed|built|made|written|run|sent|kept|set|found|held)\s+"
    r"(?:the|a|an|by|in|on|at|to|from|with|for|as|into|using|via|when|after|before|because|" + _PRONOUN + r")\b"
    r")"
)

# A comma after one of these ends an introduction ("When the cache is cold,"), not a fact.
_INTRODUCTION = re.compile(r"\W*(?:if|when|whenever|while|once|unless|until|although|after|before|since|as)\b")

# Minimum length (chars) for a fact to be worth storing independently
_MIN_FACT_LEN = 12

# Maximum length (chars) before we try to decompose
_MAX_ATOMIC_LEN = 200


def _lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


def _needs_previous(text: str) -> bool:
    """True when *text* has no meaning of its own without the text before it."""
    return bool(_DEPENDENT.match(_lower_first(text)))


def _clauses(sentence: str) -> List[str]:
    """The clauses of *sentence*, or the whole sentence when one of them can't stand alone."""
    parts = [p.strip().rstrip('.').strip() for p in _COMPOUND.split(sentence) if p and p.strip()]
    if any(_needs_previous(p) for p in parts[1:]) or any(_INTRODUCTION.match(_lower_first(p)) for p in parts):
        return [sentence]
    return parts


def decompose(text: str) -> List[str]:
    """Break text into atomic facts without any LLM call.

    Strategy:
    1. If the text is already short and atomic, return as-is.
    2. Split on sentence boundaries first, keeping a sentence that depends
       on the one before it attached to it.
    3. Split each remaining single sentence on compound conjunctions, unless
       one of its clauses can't stand alone.
    4. Deduplicate and filter out fragments that are too short.

    Examples:
        >>> decompose("CogniCore v0.9.3, 7000 downloads, MIT license")
        ['CogniCore v0.9.3', '7000 downloads, MIT license']

        >>> decompose("The page was slow. Adding an index fixed it. Parking is free.")
        ['The page was slow. Adding an index fixed it', 'Parking is free']

        >>> decompose("User prefers dark mode")
        ['User prefers dark mode']
    """
    text = text.strip()
    if not text:
        return []

    # Already atomic — short, single fact
    if len(text) <= _MAX_ATOMIC_LEN and not _SENT_SPLIT.search(text) and ',' not in text and ';' not in text:
        return [text]

    # Phase 1: sentence splitting
    sentences: List[str] = []
    joined = set()  # indexes of sentences that took in a dependent one
    for sent in _SENT_SPLIT.split(text):
        if sentences and _needs_previous(sent):
            sentences[-1] = f"{sentences[-1]} {sent}"
            joined.add(len(sentences) - 1)
        else:
            sentences.append(sent)

    # Phase 2: compound splitting within each sentence
    facts = []
    for i, sent in enumerate(sentences):
        sent = sent.strip().rstrip('.')
        if not sent:
            continue

        # Try compound split; joined sentences stay whole, since "it" may mean any part of the first
        parts = [sent] if i in joined else _clauses(sent)

        if len(parts) > 1:
            # Validate each part is meaningful
            for part in parts:
                if len(part) >= _MIN_FACT_LEN:
                    facts.append(part)
                elif facts:
                    # Short fragment — attach to previous fact
                    facts[-1] = f"{facts[-1]}, {part}"
        else:
            facts.append(sent)

    # Phase 3: deduplicate (preserve order)
    seen = set()
    unique = []
    for f in facts:
        key = f.lower().strip()
        if key not in seen:
            seen.add(key)
            unique.append(f)

    return unique if unique else [text]
