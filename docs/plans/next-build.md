# Next build: context diet, hosted AI summaries, Trident-style features

Written 2026-11-15. Do one item per PR, smallest first. No Claude co-author lines. `main` is protected: branch + PR.

## Pending PRs to merge first
- `feat/descriptive-handoff` (507c55b): "Done:" section, 5-sentence state, latest-question ranking, auto-closing finished tasks.
- `feat/clear-hint` (e4cc35b): Stop hook tip when context > 80k tokens (`COGNICORE_CLEAR_AT`), `/clear` re-injects the brief.
- `skill/never-twice-1.0.1` (1bab591, 70d5ce7): Never Twice 1.0.1/1.0.2, not yet published to ClawHub as 1.0.2.

## 1. Context diet ("context takes ~25% of tokens"), all four sources
Facts: a plugin cannot delete or rewrite messages already in Claude Code's context. It can add context (SessionStart/UserPromptSubmit), and a PreToolUse hook can change a tool's input (`updatedInput`).

1a. **Startup context report**: `cognicore context`. The first assistant turn's usage in each transcript (input + cache read + cache write) is the real startup size. Show it per project, plus the enabled MCP servers and plugins (from `~/.claude.json` and settings), and flag servers whose tools were never called in the last N transcripts. Suggest what to disable. No model calls.
1b. **Long tool outputs**: `cognicore run -- <cmd>` keeps the exit code. Output under ~3k characters prints unchanged; longer output prints error/warning lines, failing-test lines and the last ~40 lines, plus `full output: cognicore output <id>` (saved locally, redacted). An opt-in PreToolUse hook on Bash wraps known noisy commands (pytest, npm/pnpm test, cargo test, git log, docker logs...). Measure the saving on real transcripts before claiming a number.
1c. **Long pastes**: they can't be shrunk in place. Use the 1d tip to say so, and in the brief keep only a one-line summary of a long paste, stored for `cognicore_recall`.
1d. **CogniCore's own share**: default brief budget 1000 -> 700 tokens; keep `COGNICORE_TOOLSETS=search` (one tool, ~230 tokens).

## 2. AI summaries on the hosted server with Sarvam
- The key lives ONLY on the VM: `SARVAM_API_KEY` in `/mnt/cognicore-data/.../deploy/.env` (docker-compose passes it). Never in the repo, the package or client code. The user adds it on the VM; Claude cannot SSH there.
- Endpoint: `https://api.sarvam.ai/v1/chat/completions`, OpenAI-compatible, model `sarvam-105b` (reasoning model: give `max_tokens` >= 4000). Verified 2026-11-12: tool calls and JSON work.
- Flow: on `PUT /sync/sessions`, throttled (only when the conversation grew 3k+ tokens since the last summary), a background task summarises into the handoff schema (goal, current_state, completed, decisions with why, open_tasks, key_facts, files). Reuse `cognicore/memory/ai_compress.py` grounding (`_keep_grounded`) so invented values are dropped. Store it with a higher revision, so the client's next pull imports it.
- PRIVACY.md: synced sessions may be summarised by Sarvam AI (India). Off unless the server has the key.

## 3. Trident-style features (from the Atlan Trident study)
3a. `cognicore usage`: sessions, tokens per session, brief size, tokens saved (history tokens minus brief tokens) per agent and project, plus startup size from 1a.
3b. Session viewer: `cognicore ui` serves a local page listing sessions (all agents) with brief, Done, files and timeline.
3c. Team memory and lessons: `.cognicore/team-lessons.jsonl` committed to the repo; `cognicore lesson check` reads it too; `lesson add --scope team` writes it.
3d. Skill registry and evals: publish Never Twice in Atlan's Registry OSS format; an eval that runs an agent through "correct once, new session, check it applies the lesson" (needs a working model key: Gemini/Claude/OpenAI, not Sarvam, which ignores skills).

## Watch-outs
- Keys pasted into chat (DeepSeek, two Sarvam keys) must be rotated.
- The `cognicore` on the user's PATH is 0.11.0 (Python311): run `pip install -U cognicore-env`.
