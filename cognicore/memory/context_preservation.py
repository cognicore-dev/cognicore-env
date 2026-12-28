"""
Context Preservation System for CogniCore Memory.

Provides automatic context compression, session archiving, and session resumption
to solve token exhaustion in long LLM conversations without requiring additional LLM API calls.
"""

import contextlib
import functools
import os
import re
import json
import time
import uuid
import logging
from typing import List, Dict, Any, Optional, Sequence, Tuple
from datetime import datetime

from cognicore.memory.base import MemoryEntry, MemoryScope
from cognicore.memory.decompose import decompose
from cognicore.memory.categorize import auto_categorize
from cognicore.memory.handoff import (
    HandoffInputError,
    SCHEMA_VERSION,
    SECTION_PRIORITY,
    SECTIONS,
    build_handoff,
    extract_exact_values,
    clean_statement as _clean_statement,
    conversation_hash,
    environment_warnings,
    extract_sentences as _extract_sentences,
    handoff_from_legacy,
    display_name,
    handoff_text_for_matching,
    is_fragment,
    is_misread_task,
    session_dates,
    json_cost,
    normalize_environment,
    normalize_sentence as _normalize_sentence,
    render_text,
    select_for_budget,
    text_cost,
    validate_handoff,
)
from cognicore.memory.redact import redact_secrets
from cognicore.memory import brief_filters as bf

logger = logging.getLogger("cognicore.context_preservation")

# Keywords for zero-LLM extractive compression
COMPRESSION_KEYWORDS = {
    "decisions", "agreed", "solved", "fixed", "found",
    "learned", "next", "todo", "important", "result",
    "numbers", "percentages", "dates", "names",
    "decision", "agree", "solve", "fix", "find", "learn",
    "percent", "date", "name", "error", "bug", "issue",
    "success", "fail", "test", "pass", "implemented", "created",
    "changed", "updated", "removed", "added", "bugfix", "goal"
}


class TokenBudget:
    """Manages context window token thresholds and automatic preservation triggers."""
    WARNING_THRESHOLD  = 150_000  # warn user
    COMPRESS_THRESHOLD = 170_000  # auto compress
    SAVE_THRESHOLD     = 190_000  # force save session

    @staticmethod
    def estimate_tokens(messages: Any) -> int:
        """Estimate token count: total characters / 4."""
        if not messages:
            return 0
        total_chars = 0
        if isinstance(messages, str):
            total_chars = len(messages)
        elif isinstance(messages, list):
            for m in messages:
                if isinstance(m, dict):
                    content = m.get("content", "")
                    if isinstance(content, str):
                        total_chars += len(content)
                    elif isinstance(content, list):
                        for part in content:
                            if isinstance(part, dict) and "text" in part:
                                total_chars += len(str(part["text"]))
                            elif isinstance(part, str):
                                total_chars += len(part)
                elif isinstance(m, str):
                    total_chars += len(m)
        return total_chars // 4

    @staticmethod
    def estimate_recent_tokens(messages: List[Dict[str, Any]], last_n: int = 10) -> int:
        """Estimate tokens from last N messages as specified in trigger rules."""
        if not messages or not isinstance(messages, list):
            return 0
        recent = messages[-last_n:] if len(messages) > last_n else messages
        return TokenBudget.estimate_tokens(recent)

    @staticmethod
    def check_threshold(token_count: int) -> str:
        """Return trigger status: 'save', 'compress', 'warn', or 'ok'."""
        if token_count > TokenBudget.SAVE_THRESHOLD:
            return "save"
        if token_count > TokenBudget.COMPRESS_THRESHOLD:
            return "compress"
        if token_count > TokenBudget.WARNING_THRESHOLD:
            return "warn"
        return "ok"


DAYS_MONTHS_CURRENCY_KEYWORDS = {
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "percent", "dollar", "dollars", "usd", "eur", "gbp", "yen"
}


def _is_key_number_line(cleaned_line: str) -> bool:
    """Check if a line contains digits, percent, currency, or dates, and exclude questions/opinions."""
    s_lower = cleaned_line.lower()

    # Exclude questions
    if cleaned_line.endswith("?") or s_lower.startswith(("what", "why", "how", "when", "where", "who", "is ", "are ", "can ", "could ", "should ", "would ")):
        return False

    has_digit = bool(re.search(r'\d+', cleaned_line))
    has_percent = "%" in cleaned_line or "percent" in s_lower
    has_currency = bool(re.search(r'[$€£¥]|usd|eur|dollar', s_lower))
    has_date_or_keyword = any(k in s_lower for k in DAYS_MONTHS_CURRENCY_KEYWORDS)

    if not (has_digit or has_percent or has_currency or has_date_or_keyword):
        return False

    # Exclude generic opinions without digits
    generic_opinions = ["i think", "i believe", "in my opinion", "seems like", "maybe"]
    if any(op in s_lower for op in generic_opinions) and not has_digit:
        return False

    return True


def _is_meaningful_statement(s: str) -> bool:
    """Check if statement is self-contained and meaningful (>12 chars and at least 2 words)."""
    cleaned = _clean_statement(s)
    words = cleaned.split()
    if len(cleaned) < 12 or len(words) < 2:
        return False
    vague_fragments = {
        "good fix", "critical next step", "critical step", "next step",
        "todo item", "small fix", "bug fix", "good progress"
    }
    if cleaned.lower() in vague_fragments:
        return False
    return True


def _redact_conversation(conversation: List[Any]) -> Tuple[List[Any], int]:
    """Copy of the conversation with secret-like values redacted, plus the redaction count."""
    total = 0
    out = []
    for msg in conversation:
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            text, n = redact_secrets(msg["content"])
            total += n
            msg = {**msg, "content": text}
        elif isinstance(msg, str):
            msg, n = redact_secrets(msg)
            total += n
        out.append(msg)
    return out, total


def compress_context(
    backend: Any,
    conversation: List[Dict[str, Any]],
    keep_last_n: int = 5
) -> str:
    """
    TOOL 1: cognicore_compress_context
    Compress older messages into a dense, structured summary without LLM calls and store in SQLite.
    """
    if not conversation or not isinstance(conversation, list):
        res = {
            "summary": "No conversation messages provided to compress.",
            "messages_compressed": 0,
            "tokens_before": 0,
            "tokens_after": 0,
            "compression_ratio": "1x",
            "stored_memory_id": None
        }
        return json.dumps(res, indent=2)

    tokens_before = TokenBudget.estimate_tokens(conversation)
    conversation, redactions = _redact_conversation(conversation)

    # Separate older messages vs verbatim recent messages.
    # keep_last_n <= 0 means "compress everything" (conversation[:-0] would be empty).
    if 0 < keep_last_n < len(conversation):
        older_messages = conversation[:-keep_last_n]
        recent_messages = conversation[-keep_last_n:]
    else:
        older_messages = conversation
        recent_messages = []

    messages_compressed = len(older_messages)

    # Calculate input text size in characters for 40% hard limit check
    input_text_len = sum(
        len(m.get("content", "")) if isinstance(m, dict) else len(str(m))
        for m in older_messages
    )

    project_status = ""
    key_numbers = []
    decisions = []
    problems_solved = []
    next_steps = []
    ideas_discussed = []
    code_blocks = []

    seen_normalized = set()

    for msg in older_messages:
        content = msg.get("content", "") if isinstance(msg, dict) else str(msg)
        if not isinstance(content, str):
            continue

        # Extract code blocks verbatim
        found_code = re.findall(r'```[\s\S]*?```', content)
        for cb in found_code:
            cb_clean = cb.strip()
            if cb_clean not in code_blocks:
                code_blocks.append(cb_clean)

        # Remove code blocks before sentence extraction
        text_without_code = re.sub(r'```[\s\S]*?```', ' ', content)
        sentences = _extract_sentences(text_without_code)

        for sent in sentences:
            cleaned = _clean_statement(sent)
            norm = _normalize_sentence(cleaned)
            if not norm or norm in seen_normalized or not _is_meaningful_statement(sent):
                continue

            sl = cleaned.lower()

            # 1. Key numbers / metrics (Strict Bug 2 rules)
            is_number_fact = _is_key_number_line(cleaned)
            
            # 2. Decisions made
            is_decision = any(w in sl for w in ["decid", "agreed", "chose", "opted", "selected", "will use", "architecture", "design choice", "settled on", "going with", "determined"])
            
            # 3. Problems solved
            is_problem_solved = any(w in sl for w in ["fixed", "solv", "resolv", "bugfix", "repaired", "patched", "fix for", "solution", "working now", "corrected"])
            
            # 4. Next steps
            is_next_step = any(w in sl for w in ["next step", "todo", "action item", "will implement", "plan to", "need to", "must do", "critical next", "deploy", "upcoming", "priority"])
            
            # 5. Ideas discussed
            is_idea = any(w in sl for w in ["proposal", "propose", "suggest", "idea", "concept", "discuss", "feature", "potential", "strategy", "explore"])

            # 6. Project status detection
            if not project_status and any(w in sl for w in ["project", "status", "building", "working on", "goal is", "cognicore", "mcp server", "system"]):
                project_status = cleaned

            added = False
            if is_number_fact:
                key_numbers.append(cleaned)
                added = True
            if is_decision:
                decisions.append(cleaned)
                added = True
            if is_problem_solved:
                problems_solved.append(cleaned)
                added = True
            if is_next_step:
                next_steps.append(cleaned)
                added = True
            if is_idea and not added:
                ideas_discussed.append(cleaned)
                added = True

            if added:
                seen_normalized.add(norm)

    if not project_status:
        for msg in older_messages:
            content = msg.get("content", "") if isinstance(msg, dict) else str(msg)
            if isinstance(content, str) and content.strip():
                sents = _extract_sentences(content)
                if sents:
                    project_status = _clean_statement(sents[0])
                    break
    def _build_summary(t_after_estimate: int, max_items: int = 10, include_all_sections: bool = True) -> str:
        lines = [f"COMPRESSED CONTEXT ({messages_compressed} messages → {t_after_estimate} tokens):\n"]
        if project_status:
            lines.append(f"Project status: {project_status}")

        if include_all_sections:
            if key_numbers:
                lines.append("\nKey numbers:")
                for kn in key_numbers[:max_items]:
                    lines.append(f"- {kn}")

            if decisions:
                lines.append("\nDecisions made:")
                for d in decisions[:max_items]:
                    lines.append(f"- {d}")

            if problems_solved:
                lines.append("\nProblems solved:")
                for ps in problems_solved[:max_items]:
                    lines.append(f"- {ps}")

            if next_steps:
                lines.append("\nNext steps:")
                for ns in next_steps[:max_items]:
                    lines.append(f"- {ns}")

            if ideas_discussed:
                lines.append("\nIdeas discussed:")
                for id_item in ideas_discussed[:max_items]:
                    lines.append(f"- {id_item}")
        else:
            # Minimal summary: Project status + Next steps only
            if next_steps:
                lines.append("\nNext steps:")
                for ns in next_steps[:max_items]:
                    lines.append(f"- {ns}")

        if code_blocks and include_all_sections:
            lines.append("\nCode artifacts preserved:\n" + "\n\n".join(code_blocks[:2]))

        return "\n".join(lines)

    # Initial draft
    initial_draft = _build_summary(0, max_items=10, include_all_sections=True)

    # BUG 1 Check & Enforce Hard Limit: MAX 40% of input size
    # For large conversations, enforce 40% limit. Set lower bound to 500 to allow complete structured headers.
    max_allowed_len = max(500, int(input_text_len * 0.4)) if input_text_len > 0 else len(initial_draft)

    summary_text = initial_draft
    if len(summary_text) > max_allowed_len:
        # Step 1: Reduce item count per section
        for items_limit in [5, 3, 2, 1]:
            candidate = _build_summary(0, max_items=items_limit, include_all_sections=True)
            if len(candidate) <= max_allowed_len:
                summary_text = candidate
                break
        else:
            # Step 2: Keep ONLY Project status + Next steps
            candidate_minimal = _build_summary(0, max_items=3, include_all_sections=False)
            if len(candidate_minimal) <= max_allowed_len:
                summary_text = candidate_minimal
            else:
                candidate_one = _build_summary(0, max_items=1, include_all_sections=False)
                summary_text = candidate_one if len(candidate_one) <= max_allowed_len else candidate_one[:max_allowed_len]

    tokens_after = TokenBudget.estimate_tokens([{"content": summary_text}] + recent_messages)
    # Re-inject accurate tokens_after count into final header
    summary_text = summary_text.replace("→ 0 tokens", f"→ {tokens_after} tokens")

    # Store summary in CogniCore memory
    entry = MemoryEntry(
        text=summary_text,
        category="conversation_summary",
        memory_type="semantic",
        creation_reason="cognicore_compress_context"
    )
    stored_id = backend.store(entry)

    # Report the real ratio. Very short inputs can come out larger than they went
    # in (the section headers cost more than they save); say so instead of "1x".
    ratio_val = round(tokens_before / max(1, tokens_after), 1)

    result = {
        "summary": summary_text,
        "messages_compressed": messages_compressed,
        "tokens_before": tokens_before,
        "tokens_after": tokens_after,
        "compression_ratio": f"{ratio_val:g}x",
        "expanded": tokens_after > tokens_before,
        "redactions": redactions,
        "stored_memory_id": stored_id
    }
    return json.dumps(result, indent=2)



DEFAULT_RESUME_TOKENS = 1500
# Below this the header, provenance and "more" pointer leave no room for the goal.
MIN_RESUME_TOKENS = {"text": 120, "json": 200}
# Most open tasks a budgeted brief shows, so decisions still fit after them; the
# rest are counted in the "more" pointer and fetched with section="open_tasks".
BRIEF_TASK_LIMIT = 10
# "Done" comes before the open tasks, so a long list must not use up their space.
BRIEF_DONE_LIMIT = 6


def _summary_text(session_name: str, timestamp: float, handoff: Dict[str, Any], facts_stored: int) -> str:
    lines = [f"Session '{session_name}' ({datetime.fromtimestamp(timestamp).strftime('%d %b %Y')}):"]
    if handoff["goal"]:
        lines.append(f"- Goal: {handoff['goal']}")
    for d in [d for d in handoff["decisions"] if d["status"] == "made"][:3]:
        lines.append(f"- Decided: {d['what']}")
    for t in [t for t in handoff["open_tasks"] if t["status"] == "open"][:3]:
        lines.append(f"- Action: {t['task']}")
    if len(lines) == 1:
        lines.append(f"- Recorded {facts_stored} facts across conversation.")
    return "\n".join(lines)


def _memory_rows(handoff: Dict[str, Any]) -> List[Tuple[str, str, str]]:
    """Searchable rows for a handoff: (text, category, creation_reason), each statement once."""
    rows: List[Tuple[str, str, str]] = []
    if handoff["goal"]:
        rows.append((handoff["goal"], "goals", "session_goal"))
    if handoff["current_state"]:
        rows.append((handoff["current_state"], auto_categorize(handoff["current_state"])[0], "session_state"))
    for d in handoff["decisions"]:
        text = f"Rejected: {d['what']}" if d["status"] == "rejected" else d["what"]
        if d.get("why"):
            text += f" (why: {d['why']})"
        rows.append((text, "decisions", "session_decision"))
    for t in handoff["open_tasks"]:
        rows.append((t["task"], "action_items", "session_action"))
    for c in handoff.get("completed") or []:
        if isinstance(c, str) and c.strip():
            rows.append((c, "completed", "session_completed"))
    for fact in handoff["key_facts"]:
        if isinstance(fact, str):
            for atom in decompose(fact):
                rows.append((atom, auto_categorize(atom)[0], "session_fact"))
    for c in handoff["code"]:
        if not isinstance(c, dict) or not c.get("code"):
            continue
        head = f"{c['context']}\n" if c.get("context") else ""
        rows.append((f"{head}```{c.get('lang', '')}\n{c['code']}\n```", "code_snippets", "session_code"))

    seen, unique = set(), []
    for text, cat, reason in rows:
        key = _normalize_sentence(text)
        if key and key not in seen:
            seen.add(key)
            unique.append((text, cat, reason))
    return unique


def _existing_ids_by_text(conn, texts: List[str]) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for i in range(0, len(texts), 500):
        chunk = texts[i:i + 500]
        placeholders = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"SELECT entry_id, text FROM memory_entries WHERE text IN ({placeholders})", chunk  # nosec B608 - placeholders only
        ).fetchall():
            found.setdefault(row["text"], str(row["entry_id"]))
    return found


def _normalized(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(path))).rstrip("\\/")


@functools.lru_cache(maxsize=256)
def _project_key_cached(path: str) -> str:
    from cognicore.repo import project_folder

    return _normalized(str(project_folder(path)))


def project_key(path: str) -> str:
    """The key that names a project: one per repository, whatever folder inside it the agent is in.

    It is the repository's top-level folder (every linked worktree maps to the
    main checkout), else the folder itself when it isn't in a repository. A
    repository at the home folder doesn't count. Normalized, so the same folder
    always gives the same key.
    """
    if not path:
        return ""
    try:
        return _project_key_cached(str(path))
    except (OSError, RuntimeError, ValueError):
        return _normalized(str(path))


_KEYED_COLUMNS = {("sessions", "project"), ("lessons", "scope")}


def migrate_project_keys(conn, table: str = "sessions", column: str = "project") -> int:
    """Re-key rows saved under a subfolder or worktree path to their project's key.

    Runs once per database and table (a marker row records it). Only the key
    column changes; no row is removed. Paths that don't exist on this machine
    (synced from another device) are kept verbatim. Returns the rows re-keyed.
    """
    if (table, column) not in _KEYED_COLUMNS:
        raise ValueError(f"not a project-keyed column: {table}.{column}")
    marker = f"project_keys_v2:{table}"
    conn.execute("CREATE TABLE IF NOT EXISTS cognicore_meta (key TEXT PRIMARY KEY, value TEXT)")
    if conn.execute("SELECT 1 FROM cognicore_meta WHERE key = ?", (marker,)).fetchone():
        return 0
    moved = 0
    # table and column come from the fixed _KEYED_COLUMNS set above, never from input
    for (old,) in conn.execute(
            f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL AND {column} != ''"  # nosec B608
    ).fetchall():
        if old == "global" or not os.path.isdir(old):
            continue  # another machine's path (synced) or a deleted folder: keep it verbatim
        new = project_key(old)
        if new and new != old:
            moved += conn.execute(f"UPDATE {table} SET {column} = ? WHERE {column} = ?",  # nosec B608
                                  (new, old)).rowcount
    conn.execute("INSERT OR REPLACE INTO cognicore_meta (key, value) VALUES (?, ?)",
                 (marker, str(int(time.time()))))
    return moved


def save_session(
    backend: Any,
    conversation: Optional[List[Dict[str, Any]]] = None,
    session_name: Optional[str] = None,
    agent: str = "",
    client: str = "",
    goal: str = "",
    current_state: str = "",
    environment: Any = None,
    supplied_handoff: Any = None,
    session_key: str = "",
    project: str = "",
    compact: bool = False,
    compression: Optional[Dict[str, Any]] = None,
    project_context: Optional[Dict[str, Any]] = None,
    goal_source: str = "",
) -> str:
    """
    TOOL 2: cognicore_save_session
    Save a conversation as a versioned handoff (``cognicore.handoff/v1``) plus
    searchable memory rows, so another agent can resume the work.

    ``supplied_handoff`` lets the agent write the handoff itself (goal,
    completed, decisions, open_tasks, key_facts, files) instead of, or on top of,
    sending the conversation. That is the token-efficient path: its cost
    does not grow with the conversation.

    Secrets are redacted, chatter is dropped, each statement is stored once
    (statements already in memory are linked, not copied), and saving the
    same content again returns the existing session.
    """
    if not conversation or not isinstance(conversation, list):
        conversation = []
    hashed = list(conversation)
    if supplied_handoff:
        canonical = supplied_handoff
        if isinstance(canonical, str):
            try:
                canonical = json.loads(canonical)  # same content as a dict or a JSON string hashes the same
            except json.JSONDecodeError:
                pass
        hashed.append({"role": "handoff", "content": json.dumps(canonical, sort_keys=True, default=str)})
    conv_hash = conversation_hash(hashed)

    if hashed:
        with backend._get_conn() as conn:
            existing = conn.execute(
                "SELECT s.session_id, m.text FROM sessions s LEFT JOIN memory_entries m "
                "ON m.entry_id = s.summary_memory_id WHERE s.conversation_hash = ? LIMIT 1",
                (conv_hash,),
            ).fetchone()
        if existing:
            return _compact_json({
                "session_id": existing["session_id"],
                "memories_stored": 0,
                "decisions_saved": 0,
                "action_items_saved": 0,
                "code_snippets_saved": 0,
                "summary": "Already saved; returning the existing session.",
                "deduplicated": True,
            })

    timestamp = time.time()
    dt_str = datetime.fromtimestamp(timestamp).strftime("%Y%m%d_%H%M%S")
    project = project_key(project) if project else ""
    previous = None
    if session_key:
        # Automatic capture saves the same conversation again as it grows: update one session.
        with backend._get_conn() as conn:
            previous = conn.execute(
                "SELECT session_id, name, summary_memory_id FROM sessions WHERE external_id = ?", (session_key,)
            ).fetchone()
    # The random suffix keeps two agents saving in the same second from
    # overwriting each other's session row.
    session_id = previous["session_id"] if previous else f"sess_{dt_str}_{uuid.uuid4().hex[:8]}"
    if previous and not session_name:
        session_name = previous["name"]
    started_at = ""
    if previous:
        with backend._get_conn() as conn:
            prev_doc = conn.execute("SELECT handoff_json FROM sessions WHERE session_id = ?",
                                    (previous["session_id"],)).fetchone()
        try:
            started_at = json.loads(prev_doc["handoff_json"] or "{}").get("provenance", {}).get("created_at", "")
        except (TypeError, ValueError, AttributeError):
            started_at = ""

    if not session_name:
        date_pretty = datetime.fromtimestamp(timestamp).strftime("%b %d, %Y")
        session_name = f"Session {date_pretty}"

    overflow: List[str] = []  # statements the handoff's caps left out: stored, searchable, not briefed
    try:
        handoff = build_handoff(
            conversation, session_id, session_name, timestamp,
            agent=agent, client=client, goal=goal, current_state=current_state, environment=environment,
            supplied=supplied_handoff, project=project, compact=compact, compression=compression,
            overflow=overflow,
        )
    except HandoffInputError as e:
        return _compact_json({"error": str(e)})
    prov = handoff["provenance"]
    if started_at:
        first, _ = session_dates({"session_id": session_id, "created_at": started_at})
        prov["updated_at"] = prov["created_at"]
        prov["created_at"] = started_at if started_at.startswith(first) else first + "T00:00:00Z"
    else:
        prov["updated_at"] = prov["created_at"]
    if goal_source:
        prov["goal_source"] = goal_source  # "carried": not stated in this session, so never carried again
    if project_context:
        handoff["project_context"] = project_context  # travels with sync, so hosted briefs have it too
    new_rows, existing_ids = _store_session(
        backend, handoff, session_id, session_name, timestamp, previous,
        message_count=len(conversation), tokens=TokenBudget.estimate_tokens(conversation),
        conv_hash=conv_hash if hashed else None, agent=agent, client=client,
        external_id=session_key, project=project, detail=overflow,
    )

    def _count(category: str) -> int:
        return sum(1 for _, cat, _ in new_rows if cat == category)

    # The agent already knows what it saved, so the reply is ids and counts only.
    n_tasks = sum(1 for t in handoff["open_tasks"] if t["status"] == "open")
    res = {
        "session_id": session_id,
        "memories_stored": len(new_rows),
        "decisions_saved": _count("decisions"),
        "action_items_saved": _count("action_items"),
        "code_snippets_saved": _count("code_snippets"),
        "summary": f"Saved '{session_name}': {len(handoff['decisions'])} decisions, {n_tasks} open tasks, "
                   f"{len(handoff['key_facts'])} facts.",
        "schema": SCHEMA_VERSION,
        "already_in_memory": len(existing_ids),
        "redactions": handoff["redactions"],
        "deduplicated": False,
    }
    return _compact_json(res)


def _store_session(backend: Any, handoff: Dict[str, Any], session_id: str, session_name: str,
                   timestamp: float, previous: Any, message_count: int, tokens: int,
                   conv_hash: Optional[str], agent: str, client: str, external_id: str,
                   project: str, detail: Optional[List[str]] = None) -> Tuple[List[Tuple[str, str, str]], Dict[str, str]]:
    """Write a handoff's searchable rows, its summary and its session row (insert or update).

    Returns ``(new_rows, existing_ids)``: rows stored now, and statements already
    in memory that were linked instead of copied.
    """
    rows = _memory_rows(handoff)
    # Long sessions: what the handoff's caps left out stays searchable with
    # cognicore_recall. It is not in handoff_json, so briefs and sync stay small.
    seen = {_normalize_sentence(text) for text, _, _ in rows}
    for statement in detail or []:
        for atom in decompose(statement):
            key = _normalize_sentence(atom)
            if key and key not in seen:
                seen.add(key)
                rows.append((atom, auto_categorize(atom)[0], "session_detail"))
    with backend._get_conn() as conn:
        existing_ids = _existing_ids_by_text(conn, [text for text, _, _ in rows])
    new_rows = [r for r in rows if r[0] not in existing_ids]
    entries = [
        MemoryEntry(
            text=text,
            category=cat,
            session_id=session_id,
            timestamp=timestamp,
            creation_reason=reason,
            source_agent=agent or "",
        )
        for text, cat, reason in new_rows
    ]
    summary_text = _summary_text(session_name, timestamp, handoff, len(new_rows))
    entries.append(MemoryEntry(
        text=summary_text,
        category="session_summary",
        session_id=session_id,
        timestamp=timestamp,
        creation_reason="session_summary",
        source_agent=agent or "",
    ))
    if hasattr(backend, "store_many"):
        new_ids = backend.store_many(entries)
    else:
        new_ids = [backend.store(e) for e in entries]
    summary_id = new_ids[-1]
    linked_ids = list(new_ids) + list(existing_ids.values())

    handoff_json = json.dumps(handoff, ensure_ascii=False)
    with backend._get_conn() as conn:
        values = (session_name, timestamp, message_count, tokens,
                  summary_id, handoff_json, conv_hash, agent or "", client or "",
                  external_id or None, project or None)
        if previous:
            conn.execute("""
                UPDATE sessions SET name = ?, timestamp = ?, message_count = ?, total_tokens_estimated = ?,
                    summary_memory_id = ?, handoff_json = ?, conversation_hash = ?, agent = ?, client = ?,
                    external_id = ?, project = COALESCE(NULLIF(project, ''), ?)
                WHERE session_id = ?
            """, values + (session_id,))
            # The rebuilt summary replaces the previous one.
            old_summary = previous["summary_memory_id"]
            if old_summary and str(old_summary) != str(summary_id):
                conn.execute("DELETE FROM memory_entries WHERE entry_id = ?", (old_summary,))
                conn.execute("DELETE FROM session_memories WHERE memory_id = ?", (old_summary,))
        else:
            conn.execute("""
                INSERT INTO sessions (
                    name, timestamp, message_count, total_tokens_estimated, summary_memory_id,
                    handoff_json, conversation_hash, agent, client, external_id, project, session_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, values + (session_id,))
        conn.executemany(
            "INSERT OR IGNORE INTO session_memories (session_id, memory_id) VALUES (?, ?)",
            [(session_id, int(mid)) for mid in linked_ids if str(mid).isdigit()],
        )
    return new_rows, existing_ids


def _redact_strings(value: Any) -> Tuple[Any, int]:
    """Redact secrets in every string of a JSON-like value. Returns (value, redactions)."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        out, total = [], 0
        for item in value:
            item, n = _redact_strings(item)
            out.append(item)
            total += n
        return out, total
    if isinstance(value, dict):
        out_d, total = {}, 0
        for key, item in value.items():
            item, n = _redact_strings(item)
            out_d[key] = item
            total += n
        return out_d, total
    return value, 0


def import_handoff(backend: Any, doc: Any, external_id: str, revision: Optional[float] = None) -> Dict[str, Any]:
    """Store a complete handoff made elsewhere (another machine, or the hosted server), as is.

    Used by sync. ``external_id`` identifies the session across stores and
    ``revision`` is when it was last saved. An older or equal revision than the
    one already stored changes nothing, so pushes and pulls can repeat or
    arrive out of order. The handoff's ``provenance.project`` is kept verbatim.
    Returns ``{"session_id", "status"}`` with status created, updated or
    unchanged, or ``{"error"}``.
    """
    if isinstance(doc, str):
        try:
            doc = json.loads(doc)
        except json.JSONDecodeError:
            return {"error": "handoff is not valid JSON"}
    errors = validate_handoff(doc)
    if errors:
        return {"error": "; ".join(errors)}
    if not external_id or not isinstance(external_id, str) or len(external_id) > 200:
        return {"error": "external_id is required (at most 200 characters)"}
    revision = float(revision if revision is not None else time.time())
    doc, redactions = _redact_strings(doc)  # never trust the sender to have redacted
    doc["redactions"] = int(doc.get("redactions") or 0) + redactions

    with backend._get_conn() as conn:
        previous = conn.execute(
            "SELECT session_id, name, summary_memory_id, timestamp FROM sessions WHERE external_id = ?",
            (external_id,),
        ).fetchone()
    if previous and previous["timestamp"] >= revision:
        return {"session_id": previous["session_id"], "status": "unchanged"}

    prov = doc["provenance"]
    session_id = previous["session_id"] if previous else ""
    sent_id = str(prov.get("session_id") or "")
    if not session_id and re.fullmatch(r"sess_[0-9]{8}_[0-9]{6}_[0-9a-f]{8}", sent_id):
        with backend._get_conn() as conn:
            taken = conn.execute("SELECT 1 FROM sessions WHERE session_id = ?", (sent_id,)).fetchone()
        session_id = "" if taken else sent_id
    elif previous and session_id != sent_id and re.fullmatch(r"sess_[0-9]{8}_[0-9]{6}_[0-9a-f]{8}", sent_id):
        # Stored under an id this store made up before ids were kept: take the sender's id.
        with backend._get_conn() as conn:
            if not conn.execute("SELECT 1 FROM sessions WHERE session_id = ?", (sent_id,)).fetchone():
                for table in ("sessions", "memory_entries", "session_memories"):  # fixed names, not user input
                    conn.execute(f"UPDATE {table} SET session_id = ? WHERE session_id = ?",  # nosec B608
                                 (sent_id, session_id))
                session_id = sent_id
    session_id = session_id or \
        f"sess_{datetime.fromtimestamp(revision).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    prov["session_id"] = session_id
    session_name = str(prov.get("session_name") or (previous["name"] if previous else "") or
                       f"Session {datetime.fromtimestamp(revision).strftime('%b %d, %Y')}")
    _store_session(
        backend, doc, session_id, session_name, revision, previous,
        message_count=int(prov.get("message_count") or 0), tokens=0, conv_hash=None,
        agent=str(prov.get("agent") or ""), client=str(prov.get("client") or ""),
        external_id=external_id, project=str(prov.get("project") or ""),
    )
    return {"session_id": session_id, "status": "updated" if previous else "created"}


def _compact_json(obj: Dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


_STOPWORDS = {
    "the", "and", "for", "with", "what", "how", "was", "are", "our", "this", "that", "from", "about",
    "work", "working", "continue", "resume", "session", "where", "were", "left", "off",
}


# "What did we do recently?", "the latest PR": the newest work matters more than the best text match.
_RECENT = re.compile(r"\b(?:latest|recent|recently|last|newest|just now|today|yesterday|so far)\b", re.I)
RECENT_WINDOW = 5


def _rank_sessions(query: Optional[str], docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Best match first. For a question about recent work, the newest matching session
    among the latest few wins; with no match there, the newest session."""
    if not query or not query.strip():
        return docs
    if _RECENT.search(query):
        window = docs[:RECENT_WINDOW]
        matching = [d for d in window if _query_score(query, d) > 0]
        first = matching[0] if matching else docs[0]
        return [first] + [d for d in docs if d is not first]
    return sorted(docs, key=lambda d: -_query_score(query, d))  # stable: ties keep newest first


def _done_text(docs: List[Dict[str, Any]]) -> str:
    """Everything the given sessions report as finished, lowercased for matching."""
    parts: List[str] = []
    for d in docs:
        parts += list(d.get("completed") or [])
        parts.append(d.get("current_state") or "")
        parts += [t["task"] for t in d.get("open_tasks") or [] if t.get("status") == "done"]
    return " ".join(parts).lower()


def _finished_later(task: str, done_text: str) -> bool:
    """A newer session reports this task's work as done: every exact value the task names
    (file, path, branch, id, version) appears in that session's finished work."""
    values = [v["value"].lower() for v in extract_exact_values(task)]
    return bool(values) and bool(done_text) and all(v in done_text for v in values)


def _query_score(query: str, doc: Dict[str, Any]) -> int:
    text = handoff_text_for_matching(doc)
    goal = (doc.get("goal") or "").lower()
    terms = {t for t in re.findall(r"[a-z0-9][a-z0-9_.\-/]*", query.lower())
             if t not in _STOPWORDS and (len(t) >= 3 or t.isdigit())}
    return sum((2 if t in goal else 1) for t in terms if t in text)


def _load_handoff(backend: Any, row: Any) -> Dict[str, Any]:
    raw = row["handoff_json"] if "handoff_json" in row.keys() else None
    if raw:
        try:
            doc = json.loads(raw)
            if not validate_handoff(doc):
                return doc
            logger.warning("Invalid handoff for %s; rebuilding from memory rows", row["session_id"])
        except json.JSONDecodeError:
            logger.warning("Unreadable handoff for %s; rebuilding from memory rows", row["session_id"])
    with backend._get_conn() as conn:
        mem_rows = conn.execute(
            "SELECT text, category FROM memory_entries WHERE session_id = ? ORDER BY entry_id",
            (row["session_id"],),
        ).fetchall()
    return handoff_from_legacy([dict(r) for r in mem_rows], row["session_id"], row["name"], row["timestamp"] or 0.0)


def _relevant_experiences(backend: Any, query: str, environment: Any, top_k: int = 3) -> List[Dict[str, Any]]:
    """Verified experiences relevant to the resumed work (empty if none or unavailable)."""
    if not query:
        return []
    try:
        from cognicore.experience.manager import ExperienceManager
        from cognicore.experience.schema import EnvironmentContext
        env = normalize_environment(environment)
        result = ExperienceManager(backend).retrieve(
            query=query,
            current_env=EnvironmentContext.from_dict(env) if env else None,
            include_failures=False,
            require_verified=True,
            top_k=top_k,
        )
    except Exception as e:  # experiences are optional context for a resume
        logger.debug("Experience lookup skipped: %s", e)
        return []
    return [
        {"experience_id": e.experience_id, "task": e.task, "solution": e.solution,
         "status": str(getattr(e.verification_status, "value", e.verification_status))}
        for e in result.experiences
    ]


def _render(fmt: str, included: Dict[str, Any], omitted: Dict[str, int], provenance: Dict[str, Any],
            environment: Dict[str, Any], max_tokens_applied: Optional[int] = None,
            preface: Sequence[str] = (), fetch_with: str = "") -> str:
    more = ""
    if omitted:
        counts = ", ".join(f"{n} {s}" for s, n in omitted.items())
        fetch = (fetch_with or "cognicore_resume_session(session_id='{session_id}', section=<name>)")
        more = f"More available ({counts}): {fetch.replace('{session_id}', str(provenance.get('session_id')))}"
    if fmt == "json":
        doc = {"schema": SCHEMA_VERSION, "provenance": provenance,
               **({"project_context": list(preface)} if preface else {}), **included}
        if max_tokens_applied:
            doc["max_tokens_applied"] = max_tokens_applied
        if environment:
            doc["environment"] = environment
        if omitted:
            doc["omitted"] = omitted
            doc["more"] = more
        body = json.dumps(doc, ensure_ascii=False)
        return json.dumps({**doc, "tokens": TokenBudget.estimate_tokens(body)}, ensure_ascii=False)
    brief = render_text(included, provenance, more, preface)
    return f"{brief}\n\n=== END CONTEXT | {TokenBudget.estimate_tokens(brief)} tokens ==="


def _drop_last_item(included: Dict[str, Any], omitted: Dict[str, int]) -> bool:
    """Remove the lowest-priority included item. Returns False when nothing is left to drop."""
    for section in reversed(SECTION_PRIORITY):
        value = included.get(section)
        if not value:
            continue
        if isinstance(value, list) and len(value) > 1:
            value.pop()
        else:
            del included[section]
        omitted[section] = omitted.get(section, 0) + 1
        return True
    return False


def _content_key(doc: Dict[str, Any]) -> Tuple[str, ...]:
    return (_normalize_sentence(doc.get("goal") or ""), _normalize_sentence(doc.get("current_state") or ""),
            *sorted(_normalize_sentence(f) for f in (doc.get("key_facts") or [])[:10] if isinstance(f, str)))


def _without_duplicates(docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One session per content: a session copied under a second id (an old sync, a re-import) is listed once."""
    seen, out = set(), []
    for d in docs:
        key = _content_key(d)
        if any(key[:2]) and key in seen:
            continue
        seen.add(key)
        out.append(d)
    return out


def _carried_goal(doc: Dict[str, Any], by_time: List[Dict[str, Any]]) -> bool:
    """The goal is an older session's goal carried forward: that session started 2+ days earlier."""
    goal = _normalize_sentence(doc.get("goal") or "")
    if not goal:
        return False
    first = session_dates(doc.get("provenance") or {})[0]
    for other in by_time:
        if other is doc or _normalize_sentence(other.get("goal") or "") != goal:
            continue
        other_first = session_dates(other.get("provenance") or {})[0]
        try:
            if other_first and first and (datetime.fromisoformat(first) - datetime.fromisoformat(other_first)).days >= 2:
                return True
        except ValueError:
            continue
    return False


def _session_line(doc: Dict[str, Any]) -> str:
    prov = doc.get("provenance") or {}
    started, updated = session_dates(prov)
    when = started + (f", updated {updated}" if updated and updated != started else "")
    by = f", by {prov['agent']}" if prov.get("agent") else ""
    what = doc.get("current_state") or doc.get("goal") or ""
    return f"- {display_name(prov, doc.get('files'))} ({prov.get('session_id')}, {when}{by}): {what[:140]}"


def _no_sessions_on(day: Any, by_time: List[Dict[str, Any]]) -> str:
    """Answer for a day with no saved sessions: say so, and list the nearest ones by date."""
    def distance(d: Dict[str, Any]) -> int:
        first, last = session_dates(d.get("provenance") or {})
        try:
            return min(abs((datetime.fromisoformat(x).date() - day).days) for x in (first, last) if x)
        except ValueError:
            return 10 ** 6
    nearest = sorted(by_time, key=distance)[:3]
    lines = ["=== COGNICORE CONTEXT RESUME ===", f"No sessions were saved on {day.isoformat()}."]
    if nearest:
        lines.append("Nearest sessions:")
        lines += [_session_line(d) for d in nearest]
    brief = "\n".join(lines)
    return f"{brief}\n\n=== END CONTEXT | {TokenBudget.estimate_tokens(brief)} tokens ==="


def resume_session(
    backend: Any,
    query: Optional[str] = None,
    last_n_sessions: int = 3,
    include_action_items: bool = True,
    max_tokens: Optional[int] = None,
    format: str = "text",
    session_id: Optional[str] = None,
    section: Optional[str] = None,
    environment: Any = None,
    project: Optional[str] = None,
    curated: Optional[Dict[str, Any]] = None,
    fetch_with: str = "",
) -> str:
    """
    TOOL 3: cognicore_resume_session
    Reconstruct context from past sessions at the start of a new conversation.

    The best-matching session (by ``query``, else the latest) is returned in
    priority order — goal, current state, environment warnings, open tasks,
    decisions, key facts, files, exact values, experiences, code, other
    sessions — until ``max_tokens`` is used. Whatever did not fit is listed
    so it can be fetched with ``session_id`` + ``section``.

    ``curated`` is the project context (:mod:`cognicore.project_context`). It
    comes first, within its own share of the budget, and its goal replaces the
    session's guessed one; session decisions it already states are not repeated.

    ``fetch_with`` is the call that fetches what did not fit, with ``{session_id}`` in it, for a
    *backend* that is not the reader's own memory (a team's).
    """
    fmt = "json" if str(format).lower() == "json" else "text"
    if section and section not in SECTIONS and section != "all":
        return f"Error: section must be one of: all, {', '.join(SECTIONS)}."

    with backend._get_conn() as conn:
        if session_id:
            rows = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchall()
            if not rows:  # an id another store gave the same session (synced before ids were kept)
                rows = conn.execute("SELECT * FROM sessions WHERE handoff_json LIKE ? ORDER BY timestamp DESC "
                                    "LIMIT 1", (f'%"session_id": "{session_id}"%',)).fetchall()
        else:
            limit = 200 if query and query.strip() else max(1, last_n_sessions)
            if project:  # only this project's sessions
                rows = conn.execute("SELECT * FROM sessions WHERE project = ? ORDER BY timestamp DESC LIMIT ?",
                                    (project_key(project), limit)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM sessions ORDER BY timestamp DESC LIMIT ?", (limit,)).fetchall()
    if not rows:
        if session_id:
            return f"Error: no saved session with id {session_id!r}."
        return _resume_without_sessions(backend, query, include_action_items)

    by_time = _without_duplicates([_load_handoff(backend, row) for row in rows])  # newest first
    notices: List[str] = []
    pool = by_time
    day = None if session_id else bf.date_in_query(query)
    agent = "" if session_id else bf.agent_in_query(query)
    if day:
        pool = [d for d in by_time if bf.on_day(d, day)]
        if not pool:
            return _no_sessions_on(day, by_time)
        notices.append(f"Sessions on {day.isoformat()}: {len(pool)}")
        notices += [_session_line(d) for d in pool]
    if agent:
        mine = [d for d in pool if bf.by_agent(d, agent)]
        if mine:
            pool = mine
            notices.append(f"Sessions saved by {agent}: {len(mine)}")
        else:
            notices.append(f"No sessions saved by {agent}" + (f" on {day.isoformat()}" if day else "") +
                           "; showing the best match from other agents.")
    docs = pool if session_id else _rank_sessions(query, pool)
    docs = docs[:max(1, last_n_sessions, len(pool) if day else 0)]
    primary, others = docs[0], docs[1:]
    env_saved = primary.get("environment") or {}

    def still_open(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Open tasks of *doc*, minus those it or a newer session reports as finished."""
        newer = by_time[:next((i for i, d in enumerate(by_time) if d is doc), 0)]
        done = _done_text(newer)
        reported = [c for d in newer + [doc] for c in d.get("completed") or []]
        return [t for t in doc.get("open_tasks", [])
                if t.get("status") == "open"
                and (t.get("planned") or not (is_misread_task(t["task"]) or is_fragment(t["task"])))
                and not _finished_later(t["task"], done) and not bf.done_by(t["task"], reported)]

    goal = primary.get("goal", "")
    if goal and _carried_goal(primary, by_time):
        goal = ""  # a goal carried forward from older work describes that work, not this session's
    sections: Dict[str, Any] = {
        "goal": goal,
        "current_state": bf.consistent_state(primary.get("current_state", ""), primary.get("completed") or []),
        "completed": list(reversed(primary.get("completed", []))),  # most recent first
        "environment_warnings": environment_warnings(env_saved, environment),
        "open_tasks": still_open(primary) if include_action_items else [],
        "decisions": [d for d in reversed(primary.get("decisions", [])) if bf.real_decision(d)],  # newest first
        "key_facts": [f for f in primary.get("key_facts", []) if bf.real_fact(f)],
        "files": primary.get("files", []),
        "experiences": _relevant_experiences(backend, (query or "").strip() or primary.get("goal", ""), environment),
        "code": [c for c in primary.get("code", []) if bf.real_code(c)],
        "other_sessions": [
            {
                "session_id": d["provenance"]["session_id"],
                "session_name": display_name(d["provenance"], d.get("files")),
                "created_at": d["provenance"].get("created_at", ""),
                "updated_at": d["provenance"].get("updated_at", ""),
                "agent": d["provenance"].get("agent", ""),
                "goal": "" if _carried_goal(d, by_time) else d.get("goal", ""),
                "current_state": bf.consistent_state(d.get("current_state", ""), d.get("completed") or []),
                "completed": (d.get("completed") or [])[-5:],
                "open_tasks": [t["task"] for t in still_open(d)][:3],
                "decisions": [x["what"] for x in d.get("decisions", [])
                              if x.get("status") == "made" and bf.real_decision(x)][-3:],
                "key_facts": [f for f in d.get("key_facts", []) if bf.real_fact(f)][:5],
            }
            for d in others
        ],
    }
    provenance = {**primary["provenance"], "session_name": display_name(primary["provenance"], primary.get("files"))}
    if curated is None and not section:
        curated = primary.get("project_context")  # synced with the session from the machine that has context.md

    preface: List[str] = list(notices)
    if curated and not section:
        from cognicore.project_context import brief_lines

        preface += brief_lines(curated)
        if preface and curated.get("goal"):
            sections["goal"] = ""  # the curated goal is in the preface
        stated = {str(d.get("what", "")).strip().lower() for d in curated.get("decisions") or []}
        sections["decisions"] = [d for d in sections["decisions"]
                                 if str(d.get("what", "")).strip().lower() not in stated]

    if section:
        # On-demand retrieval of what a budgeted resume left out.
        if section in ("provenance", "environment"):
            return json.dumps(provenance if section == "provenance" else env_saved, indent=2)
        sections["exact_values"] = primary.get("exact_values", [])
        if section != "all":
            sections = {section: sections.get(section)}
        budget = max_tokens if max_tokens and max_tokens > 0 else None
    else:
        budget = max_tokens if max_tokens and max_tokens > 0 else DEFAULT_RESUME_TOKENS
    if budget is not None:
        budget = max(budget, MIN_RESUME_TOKENS[fmt])

    def render(inc: Dict[str, Any], om: Dict[str, int]) -> str:
        return _render(fmt, inc, om, provenance, env_saved if fmt == "json" else {},
                       max_tokens_applied=budget if max_tokens and budget != max_tokens else None,
                       preface=preface, fetch_with=fetch_with)

    cost = json_cost if fmt == "json" else text_cost
    fixed = TokenBudget.estimate_tokens(render({}, {})) + 30
    limits = None if section else {"open_tasks": BRIEF_TASK_LIMIT, "completed": BRIEF_DONE_LIMIT}

    included, omitted = select_for_budget(sections, budget, cost, fixed, limits)
    if not section:
        # List files (text brief) and exact values only when the selected text does not
        # already mention them: cheap insurance without repeating what is on screen.
        visible = json.dumps({k: v for k, v in included.items() if k not in ("files", "exact_values")},
                             ensure_ascii=False).lower()
        if fmt == "text":
            sections["files"] = [f for f in primary.get("files", []) if f.lower() not in visible]
            sections["code"] = [{**c, "context": ""} if c.get("context") and c["context"].lower() in visible else c
                                for c in primary.get("code", [])]
        shown = visible + " " + " ".join(sections["files"] or []).lower()
        sections["exact_values"] = [v for v in primary.get("exact_values", []) if v["value"].lower() not in shown]
        included, omitted = select_for_budget(sections, budget, cost, fixed, limits)

    out = render(included, omitted)
    while budget is not None and TokenBudget.estimate_tokens(out) > budget and _drop_last_item(included, omitted):
        out = render(included, omitted)
    return out


_TOPIC_FILLER = _STOPWORDS | {"my", "our", "the", "a", "an", "of", "on", "in", "to", "is", "it", "we", "i", "sessions", "handoff", "one"}


def topic_words(topic: str) -> list[str]:
    """The words of *topic* that say which session is meant; empty for "my latest session"."""
    words = [w.strip(".,;:!?\"'()[]`") for w in _RECENT.sub(" ", topic or "").lower().split()]
    return [w for w in words if w and w not in _TOPIC_FILLER]


def recent_sessions(backend: Any, limit: int = 5) -> list[dict[str, Any]]:
    """The newest saved sessions: ``{"session_id", "saved", "goal"}``."""
    with contextlib.closing(backend._get_conn()) as conn:
        rows = conn.execute("SELECT * FROM sessions ORDER BY timestamp DESC LIMIT ?", (limit,)).fetchall()
    return [{"session_id": row["session_id"], "saved": float(row["timestamp"] or 0.0),
             "goal": session_goal(_load_handoff(backend, row))} for row in rows]


def session_goal(doc: dict[str, Any]) -> str:
    """One line saying what a session was about: its goal, else its state, else its name."""
    text = doc.get("goal") or doc.get("current_state") or (doc.get("provenance") or {}).get("session_name") or ""
    text = " ".join(redact_secrets(str(text))[0].split())
    return text if len(text) <= 140 else text[:139].rstrip() + "…"


def saved_handoff(backend: Any, topic: str = "", session_id: str = "") -> tuple[dict[str, Any], float] | None:
    """``(handoff, saved at)`` of the session with this id, or the one *topic* is about: every word of
    the topic has to be in it, and the best and then newest match wins. None when there is no such
    session: unlike :func:`resume_session`, this never falls back to another one."""
    with contextlib.closing(backend._get_conn()) as conn:
        if session_id:
            rows = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchall()
            if not rows:  # an id another store gave the same session (synced before ids were kept)
                rows = conn.execute("SELECT * FROM sessions WHERE handoff_json LIKE ? ORDER BY timestamp DESC LIMIT 1",
                                    (f'%"session_id": "{session_id}"%',)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM sessions ORDER BY timestamp DESC LIMIT 200").fetchall()
    found = [(_load_handoff(backend, row), float(row["timestamp"] or 0.0)) for row in rows]
    if session_id:
        return found[0] if found else None
    words = topic_words(topic)
    patterns = [re.compile(r"(?<!\w)" + re.escape(w[:-1] if len(w) > 3 and w.endswith("s") else w)) for w in words]
    matching = [f for f in found if patterns and all(p.search(handoff_text_for_matching(f[0])) for p in patterns)]
    return max(matching, key=lambda f: _query_score(topic, f[0]), default=None)  # ties keep newest first


def _resume_without_sessions(backend: Any, query: Optional[str], include_action_items: bool) -> str:
    """Pre-session behaviour: build a brief from loose memories when no session was ever saved."""
    lines = ["=== COGNICORE CONTEXT RESUME ===\n"]

    fact_results = backend.search(query if query and query.strip() else "", top_k=5)
    if fact_results:
        lines.append("Key facts:")
        for r in fact_results[:5]:
            lines.append(f"  - {r.entry.text}")
        lines.append("")

    if include_action_items:
        action_results = backend.search("", top_k=5, category="action_items")
        if action_results:
            lines.append("Pending action items:")
            for r in action_results[:5]:
                lines.append(f"  - {r.entry.text}")
            lines.append("")

    dec_results = backend.search("", top_k=3, category="decisions")
    if dec_results:
        lines.append("Recent decisions:")
        for r in dec_results[:3]:
            lines.append(f"  - {r.entry.text}")
        lines.append("")

    brief_text = "\n".join(lines).strip()
    token_count = TokenBudget.estimate_tokens(brief_text)

    return f"{brief_text}\n\n=== END CONTEXT | {token_count} tokens ==="


def handle_token_triggers(
    backend: Any,
    conversation: Optional[List[Dict[str, Any]]] = None,
    current_response: str = ""
) -> str:
    """
    Check TokenBudget thresholds on every tool call and apply triggers.
    """
    if not conversation or not isinstance(conversation, list):
        return current_response

    token_count = TokenBudget.estimate_recent_tokens(conversation, last_n=10)
    status = TokenBudget.check_threshold(token_count)

    if status == "save":
        save_session(backend, conversation)
        return "Session saved. Start fresh conversation and run cognicore_resume_session to continue."
    elif status == "compress":
        compressed_json = compress_context(backend, conversation)
        try:
            data = json.loads(compressed_json)
            summary_msg = f"\n\n[Auto-Compressed Context ({data.get('compression_ratio')})]:\n{data.get('summary')}"
            return current_response + summary_msg
        except Exception:
            return current_response + f"\n\n[Auto-Compressed Context]:\n{compressed_json}"
    elif status == "warn":
        warn_msg = "\n\n[WARNING] Context at 75% -- consider running cognicore_save_session soon"
        return current_response + warn_msg

    return current_response
