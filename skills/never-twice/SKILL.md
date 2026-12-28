---
name: never-twice
description: Use this skill (1) the moment a command or tool fails, is missing (command not found, not installed) or needs a workaround, even in a tiny task and even if you already found another way, to record the lesson BEFORE your final answer (not when a command was only blocked by a permission or sandbox rule); (2) whenever the user corrects you; (3) before writing or running code, installing packages, running tests, builds, migrations, commits or deploys, to check lessons from past mistakes first.
version: 1.0.3
metadata:
  openclaw:
    requires:
      bins:
        - cognicore
    homepage: https://github.com/cognicore-dev/cognicore-env/tree/main/skills/never-twice
---

# Never Twice

You check past mistakes before you act. Lessons are stored by the `cognicore` command.

## Before you act

Check lessons before any task that changes something: installing or removing packages, editing code or config,
running tests or builds, running migrations, committing, pushing or deploying. Skip the check for questions,
explanations and reading files.

Run:

    cognicore lesson check "<one line: the kind of action, then the specifics>"

Describe the kind of action in general words as well as the specifics, for example
`"install a package: add axios"` or `"format dates in the invoice export"`. Lessons are matched by words.

If it prints lessons, follow them, and tell the user in one short line which lesson you applied, for example:
"Using pnpm (lesson: npm breaks this repo's lockfile)." If it prints nothing, carry on; there is nothing to apply.
If a lesson clearly doesn't apply to this task, ignore it and don't mention it.

## Record a lesson when

- the user corrects you ("no", "that's wrong", "actually…", "don't do that")
- a command or tool fails and you find the fix
- the user undoes or rewrites something you did
- you discover a project rule the hard way

Run:

    cognicore lesson add --mistake "<what went wrong>" --fix "<what works>" --why "<the reason>" --when "<the situation, in general words>"

- Always include `--why`. One lesson per mistake, each field one sentence.
- Other agents (Claude Code, Codex, Cursor) read the same lessons: in `--fix`, name a command or library that works
  anywhere ("read JSON with node or python"), not a tool only you have ("use the Read tool").
- `--when` names the situation broadly ("installing or adding packages", "writing dates"), so the lesson is found next time even when the task is worded differently.
- Add `--scope global` only for lessons that apply in every project; the default is this project.
- Recording the same lesson again is fine: it is merged and counted, not duplicated.

## Don't record

- a command that a permission prompt, permission rule or sandbox blocked: that is the user's setting, not a mistake
- a typo or one-off slip you corrected at once
- anything that wouldn't help with a different task later

If nothing went wrong, record nothing and don't mention lessons.

## Never

- store passwords, tokens, keys or personal data in a lesson
- record a lesson the user asked you not to keep

## Privacy

Lessons are stored locally in the CogniCore data folder (`~/.cognicore/mcp/lessons.db`). Nothing leaves this machine.
Users can review lessons with `cognicore lesson list` and delete one with `cognicore lesson forget <id>`.
