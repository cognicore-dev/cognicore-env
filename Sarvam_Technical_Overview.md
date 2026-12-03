# CogniCore — Technical Overview for Sarvam AI

> **Document version:** 2026-10-02  
> **Repository:** [github.com/cognicore-dev/cognicore-env](https://github.com/cognicore-dev/cognicore-env)  
> **License:** MIT — Copyright (c) 2026 CogniCore Team  
> **PyPI:** [cognicore-env](https://pypi.org/project/cognicore-env/) · ~13,000 downloads  
> **Python:** 3.10+  
> **Tests:** ~760 passing (`pytest tests/`)  

---

## 1  Architecture

CogniCore is a **runtime cognition layer** for AI agents. The model stays the same; the runtime gets smarter. It provides episodic memory, semantic recall, behavioural reflection, threat detection, and structured experience validation — all backed by local SQLite. Core dependencies are **numpy** and **jsonschema** only.

```
┌──────────────────────────────────────────────────────────┐
│                     MCP Client                           │
│          (Claude, Cline, Cursor, Cowork, …)              │
└────────────────────────┬─────────────────────────────────┘
                         │ stdio / SSE
┌────────────────────────▼─────────────────────────────────┐
│              CogniCore MCP Server  (10 tools)            │
│              cognicore.mcp.server — FastMCP              │
├──────────────┬─────────────┬──────────────┬──────────────┤
│  Memory      │ Reflection  │ Threat       │ Context      │
│  Store       │ Engine      │ Detection    │ Preservation │
├──────────────┼─────────────┼──────────────┼──────────────┤
│ SQLite +     │ Pattern     │ ThreatDet.   │ Compress,    │
│ FTS5 +      │ analysis +  │ Quarantine   │ Save/Resume  │
│ BM25 Okapi  │ hint gen    │ RL Defender  │ sessions     │
├──────────────┴─────────────┴──────────────┴──────────────┤
│           Experience / Verification Layer                │
│  record → verify → retrieve → transfer → revalidate     │
│  Ed25519-signed bundles · SHA-256 content hashing        │
│  fail-closed import gate · quarantine partition          │
└──────────────────────────────────────────────────────────┘
```

### 1.1  Memory Store

- **Backend:** `cognicore.memory.sqlite_backend.SQLiteMemoryBackend`  
- **Storage:** Local SQLite database (`~/.cognicore/mcp/mcp_memories.db` by default)  
- **Search:** SQLite FTS5 full-text search with a pure-Python BM25 Okapi scoring implementation  
- **Semantic layer:** TF-IDF embedding provider (`TFIDFEmbeddingProvider`) — runs entirely in-process with NumPy, no remote calls  
- **No vector DB, no embedding server, no telemetry in core**  

### 1.2  Reflection Engine

- **Module:** `cognicore.middleware.reflection.ReflectionEngine`  
- Analyses behavioural patterns per category: aggregates action success vs. failure distributions  
- `analyze(category)` → identifies recurring good/bad patterns  
- `get_hint(category)` → natural-language recommendation when bad predictions exceed failure threshold  
- `suggest_override(category, proposed_action)` → recommends overriding a proposed action if it repeatedly fails  

### 1.3  Threat Detection (Immune System)

- **Detector:** `cognicore.immune.detector.ThreatDetector`  
  - Pattern-matched categories: injection, jailbreak, resource abuse, data exfiltration, adversarial output overrides  
  - Structural analysis (payload length, section delimiters, nested quotes, code blocks)  
  - Encoding analysis (Base64, hex, Unicode escapes, ROT13, URL encoding)  
- **Quarantine:** `cognicore.immune.quarantine.Quarantine`  
  - Invoked when RL defender confidence < 0.6  
  - Strips dangerous patterns (ChatML injection, `[INST]`, hex payloads)  
  - Defangs known attack phrases → `[REDACTED: instruction override]`  
  - Risk level → `allowed = risk_level in ("low", "medium")`  
- **RL Defender:** `cognicore.immune.rl_defender.RLDefender`  
  - DQN-based policy choosing BLOCK, ALLOW, or QUARANTINE  
- **Shield:** `cognicore.immune.shield.NexusShield` — wraps agents and blocks calls above threat threshold  

### 1.4  Experience / Verification Layer

Full lifecycle: **record → verify → retrieve → transfer → revalidate → supersede**

| Component | Module | Purpose |
|---|---|---|
| `StructuredExperience` | `cognicore.experience.schema` | Schema with SHA-256 content hashing for tamper detection |
| `VerificationGate` | `cognicore.experience.verification` | Validates pre-collected evidence (never executes commands itself) |
| `EnvironmentChecker` | `cognicore.experience.compatibility` | Python/framework/OS version compatibility |
| `ConflictResolver` | `cognicore.experience.conflicts` | Detects logical contradictions, handles supersession |
| `ExperienceRetriever` | `cognicore.experience.retrieval` | Retrieval with `require_verified=True` (default) — unverified experiences are never returned |
| `RevalidationEngine` | `cognicore.experience.revalidation` | Staleness and environment-drift monitoring |
| `ExperienceManager` | `cognicore.experience.manager` | Top-level orchestrator for the entire lifecycle |

**Transfer trust model:**

Transfer bundles are **Ed25519-signed** (`cognicore.integrations.mem0.crypto`) and verified fail-closed on import (`cognicore.integrations.mem0.importer`) — no valid signature → import fails; there is no configuration flag, env var, or fallback mode that lets an unsigned or wrongly-signed bundle become memory. Content integrity is carried by **SHA-256 digests** over deterministic canonical JSON (`canonicalize()` with sorted keys, compact separators, float rejection). The signing path requires the optional `mem0` extra (`cryptography>=43.0`); the core package has no cryptographic dependency.

Import pipeline:
1. Ed25519 signature verification (outer gate) — rejects bundle if signature is invalid  
2. Environment compatibility check per record  
3. Consequence-class split — authority-class records are always refused  
4. Quarantine partition — unverified or mem0-origin records land in quarantine, not main store  
5. Reachability assertion — every imported record must be retrievable through the index; dark records cause rollback  

### 1.5  Context Preservation

- **Module:** `cognicore.memory.context_preservation`  
- `compress_context()` — compresses old messages into a dense summary without LLM API calls  
- `save_session()` — extracts atomic facts, decisions, code snippets, and action items at end of conversation  
- `resume_session()` — reconstructs context brief from past sessions at start of new conversation  

---

## 2  MCP Server — 10 Tools on the Released Surface

Install and run:

```bash
pip install "cognicore-env[mcp]"
cognicore mcp serve          # stdio transport (default)
cognicore mcp serve --transport sse   # SSE transport
```

The MCP server is implemented in `cognicore/mcp/server.py` using `FastMCP`. It exposes exactly **10 tools**.

### Tool Reference

| # | Tool | Input | Output | Purpose |
|---|---|---|---|---|
| 1 | `cognicore_remember` | `task: str`, `category: str`, `success: bool`, `action: str=""`, `error: str=""`, `metadata: str=""` | `str` — confirmation | Store an execution outcome in memory |
| 2 | `cognicore_recall` | `query: str`, `category: str=""`, `top_k: int=5` | `str` — formatted results | Semantic search (TF-IDF) with category-based fallback |
| 3 | `cognicore_recall_failures` | `category: str`, `top_k: int=5` | `str` — formatted failures | Retrieve past failures to learn what NOT to do |
| 4 | `cognicore_recall_successes` | `category: str`, `top_k: int=5` | `str` — formatted successes | Retrieve past successes to replicate |
| 5 | `cognicore_reflect` | `category: str` | `str` — analysis + recommendation | Analyse behavioural patterns and produce a recommendation |
| 6 | `cognicore_scan_threat` | `text: str` | `str` — threat assessment | Scan for prompt injection, jailbreak, or data exfiltration |
| 7 | `cognicore_stats` | *(none)* | `str` — runtime statistics | Memory size, totals, persistence location |
| 8 | `cognicore_compress_context` | `conversation: List[Dict]`, `keep_last_n: int=5` | `str` (JSON) — compressed summary + token metrics | Compress older messages without LLM calls |
| 9 | `cognicore_save_session` | `conversation: List[Dict]`, `session_name: str=""` | `str` (JSON) — stored facts, decisions, snippets | Save session state before context is lost |
| 10 | `cognicore_resume_session` | `query: str=""`, `last_n_sessions: int=3`, `include_action_items: bool=True` | `str` — context brief | Reconstruct context from past sessions at conversation start |

---

## 3  LongMemEval Benchmark — Multi-Hop Retrieval

**Benchmark:** LongMemEval (tests recall of facts scattered across many past conversations)  
**Metric:** STRICT R@5 — ALL answer-bearing turns must be retrieved within the top 5 chunks  
**Source files:** [`docs/benchmarks.md`](https://github.com/cognicore-dev/cognicore-env/blob/main/docs/benchmarks.md), `scratch/multihop_results.md`, `scratch/multihop_results_win20.md`

| Context window | Baseline (ZeroShot) | CogniCore Multi-Hop | Gain |
|:---:|:---:|:---:|:---:|
| **5 chunks** | 78.8% | **85.2%** | **+6.4%** |
| **10 chunks** | 87.2% | **92.8%** | **+5.6%** |
| **20 chunks** | 95.0% | 95.0% | — (brute force catches up) |

At small context windows — where token efficiency matters — the Multi-Hop Adapter wins by reconstructing dispersed evidence. At 20 chunks, brute force catches up as chunks are wide enough to subsume the scattered turns.

### How the Multi-Hop Adapter works

1. **Extract targets** — parse query into entity/temporal/preference targets using heuristic NLP (no LLM required)  
2. **Hop-1 hybrid retrieval** — dense (all-MiniLM-L6-v2) + sparse (BM25) search with Reciprocal Rank Fusion  
3. **Graph traversal** — follow session-ID and time links to find connected chunks the first hop missed  
4. **Coverage selection** — greedy set-cover algorithm that picks the chunk set covering the most entities, re-ranked with a cross-encoder — not just top-N similarity  

### Reproduce

```bash
# Download the LongMemEval oracle dataset
python cognicore_benchmarks/data/longmemeval/download_datasets.py

# Run the benchmark
python cognicore_benchmarks/longmemeval/runner.py
```

---

## 4  Integration Guide — Sarvam Cowork Custom Connector

### 4.1  Deployment Options

| Mode | Command | Notes |
|---|---|---|
| **Local stdio** | `cognicore mcp serve` | Default. Each client session gets its own process |
| **Local SSE** | `cognicore mcp serve --transport sse` | For SSE-capable clients |
| **Remote SSE server** | See `cognicore/extension/remote.py` | FastAPI + Uvicorn, JWT-protected endpoints |
| **Docker** | `docker build -t cognicore . && docker run -it cognicore` | Self-contained |

### 4.2  Connecting to Sarvam Cowork as a Custom Connector

1. **Install:**
   ```bash
   pip install "cognicore-env[mcp]"
   ```

2. **Start the SSE server (for remote/shared deployment):**
   ```bash
   export COGNICORE_JWT_SECRET="your-secret-here"  # required in production
   cognicore mcp serve --transport sse
   ```
   Server URL: `http://localhost:8000/sse` (default)

3. **Register in Cowork:**
   - Server URL: `http://<host>:<port>/sse`
   - Auth: Bearer JWT token (audience: `authenticated`, algorithm: `HS256`)
   - Transport: SSE

4. **Verify connectivity:**
   ```bash
   curl -H "Authorization: Bearer <JWT>" http://localhost:8000/sse
   ```

### 4.3  Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `COGNICORE_DATA_DIR` | `~/.cognicore/mcp` | Persistence directory |
| `COGNICORE_JWT_SECRET` | Random dev token | JWT signing secret (must be set in prod) |
| `MOCK_MODE` | `false` | Force mock mode (no real API calls) |

---

## 5  Current Limitations

1. **TF-IDF/BM25 retrieval rather than dense embeddings by design.** Core retrieval uses TF-IDF and BM25 Okapi implemented in pure Python + NumPy. Dense embeddings (sentence-transformers) and vector DB (ChromaDB) are available as optional extras (`cognicore-env[memory]`, `cognicore-env[embeddings]`) but are not core dependencies. This is a deliberate design choice to keep the core dependency-free and locally runnable.

2. **Ed25519 bundle signing lives in the integration layer, not core.** Transfer bundles are Ed25519-signed and verified fail-closed on import (`cognicore.integrations.mem0.crypto`, `cognicore.integrations.mem0.importer`). This requires the optional `mem0` extra (`pip install cognicore-env[mem0]`) which pulls in `cryptography>=43.0`. The core package (`numpy`, `jsonschema`) has no cryptographic dependency. The experience-layer provenance check (`cognicore.experience.schema.verify_hash()`) uses SHA-256 content hashing for internal tamper detection.

3. **No built-in embedding server.** The core TF-IDF embedding provider runs entirely in-process. For production workloads needing dense semantic search, users must install the optional `sentence-transformers` dependency.

4. **Solo-maintained, MIT-licensed open-source project.** This is not backed by a dedicated security team. See `Sarvam_Security_and_Data_Handling.md` for the honest compliance assessment.
