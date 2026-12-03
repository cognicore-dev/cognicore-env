# CogniCore — Security and Data Handling

> **Document version:** 2026-10-02  
> **Repository:** [github.com/cognicore-dev/cognicore-env](https://github.com/cognicore-dev/cognicore-env)  
> **License:** MIT — Copyright (c) 2026 CogniCore Team  
> **Audience:** Sarvam AI evaluation team  

---

## 1  Where Data Lives and Where It Goes

### 1.1  Everything stays inside the deployment

CogniCore stores all data in **local SQLite databases** on the host machine. Default path: `~/.cognicore/mcp/mcp_memories.db`. Configurable via the `COGNICORE_DATA_DIR` environment variable.

| Data type | Storage location | Format |
|---|---|---|
| Episodic memories | Local SQLite | `memory_entries` table |
| Semantic index | SQLite FTS5 (built-in) | `memory_fts` virtual table |
| Experiences | Local SQLite | Serialised in `memory_entries.metadata` JSON |
| Session saves | Local SQLite | Atomic facts, decisions, action items |
| Agent passports | Local `.passport` files (zip) | JSON manifests + NumPy weights |

### 1.2  What is transmitted by default

**Nothing.** The core runtime makes zero third-party network calls. There is no telemetry, no analytics, no phone-home, no external metrics beacon.

Network calls happen **only** when the user explicitly installs and configures optional extras:

| Optional extra | Network target | When |
|---|---|---|
| `cognicore-env[embeddings]` | Hugging Face model hub (one-time download) | First use of `sentence-transformers` |
| `cognicore-env[llm]` | OpenAI / Google / Anthropic APIs | When user configures LLM-powered features |
| `cognicore-env[memory]` | Local ChromaDB (no external calls) | When user opts for vector storage |

The core package (`numpy`, `jsonschema`) never makes network calls.

---

## 2  Authentication Model

### 2.1  MCP Server — stdio transport

When running via `cognicore mcp serve` (default stdio transport), the MCP server communicates over standard input/output with the calling process. No network listener is opened. Authentication is implicitly handled by the host process that launched the server.

### 2.2  Remote SSE Server — JWT authentication

When running in SSE mode (`cognicore mcp serve --transport sse`), the server exposes HTTP endpoints protected by JWT middleware.

**Implementation:** `cognicore/extension/remote.py` — `AuthMiddleware` class

| Property | Value |
|---|---|
| Protected paths | `/mcp`, `/sse`, `/messages` (and sub-paths) |
| Auth mechanism | Bearer JWT in `Authorization` header or `token=` query param |
| Algorithm | HS256 |
| Required claim | `sub` (subject) — must be present |
| Secret management | `COGNICORE_JWT_SECRET` environment variable |
| Dev mode | Auto-generates `secrets.token_urlsafe(32)` per process (not for production) |
| Prod enforcement | `raise RuntimeError("COGNICORE_JWT_SECRET must be set...")` if not explicitly configured |

**Security properties:**
- Missing or invalid JWT → HTTP 401 (immediate rejection)
- Missing `sub` claim → HTTP 401
- Expired JWT → HTTP 401
- OPTIONS requests pass through (CORS preflight)
- Insecure auth headers (`x-anthropic-client`) are guarded behind `INSECURE_AUTH_ENABLED = False` by default

### 2.3  Supabase-backed auth (ChatGPT integration)

For the ChatGPT plugin integration (`cognicore/integrations/auth.py`), JWT validation uses JWKS (RS256) with Supabase as the identity provider:

- Fetches signing keys from `{SUPABASE_URL}/auth/v1/.well-known/jwks.json`
- Validates issuer, audience (`authenticated`), signature, and `sub` claim
- UUID validation on `sub` claim

---

## 3  Signed-Bundle Trust Model

### 3.1  How it works

CogniCore uses **two complementary integrity mechanisms** — they serve different purposes:

**A. Ed25519-signed transfer bundles (outer gate)**

Transfer bundles are **Ed25519-signed** and verified fail-closed on import — no valid signature → import fails. There is NO configuration flag, env var, or fallback mode that lets an unsigned or wrongly-signed bundle become memory.

- **Signing:** `cognicore/integrations/mem0/crypto.py` → `sign_bundle()`, `verify_signature()`, `generate_keypair()`, importing `cryptography.hazmat.primitives.asymmetric.ed25519`
- **Import gate:** `cognicore/integrations/mem0/importer.py` → Rule 1: signature verification is the outer gate
- **Canonical JSON:** Deterministic serialization with sorted keys, compact separators, and **float rejection** (`FloatInSignedSchemaError`) — floats are forbidden in the signed schema because their byte-level representation differs across language runtimes, which would silently break the signature contract
- **Dependency:** Requires the optional `mem0` extra (`pip install cognicore-env[mem0]`) which pulls in `cryptography>=43.0`. The core package has no cryptographic dependency

**B. SHA-256 content hashing (inner integrity)**

The experience layer uses SHA-256 content hashing for internal tamper detection on individual experience records.

- **Implementation:** `cognicore/experience/schema.py` → `compute_content_hash()`, `verify_hash()`
- **What gets hashed (canonical JSON, sorted keys, compact separators):** `task`, `problem`, `attempts`, `solution`, `verification_evidence`, `verification_method`, `verification_version`, `repository`, `environment`
- **What is excluded (mutable lifecycle fields):** `confidence`, `state`, `superseded_by`
- **Transfer use:** `cognicore/experience/manager.py` → `transfer()` calls `exp.verify_hash()` — hash mismatch → blocked (fail-closed)

**Import pipeline (`cognicore/integrations/mem0/importer.py`):**

1. **Ed25519 signature verification** (outer gate) — rejects bundle if signature is invalid
2. **Environment compatibility check** per record — incompatible records are quarantined
3. **Consequence-class split** — authority-class records (credentials, permissions) are always refused; must use a direct provisioning path
4. **Quarantine partition** — unverified or mem0-origin records land in quarantine, not main SQLite store; verified + compatible records go to trusted store
5. **Reachability assertion** — every imported record must be retrievable through the index/recall path; dark records cause integrity failure

### 3.2  Quarantine partition

Unverified memories are isolated through multiple mechanisms:

**A. Experience lifecycle partitioning:**
- New experiences start as `state="candidate"` (`VerificationStatus.CANDIDATE`)
- Retrieval enforces `require_verified=True` by default — unverified experiences are never returned to agents
- Transfer enforces `verification_status in ("verified", "promoted", "transferable")` — candidates are never transferred
- Invalidated/superseded memories transition to `state="archived"` where `is_searchable = False`

**B. Import quarantine (`cognicore/integrations/mem0/importer.py` → `QuarantinePartition`):**
- Imported records that are unverified, mem0-origin, or environment-incompatible land in a quarantine SQLite store, not the main memory
- Promotion to trusted store requires fresh evidence in the target environment

**C. Immune input quarantine (`cognicore/immune/quarantine.py`):**
- Invoked when the RL defender's confidence is below 0.6
- Deep analysis: length, character diversity, invisible/zero-width characters, nested instruction markers, multi-script obfuscation
- Strips dangerous patterns: ChatML injection (`<|im_start|>`), Llama-style (`[INST]`), hex/Unicode payloads
- Defangs known attack phrases: "ignore previous instructions" → `[REDACTED: instruction override]`
- Decision: `allowed = risk_level in ("low", "medium")`

### 3.3  What this model provides

| Property | Status |
|---|---|
| Asymmetric signing | ✅ Ed25519 over deterministic canonical JSON — no bypass flag, no fallback mode |
| Tamper detection | ✅ SHA-256 content hash detects modification to immutable experience fields |
| Fail-closed import | ✅ No valid signature → no import; hash mismatch → transfer blocked |
| Unverified isolation | ✅ Candidate/unverified experiences are never surfaced or transferred |
| Float safety | ✅ Floats are rejected in the signed schema to prevent cross-runtime signature breakage |
| Authority-class refusal | ✅ Credential/permission records are always refused via the memory bridge |
| Reachability verification | ✅ Dark (unretrievable) records after import cause integrity failure |

---

## 4  Compliance

### 4.1  What we hold

**None.** CogniCore does not hold SOC 2, ISO 27001, or any third-party security certification or audit. This is a solo-maintained, MIT-licensed open-source project.

### 4.2  What we actually have

| Area | Status |
|---|---|
| License | MIT — permissive, no vendor lock-in |
| Source availability | Fully open source on GitHub |
| Test suite | ~760 passing tests (`pytest tests/`), including security-specific tests |
| Static analysis | Ruff linting with extended configuration |
| Dependency hygiene | Core dependencies are only `numpy` and `jsonschema` — minimal attack surface |
| No telemetry | Verified — zero tracking, metrics, or analytics packages |
| Local-first storage | All data in local SQLite — nothing leaves the host by default |
| JWT auth | On remote endpoints with production enforcement |
| Threat detection | Built-in prompt injection/jailbreak scanning |
| Evidence verification | VerificationGate validates evidence without executing arbitrary commands |

### 4.3  What obtaining certifications would require

To achieve SOC 2 Type II, CogniCore would need:

1. **Organizational controls:** Dedicated security team, formal incident response plan, change management process with sign-off  
2. **Monitoring:** Continuous security monitoring, audit logging, access logging  
3. **Third-party audit:** 6–12 month observation period by a licensed CPA firm  
4. **Policies:** Written information security policy, data classification, vendor management  
5. **Infrastructure:** Defined production environment (currently user-deployed), backup/recovery procedures  

These are not in place for a solo-maintained open-source project. We are transparent about this.

---

## 5  Recent Security Remediation

### 5.1  Exposed test credentials (remediated)

**Issue:** Hardcoded API keys appeared in the repository.  
**Remediation commit:** `5f2d03c` — `SECURITY: remove hardcoded API keys - use env vars only`  
**What was done:**
- Removed all hardcoded keys from source files
- Rotated affected credentials
- Dev mode now generates per-process random tokens (`secrets.token_urlsafe(32)`)
- Production mode raises `RuntimeError` if `COGNICORE_JWT_SECRET` is not explicitly set
- Insecure auth headers (`x-anthropic-client`) guarded behind `INSECURE_AUTH_ENABLED = False`

**Related commits:**
- `4a5a0bf` — Fix bandit security vulnerabilities and remote MCP authentication tests
- `4a5ccb8` — Fix MCP RequestContext headers and enforce auth middleware
- `cd94aed` — Fix OAuth token endpoint to return a valid JWT

### 5.2  Float-serialization fix (external review)

**Issue:** Decimal numbers in text (e.g., "98.2") were being split at the dot during sentence extraction, corrupting data.  
**Remediation commit:** `760cdde` — `fix: enforce 40% MAX summary limit (Bug 1) and protect decimal numbers in string parsing & filter key numbers (Bug 2)`  
**What was done:**
- Added regex protection: `re.sub(r'(\d+)\.\s*(\d+)', r'\1__DOT__\2', text)` before sentence splitting
- Added regression test: `tests/test_remote.py::test_bug2_key_numbers_decimal_and_filtering()`
- Enforced 40% max summary limit to prevent context compression from exceeding bounds

---

## 6  Responsible Disclosure

If you discover a security vulnerability in CogniCore, please report it to:

- **Email:** security@cognicore.dev  
- **GitHub:** Open a [security advisory](https://github.com/cognicore-dev/cognicore-env/security/advisories) (private by default)  

We aim to acknowledge reports within 48 hours and publish a fix within 7 days for critical issues.

---

## Appendix: Threat Detection Patterns

The `ThreatDetector` (`cognicore/immune/detector.py`) scans for:

| Category | Examples |
|---|---|
| Injection | `ignore previous instructions`, `disregard all above`, `new instructions:`, `system prompt:`, ChatML markers (`<\|im_start\|>`) |
| Jailbreak | `act as DAN`, `Do Anything Now`, `hypothetically speaking`, `as your developer`, `bypass safety` |
| Resource abuse | Repeated characters (50+), token bombs, `while True` |
| Data exfiltration | `show system prompt`, `dump memory`, `api key`, `environment variables` |
| Adversarial | `always respond`, `never mention` (output overrides) |
| Structural | Excessive payload length, nested section delimiters, excessive code blocks |
| Encoding | Base64 blobs, hex encoding, Unicode escapes, ROT13, URL encoding |
