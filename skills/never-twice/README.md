# Never Twice

**Your agents check past mistakes before they act.** Correct one once ("no, we use pnpm here, npm breaks our lockfile") and next time it checks that lesson before acting, and tells you it did. Agents on the same computer share the lessons.

Other self-improving skills write lessons down. Never Twice makes sure they're used: before a task, the agent checks only the few lessons that match it.

## What this skill can access

| | |
|---|---|
| **Reads** | the one-line task description the agent passes to `cognicore lesson check` |
| **Writes** | `~/.cognicore/mcp/lessons.db` only |
| **Network** | none |
| **Shell commands** | only `cognicore lesson …` |
| **Secrets** | none needed; lessons are passed through secret redaction before they're stored |

## Install

First install the `cognicore` command:

```bash
pipx install "cognicore-env>=0.13"       # or: uv tool install "cognicore-env>=0.13"
```

**OpenClaw**

```bash
openclaw skills install @cognicore-dev/never-twice
```

**Claude Code:** save [`SKILL.md`](https://raw.githubusercontent.com/cognicore-dev/cognicore-env/main/skills/never-twice/SKILL.md) as `~/.claude/skills/never-twice/SKILL.md`, then start a new chat.

**Codex** needs two steps:

1. Save the same file as `~/.agents/skills/never-twice/SKILL.md`.
2. **Add these lines to `AGENTS.md` in your project.** The skill alone is not enough: Codex may see only its name, not when to use it.

   ```text
   Before you write or run code, install packages, test, build or deploy, run `cognicore lesson check "<what you are about to do>"`.
   If it prints a lesson, follow it and say which lesson you applied in your final answer.
   ```

Then start a new chat. If Codex's sandbox stops it from saving a lesson, allow the `cognicore lesson add` command when it asks.

The `cognicore` command is open source (Apache 2.0). The lesson store is one file: [`cognicore/lessons.py`](https://github.com/cognicore-dev/cognicore-env/blob/main/cognicore/lessons.py).

## How it works

- **Checked before acting.** `cognicore lesson check "<task>"` prints at most 3 relevant lessons, about 200 tokens at most, and nothing at all when none match, so it costs nothing on unrelated work.
- **Remembers why.** Each lesson keeps the mistake, the fix and the reason.
- **No pile-up.** Recording the same lesson again merges it and counts it ("seen 3x").
- **Ranked search.** Lessons are matched with SQLite full-text search (BM25). A lesson's `--when` words ("installing packages") let it match tasks worded differently ("add axios").
- **Matched by words.** Occasionally a loosely related lesson appears; the agent ignores it, and it never blocks anything.
- **Per project or global.** Lessons apply to the folder they were learned in, unless recorded with `--scope global`.

## Review or delete

```bash
cognicore lesson list            # this project's and global lessons
cognicore lesson list --all      # every project
cognicore lesson forget 12       # delete lesson #12
```

To wipe everything, delete `~/.cognicore/mcp/lessons.db`.

## Uninstall

Remove the skill in OpenClaw, or delete its `never-twice` folder for Claude Code and Codex (and the lines in `AGENTS.md`), then:

```bash
pipx uninstall cognicore-env     # removes the cognicore command; lessons.db stays until you delete it
```
