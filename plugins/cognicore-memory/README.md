# CogniCore Memory — Claude Plugin

> Give Claude a memory that survives across conversations.

Claude forgets everything when a conversation ends. CogniCore Memory connects Claude to the hosted
CogniCore server, so you can save decisions, preferences, bug fixes, session handoffs and documents,
and recall them in a later conversation. Data goes only to the CogniCore server at
`https://mcp.cognicoree.tech`, and only when you ask for something to be saved or for something that
needs your saved memories. See the
[privacy policy](https://github.com/cognicore-dev/cognicore-env/blob/main/PRIVACY.md).

| Without CogniCore | With CogniCore |
|---|---|
| Re-explain your stack every chat | Claude can recall your stack |
| Repeat your preferences each session | Claude can recall what you like |
| Forget which bug was already fixed | Claude can recall the fix |

---

## Install

In Claude Code:

```
/plugin marketplace add cognicore-dev/cognicore-env
/plugin install cognicore-memory@cognicore-beta-marketplace
```

The first time a CogniCore tool runs, your browser opens to sign in with **GitHub or Google**.
The two are separate accounts: memories saved while signed in with one are not visible from the other.

---

## What this plugin contains

| Part | What it does |
|---|---|
| MCP server (`.mcp.json`) | Connects to `https://mcp.cognicoree.tech/mcp/stream` over Streamable HTTP. No local code runs. |
| Commands | `/remember`, `/recall`, `/memory-list`, `/forget` |
| Skill `memory` | Guidance on when to search memory and when to offer to save something |
| Agent `memory-assistant` | Searches memory when your request depends on earlier work, and **asks you before saving** anything, unless you said "remember this" |

The plugin has no hooks. It does not read your files or transcripts, and no tool accepts the
conversation: only what Claude passes as a tool's arguments is sent to the server.

---

## Tools

The hosted server offers **10 tools**. Each one runs only when Claude calls it, and every tool is
labelled read-only, write or delete so your client can ask before it runs.

**Memory (5):** `cognicore_remember`, `cognicore_recall`, `cognicore_list`, `cognicore_forget`,
`cognicore_stats` — save, search, list, delete and count your memories.

**Sessions (2):** `cognicore_save_session`, `cognicore_resume_session` — save a handoff of the
current work (goal, state, decisions, open tasks, exact values) that Claude writes from what you
worked on, and return it later, in this or another app. Only the handoff is stored, never the
conversation itself.

**Documents (3):** `cognicore_add_document`, `cognicore_list_documents`, `cognicore_remove_document` —
add a PDF, image, `.txt` or `.md` file (up to 25 MB) so memory search can return its sections, list
your documents, and remove one. In Claude, adding a document returns a single-use link, valid for
15 minutes, where you upload the file from your browser.

Nothing you store is shared with other users. Experience, Figma, ElevenLabs and team tools exist in
the code but are not offered by the hosted server; a self-hosted server can turn them on with
`COGNICORE_TOOLSETS`.

---

## Slash Commands

| Command | Example |
|---|---|
| `/remember <text>` | `/remember I use FastAPI and PostgreSQL` |
| `/recall <query>` | `/recall what database do I use` |
| `/memory-list` | Browse everything stored |
| `/forget <id>` | `/forget 3` |

```
/remember This project uses FastAPI and PostgreSQL --scope project
/remember I prefer TypeScript over JavaScript --scope user
/recall what database does this project use
/memory-list
```

## How Search Works

Recall uses **BM25** ranking, so specific terms rank higher than common words, and natural
language queries such as "auth bug fix" or "my preferred stack" work well.

## Scopes

- **`user`** — personal preferences that apply everywhere (the default)
- **`project`** — decisions specific to the current codebase

---

## Where Your Memories Live

Memories are stored on the hosted CogniCore server at `https://mcp.cognicoree.tech`, in a database
of your own, separate from every other user's. The server runs on Microsoft Azure.
The server stores only what a tool call passes it: memories you save, session handoffs and documents
you add. Databases are backed up nightly and each backup is deleted after 30 days (the storage
provider may keep it up to 7 more days); server logs are kept for up to 14 days. Sarvam AI is used
only to shorten sessions synced from your computer with the separate `cognicore login` command, not
sessions saved through this plugin.

- Other users cannot read your memories.
- Delete any memory at any time with `/forget <id>`, and a document with `cognicore_remove_document`.
- To delete or export everything, email the address in the
  [privacy policy](https://github.com/cognicore-dev/cognicore-env/blob/main/PRIVACY.md), which also
  covers what is collected, which providers process it and how long it is kept.

## Self-Hosting

The hosted server is the same code as this repository.
[docs/remote-mcp-server.md](https://github.com/cognicore-dev/cognicore-env/blob/main/docs/remote-mcp-server.md)
covers deploying it with Docker Compose. Once it runs, point `url` in this plugin's `.mcp.json` at
your own server.

For memory with no server at all, `pip install cognicore-env` and run the local stdio MCP server —
see the [README](https://github.com/cognicore-dev/cognicore-env#mcp-server).

For automatic saving and resuming in Claude Code and Codex, see the local
[`cognicore` plugin](https://github.com/cognicore-dev/cognicore-env/tree/main/plugins/cognicore).

## License

Apache License 2.0 © CogniCore
