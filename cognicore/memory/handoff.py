"""
Versioned session handoff — the unit of memory transfer between agents.

A handoff is a small JSON document (schema ``cognicore.handoff/v1``, see
``docs/handoff-schema.json``) built from a conversation at save time, so an
agent in another client can resume the work without re-explaining:

    goal, current_state, decisions (what + why), open_tasks, key_facts,
    exact_values, files, code, environment, provenance

Extraction is rule based and makes zero LLM calls. Exact values (ids,
versions, hashes, paths, numbers, error codes, env var names) are copied
verbatim, chatter is dropped and repeated statements are merged.

Resume uses :func:`select_for_budget` to return the most important items
first within a token budget and to report what was left out, so the rest
can be fetched on demand.
"""

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from cognicore.memory.redact import redact_secrets

SCHEMA_VERSION = "cognicore.handoff/v1"

# Resume order: most important first.
SECTION_PRIORITY = [
    "goal", "current_state", "completed", "environment_warnings", "open_tasks", "decisions",
    "key_facts", "files", "exact_values", "experiences", "code", "other_sessions",
]
SECTIONS = SECTION_PRIORITY + ["provenance", "environment"]

ENV_KEYS = ("python_version", "os", "framework", "framework_version", "dependencies")


# ---------------------------------------------------------------------------
# Sentence helpers (shared with context_preservation)
# ---------------------------------------------------------------------------

def extract_sentences(text: str) -> List[str]:
    """Split text into sentences cleanly, protecting decimal numbers and file extensions."""
    if not text:
        return []
    # Protect decimal numbers (e.g. 98.2, 98. 2) so dots aren't treated as sentence boundaries
    protected_text = re.sub(r'(\d+)\.\s*(\d+)', r'\1__DOT__\2', text)

    # Split on periods, exclamation marks, question marks followed by space/newline, or newlines
    raw_sentences = re.split(r'(?<=[.!?])\s+|\n+', protected_text)

    # Restore decimal points
    restored = [s.replace("__DOT__", ".").strip() for s in raw_sentences]
    return [s for s in restored if s and len(s) > 5]


def normalize_sentence(s: str) -> str:
    """Normalize sentence for deduplication."""
    return re.sub(r'[^a-z0-9]', '', s.lower())


def clean_statement(s: str) -> str:
    """Clean bullet/heading markers, bold markers and whitespace while keeping full content."""
    cleaned = re.sub(r'^(?:#{1,6}\s+|[-*•]\s*|\d+\.\s*)', '', s.strip())
    # Bold markers, and a stray single "*" left at either end by italics split across sentences.
    return re.sub(r'^\*+(?=\S)|(?<=\S)\*+$', '', cleaned.replace("**", "")).strip()


_TABLE_SEPARATOR = re.compile(r"^\|?\s*:?-{3,}")


def is_fragment(sentence: str) -> bool:
    """Formatting rather than a statement: a table row, or a lead-in to a list or table.

    Such lines still contribute their exact values, but never become a task,
    decision or fact on their own.
    """
    s = sentence.strip()
    # A markdown heading such as "**What changed:**" or "## Next steps:" is a lead-in too.
    bare = s.strip("*_#` ").strip()
    words = re.findall(r"[\w'.-]+", bare)
    return (s.startswith("|") or s.count("|") >= 2 or bool(_TABLE_SEPARATOR.match(s))
            or bare.endswith(":") or bare == ""
            # A heading ("PART 2 - decision history ...") or a piece cut out of a quote.
            or bool(_HEADING.match(bare)) or bare.count('"') % 2 == 1 or bare[:1] in ")]}\"'"
            # Too short, or a pronoun with nothing it refers to: "Before you merge", "It's on the local server only."
            or (len(words) <= 3 and not bare.endswith((".", "!")))
            or bool(_DANGLING.match(bare) and len(words) <= 6))


_HEADING = re.compile(r"^(?:part|step|phase|section|check)\s+\d+\s*(?:[-–—:.)]|$)", re.I)
_DANGLING = re.compile(r"^(?:it|it's|this|that|these|those|they|there)\b|\bsays so\.?$", re.I)


# ---------------------------------------------------------------------------
# Exact values
# ---------------------------------------------------------------------------

_MONTHS = (r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
           r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)")
_FILE_EXT = (r"(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|sql|prisma|json|ya?ml|toml|ini|cfg|md|txt|csv|"
             r"go|rs|java|kt|rb|php|cs|cpp|c|h|hpp|swift|sh|ps1|html|css|scss|lock|env|ipynb|proto)")

# (kind, pattern) — earlier patterns claim their span first.
_VALUE_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("redacted", re.compile(r"\[REDACTED:[a-z_]+\]")),
    # Parentheses are kept when balanced, so a Wikipedia-style ".../Foo_(bar)" is not cut at "(bar".
    ("url", re.compile(r"\b(?:https?|s3|gs|wss?|ftp|ssh|git|file|postgres(?:ql)?|mysql|redis|mongodb)://"
                       r"(?:[^\s<>\"'()\]]|\([^\s<>\"'()]*\))*"
                       r"(?:[^\s<>\"'()\].,;:!?]|\([^\s<>\"'()]*\))")),
    ("money", re.compile(r"[$€£¥₹]\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:k|m|bn|million|billion))?(?:/\w+)?")),
    # A path starts at a root (/, ./, ../, ~/, C:/), has 2+ slashes, or ends in a file extension.
    # Windows paths (C:\dir\file, \\server\share) are matched whole, not cut to the file name.
    # Prose like "Decimal/ROUND_HALF_UP" or "staging/reviewer" is not a path.
    ("path", re.compile(
        r"(?<![\w@])(?:(?:[A-Za-z]:|\.{1,2}|~)?/(?:[\w.\-]+/)*[\w.\-]*[\w\-]"
        r"|(?:[A-Za-z]:|\\)\\(?:[\w.\-]+\\)*[\w.\-]*[\w\-]"
        r"|(?:[\w.\-]+/){2,}[\w.\-]*[\w\-]"
        r"|(?:[\w.\-]+/)+[\w\-]+(?:\.[\w\-]+)*\.[A-Za-z0-9]{1,8}\b)")),
    # UUIDs and cloud resource ids (i-0abc..., vol-..., sg-...) whole, before "hash" or "code"
    # can claim one of their hex groups.
    ("id", re.compile(
        r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        r"|(?<![\w-])(?:i|vol|sg|subnet|vpc|ami|snap|eni|igw|rtb|nat|eipalloc|lt)-[0-9a-f]{8,17}\b")),
    # host:port and IPv4 addresses, before "domain" drops the port and "version" reads an IP.
    ("address", re.compile(
        r"(?<![\w.\-])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?::\d{2,5})?(?![\w\-]|\.\w)"
        r"|(?<![\w.\-])(?:localhost|(?:[a-z0-9-]+\.)+[a-z]{2,}):\d{2,5}(?![\w\-]|\.\w)", re.IGNORECASE)),
    ("file", re.compile(rf"\b[\w\-]+(?:\.[\w\-]+)*\.{_FILE_EXT}\b")),
    ("domain", re.compile(
        r"\b(?:[a-z0-9-]+\.)+(?:com|dev|io|ai|org|net|app|co|sh|xyz|cloud|tech|so|me|us|uk|in)\b", re.I)),
    ("inline_code", re.compile(r"`([^`\n]{2,80})`")),
    # A command-line flag keeps its leading "--" or "-"; a full stop ending the sentence is not
    # part of the value.
    ("assignment", re.compile(r"(?:(?<![\w-])--?(?=\w))?\b[\w.\-]+=[^\s,;]*[^\s,;.:!?]")),
    ("env_var", re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")),
    # A ticket or codename may have several parts (BLUE-HERON-47, OPS-2024-17). It never starts
    # inside an upper-case hyphenated run, which would keep only its tail (HERON-47); after a
    # lower-case word ("feature-PROJ-12") it still starts at the ticket.
    ("ticket", re.compile(r"(?<![A-Za-z0-9_])(?<![A-Z0-9]-)[A-Z][A-Z0-9]{1,9}(?:-[A-Z0-9]{1,10})*-\d+\b")),
    ("color", re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")),
    ("date", re.compile(rf"\b{_MONTHS}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?\b|"
                        r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?\b")),
    # "Python 3.11.4" keeps the name it versions; a function word or verb before it does not
    # ("upgrade to 1.2.0", "tag v2.3.1-rc1").
    ("version", re.compile(
        r"(?:\b(?!(?i:to|is|was|are|were|be|been|at|on|in|of|from|for|and|or|the|a|an|by|with|as|"
        r"than|via|tag|tagged|pin|pinned|bump|bumped|use|using|run|running|install|upgrade|"
        r"downgrade|ship|deploy)\s)[A-Za-z][\w+\-]*\s+)?\bv?\d+\.\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.]+)?\b"
        r"(?!\s*(?:%|percent|million|billion|thousand|k\b|x\b))")),
    ("percent", re.compile(r"\b\d+(?:\.\d+)?\s?(?:%|percent\b)")),
    ("quantity", re.compile(
        r"\b\d[\d,]*(?:\.\d+)?\s?(?:million|billion|thousand|k|ms|seconds?|secs?|minutes?|mins?|"
        r"hours?|h|days?|d|weeks?|months?|years?|GB|MB|KB|TB|rows|users|signups|requests|rps|qps|x)\b")),
    ("number", re.compile(r"\b\d{1,3}(?:,\d{3})+\b")),
    ("hash", re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")),
    # Upper-case codes, kept whole when hyphenated (ABC123-DEF456, A1B2-C3D4-E5F6).
    ("code", re.compile(r"(?<![\w-])(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9]{4,}(?:-[A-Z0-9]{4,})*(?![\w-])"
                        r"|\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{4,}\b")),
    ("identifier", re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")),
    ("http_status", re.compile(r"\b[1-5]\d\d(?=s?\b)(?=\s*(?:s\b|errors?|responses?|status))")),
]


def extract_exact_values(text: str) -> List[Dict[str, str]]:
    """Return ``[{"value", "kind"}]`` for every exact value in *text*, verbatim, in order."""
    taken: List[Tuple[int, int]] = []
    found: List[Tuple[int, str, str]] = []
    for kind, pattern in _VALUE_PATTERNS:
        for m in pattern.finditer(text):
            start, end = m.span()
            if any(start < e and s < end for s, e in taken):
                continue
            taken.append((start, end))
            value = (m.group(1) if kind == "inline_code" else m.group(0)).strip()
            # Redaction markers claim their span but are not values worth keeping.
            if kind != "redacted" and len(value) >= 2:
                found.append((start, kind, value))
    found.sort()
    return [{"value": v, "kind": k} for _, k, v in found]


# ---------------------------------------------------------------------------
# Sentence classification
# ---------------------------------------------------------------------------

_ACKS = {
    "hey", "hi", "hello", "ok", "okay", "sure", "thanks", "thank", "thx", "cheers", "great",
    "nice", "perfect", "cool", "yes", "yeah", "yep", "no", "nope", "noted", "got", "sounds",
    "awesome", "right", "alright", "understood", "agreed", "lgtm", "done", "good",
}

_GOAL = re.compile(
    # "the Goal line", "the goal field" name a thing; "our goal is", "Main goal: X" state one.
    r"\b(?:(?:our|the|my|main)\s+goal(?:\s+(?:for|of)\s+(?:[\w-]+\s+){1,4}?)?\s*(?=is\b|was\b|here\b|:|-)"
    r"|goal\s+is|objective|we(?:'re| are)\s+(?:trying|migrating|building|"
    r"working)|trying to|working on|let'?s (?:plan|build|fix|migrate)|the task is|aim is|we want to)\b", re.I)
# The bare noun "decision" is not a decision ("Every decision records its source",
# "PART 2 - decision history"); neither is an agent narrating its next step
# ("I'll switch to the Edit tool"). "Decision: X" and "we decided" are.
_DECISION = re.compile(
    r"\b(?:decided|agreed to|we agreed|chose|opted|will use|let'?s use|going with|"
    r"settled on|switched (?:from|to)|(?:we|let'?s|we'll|we will) switch (?:from|to)|we picked|went with)\b"
    r"|^decision\s*:", re.I)
# An agent describing what it is about to do: never a decision, task or fact of the work.
_NARRATION = re.compile(r"^(?:i'?ll|i will|i'm going to|i am going to|let me|now i'?ll|next,? i'?ll)\b", re.I)
# Something that was tried and dropped. Past tense marks an attempt ("it didn't
# work"); present tense ("X doesn't work there") usually describes a limitation,
# so it only counts when the sentence says it was tried.
_REJECTED = re.compile(
    r"\b(?:did not help|didn'?t help|did not work|didn'?t work|no luck|ruled out|we rejected|"
    r"rejected (?:the|this|that) (?:idea|approach|option|proposal)|made it worse|gave up on)\b"
    r"|\b(?:tried|trying|attempted)\b.*\b(?:doesn'?t|does not)\s+(?:work|help)\b", re.I)
# "follow-up" is a task only in task form ("Follow-up: ...", "as a follow-up"), not
# in reports like "both completed every follow-up".
_TASK = re.compile(
    r"(?:^|\b)(?:todo|to-do|next step|action item|need(?:s)? to|must|pending|remaining|"
    r"still have to|blocked on|we should|don'?t forget)\b|- \[[ x]\]"
    r"|\bfollow[- ]up\s*[:\-]|\b(?:as a|a quick|one more|next)\s+follow[- ]up\b|^follow[- ]up\b", re.I)
# Quoted text is mentioned, not meant: 'only "it didn't work" counts' rejects nothing.
_QUOTED = re.compile(r'"[^"\n]{1,300}"|“[^”\n]{1,300}”|`[^`\n]{1,200}`')
# Phrases that contain a task keyword without stating a task:
# "messier than it needs to be", "the remaining cost is tokens".
_NOT_TASK = re.compile(
    r"\bthan\s+(?:\w+\s+){1,2}needs?\s+to\b"
    r"|\bremaining\b(?!\s*(?::|tasks?|work|items?|steps?|todos?|issues?|follow[- ]?ups?)\b)"
    # "you don't need to do anything", "no need to", "it would need to find ..."
    r"|\b(?:don'?t|doesn'?t|do not|does not|didn'?t|won'?t|never|no|would|could|might)\s+needs?\s+to\b"
    # A rule, not a task: "compaction must never hide an error"
    r"|\bmust\s+(?:never|not)\b"
    # An inference: "the URL must be one of those" (passive "must be rotated" stays a task)
    r"|\bmust\s+be\s+(?!(?:\w+(?:ed|en)|done|set|run|put|built|sent|kept|made|paid|read|cut|split|left|told|"
    r"found|shown|written|taken|given)\b)"
    # A consequence or a reason: ", so a hosted server must run ...", "since both apps must point ..."
    r"|(?:[,;]\s*so|\bsince)\s+(?:[\w`'/.-]+\s+){1,6}must\b"
    # A state: "sees it as pending", "still pending"
    r"|\b(?:is|are|was|were|as|still)\s+pending\b"
    # "pending suggestions stay in ..." describes things, it asks for nothing
    r"|\bpending\s+(?!(?:review|approval|merge|fix|tasks?|items?|work)\b)[a-z]+s\b"
    # "That's the most useful next step." names no step; "Next step: ..." does.
    r"|\bnext\s+steps?\b(?!\s*(?::|-|is\b|are\b|would be\b|will be\b|here\b))"
    r"|\bto-?do\s+(?:tool|app|tracker|feature)s?\b", re.I)
# A user setting work aside for later: "Next session we add X", "For the next session: ...",
# "Tomorrow we move ...", "Also part of next session: ...". From that sentence on, the rest of the
# user's message is the plan (see _plan_sentences). "The next session token expires" is not a plan.
_PLAN = re.compile(
    r"\b(?:in|for|during|(?:as\s+)?part\s+of)\s+(?:the\s+)?next\s+(?:session|time|chat|conversation)\b"
    r"|^(?:also[,:]?\s+|and\s+)?next\s+(?:session|time)\b(?!\s+(?:tokens?|ids?|keys?|cookies?|files?|objects?)\b)"
    r"|^(?:also[,:]?\s+|and\s+)?(?:tomorrow|later(?:\s+on)?)\b[,:]?\s+(?:we|you|i|let'?s)\b"
    # "Later you told me ..." is about the past
    r"(?!\s+(?:\w+ly\s+|also\s+|then\s+)?(?:(?!need|feed|embed|seed)\w+ed|told|said|gave|found|saw|made|went|did|had|"
    r"was|were|got|took|chose|wrote|built|sent|ran|kept|left|began|came|thought|knew)\b)"
    r"|\b(?:we|you|i)(?:'ll|\s+will)\s+(?:do|add|build|implement|handle|tackle|pick\s+up|finish)\b"
    r"[^.;]*\b(?:next\s+(?:session|time)|tomorrow)\b", re.I)
# A sentence after the plan that reports something instead of planning it: a decision, a rejected
# option (_REJECTED), finished work or the current state. The keyword lists used outside a plan are
# too broad here: "is logged with the error code E_X" and "files are deleted by the job" are details
# of the plan.
_DONE_VERBS = (
    r"fixed|done|finished|completed|committed|pushed|merged|published|released|"
    r"deployed|shipped|added|created|implemented|installed|renamed|removed|deleted|updated|refactored|migrated|"
    r"upgraded|replaced|moved")
_REPORT = re.compile(
    r"\b(?:decided|(?:we|i|you)(?:'ve|\s+have)?\s+(?:agreed|chose|chosen|opted|picked|settled\s+on|went\s+with|"
    r"switched))\b|^decision\s*:"
    # "Fixed: ...", "Merged as #212"; not "Fixed window of 60 seconds"
    r"|^(?:already\s+)?(?:" + _DONE_VERBS + r")(?:\s*[:,]|\s+(?:the|a|an|it|this|that|these|all|both|in|on|as|to|and|our|my|"
    r"[0-9a-f]{7,40})\b)"
    r"|\b(?:i|we|you)(?:'ve|\s+have)?\s+(?:already\s+|just\s+|also\s+)*(?:" + _DONE_VERBS + r")\b"
    r"|\b(?:has|have)\s+(?:already\s+|just\s+|now\s+)?been\s+(?:" + _DONE_VERBS + r")\b"
    r"|\b(?:is|are)\s+(?:now|already)\s+(?:live|" + _DONE_VERBS + r")\b"
    r"|\b(?:is|are|was|were)\s+(?:fixed|done|finished|merged|deployed|released|shipped|live)\s*[.!]*$"
    r"|\b(?:is|are|keeps?)\s+(?:still\s+|now\s+|currently\s+)*(?:failing|broken|crashing|passing|blocked\s+(?:on|by))\b"
    r"|\broot\s+cause\b|\bcurrently\b|\bworks\s+now\b", re.I)
# "If the upload is failing, retry it": a condition of the plan, not a report.
_CONDITION = re.compile(r"\b(?:if|when|whenever|once|unless|until|after)\b", re.I)
# A short detail of the plan, which is_fragment would drop: "It will use the header X."
_PLAN_DETAIL = re.compile(r"^(?:it|they|these|this)\b(?:\s+\S+){2,}[.!]$", re.I)
# "Don't build it yet", "not now": part of a plan, but an instruction about this session, not a task.
_DEFER = re.compile(
    r"\b(?:don'?t|do\s+not)\s+(?:\w+\s+){0,2}?(?:implement|build|start|do|write|code|change|add|make|touch)\b"
    r"[^.;]{0,40}\byet\b|^not\s+(?:yet|now)\b", re.I)
# A request for something now ends the plan: "Summarize where we are."
_NOW = re.compile(
    r"^(?:please\s+|now\s+|ok(?:ay)?,?\s+)?(?:summari[sz]e|recap|tell|show|explain|list|give|reply|answer|stop|"
    r"run|commit|push|wrap\s+up|write\s+up)\b", re.I)
# An assistant hedging, not committing to work: "I'd need to confirm ...", "it may need to ...",
# "I need to know which region ...". The user's own tasks are never filtered this way.
_HEDGE = re.compile(
    r"\b(?:i'?d|we'?d|you'?d|it'?d|would|may|might|could|possibly|probably|perhaps)\s+(?:also\s+|still\s+|first\s+)?"
    r"(?:need|have|want)\s+to\b"
    r"|\bi\s+(?:need|have)\s+to\s+(?:know|confirm|check\s+with\s+you|ask)\b", re.I)
# A user stating a decision or a limit: "One more decision: X", "Change of plan: X", "Don't switch to
# integers", "never use floats", "We're not doing the rebuild". Not "don't change anything yet" (about
# this session), "I don't know" or "they never ..." (no instruction).
_USER_DECISION = re.compile(
    r"^(?:(?:one|and)\s+)?(?:(?:more|another|last|final|other)\s+)?(?:decision|change\s+of\s+plans?)\s*:"
    r"|(?:^|[,;:]\s*|\b(?:and|so|but|please)\s+)(?:please\s+)?(?:don'?t|do\s+not|never)\s+(?:ever\s+)?"
    r"(?!(?:forget|worry|know|think|see|mind|remember|need|want|have|care|bother|hesitate|understand|get|"
    r"be|look|agree)\b)[a-z]+\b"
    r"|\bwe(?:'re|\s+are)\s+not\s+(?:doing|using|going\s+(?:to|with|back)|adding|keeping|switching)\b", re.I)
_FOR_NOW = re.compile(r"\b(?:yet|for\s+now|right\s+now|until|today|anything)\b", re.I)
# What a user drops: "drop Redis", "don't bring Redis back", "Postgres instead of MySQL".
_DROPS = re.compile(
    r"\b(?:drop(?:ping)?|ditch|scrap|abandon|get\s+rid\s+of|instead\s+of|no\s+longer\s+(?:use|using|doing)|"
    r"not\s+(?:using|doing|going\s+(?:back\s+to|with))|(?:don'?t|do\s+not|never)\s+(?:bring|use|go\s+back\s+to))\s+"
    r"(?:the\s+|an?\s+|our\s+|that\s+|this\s+)?([\w.+-]+(?:\s+[\w.+-]+){0,3})", re.I)
# Words that end the dropped thing; the first group limits it to a place or a case ("don't use Redis in tests").
_LIMITS = {"in", "for", "on", "when", "if", "unless", "during", "inside", "outside", "as", "at", "with", "until", "yet"}
_ENDS = {"and", "or", "but", "so", "back", "again", "any", "anymore", "anywhere", "now", "altogether", "completely",
         "because", "since", "to", "here", "is", "it", "them", "we", "after", "ever"}
_NEGATED = re.compile(r"\b(?:not|no|never|don'?t|drop\w*|instead\s+of|rather\s+than|without|from)\b", re.I)
# A request the session itself carried out ("Run the tests"), and an agent's proposal ("I'd retry on 429").
_REQUEST = re.compile(
    r"^(?:(?:please|now|then|ok(?:ay)?|also|just|first|quick\s+experiment)[,:]?\s+)*(?:run|re-?run|read|look|have\s+a\s+look|"
    r"tell|show|explain|summari[sz]e|recap|try|revert|undo|back\s+out|give|propose|start|go\s+ahead)\b"
    r"|^(?:(?:right|ok(?:ay)?|so)[,.]?\s+)?that's\s+(?:it|all|me)\b|^(?:don'?t|do\s+not)\b.*\byet\b", re.I)
_PROPOSAL = re.compile(
    r"^(?:i'd|i\s+(?:would|could|can|recommend|suggest)|we\s+(?:could|might)|you\s+(?:could|might)|if\s+you|once\s+you|"
    r"tell\s+me|(?:my\s+)?(?:recommendation|suggestion)\b|decision\s+for\s+you\b)", re.I)
_DONE = re.compile(r"- \[x\]|\b(?:done|completed|finished|shipped|merged)\s*[:\-]", re.I)
_STATE = re.compile(
    r"\b(?:root cause|currently|status|is working|works now|fixed|failed with|failing|blocked|committed|"
    r"deployed|merged|released|pushed|passing|broken|error)\b", re.I)
_STALLING = re.compile(
    r"\b(?:let me (?:think|check|look|see)|get back to you|take your time|wait here|ready to continue|"
    r"one (?:sec|second|moment)|happy to help|let me know|that'?s all|anything else|take a look)\b", re.I)
# Bare "as" and "so" are not reasons: "saved as a decision", "PRIVACY.md says so".
_WHY = re.compile(r"\s+(?:because|since|so that)\s+|,\s+(?:because|since|so)\s+", re.I)
# Work that was finished: "Committed and pushed 1bab591", "Merged as #212", "I published 0.13.0".
_COMPLETED = re.compile(
    r"\b(?:committed|pushed|merged|published|released|deployed|shipped|tagged|fixed|added|created|wrote|"
    r"implemented|installed|built|bumped|renamed|removed|deleted|updated|rewrote|refactored|migrated|"
    r"opened|closed|configured|enabled|disabled|upgraded|replaced|moved|is (?:now )?(?:live|merged|published|"
    r"on main)|went live|passed|now passes?)\b", re.I)
# ... unless it is a plan, a wish or a negation: "I'll push it", "once it's merged", "wasn't fixed".
_NOT_DONE = re.compile(  # whole words only: "never-twice" or "fix/not-found" are names
    r"(?<![\w/-])(?:will|won'?t|would|could|should|shall|can|can'?t|cannot|may|might|must|going to|"
    r"need(?:s)? to|have to|has to|want(?:s)? to|plan(?:s|ned)? to|let'?s|let me|once|after|before|until|"
    r"when|if|unless|not|no|never|nothing|none|yet|tbd|todo|to be|next|whether|decide|left to|still)(?![\w/-])"
    r"|n'?t\b|['’](?:ll|d)\b|^(?:to|please)\b"
    r"|^(?:use|run|merge|open|click|add|set|make|try|check|install|ask|see|go|delete|remove)\b", re.I)
# "the published files", "for installed skills": the verb describes a noun, it reports no work.
_ATTRIBUTIVE = {"the", "a", "an", "its", "your", "our", "their", "this", "that", "these", "those", "each",
                "every", "any", "some", "for", "of", "with", "by", "all", "already-"}


# "Default: 45 seconds, configured as DEFAULT_TIMEOUT_S" says how a setting works, not that work was done.
_SETTING = re.compile(r"(?:^|,\s*|\b(?:is|are)\s+)(?:configured|enabled|disabled)\s+(?:as|by|via|through|with|in)\b", re.I)


def _plain(sentence: str) -> str:
    """*sentence* with straight apostrophes, for matching: Codex writes "I\u2019ll" and "haven\u2019t"."""
    return sentence.replace("\u2019", "'")


def _is_completed(sentence: str) -> bool:
    """A statement that work was finished, not planned, conditional, denied or descriptive."""
    if sentence.endswith("?") or _NOT_DONE.search(sentence):
        return False
    if _SETTING.search(sentence):
        return False
    for m in _COMPLETED.finditer(sentence):
        before = re.findall(r"[\w'-]+", sentence[:m.start()].lower())
        if not before or before[-1] not in _ATTRIBUTIVE:
            return True
    return False


def is_chatter(sentence: str) -> bool:
    """Greetings, acknowledgements and short bare questions carry no transferable state."""
    s = _plain(sentence.strip())
    words = re.findall(r"[a-z']+", s.lower())
    if not words:
        return True
    if extract_exact_values(s):
        return False
    if s.endswith("?") and len(words) <= 10:
        return True
    if any(p.search(s) for p in (_TASK, _DECISION, _REJECTED, _STATE, _GOAL)):
        return False
    if words[0].strip("'") in _ACKS and len(words) <= 4:
        return True
    return bool(_STALLING.search(s))


def stated_goal(conversation: List[Any]) -> str:
    """The first sentence that states a goal, or "" if the conversation never states one.

    Continuation sessions ("continue where we left off") usually don't restate the
    task; callers can then carry the project's previous goal forward instead of
    promoting the first instruction to goal.
    """
    for msg in conversation or []:
        content = msg.get("content", "") if isinstance(msg, dict) else str(msg)
        if not isinstance(content, str):
            continue
        for sent in extract_sentences(re.sub(r"```[\s\S]*?```", " ", content)):
            s = clean_statement(sent)
            if s and not s.endswith("?") and not is_chatter(s) and _GOAL.search(s):
                return s
    return ""


def _is_task(sentence: str) -> bool:
    return bool(_TASK.search(_NOT_TASK.sub(" ", sentence)))


def _dropped_things(sentence: str) -> List[set]:
    """The things a user's sentence drops for good, each as a set of word stems."""
    out = []
    for m in _DROPS.finditer(sentence):
        if _CONDITION.search(sentence, 0, m.start()):
            continue
        thing: List[str] = []
        for w in m.group(1).split():
            low = w.lower().rstrip(".")
            if low in _LIMITS:
                thing = []  # only in one place or case: the choice itself still holds
                break
            if low in _ENDS:
                break
            thing.append(low)
            if w.endswith("."):
                break
        if thing:
            out.append(_word_stems(" ".join(thing)))
    return [t for t in out if t]


def _word_stems(text: str) -> set:
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in re.findall(r"[a-z0-9]+", text.lower())}


def _chooses(sentence: str, thing: set) -> bool:
    """*sentence* speaks for *thing*: names it, and not after a "not" or "instead of"."""
    m = _NEGATED.search(sentence)
    return thing <= _word_stems(sentence[:m.start()] if m else sentence)


def _reports(sentence: str) -> bool:
    """A statement of what was decided, dropped or done, or of how things stand now."""
    return any(m and not _CONDITION.search(sentence, 0, m.start())
               for m in (_REPORT.search(sentence), _REJECTED.search(sentence)))


def _plan_sentences(sentences: List[str]) -> Dict[str, str]:
    """The sentences of one user message that set work aside for later.

    Returns {sentence: "plan" | "defer"}. The plan starts at the first sentence that says the
    work is for later and runs to the end of the message, except questions and sentences that
    report something ("We decided ...", "Fixed: ..."), which keep their own type, and except where
    the user asks for something now ("Summarize where we are."), which ends it. "defer" marks an
    instruction like "Don't build it yet": part of the plan, but not a task.
    """
    out: Dict[str, str] = {}
    active = False
    for s in sentences:
        u = _QUOTED.sub(" ", _plain(s))
        defer = bool(_DEFER.search(u))
        if _PLAN.search(u) or defer:
            active = True
        elif active and _NOW.search(u):
            active = False
        if active and not s.endswith("?") and (_PLAN.search(u) or defer or not _reports(u)):
            bare_defer = defer and not _PLAN.search(u) and not extract_exact_values(s)
            out[s] = "defer" if bare_defer else "plan"
    return out


def is_misread_task(task: str) -> bool:
    """A saved task that was only classified as one by a phrase that states no task.

    Sessions saved before a rule was tightened keep such entries ("you don't need to
    do anything"); the brief skips them. A task with no keyword at all (an agent-written
    "Publish 0.12.0 to PyPI") is never misread.
    """
    unquoted = _QUOTED.sub(" ", task)
    return bool(_TASK.search(unquoted)) and not _is_task(unquoted)


# Most items a single session keeps per section (exact values and files are
# never capped, so every ID, version and path survives). Long sessions
# otherwise keep hundreds of statements, and the brief fills with old ones.
MAX_DECISIONS = 25
MAX_TASKS = 25
MAX_FACTS = 40
MAX_COMPLETED = 30
MAX_STATE_CHARS = 600
MAX_STATE_SENTENCES = 5


def _cap_facts(facts: List[str], limit: int = MAX_FACTS) -> List[str]:
    """Keep at most *limit* facts. They come ranked, the most useful first."""
    return facts[:limit]


def _split_why(sentence: str) -> Tuple[str, str]:
    m = _WHY.search(sentence)
    if not m:
        return sentence, ""
    return sentence[:m.start()].strip(" ,;"), sentence[m.end():].strip()


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def conversation_hash(conversation: List[Any]) -> str:
    """Stable content hash of a conversation, used to make re-saves idempotent."""
    norm = []
    for m in conversation or []:
        if isinstance(m, dict):
            norm.append([str(m.get("role", "")), m.get("content", "")])
        else:
            norm.append(["", str(m)])
    return hashlib.sha256(json.dumps(norm, sort_keys=True, default=str).encode()).hexdigest()


def normalize_environment(env: Any) -> Dict[str, Any]:
    """Accept a dict or JSON string; keep only the EnvironmentContext keys."""
    if not env:
        return {}
    if isinstance(env, str):
        try:
            env = json.loads(env)
        except (json.JSONDecodeError, TypeError):
            return {}
    if not isinstance(env, dict):
        return {}
    out: Dict[str, Any] = {}
    for key in ENV_KEYS:
        val = env.get(key)
        if key == "dependencies":
            if isinstance(val, dict) and val:
                out[key] = {str(k): str(v) for k, v in val.items()}
        elif val:
            out[key] = str(val)
    return out


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

def build_handoff(
    conversation: List[Any],
    session_id: str,
    session_name: str,
    created_at: float,
    agent: str = "",
    client: str = "",
    goal: str = "",
    current_state: str = "",
    environment: Any = None,
    migrated: bool = False,
    supplied: Any = None,
    project: str = "",
    compact: bool = False,
    compression: Optional[Dict[str, Any]] = None,
    overflow: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Build a ``cognicore.handoff/v1`` document from a conversation and/or an
    agent-written partial handoff (``supplied``, see :func:`parse_supplied_handoff`).

    Text is redacted before extraction, so the handoff never contains
    detected secrets. Explicit ``goal`` / ``current_state`` win over
    ``supplied`` ones, which win over the extracted ones; supplied decisions,
    tasks, facts and files come first, followed by extracted ones that do not
    repeat them. Raises :class:`HandoffInputError` for an unusable ``supplied``.
    """
    supplied, redactions = parse_supplied_handoff(supplied)
    sentences: List[Tuple[str, str]] = []  # (role, sentence)
    plan_kind: Dict[str, str] = {}  # user sentences that set work aside for later (_plan_sentences)
    code: List[Dict[str, str]] = []
    seen_code = set()
    said: Dict[str, Tuple[str, int]] = {}  # sentence -> (role, message number) where it was first said

    for number, msg in enumerate(conversation or []):
        if isinstance(msg, dict):
            role, content = str(msg.get("role", "")), msg.get("content", "")
        else:
            role, content = "", str(msg)
        if not isinstance(content, str) or not content.strip():
            continue
        content, n = redact_secrets(content)
        redactions += n

        for lang, body in re.findall(r"```(\w*)\n?([\s\S]*?)```", content):
            body = body.strip()
            if body and body not in seen_code:
                seen_code.add(body)
                before = content.split("```", 1)[0].strip()
                ctx = extract_sentences(before)
                code.append({"lang": lang, "code": body, "context": ctx[-1] if ctx else ""})
        text = re.sub(r"```[\s\S]*?```", " ", content)
        cleaned_msg = [c for c in (clean_statement(sent) for sent in extract_sentences(text)) if c]
        if role == "user":
            for s, kind in _plan_sentences(cleaned_msg).items():
                plan_kind.setdefault(s, kind)
        sentences += [(role, c) for c in cleaned_msg]
        for c in cleaned_msg:
            said.setdefault(c, (role, number))

    substantive = [(r, s) for r, s in sentences if not is_chatter(s)]

    def dropped(role: str, s: str) -> bool:
        # In a plan, "It will use the header X" refers to the task before it: keep it.
        detail = role == "user" and plan_kind.get(s) == "plan" and _PLAN_DETAIL.match(s)
        return is_fragment(s) and not detail

    fragments = [s for r, s in substantive if dropped(r, s)]
    kept = _dedupe([(r, s) for r, s in substantive if not dropped(r, s)])

    found_goal, states, decisions, tasks, facts, completed = "", [], [], [], [], []
    user_tasks: set = set()  # tasks the user stated; they rank above the assistant's
    dropped_later: set = set()  # choices the user dropped after making them
    chosen: List[str] = []  # decisions so far, in order
    for role, s in kept:
        u = _QUOTED.sub(" ", _plain(s))  # classify by what the sentence says, not what it quotes
        if role != "assistant":
            for thing in _dropped_things(u):
                dropped_later.update(c for c in chosen if _chooses(_plain(c), thing))
        kind = plan_kind.get(s) if role == "user" else None
        if kind == "defer":
            continue  # "Don't build it yet": about this session, not a task
        if kind == "plan":
            # The user's plan for later is an open task, with its values, never state or done.
            # "planned" tells the brief to show it whatever its wording ("X must never ...").
            tasks.append({"task": s, "status": "open", "planned": True})
            user_tasks.add(s)
            continue
        if role == "assistant" and _NARRATION.match(u):
            continue  # "I'll switch to the Edit tool": its exact values are still kept below
        if s.endswith("?"):
            # A question is not a task, decision or state; keep it only for its values.
            if extract_exact_values(s):
                facts.append(s)
        elif _is_task(u) and not (role == "assistant" and _HEDGE.search(u)):
            tasks.append({"task": s, "status": "done" if _DONE.search(u) else "open"})
            if role == "user":
                user_tasks.add(s)
        elif _REJECTED.search(u):
            decisions.append({"what": s, "why": "", "status": "rejected"})
        elif _DECISION.search(u) or (role == "user" and _USER_DECISION.search(u) and not _FOR_NOW.search(u)):
            what, why = _split_why(s)
            if _NARRATION.match(why):
                facts.append(what)  # "X, so I'll do Y": a fact and a plan, not a decision
                continue
            decisions.append({"what": what, "why": why, "status": "made"})
            chosen.append(what)
        elif not found_goal and _GOAL.search(u) and not s.endswith("?"):
            found_goal = s
        elif _is_completed(u):
            completed.append(s)
        elif _STATE.search(u):
            states.append(s)
        else:
            facts.append(s)

    if not found_goal:
        # First substantive user statement is the best zero-LLM guess at the goal.
        for role, s in kept:
            if role in ("user", "") and s in facts and not s.endswith("?"):
                found_goal = s
                facts.remove(s)
                break

    for d in decisions:
        if d["what"] in dropped_later:
            d["status"] = "rejected"  # said, then dropped: the next session must not go back to it

    # Long sessions: keep the latest decisions and tasks. Facts are capped below.
    # What a cap drops goes to ``overflow`` (if given) so the caller can keep it
    # searchable without putting it in the handoff.
    # Tasks the user stated come first, then the assistant's; the cap keeps the latest of each,
    # the user's first.
    by_user = [t for t in tasks if t["task"] in user_tasks]
    by_assistant = [t for t in tasks if t["task"] not in user_tasks]
    keep_user = by_user[-MAX_TASKS:]
    keep_assistant = by_assistant[max(0, len(by_assistant) - (MAX_TASKS - len(keep_user))):]
    dropped_tasks = by_user[:len(by_user) - len(keep_user)] + by_assistant[:len(by_assistant) - len(keep_assistant)]
    if overflow is not None:
        overflow.extend(d["what"] + (f" (why: {d['why']})" if d["why"] else "") for d in decisions[:-MAX_DECISIONS])
        overflow.extend(t["task"] for t in dropped_tasks)
        overflow.extend(completed[:-MAX_COMPLETED])
    decisions, tasks, completed = decisions[-MAX_DECISIONS:], keep_user + keep_assistant, completed[-MAX_COMPLETED:]

    if supplied and compact:
        # The supplied handoff is a summary (e.g. AI compression): keep an extracted
        # statement only if it carries an exact value the summary doesn't mention.
        # Every value still lands in exact_values below.
        covered = json.dumps(supplied, ensure_ascii=False).lower()

        def uncovered(text: str) -> bool:
            return any(v["value"].lower() not in covered for v in extract_exact_values(text))

        decisions = [d for d in decisions if uncovered(f"{d['what']} {d['why']}")]
        tasks = [t for t in tasks if uncovered(t["task"])]
        facts = [f for f in facts if uncovered(f)]
        states = [s for s in states if uncovered(s)]
        completed = [c for c in completed if uncovered(c)]
        if supplied.get("goal"):
            found_goal = ""
    if supplied:
        decisions = _merge_unique(supplied["decisions"], decisions, lambda d: d["what"])
        if supplied.get("superseded"):
            # The work moved on after the saved handoff: newest extracted tasks first, then the saved ones.
            tasks = _merge_unique(tasks[::-1], supplied["open_tasks"], lambda t: t["task"])
        else:
            tasks = _merge_unique(supplied["open_tasks"], tasks, lambda t: t["task"])
        facts = _merge_unique(supplied["key_facts"], facts, lambda f: f)
        completed = _merge_unique(supplied["completed"], completed, lambda c: c)
        found_goal = supplied.get("goal") or found_goal
        if supplied.get("current_state") and not current_state:
            current_state = supplied["current_state"]

    statements = [s for _, s in kept] + fragments + [found_goal, current_state or ""]
    statements += [d["what"] + " " + d["why"] for d in decisions] + [t["task"] for t in tasks] + facts + completed
    statements += (supplied or {}).get("files", [])
    exact: List[Dict[str, str]] = []
    seen_values = set()
    for s in statements:
        for v in extract_exact_values(s or ""):
            if v["value"] not in seen_values:
                seen_values.add(v["value"])
                exact.append(v)
    files = _merge_unique((supplied or {}).get("files", []),
                          [v["value"] for v in exact if v["kind"] in ("path", "file", "url", "domain")],
                          lambda f: f)

    goal_text = redact_secrets(goal)[0].strip() if goal else found_goal
    if current_state:
        state_text, older_states = redact_secrets(current_state)[0].strip(), states
    else:
        # The latest status statements describe where the work stands now: newest
        # first back to at most 5 sentences / ~600 characters, a short paragraph
        # another agent can act on. Earlier ones become facts.
        # Status statements first; with none, the latest finished work is the status
        # ("Step 7 is deployed"). What the state line uses is not repeated under "Done".
        lines = states or completed[-1:]
        picked: List[str] = []
        for s in reversed(lines):
            if len(picked) == MAX_STATE_SENTENCES or (picked and sum(map(len, picked)) + len(s) > MAX_STATE_CHARS):
                break
            picked.insert(0, s)
        state_text = " ".join(picked)
        older_states = [s for s in states if s not in picked]
        completed = [c for c in completed if c not in picked]

    own = set((supplied or {}).get("key_facts", []))

    def rank(s: str) -> Tuple[int, int]:
        if s in own:
            return -1, 0  # a summary was written to be read first
        # What the user said first, then the agent's findings; with exact values before without;
        # requests the session carried out and the agent's proposals last. Newest message first:
        # the last instructions and the closing summary say the most about what comes next.
        role, number = said.get(s, ("assistant", -1))
        valued = bool(extract_exact_values(s))
        if (_REQUEST if role != "assistant" else _PROPOSAL).match(_plain(s)):
            return 4, -number
        return (0 if valued else 1) + (2 if role == "assistant" else 0), -number

    facts = sorted(older_states + facts, key=rank)  # stable: one message's sentences keep their order
    # Agent-supplied facts are always kept; only the extracted ones are capped.
    keep = set(_cap_facts([f for f in facts if f not in own]))
    if overflow is not None:
        overflow.extend(f for f in facts if not (f in own or f in keep))
    facts = [f for f in facts if f in own or f in keep]

    doc = {
        "schema": SCHEMA_VERSION,
        "provenance": {
            "session_id": session_id,
            "session_name": session_name,
            "agent": agent or "",
            "client": client or "",
            "created_at": _utc_iso(created_at),
            "message_count": len(conversation or []),
            "migrated": migrated,
            "project": project or "",
        },
        "goal": goal_text,
        "current_state": state_text,
        "completed": completed,
        "decisions": decisions,
        "open_tasks": tasks,
        "key_facts": facts,
        "exact_values": exact,
        "files": files,
        "code": code,
        "environment": normalize_environment(environment),
        "redactions": redactions,
    }
    if compression:
        doc["compression"] = compression  # how the summary part was made (method, model, tokens)
    return doc


class HandoffInputError(ValueError):
    """The agent-supplied handoff is not usable."""


def parse_supplied_handoff(raw: Any) -> Tuple[Dict[str, Any], int]:
    """Normalize an agent-written partial handoff (dict or JSON string).

    Lets the agent send what it already knows (goal, decisions, tasks, facts)
    instead of re-sending the whole conversation, which costs output tokens
    proportional to its length. Strings are redacted like conversation text.
    Returns ``(normalized, redaction_count)``.
    """
    if not raw:
        return {}, 0
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise HandoffInputError(f"handoff must be a JSON object: {e.msg}") from e
    if not isinstance(raw, dict):
        raise HandoffInputError("handoff must be a JSON object")

    count = 0

    def clean(value: Any) -> str:
        nonlocal count
        text, n = redact_secrets(str(value).strip())
        count += n
        return text

    def as_list(key: str) -> List[Any]:
        value = raw.get(key) or []
        return value if isinstance(value, list) else [value]

    out: Dict[str, Any] = {}
    for key in ("goal", "current_state"):
        if raw.get(key):
            out[key] = clean(raw[key])
    decisions = []
    for d in as_list("decisions"):
        if isinstance(d, dict):
            what = clean(d.get("what", ""))
            status = d.get("status") if d.get("status") in ("made", "rejected") else "made"
            decisions.append({"what": what, "why": clean(d.get("why", "")) if d.get("why") else "", "status": status})
        elif str(d).strip():
            text = clean(d)
            rejected = text.lower().startswith("rejected:")
            what, why = _split_why(text[len("rejected:"):].strip() if rejected else text)
            decisions.append({"what": what, "why": why, "status": "rejected" if rejected else "made"})
    out["decisions"] = [d for d in decisions if d["what"]]
    tasks = []
    for t in as_list("open_tasks"):
        if isinstance(t, dict):
            status = t.get("status") if t.get("status") in ("open", "done") else "open"
            tasks.append({"task": clean(t.get("task", "")), "status": status})
        elif str(t).strip():
            tasks.append({"task": clean(t), "status": "open"})
    out["open_tasks"] = [t for t in tasks if t["task"]]
    out["key_facts"] = [clean(f) for f in as_list("key_facts") if str(f).strip()]
    out["completed"] = [clean(c) for c in as_list("completed") if str(c).strip()]
    out["files"] = [clean(f) for f in as_list("files") if str(f).strip()]
    # Set by the transcript reader when the conversation went on after this
    # handoff was saved: newer extracted tasks then come first.
    out["superseded"] = bool(raw.get("superseded"))
    return out, count


def _merge_unique(first: List[Any], second: List[Any], text_of: Callable[[Any], str]) -> List[Any]:
    """Agent-supplied items first, then extracted ones that do not repeat them."""
    merged, norms = [], []
    for item in first + second:
        n = normalize_sentence(text_of(item))
        if not n or any(n in m or m in n for m in norms):
            continue
        norms.append(n)
        merged.append(item)
    return merged


_FILLER_WORDS = {"the", "a", "an", "is", "are", "was", "on", "at", "and", "fyi", "so", "that", "it", "of", "to"}


def _words(s: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in _FILLER_WORDS}


def _dedupe(items: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Drop repeated statements: exact, contained in a longer one, or near-identical.

    Near-identical (80%+ word overlap) catches an assistant restating what the
    user said; the first statement, usually the user's own words, is kept.
    """
    norms = [normalize_sentence(s) for _, s in items]
    out, seen, kept = [], set(), []  # kept: (words, exact values) of each kept statement
    for i, (role, s) in enumerate(items):
        n = norms[i]
        if not n or n in seen:
            continue
        if any(n != other and n in other for other in norms):
            continue
        words = _words(s)
        values = {v["value"].lower() for v in extract_exact_values(s)}
        # Similar wording is only a repeat if it adds no exact value: "STG-39 runs 1.39.0"
        # is a different fact from "STG-0 runs 1.0.0".
        if len(words) >= 4 and any(len(words & w) / len(words | w) >= 0.8 and values <= v for w, v in kept):
            continue
        seen.add(n)
        kept.append((words, values))
        out.append((role, s))
    return out


def validate_handoff(doc: Any) -> List[str]:
    """Return a list of problems; empty means the document is a valid v1 handoff."""
    errors: List[str] = []
    if not isinstance(doc, dict):
        return ["handoff must be an object"]
    if doc.get("schema") != SCHEMA_VERSION:
        errors.append(f"schema must be {SCHEMA_VERSION!r}")
    for key in ("goal", "current_state"):
        if not isinstance(doc.get(key), str):
            errors.append(f"{key} must be a string")
    for key in ("decisions", "open_tasks", "key_facts", "exact_values", "files", "code"):
        if not isinstance(doc.get(key), list):
            errors.append(f"{key} must be a list")
    for d in doc.get("decisions") or []:
        if not isinstance(d, dict) or not isinstance(d.get("what"), str) or d.get("status") not in ("made", "rejected"):
            errors.append("decisions[] items need 'what' and status 'made'|'rejected'")
            break
    for t in doc.get("open_tasks") or []:
        if not isinstance(t, dict) or not isinstance(t.get("task"), str) or t.get("status") not in ("open", "done"):
            errors.append("open_tasks[] items need 'task' and status 'open'|'done'")
            break
    prov = doc.get("provenance")
    if not isinstance(prov, dict) or not prov.get("session_id") or not prov.get("created_at"):
        errors.append("provenance needs session_id and created_at")
    if not isinstance(doc.get("environment"), dict):
        errors.append("environment must be an object")
    return errors


def handoff_from_legacy(rows: List[Dict[str, Any]], session_id: str, session_name: str,
                        created_at: float) -> Dict[str, Any]:
    """Rebuild a v1 handoff from a pre-v1 session's memory rows (read-only upgrade)."""
    conv = []
    for r in rows:
        if r.get("category") == "session_summary":
            continue
        conv.append({"role": "", "content": r.get("text") or ""})
    doc = build_handoff(conv, session_id, session_name or "", created_at, migrated=True)
    doc["provenance"]["message_count"] = None
    return doc


# ---------------------------------------------------------------------------
# Environment check
# ---------------------------------------------------------------------------

def environment_warnings(saved: Dict[str, Any], current: Any) -> List[str]:
    """Compare the saved fingerprint with the resuming agent's environment."""
    current = normalize_environment(current)
    if not saved or not current:
        return []
    try:
        from cognicore.experience.compatibility import EnvironmentChecker
        from cognicore.experience.schema import EnvironmentContext
    except ImportError:  # pragma: no cover - experience package is part of the repo
        return []
    res = EnvironmentChecker().check(EnvironmentContext.from_dict(saved), EnvironmentContext.from_dict(current))
    return [f"BLOCKER: {b}" for b in res.blockers] + list(res.warnings)


# ---------------------------------------------------------------------------
# Budgeted selection and rendering
# ---------------------------------------------------------------------------

def _estimate(text: str) -> int:
    return len(text) // 4


# Lead-ins that only restate the section heading. Stripped when rendering the
# brief (the stored handoff keeps the verbatim sentence); exact values never
# sit inside them.
_LEAD_INS = {
    "goal": re.compile(r"^(?:(?:our|the|my|main)\s+)?(?:goal|objective|aim|task)\s+is\s+(?:to\s+)?", re.I),
    "made": re.compile(
        r"^(?:so\s+)?(?:we|i)\s+(?:have\s+|'ve\s+)?(?:decided|agreed|chose|opted|settled|went)\s+"
        r"(?:to\s+|on\s+|for\s+|with\s+)?", re.I),
    "rejected": re.compile(r"^(?:we|i)\s+(?:tried|attempted)\s+", re.I),
    "task": re.compile(r"^(?:todo|to-do|next step|action item|pending|follow[- ]up)\s*[:\-]\s*", re.I),
}


def _trim(kind: str, text: str) -> str:
    out = _LEAD_INS[kind].sub("", text, count=1).strip()
    return out[:1].upper() + out[1:] if out else text


def _line_for(section: str, item: Any) -> str:
    if section == "goal":
        return f"Goal: {_trim('goal', item)}"
    if section == "current_state":
        return f"State: {item}"
    if section == "completed":
        return f"- {item}"
    if section == "environment_warnings":
        return f"! {item}"
    if section == "open_tasks":
        return f"- {_trim('task', item['task'])}"
    if section == "decisions":
        if item.get("status") == "rejected":
            return f"- Rejected: {_trim('rejected', item['what'])}"
        return f"- {_trim('made', item['what'])}" + (f" (why: {item['why']})" if item.get("why") else "")
    if section == "code":
        head = f"{item['context']}\n" if item.get("context") else ""
        return f"{head}```{item.get('lang', '')}\n{item['code']}\n```"
    if section == "exact_values":
        return item["value"]
    if section == "experiences":
        return f"- {item['task']} -> {item['solution']} [{item['status']}]"
    if section == "other_sessions":
        started, updated = session_dates(item)
        when = started + (f", updated {updated}" if updated and updated != started else "")
        by = f", by {item['agent']}" if item.get("agent") else ""
        parts = [f"- {display_name(item)} ({item['session_id']}, {when}{by}): {_trim('goal', item['goal'])}"]
        for label, key in (("state", "current_state"), ("done", "completed"), ("open", "open_tasks"),
                           ("decided", "decisions"), ("facts", "key_facts")):
            val = item.get(key)
            if val:
                parts.append(f"  {label}: " + ("; ".join(val) if isinstance(val, list) else val))
        return "\n".join(parts)
    return f"- {item}"


_HEADINGS = {
    "completed": "Done:",
    "environment_warnings": "Environment warnings:",
    "open_tasks": "Open tasks:",
    "decisions": "Decisions:",
    "key_facts": "Facts:",
    "files": "Files:",
    "exact_values": "Values:",
    "experiences": "Verified experiences:",
    "code": "Code:",
    "other_sessions": "Other sessions:",
}


def select_for_budget(
    sections: Dict[str, Any],
    max_tokens: Optional[int],
    cost: Callable[[str, Any], int],
    fixed_cost: int = 0,
    limits: Optional[Dict[str, int]] = None,
) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """Fill sections in priority order until the budget is used.

    Items that do not fit are skipped (smaller later items may still fit), so
    the most important information is always kept first. ``limits`` caps how
    many items a section may take, so one long list cannot crowd out the
    sections after it. Returns the included sections and a count of omitted
    items per section.
    """
    used = fixed_cost
    included: Dict[str, Any] = {}
    omitted: Dict[str, int] = {}
    for section in SECTION_PRIORITY:
        value = sections.get(section)
        if not value:
            continue
        items = value if isinstance(value, list) else [value]
        kept = []
        heading_cost = cost(section, None)
        cap = (limits or {}).get(section)
        for item in items:
            c = cost(section, item) + (heading_cost if not kept else 0)
            if (cap is None or len(kept) < cap) and (max_tokens is None or used + c <= max_tokens):
                kept.append(item)
                used += c
            else:
                omitted[section] = omitted.get(section, 0) + 1
        if kept:
            included[section] = kept if isinstance(value, list) else kept[0]
    return included, omitted


def text_cost(section: str, item: Any) -> int:
    if item is None:
        heading = _HEADINGS.get(section)
        return _estimate(heading) + 1 if heading else 0
    if section in ("files", "exact_values"):
        return _estimate((item["value"] if isinstance(item, dict) else item) + ", ")
    return _estimate(_line_for(section, item)) + 1


def json_cost(section: str, item: Any) -> int:
    if item is None:
        return _estimate(json.dumps(section)) + 2
    return _estimate(json.dumps(item)) + 1


def render_text(included: Dict[str, Any], provenance: Dict[str, Any], more: str = "",
                preface: Sequence[str] = ()) -> str:
    """Compact text brief. The session id is only printed in the "more" pointer, where it is needed.

    *preface* (the curated project context) goes first, before the session's own sections.
    """
    started, updated = session_dates(provenance)
    head = [f"Session: {display_name(provenance)}",
            started + (f" (updated {updated})" if updated and updated != started else "")]
    if provenance.get("agent"):
        head.append(f"by {provenance['agent']}" + (f" via {provenance['client']}" if provenance.get("client") else ""))
    elif provenance.get("client"):
        head.append(f"via {provenance['client']}")
    if provenance.get("migrated"):
        head.append("migrated from pre-v1 session")
    lines = ["=== COGNICORE CONTEXT RESUME ===", *preface, " | ".join(h for h in head if h)]
    for section in SECTION_PRIORITY:
        value = included.get(section)
        if not value:
            continue
        if section in ("goal", "current_state"):
            lines.append(_line_for(section, value))
            continue
        if section in ("files", "exact_values"):
            vals = [v["value"] if isinstance(v, dict) else v for v in value]
            lines.append(f"{_HEADINGS[section]} " + ", ".join(vals))
            continue
        lines.append(_HEADINGS[section])
        lines.extend(_line_for(section, item) for item in value)
    if more:
        lines.append(more)
    return "\n".join(lines).strip()


_ID_DATE = re.compile(r"^sess_(\d{4})(\d{2})(\d{2})_")


def session_dates(prov: Dict[str, Any]) -> Tuple[str, str]:
    """(started, last saved) as YYYY-MM-DD.

    ``created_at`` used to be overwritten each time a growing session was saved again,
    so for such sessions the date in the session id (when it was first saved) is the
    start and ``created_at`` is the last save.
    """
    created = str(prov.get("created_at") or "")[:10]
    updated = str(prov.get("updated_at") or "")[:10]
    m = _ID_DATE.match(str(prov.get("session_id") or ""))
    from_id = f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else ""
    if from_id and created and from_id < created:
        return from_id, max(created, updated)
    return created or from_id, updated or created or from_id


_GENERIC_DIRS = {"src", "lib", "app", "tests", "test", "docs", "scripts", "packages", "cognicore", "."}


def display_name(prov: Dict[str, Any], files: Optional[Sequence[str]] = None) -> str:
    """The session's project name, corrected when the work happened in a sub-project.

    A session started in a parent folder that only works inside one repo below it
    ("cognicore-my-openenv/cognicore/hooks.py", ...) is that repo's work.
    """
    name = str(prov.get("session_name") or "")
    files = list(files if files is not None else prov.get("files") or [])
    tops = [f.replace("\\", "/").split("/", 1)[0] for f in files
            if isinstance(f, str) and "/" in f.replace("\\", "/") and not re.match(r"^[a-zA-Z]:|^/|^~|^https?:", f)]
    if len(tops) >= 3:
        top = max(set(tops), key=tops.count)
        if tops.count(top) / len(tops) >= 0.6 and top.lower() not in _GENERIC_DIRS and top != name:
            return top
    return name


def handoff_text_for_matching(doc: Dict[str, Any]) -> str:
    """All human-readable text of a handoff, for ranking sessions against a query."""
    parts = [doc.get("goal", ""), doc.get("current_state", "")]
    parts += [d.get("what", "") + " " + d.get("why", "") for d in doc.get("decisions") or []]
    parts += [t.get("task", "") for t in doc.get("open_tasks") or []]
    parts += list(doc.get("completed") or [])
    parts += list(doc.get("key_facts") or [])
    parts += list(doc.get("files") or [])
    parts.append(doc.get("provenance", {}).get("session_name", ""))
    return " ".join(p for p in parts if p).lower()
