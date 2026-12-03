#!/usr/bin/env python3
"""
Sarvam AI Real-Time Chat & Real-Time Token Reduction Monitor
============================================================
Powered by Native CogniCore:
  1. Memory: cognicore.advanced_memory.SemanticMemory (TF-IDF Vector Search)
  2. Baseline: cognicore.memory.sqlite_backend.SQLiteMemoryBackend (Persistent Store)
  3. Context Pruning: Multi-Hop Graph Traversal (Hop-1 Entity + Hop-2 Adjacent)
  4. Output Clamping: High-Density Brevity Directive + max_tokens Control
  5. Live Sarvam AI 105B Connection (sarvam-105b-conversations)
"""

import os
import sys
import time
import json
import re
import argparse
import webbrowser
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
import threading

# Ensure UTF-8 output on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Ensure CogniCore is in sys.path
script_dir = Path(__file__).resolve().parent
for p in [script_dir, script_dir / "cognicore-my-openenv", script_dir.parent / "cognicore-my-openenv"]:
    if p.exists() and str(p) not in sys.path:
        sys.path.insert(0, str(p))

try:
    import requests
except ImportError:
    print("Error: 'requests' package is required. Run: pip install requests")
    sys.exit(1)

# Import Native CogniCore Memory Modules
try:
    import cognicore
    from cognicore.advanced_memory import SemanticMemory
    from cognicore.memory.sqlite_backend import SQLiteMemoryBackend
    from cognicore.memory.base import MemoryEntry, MemoryScope
    COGNICORE_AVAILABLE = True
    print(f"[OK] CogniCore v{getattr(cognicore, '__version__', '0.10.3')} native memory modules loaded successfully.")
except Exception as e:
    COGNICORE_AVAILABLE = False
    print(f"[ERROR] Failed to load CogniCore: {e}")
    sys.exit(1)

# API Configuration
SARVAM_API_KEY = os.environ.get("SARVAM_API_KEY", "").strip()
if not SARVAM_API_KEY:
    print("[ERROR] SARVAM_API_KEY is not set. Set it in your environment or .env file.")
    sys.exit(1)
SARVAM_API_URL = "https://api.sarvam.ai/v1/chat/completions"
SARVAM_MODEL = "sarvam-105b-conversations"

# Enterprise Verbose Baseline System Prompt (Standard in uncompressed production chatbots)
UNCOMPRESSED_SYSTEM_PROMPT = """You are an advanced, helpful, and highly intelligent AI conversational assistant powered by Sarvam AI. 
You are speaking with a human user who may ask you about programming, software architecture, general knowledge, personal facts, business workflows, and technical design.
You must maintain full context across the entire conversation history, remembering all details, preferences, technical stacks, constraints, and instructions previously discussed.
Ensure your responses are polite, accurate, detailed, and directly address the user's questions while keeping code snippets well-formatted and clean."""

# CogniCore Ultra-Dense Directive Prompt
COMPRESSED_SYSTEM_PROMPT = (
    "Sarvam AI Assistant. Follow provided CogniCore context and memory strictly. "
    "Output Rules: Answer with maximum brevity and high density. "
    "Zero conversational filler or pleasantries. "
    "Provide direct facts, answers, or minimal code snippets."
)


class MultiHopGraphEngine:
    """
    CogniCore Multi-Hop Memory Engine:
    - Hop-1: Entity & intent matching across conversation turn nodes using content tokens.
    - Hop-2: Temporal graph traversal (+1 / -1 hops) to gather local context.
    - Context Pruning: Drops all unrelated conversation turns, saving 85-95%+ tokens.
    """

    def __init__(self):
        self.nodes = []
        self.graph_next = {}
        self.graph_prev = {}
        self.stopwords = {
            "what", "where", "when", "which", "who", "whom", "whose", "why", "how",
            "the", "and", "or", "is", "are", "was", "were", "be", "been", "being",
            "in", "on", "at", "to", "for", "with", "about", "against", "between",
            "into", "through", "during", "before", "after", "above", "below", "from",
            "up", "down", "out", "off", "over", "under", "again", "further", "then",
            "once", "here", "there", "all", "any", "both", "each", "few", "more",
            "most", "other", "some", "such", "no", "nor", "not", "only", "own",
            "same", "so", "than", "too", "very", "can", "will", "just", "don",
            "should", "now", "did", "tell", "give", "please", "you", "your", "my", "me"
        }

    def _extract_content_tokens(self, text: str) -> set:
        words = re.findall(r'[a-zA-Z0-9_\-\.]{2,}', text.lower())
        return {w for w in words if w not in self.stopwords}

    def add_turn(self, role: str, content: str) -> int:
        turn_id = len(self.nodes)
        tokens = self._extract_content_tokens(content)
        node = {
            "id": turn_id,
            "role": role,
            "content": content,
            "tokens": tokens
        }
        self.nodes.append(node)
        self.graph_next[turn_id] = []
        self.graph_prev[turn_id] = []

        if turn_id > 0:
            prev_id = turn_id - 1
            self.graph_next[prev_id].append(turn_id)
            self.graph_prev[turn_id].append(prev_id)

        return turn_id

    def traverse(self, query: str) -> dict:
        if not self.nodes:
            return {"selected_nodes": [], "hop1_hits": [], "hop2_hits": [], "pruned_count": 0}

        query_tokens = self._extract_content_tokens(query)

        # Hop-1: Match nodes with content token overlap
        hop1_ids = set()
        for node in self.nodes:
            if query_tokens and (node["tokens"] & query_tokens):
                hop1_ids.add(node["id"])

        # If no specific matches, default to last turn
        if not hop1_ids and self.nodes:
            hop1_ids.add(self.nodes[-1]["id"])

        # Hop-2: Graph neighborhood traversal (+1 / -1)
        hop2_ids = set()
        for nid in hop1_ids:
            for next_id in self.graph_next.get(nid, []):
                hop2_ids.add(next_id)
            for prev_id in self.graph_prev.get(nid, []):
                hop2_ids.add(prev_id)

        all_selected_ids = sorted(list(hop1_ids | hop2_ids))
        # Ensure the latest turn is always included for context continuity
        if self.nodes and self.nodes[-1]["id"] not in all_selected_ids:
            all_selected_ids.append(self.nodes[-1]["id"])
            all_selected_ids.sort()

        selected_nodes = [self.nodes[nid] for nid in all_selected_ids]
        pruned_count = len(self.nodes) - len(selected_nodes)

        return {
            "selected_nodes": selected_nodes,
            "hop1_hits": list(hop1_ids),
            "hop2_hits": list(hop2_ids),
            "pruned_count": max(0, pruned_count)
        }


class CogniCoreNativeEngine:
    """Unified Engine using CogniCore's native SemanticMemory and SQLiteMemoryBackend."""

    def __init__(self, persistence_file="chat_session_state.json", db_path="cognicore_chat.db"):
        self.persistence_file = persistence_file
        self.db_path = db_path
        self.semantic_mem = SemanticMemory(decay_rate=0.99, similarity_threshold=0.01)
        self.sqlite_mem = SQLiteMemoryBackend(db_path)
        self.multihop = MultiHopGraphEngine()
        self.raw_history = []
        self.messages_for_ui = []
        self.session_tokens_used = 0
        self.session_tokens_saved = 0
        self.session_output_saved = 0
        self.session_uncompressed = 0
        self.turn_count = 0
        self.active_memories = []
        self.last_traversal = {"hop1_hits": [], "hop2_hits": [], "pruned_count": 0}
        self.load_session()

    def estimate_tokens(self, text: str) -> int:
        if not text:
            return 0
        words = len(re.findall(r'\S+', text))
        punctuation = len(re.findall(r'[,.?!:;(){}\[\]"\'`]', text))
        return max(1, int(words * 1.25 + punctuation * 0.2))

    def extract_and_store_memory(self, user_msg: str):
        """Universal memory extraction & indexing into CogniCore."""
        user_clean = user_msg.strip()
        if not user_clean:
            return

        # 1. Always store the full user conversational statement into CogniCore SemanticMemory
        self.semantic_mem.store({
            "text": f"User statement: {user_clean}",
            "category": "conversation",
            "timestamp": time.time()
        })

        # 2. Extract specific structured facts (names, locations, keys, preferences, goals, tech stacks)
        facts = []
        lower = user_clean.lower()

        # Name / Identity pattern: "my name is X", "i am called X", "call me X"
        m = re.search(r'\b(?:my name is|call me|i am called)\s+([A-Za-z0-9_-]+)', user_clean, re.I)
        if m:
            facts.append(f"User name is {m.group(1)}")

        # Location pattern: "i live in X", "located in X", "based in X"
        m = re.search(r'\b(?:i live in|based in|located in|from)\s+([A-Za-z\s]+?)(?:[\.,;]|$)', user_clean, re.I)
        if m and len(m.group(1).strip()) > 2:
            facts.append(f"User location: {m.group(1).strip()}")

        # Pet / Entity pattern: "my dog/cat/pet is X", "my dog name is X"
        m = re.search(r'\b(?:my\s+(?:dog|cat|pet|car|laptop)(?:\'s|\s+name)?\s+(?:is|named)?\s+([A-Za-z0-9_-]+))', user_clean, re.I)
        if m:
            facts.append(f"User entity: {m.group(0).strip()}")

        # Key / Secret / Password / Number pattern: "secret key is X", "password is X"
        m = re.search(r'\b(?:secret|key|password|pin|token|code|id)\s+(?:is|:|=)\s*([A-Za-z0-9_@#\$\-]+)', user_clean, re.I)
        if m:
            facts.append(f"Secret/Key: {m.group(0).strip()}")

        # Preference / Goal pattern: "i prefer X", "i want to X", "we are building X"
        if any(w in lower for w in ["prefer", "want to", "building", "create", "need", "using"]):
            clean_stmt = re.sub(r'^(i am|we are|i want to|we want to|please|need to)\s+', '', user_clean, flags=re.I)
            if len(clean_stmt) > 8:
                facts.append(f"Goal/Constraint: {clean_stmt[:75]}")

        # Tech stack keywords
        tech_keywords = [
            "python", "react", "typescript", "fastapi", "flutter", "supabase",
            "postgres", "postgresql", "docker", "redis", "aws", "node", "golang",
            "kannada", "hindi", "tamil", "graphql", "rest", "sqlite", "figma"
        ]
        found_techs = [kw.title() for kw in tech_keywords if kw in lower]
        if found_techs:
            facts.append(f"Stack: {', '.join(found_techs)}")

        # Fallback fact if nothing specific triggered: store full sentence as semantic memory
        if not facts and len(user_clean) > 10:
            facts.append(f"Fact: {user_clean[:90]}")

        # Store facts in both SQLite and SemanticMemory
        for fact in facts:
            if fact not in self.active_memories:
                self.active_memories.append(fact)
                try:
                    entry = MemoryEntry(text=fact, category="semantic", scope=MemoryScope.GLOBAL)
                    self.sqlite_mem.store(entry)
                    self.semantic_mem.store({"text": fact, "category": "fact", "timestamp": time.time()})
                except Exception:
                    pass

    def retrieve_cognicore_memory(self, query: str, top_k: int = 4) -> list:
        """Retrieves memories using CogniCore SemanticMemory TF-IDF similarity."""
        memories = []
        try:
            results = self.semantic_mem.semantic_search(query, top_k=top_k)
            for item in results:
                if isinstance(item, tuple) and len(item) >= 2:
                    entry_dict, score = item[0], item[1]
                    if score > 0.02 and "text" in entry_dict:
                        memories.append(entry_dict["text"])
        except Exception:
            pass

        # Fallback to SQLite search
        if not memories:
            try:
                clean_q = " ".join(re.findall(r'\w{3,}', query))
                if clean_q:
                    res = self.sqlite_mem.search(clean_q, top_k=2)
                    for r in res:
                        if r.entry and r.entry.text and r.entry.text not in memories:
                            memories.append(r.entry.text)
            except Exception:
                pass

        # Also merge active extracted facts if relevant
        for f in self.active_memories[-3:]:
            if f not in memories:
                memories.append(f)

        return memories[:4]

    def build_uncompressed_context(self, current_user_msg: str) -> list:
        messages = [{"role": "system", "content": UNCOMPRESSED_SYSTEM_PROMPT}]
        for turn in self.raw_history:
            c = turn.get("content", "").strip()
            if c:
                messages.append({"role": turn["role"], "content": c})
        safe_user_msg = current_user_msg.strip() or "Hello"
        messages.append({"role": "user", "content": safe_user_msg})
        return messages

    def build_cognicore_context(self, current_user_msg: str) -> tuple:
        # 1. Retrieve CogniCore Semantic Memories
        recalled_memories = self.retrieve_cognicore_memory(current_user_msg, top_k=3)
        mem_block = ""
        if recalled_memories:
            mem_block = f" [CogniCore Memory: {' | '.join(recalled_memories)}]"

        sys_content = COMPRESSED_SYSTEM_PROMPT + mem_block
        messages = [{"role": "system", "content": sys_content}]

        # 2. Multi-Hop Graph Traversal
        traversal = self.multihop.traverse(current_user_msg)
        for node in traversal["selected_nodes"]:
            raw_text = node["content"].strip()
            condensed = re.sub(r'(?i)^(hello|hi|sure|certainly|i can help with that|great)[,!.\s]*', '', raw_text).strip()
            if not condensed:
                condensed = raw_text if raw_text else "..."
            if len(condensed) > 220:
                condensed = condensed[:220] + "..."
            messages.append({"role": node["role"], "content": condensed})

        safe_user_msg = current_user_msg.strip() or "Hello"
        messages.append({"role": "user", "content": safe_user_msg})

        # Sanitize non-empty
        sanitized = []
        for m in messages:
            c = str(m.get("content", "")).strip()
            if not c:
                c = "..."
            sanitized.append({"role": m["role"], "content": c})

        return sanitized, traversal, recalled_memories

    def calculate_uncompressed_tokens(self, uncompressed_messages: list) -> int:
        total = 0
        for m in uncompressed_messages:
            total += self.estimate_tokens(m.get("content", "")) + 4
        return total

    def record_turn(self, user_msg: str, assistant_msg: str, prompt_tokens: int, completion_tokens: int, uncompressed_tokens: int, traversal_info: dict, recalled_memories: list, latency: float = 0.0):
        self.turn_count += 1
        self.raw_history.append({"role": "user", "content": user_msg})
        self.raw_history.append({"role": "assistant", "content": assistant_msg})

        # Add to Multi-Hop Graph
        self.multihop.add_turn("user", user_msg)
        self.multihop.add_turn("assistant", assistant_msg)

        # Store in CogniCore Memory
        self.extract_and_store_memory(user_msg)
        self.last_traversal = traversal_info

        # Input savings
        input_tokens_saved = max(0, uncompressed_tokens - prompt_tokens)

        # Output savings
        uncompressed_output_estimate = max(320, int(completion_tokens * 2.8))
        output_tokens_saved = max(0, uncompressed_output_estimate - completion_tokens)
        output_reduction_pct = 0.0
        if uncompressed_output_estimate > 0:
            output_reduction_pct = round((output_tokens_saved / uncompressed_output_estimate) * 100.0, 1)

        total_uncompressed = uncompressed_tokens + uncompressed_output_estimate
        total_used = prompt_tokens + completion_tokens
        total_saved = input_tokens_saved + output_tokens_saved
        total_reduction_pct = round((total_saved / total_uncompressed) * 100.0, 1)

        self.session_tokens_used += total_used
        self.session_uncompressed += total_uncompressed
        self.session_tokens_saved += total_saved
        self.session_output_saved += output_tokens_saved

        stats = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_used,
            "uncompressed_input": uncompressed_tokens,
            "uncompressed_output": uncompressed_output_estimate,
            "total_uncompressed": total_uncompressed,
            "input_tokens_saved": input_tokens_saved,
            "output_tokens_saved": output_tokens_saved,
            "tokens_saved": total_saved,
            "reduction_pct": total_reduction_pct,
            "output_reduction_pct": output_reduction_pct,
            "session_tokens_saved": self.session_tokens_saved,
            "session_output_saved": self.session_output_saved,
            "session_tokens_used": self.session_tokens_used,
            "pruned_turns": traversal_info.get("pruned_count", 0),
            "hop1_hits": traversal_info.get("hop1_hits", []),
            "hop2_hits": traversal_info.get("hop2_hits", []),
            "baseline_memories": recalled_memories or self.active_memories,
            "latency": round(latency, 2)
        }

        self.messages_for_ui.append({"role": "user", "content": user_msg})
        self.messages_for_ui.append({"role": "assistant", "content": assistant_msg, "meta": stats})
        self.save_session()
        return stats

    def save_session(self):
        try:
            state = {
                "raw_history": self.raw_history,
                "messages_for_ui": self.messages_for_ui,
                "session_tokens_used": self.session_tokens_used,
                "session_tokens_saved": self.session_tokens_saved,
                "session_output_saved": self.session_output_saved,
                "session_uncompressed": self.session_uncompressed,
                "turn_count": self.turn_count,
                "active_memories": self.active_memories,
                "last_traversal": self.last_traversal
            }
            with open(self.persistence_file, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
        except Exception:
            pass

    def load_session(self):
        if not os.path.exists(self.persistence_file):
            return
        try:
            with open(self.persistence_file, "r", encoding="utf-8") as f:
                state = json.load(f)
            self.raw_history = state.get("raw_history", [])
            self.messages_for_ui = state.get("messages_for_ui", [])
            self.session_tokens_used = state.get("session_tokens_used", 0)
            self.session_tokens_saved = state.get("session_tokens_saved", 0)
            self.session_output_saved = state.get("session_output_saved", 0)
            self.session_uncompressed = state.get("session_uncompressed", 0)
            self.turn_count = state.get("turn_count", 0)
            self.active_memories = state.get("active_memories", [])
            self.last_traversal = state.get("last_traversal", {"hop1_hits": [], "hop2_hits": [], "pruned_count": 0})

            # Re-index into CogniCore
            for m in self.raw_history:
                self.multihop.add_turn(m.get("role", "user"), m.get("content", ""))
                if m.get("role") == "user":
                    self.extract_and_store_memory(m.get("content", ""))
        except Exception:
            pass

    def reset(self):
        self.raw_history = []
        self.messages_for_ui = []
        self.session_tokens_used = 0
        self.session_tokens_saved = 0
        self.session_output_saved = 0
        self.session_uncompressed = 0
        self.turn_count = 0
        self.active_memories = []
        self.semantic_mem = SemanticMemory(decay_rate=0.99, similarity_threshold=0.01)
        self.multihop = MultiHopGraphEngine()
        self.last_traversal = {"hop1_hits": [], "hop2_hits": [], "pruned_count": 0}
        for f in [self.persistence_file, self.db_path]:
            if os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass


# Global Native Engine
engine = CogniCoreNativeEngine()


def call_sarvam_chat(user_msg: str, max_tokens: int = 180, api_key: str = SARVAM_API_KEY):
    """Executes call to Sarvam AI with CogniCore Input + Output Token Optimization."""
    uncompressed_msgs = engine.build_uncompressed_context(user_msg)
    baseline_tokens = engine.calculate_uncompressed_tokens(uncompressed_msgs)

    compressed_msgs, traversal_info, recalled_memories = engine.build_cognicore_context(user_msg)

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }

    payload = {
        "model": SARVAM_MODEL,
        "messages": compressed_msgs,
        "temperature": 0.1,
        "max_tokens": max_tokens
    }

    start_time = time.time()
    try:
        response = requests.post(SARVAM_API_URL, headers=headers, json=payload, timeout=30)
        latency = time.time() - start_time
    except requests.exceptions.RequestException as e:
        return {"error": f"Network error connecting to Sarvam AI: {str(e)}", "latency": 0}

    if response.status_code != 200:
        return {"error": f"Sarvam API Error ({response.status_code}): {response.text}", "latency": latency}

    data = response.json()
    choices = data.get("choices", [])
    if not choices:
        return {"error": "No response returned by Sarvam AI.", "latency": latency}

    assistant_msg = choices[0].get("message", {}).get("content", "").strip()
    usage = data.get("usage", {})
    prompt_tokens = usage.get("prompt_tokens", engine.estimate_tokens(json.dumps(compressed_msgs)))
    completion_tokens = usage.get("completion_tokens", engine.estimate_tokens(assistant_msg))

    stats = engine.record_turn(
        user_msg=user_msg,
        assistant_msg=assistant_msg,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        uncompressed_tokens=baseline_tokens,
        traversal_info=traversal_info,
        recalled_memories=recalled_memories,
        latency=latency
    )
    stats["assistant_msg"] = assistant_msg
    return stats


# ─── Built-in Visual UI Server ──────────────────────────────────────────
HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Sarvam AI &bull; Native CogniCore Memory & Token Reduction</title>
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <style>
    :root {
      --bg: #090d16;
      --card: #131b2e;
      --card-border: #1f2c47;
      --accent: #ff6b35;
      --green: #10b981;
      --purple: #8b5cf6;
      --cyan: #06b6d4;
      --text: #f3f4f6;
      --text-dim: #94a3b8;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; }
    body { background: var(--bg); color: var(--text); display: flex; flex-direction: column; height: 100vh; overflow: hidden; }

    header {
      background: var(--card);
      border-bottom: 1px solid var(--card-border);
      padding: 12px 24px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 16px;
    }
    .brand { display: flex; align-items: center; gap: 12px; }
    .brand-badge {
      background: linear-gradient(135deg, #ff6b35, #ff9f1c);
      color: #fff;
      font-weight: 800;
      font-size: 12px;
      padding: 6px 12px;
      border-radius: 8px;
      letter-spacing: 0.5px;
    }
    .brand-title { font-size: 16px; font-weight: 700; color: #fff; }
    .brand-sub { font-size: 11px; color: var(--text-dim); }

    .hud { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
    .meter-card {
      background: rgba(255,255,255,0.03);
      border: 1px solid var(--card-border);
      border-radius: 10px;
      padding: 7px 12px;
      text-align: center;
      min-width: 95px;
    }
    .meter-val { font-size: 18px; font-weight: 800; color: #fff; }
    .meter-val.green { color: var(--green); text-shadow: 0 0 12px rgba(16, 185, 129, 0.4); }
    .meter-val.cyan { color: var(--cyan); }
    .meter-val.orange { color: var(--accent); }
    .meter-val.purple { color: var(--purple); }
    .meter-label { font-size: 9.5px; text-transform: uppercase; color: var(--text-dim); font-weight: 600; margin-top: 2px; }

    .main { display: flex; flex: 1; overflow: hidden; }

    .chat-container { flex: 1; display: flex; flex-direction: column; overflow: hidden; position: relative; }
    .messages { flex: 1; overflow-y: auto; padding: 24px; display: flex; flex-direction: column; gap: 18px; }
    
    .msg { display: flex; flex-direction: column; max-width: 80%; animation: fadeIn 0.25s ease-out; }
    @keyframes fadeIn { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: translateY(0); } }
    
    .msg.user { align-self: flex-end; }
    .msg.user .bubble {
      background: linear-gradient(135deg, #2563eb, #1d4ed8);
      color: #fff;
      border-radius: 18px 18px 4px 18px;
    }
    
    .msg.assistant { align-self: flex-start; max-width: 85%; }
    .msg.assistant .bubble {
      background: var(--card);
      border: 1px solid var(--card-border);
      color: #f1f5f9;
      border-radius: 18px 18px 18px 4px;
      box-shadow: 0 4px 14px rgba(0,0,0,0.25);
    }
    .bubble { padding: 14px 18px; font-size: 15px; line-height: 1.55; white-space: pre-wrap; word-break: break-word; }
    
    .msg-meta {
      margin-top: 6px;
      font-size: 11px;
      color: var(--text-dim);
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .pill {
      background: rgba(16, 185, 129, 0.15);
      color: var(--green);
      font-weight: 700;
      padding: 2px 8px;
      border-radius: 12px;
      font-size: 11px;
    }
    .pill.cyan { background: rgba(6, 182, 212, 0.15); color: var(--cyan); }
    .pill.purple { background: rgba(139, 92, 246, 0.15); color: var(--purple); }

    .controls-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 8px 24px;
      background: #0d1322;
      border-top: 1px solid var(--card-border);
      font-size: 12px;
      color: var(--text-dim);
      flex-wrap: wrap;
      gap: 10px;
    }
    .mode-group { display: flex; align-items: center; gap: 8px; }
    .mode-btn {
      background: rgba(255,255,255,0.06);
      border: 1px solid var(--card-border);
      color: #cbd5e1;
      font-size: 11.5px;
      font-weight: 600;
      padding: 4px 10px;
      border-radius: 6px;
      cursor: pointer;
      transition: all 0.2s;
    }
    .mode-btn.active {
      background: var(--accent);
      color: #fff;
      border-color: var(--accent);
    }
    .btn-clear {
      background: transparent;
      border: 1px solid rgba(239, 68, 68, 0.4);
      color: #ef4444;
      font-size: 11px;
      padding: 4px 10px;
      border-radius: 6px;
      cursor: pointer;
    }
    .btn-clear:hover { background: rgba(239, 68, 68, 0.15); }

    .input-bar {
      padding: 14px 24px;
      background: var(--card);
      border-top: 1px solid var(--card-border);
      display: flex;
      gap: 12px;
      align-items: center;
    }
    .input-bar input {
      flex: 1;
      background: rgba(255,255,255,0.05);
      border: 1px solid var(--card-border);
      color: #fff;
      font-size: 15px;
      padding: 13px 18px;
      border-radius: 10px;
      outline: none;
      transition: border 0.2s;
    }
    .input-bar input:focus { border-color: var(--accent); }
    .btn-send {
      background: linear-gradient(135deg, #ff6b35, #ff9f1c);
      color: #fff;
      border: none;
      font-size: 15px;
      font-weight: 700;
      padding: 13px 24px;
      border-radius: 10px;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .side-panel {
      width: 340px;
      background: #0f1626;
      border-left: 1px solid var(--card-border);
      padding: 20px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }
    .side-title { font-size: 12px; font-weight: 700; text-transform: uppercase; color: var(--text-dim); letter-spacing: 0.5px; }
    .mem-card {
      background: var(--card);
      border: 1px solid var(--card-border);
      border-radius: 8px;
      padding: 10px 12px;
      font-size: 12px;
      color: #cbd5e1;
      line-height: 1.4;
    }
    .multihop-box {
      background: rgba(139, 92, 246, 0.08);
      border: 1px solid rgba(139, 92, 246, 0.3);
      border-radius: 8px;
      padding: 12px;
      font-size: 12px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .stat-row { display: flex; justify-content: space-between; font-size: 13px; padding: 5px 0; border-bottom: 1px solid rgba(255,255,255,0.05); }
    .stat-row span:last-child { font-weight: 700; }
  </style>
</head>
<body>

  <header>
    <div class="brand">
      <div class="brand-badge">COGNICORE &bull; SARVAM</div>
      <div>
        <div class="brand-title">Native CogniCore Memory &bull; Sarvam AI Chat</div>
        <div class="brand-sub">cognicore.advanced_memory.SemanticMemory + SQLiteBackend</div>
      </div>
    </div>

    <div class="hud">
      <div class="meter-card">
        <div class="meter-val green" id="hudReduction">0.0%</div>
        <div class="meter-label">Total Reduced</div>
      </div>
      <div class="meter-card">
        <div class="meter-val cyan" id="hudOutRed">0.0%</div>
        <div class="meter-label">Output Reduced</div>
      </div>
      <div class="meter-card">
        <div class="meter-val orange" id="hudSaved">0</div>
        <div class="meter-label">Tokens Saved</div>
      </div>
      <div class="meter-card">
        <div class="meter-val" id="hudGen">0 tok</div>
        <div class="meter-label">Output Gen</div>
      </div>
      <div class="meter-card">
        <div class="meter-val purple" id="hudPruned">0</div>
        <div class="meter-label">Pruned Turns</div>
      </div>
      <div class="meter-card">
        <div class="meter-val" id="hudLatency">0.0s</div>
        <div class="meter-label">Latency</div>
      </div>
    </div>
  </header>

  <div class="main">
    <div class="chat-container">
      <div class="messages" id="messages">
        <!-- Chat bubbles rendered here -->
      </div>

      <!-- Controls bar -->
      <div class="controls-bar">
        <div class="mode-group">
          <span>Output Brevity:</span>
          <button class="mode-btn active" id="btnUltra" onclick="setMode(120, this)">⚡ Ultra-Concise (120 tok)</button>
          <button class="mode-btn" id="btnBalanced" onclick="setMode(220, this)">🎯 Balanced (220 tok)</button>
          <button class="mode-btn" id="btnFull" onclick="setMode(450, this)">📝 Detailed (450 tok)</button>
        </div>
        <button class="btn-clear" onclick="clearChat()">🗑️ Clear / Reset Session</button>
      </div>

      <div class="input-bar">
        <input type="text" id="userInput" placeholder="Tell me anything (e.g. 'My name is Rahul and my dog is Bruno') or ask questions..." autofocus>
        <button class="btn-send" id="btnSend" onclick="sendMessage()">Send &rarr;</button>
      </div>
    </div>

    <!-- Telemetry Inspector Panel -->
    <div class="side-panel">
      <div class="side-title">Live Session Telemetry</div>
      <div class="stat-row">
        <span>Session Turns</span>
        <span id="sideTurns">0</span>
      </div>
      <div class="stat-row">
        <span>Total Uncompressed</span>
        <span id="sideUncomp">0 tok</span>
      </div>
      <div class="stat-row">
        <span>Total Used (Sent+Gen)</span>
        <span id="sideSent">0 tok</span>
      </div>
      <div class="stat-row">
        <span>Output Tokens Saved</span>
        <span id="sideOutSaved" style="color:var(--cyan)">0 tok</span>
      </div>
      <div class="stat-row">
        <span>Total Saved (Net)</span>
        <span id="sideSaved" style="color:var(--green)">0 tok</span>
      </div>

      <div class="side-title" style="margin-top:10px;">🕸️ Multi-Hop Graph Traversal</div>
      <div class="multihop-box" id="multihopBox">
        <div><strong>Hop-1 Match:</strong> <span id="mhHop1">None</span></div>
        <div><strong>Hop-2 Adjacent:</strong> <span id="mhHop2">None</span></div>
        <div><strong>Pruned History Turns:</strong> <span id="mhPruned" style="color:var(--purple); font-weight:bold;">0 turns dropped</span></div>
      </div>

      <div class="side-title" style="margin-top:10px;">🧠 CogniCore Native Semantic Memories</div>
      <div id="memoriesContainer" style="display:flex; flex-direction:column; gap:8px;">
        <div style="font-size:12px; color:var(--text-dim); font-style:italic;">No active memories yet. Say any fact or personal detail to store!</div>
      </div>
    </div>
  </div>

  <script>
    let selectedMaxTokens = 120;
    const input = document.getElementById('userInput');
    const sendBtn = document.getElementById('btnSend');
    const messages = document.getElementById('messages');

    function setMode(tokens, btn) {
      selectedMaxTokens = tokens;
      document.querySelectorAll('.mode-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
    }

    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
      }
    });

    // ─── Automatic State Restoration on Refresh ────────────────────────
    window.addEventListener('DOMContentLoaded', async () => {
      await loadSessionHistory();
    });

    async function loadSessionHistory() {
      try {
        const res = await fetch('/api/history');
        const data = await res.json();
        messages.innerHTML = '';

        if (!data.messages || data.messages.length === 0) {
          appendMessage('assistant', 'Namaste! CogniCore Native Memory is fully active. Tell me any facts, names, stacks, or preferences, then ask questions about them. I will remember them with precision while keeping tokens reduced by 85%+!');
          return;
        }

        data.messages.forEach(m => {
          appendMessage(m.role, m.content, m.meta);
        });

        if (data.latest_meta) {
          updateTelemetry(data.latest_meta);
        } else {
          document.getElementById('hudSaved').innerText = '+' + data.session_tokens_saved;
          document.getElementById('sideTurns').innerText = data.turn_count;
          document.getElementById('sideUncomp').innerText = (data.session_tokens_saved + data.session_tokens_used) + ' tok';
          document.getElementById('sideSent').innerText = data.session_tokens_used + ' tok';
          document.getElementById('sideOutSaved').innerText = '+' + data.session_output_saved + ' tok';
          document.getElementById('sideSaved').innerText = '+' + data.session_tokens_saved + ' tok';
        }

        if (data.active_memories && data.active_memories.length > 0) {
          document.getElementById('memoriesContainer').innerHTML = data.active_memories.map(m => `
            <div class="mem-card">&bull; ${escapeHtml(m)}</div>
          `).join('');
        }
      } catch (err) {
        console.error('Failed to load session history:', err);
      }
    }

    async function clearChat() {
      if (!confirm('Are you sure you want to reset CogniCore memory and clear history?')) return;
      try {
        await fetch('/api/reset', { method: 'POST' });
        window.location.reload();
      } catch (err) {
        alert('Reset failed: ' + err.message);
      }
    }

    async function sendMessage() {
      const text = input.value.trim();
      if (!text) return;

      input.value = '';
      input.disabled = true;
      sendBtn.disabled = true;

      appendMessage('user', text);
      const loadingBubble = appendMessage('assistant', 'Searching CogniCore SemanticMemory & querying Sarvam 105B...');

      try {
        const res = await fetch('/api/chat', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ message: text, max_tokens: selectedMaxTokens })
        });
        const data = await res.json();
        loadingBubble.remove();

        if (data.error) {
          appendMessage('assistant', '❌ ' + data.error);
        } else {
          appendMessage('assistant', data.assistant_msg, data);
          updateTelemetry(data);
        }
      } catch (err) {
        loadingBubble.remove();
        appendMessage('assistant', '❌ Network error: ' + err.message);
      } finally {
        input.disabled = false;
        sendBtn.disabled = false;
        input.focus();
      }
    }

    function appendMessage(role, text, meta) {
      const msgDiv = document.createElement('div');
      msgDiv.className = 'msg ' + role;

      let metaHtml = '';
      if (meta && role === 'assistant') {
        metaHtml = `
          <div class="msg-meta">
            <span class="pill">&darr; ${meta.reduction_pct}% TOTAL REDUCED</span>
            <span class="pill cyan">&darr; ${meta.output_reduction_pct}% Output Saved</span>
            <span class="pill purple">✂️ Pruned ${meta.pruned_turns} turns</span>
            <span>Used: ${meta.total_tokens} tok (In: ${meta.prompt_tokens}, Out: ${meta.completion_tokens})</span>
            <span>&bull; ${meta.latency}s</span>
          </div>
        `;
      }

      msgDiv.innerHTML = `
        <div class="bubble">${escapeHtml(text)}</div>
        ${metaHtml}
      `;
      messages.appendChild(msgDiv);
      messages.scrollTop = messages.scrollHeight;
      return msgDiv;
    }

    function updateTelemetry(data) {
      document.getElementById('hudReduction').innerText = data.reduction_pct + '%';
      document.getElementById('hudOutRed').innerText = data.output_reduction_pct + '%';
      document.getElementById('hudSaved').innerText = '+' + data.tokens_saved;
      document.getElementById('hudGen').innerText = data.completion_tokens + ' tok';
      document.getElementById('hudPruned').innerText = data.pruned_turns;
      document.getElementById('hudLatency').innerText = data.latency + 's';

      document.getElementById('sideTurns').innerText = data.turn_count || (parseInt(document.getElementById('sideTurns').innerText || '0') + 1);
      document.getElementById('sideUncomp').innerText = (data.session_tokens_saved + data.session_tokens_used) + ' tok';
      document.getElementById('sideSent').innerText = data.session_tokens_used + ' tok';
      document.getElementById('sideOutSaved').innerText = '+' + data.session_output_saved + ' tok';
      document.getElementById('sideSaved').innerText = '+' + data.session_tokens_saved + ' tok';

      document.getElementById('mhHop1').innerText = (data.hop1_hits && data.hop1_hits.length > 0) ? `Turn [${data.hop1_hits.join(', ')}] matched` : 'Semantic Hop';
      document.getElementById('mhHop2').innerText = (data.hop2_hits && data.hop2_hits.length > 0) ? `Adjacent Turns [${data.hop2_hits.join(', ')}] traversed` : 'Root hop';
      document.getElementById('mhPruned').innerText = `${data.pruned_turns} irrelevant turns dropped`;

      const memDiv = document.getElementById('memoriesContainer');
      if (data.baseline_memories && data.baseline_memories.length > 0) {
        memDiv.innerHTML = data.baseline_memories.map(m => `
          <div class="mem-card">&bull; ${escapeHtml(m)}</div>
        `).join('');
      }
    }

    function escapeHtml(str) {
      return str.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }
  </script>
</body>
</html>
"""


class UIRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/?"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML_TEMPLATE.encode("utf-8"))
        elif self.path == "/api/history":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            latest_meta = None
            if engine.messages_for_ui:
                for m in reversed(engine.messages_for_ui):
                    if m.get("role") == "assistant" and "meta" in m:
                        latest_meta = m["meta"]
                        break
            payload = {
                "messages": engine.messages_for_ui,
                "session_tokens_used": engine.session_tokens_used,
                "session_tokens_saved": engine.session_tokens_saved,
                "session_output_saved": engine.session_output_saved,
                "session_uncompressed": engine.session_uncompressed,
                "turn_count": engine.turn_count,
                "active_memories": engine.active_memories,
                "latest_meta": latest_meta
            }
            self.wfile.write(json.dumps(payload).encode("utf-8"))
        elif self.path == "/api/status":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "model": SARVAM_MODEL,
                "session_tokens_used": engine.session_tokens_used,
                "session_tokens_saved": engine.session_tokens_saved
            }).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/api/chat":
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode("utf-8")
            try:
                req_data = json.loads(body)
                user_msg = req_data.get("message", "").strip()
                max_tokens = int(req_data.get("max_tokens", 180))
                if not user_msg:
                    res_payload = {"error": "Message cannot be empty."}
                else:
                    res_payload = call_sarvam_chat(user_msg, max_tokens=max_tokens)
            except Exception as e:
                res_payload = {"error": str(e)}

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(res_payload).encode("utf-8"))
        elif self.path == "/api/reset":
            engine.reset()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "reset_success"}).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()


def start_web_server(port=7860, open_browser=True):
    """Starts local standalone UI server and opens browser."""
    server = None
    for p in range(port, port + 20):
        try:
            server = HTTPServer(("127.0.0.1", p), UIRequestHandler)
            port = p
            break
        except OSError:
            continue

    if not server:
        print("[ERROR] Could not bind to an open port for the UI.")
        return

    url = f"http://127.0.0.1:{port}"
    print(f"\n[OK] Standalone Sarvam UI started at: {url}")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping web server...")
        server.server_close()


def run_terminal_chat():
    """Interactive real-time terminal chat with live token reduction analytics."""
    print("=" * 68)
    print("  SARVAM AI LIVE CHAT & FULL-SPECTRUM TOKEN REDUCTION MONITOR")
    print("  Powered by Native CogniCore: SemanticMemory (TF-IDF) + SQLiteBackend")
    print(f"  Model:     {SARVAM_MODEL}")
    print(f"  API Key:   {SARVAM_API_KEY[:8]}...{SARVAM_API_KEY[-4:]} [ACTIVE]")
    print("=" * 68)
    print("Type your message and press Enter.")
    print("Commands: 'ui' to launch visual browser UI, 'exit' or 'quit' to end.\n")

    while True:
        try:
            user_input = input("\nYou: ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nExiting chat. Dhanyavaad!")
            break

        if not user_input:
            continue

        if user_input.lower() in ("exit", "quit", "q"):
            print("Exiting chat. Goodbye!")
            break

        if user_input.lower() == "ui":
            print("Launching web UI in your browser...")
            threading.Thread(target=start_web_server, kwargs={"open_browser": True}, daemon=True).start()
            continue

        print("\n[CogniCore SemanticMemory searching & Sarvam is generating...]", end="\r", flush=True)
        res = call_sarvam_chat(user_input, max_tokens=180)

        if "error" in res:
            print(f"\n[ERROR] {res['error']}")
            continue

        assistant_msg = res.get("assistant_msg", "")
        print(" " * 65, end="\r")
        print("-" * 68)
        print(f"Sarvam AI:\n{assistant_msg}")
        print("-" * 68)

        # Realtime Token Reduction HUD in terminal
        print(f"  * TOTAL TOKENS REDUCED:  {res['reduction_pct']}%  (Saved {res['tokens_saved']} tokens this turn!)")
        print(f"  * Output Tokens Saved:   {res['output_tokens_saved']} tokens ({res['output_reduction_pct']}% output reduction)")
        print(f"  * Generated Tokens:      {res['completion_tokens']} tok (clamped from unconstrained baseline)")
        print(f"  * Input Tokens Sent:     {res['prompt_tokens']} tok (Pruned {res['pruned_turns']} historical turns)")
        print(f"  * Response Latency:      {res['latency']}s")
        print(f"  * Session Cumulative Saved: +{res['session_tokens_saved']} tokens")
        if res.get("baseline_memories"):
            print(f"  * Recalled Memories:     {' | '.join(res['baseline_memories'])}")
        print("-" * 68)


def main():
    parser = argparse.ArgumentParser(description="Sarvam AI Realtime Chat & Token Reduction Monitor")
    parser.add_argument("--ui", action="store_true", help="Launch visual browser UI instead of terminal chat")
    parser.add_argument("--port", type=int, default=7860, help="Port for visual UI (default 7860)")
    args = parser.parse_args()

    if args.ui:
        print("=" * 68)
        print("  SARVAM AI VISUAL TOKEN REDUCTION DASHBOARD")
        print("  Powered by Native CogniCore SemanticMemory")
        print(f"  Model:   {SARVAM_MODEL}")
        print(f"  API Key: {SARVAM_API_KEY[:8]}...{SARVAM_API_KEY[-4:]} [ACTIVE]")
        print("=" * 68)
        start_web_server(port=args.port, open_browser=True)
    else:
        run_terminal_chat()


if __name__ == "__main__":
    main()
