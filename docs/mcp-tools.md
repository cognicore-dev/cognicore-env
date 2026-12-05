# Hosted MCP tool reference

For consented historical archives, see the [opt-in local stdio history tools](history.md#local-mcp-example).

The hosted server at `https://mcp.cognicoree.tech/mcp/stream` offers 10 tools: the memory, session
and document groups. The other groups on this page are opt-in: a self-hosted server offers them only
when `COGNICORE_TOOLSETS` names them (see [Remote MCP server](remote-mcp-server.md)), and
mcp.cognicoree.tech does not. This page lists what each tool does, so you can tell before you call it
whether it reads your data, changes it, or talks to a third-party service.

Every tool carries a title and behaviour annotations, which MCP clients use to decide when to ask
you for confirmation:

| Annotation | Meaning |
|---|---|
| **read** | Reads your data only (`readOnlyHint`) |
| **write** | Changes your data (`destructiveHint: false`) |
| **delete** | Removes data (`destructiveHint`) |
| **external** | Sends a request to a service outside CogniCore (`openWorldHint`) |

Tools work on the signed-in user's own database. No tool accepts the conversation or its transcript:
the server receives only a tool's arguments. See [Remote MCP server](remote-mcp-server.md) for
sign-in and deployment.

---

## Memory (offered by default)

The core of CogniCore. On the hosted server, search is BM25 over your own entries; no embedding
service is involved.

| Tool | Kind | What it does |
|---|---|---|
| `cognicore_remember` | write | Save a fact. Optional `category`, and `scope` of `user` (applies everywhere) or `project`. |
| `cognicore_recall` | read | Search your memories and return the `top_k` most relevant (default 5). |
| `cognicore_list` | read | List recent memories, filtered by category or scope. |
| `cognicore_forget` | delete | Delete one memory by its id. |
| `cognicore_stats` | read | Total memories, a count per category, and server uptime. |

## Sessions (offered by default)

| Tool | Kind | What it does |
|---|---|---|
| `cognicore_save_session` | write | Store a handoff of the current work, written by the AI app: `handoff_json` (goal, state, decisions, open tasks, facts, files), or `goal` and `current_state`. Secrets are redacted. |
| `cognicore_resume_session` | read | Return a saved handoff, the one matching `query` or else the latest, within a token budget. |

## Documents (offered by default)

| Tool | Kind | What it does |
|---|---|---|
| `cognicore_add_document` | write | Add a PDF, image, `.txt` or `.md` file (up to 25 MB), split into sections that recall returns. Without an attached file it returns a single-use upload link, valid for 15 minutes. |
| `cognicore_list_documents` | read | List your documents, and any still being read or that failed. |
| `cognicore_remove_document` | delete | Remove a document and all of its sections. |

## Experiences (opt-in: `experience`)

A record of what was *tried*, not just what was said. An experience starts as a candidate and
becomes verified only when you supply evidence that the solution worked.

| Tool | Kind | What it does |
|---|---|---|
| `cognicore_record_experience` | write | Record a solved problem: the task, attempts that failed, what worked and why, plus the environment (Python version, framework, dependencies) it worked in. |
| `cognicore_verify_experience` | write | Promote a candidate experience to verified by attaching evidence, such as test results or command output. |
| `cognicore_recall_experience` | read | Find relevant past experiences before starting a task. Includes known failures, and can require verified ones only. |
| `cognicore_check_experience` | read | Check whether an experience still applies after your environment changed. |
| `cognicore_share_experience` | write | Copy verified experiences to another agent id, failure warnings included. On a hosted server the target must be your own account; any other id is refused. |

## Figma (opt-in: `figma`)

The one integration that calls a third-party API. `cognicore_figma_sync` requests your file from
`api.figma.com` and stores the design data in your memory; every other tool here then works from
that stored copy, with no token needed.

Pass your Figma personal access token as the `access_token` argument (`token` on `cognicore_fabric_sync_figma`). It is used for that request
only and is never stored. On the hosted server you must pass it explicitly — the
`FIGMA_ACCESS_TOKEN` environment variable is a deployment setting, not your token. Prefer a
read-only token, and revoke it when you are done.

| Tool | Kind | What it does |
|---|---|---|
| `cognicore_figma_sync` | external | Pull styles, components, variables and file metadata from a Figma file into memory. Takes the `file_key` from the file URL. |
| `cognicore_figma_recall` | read | Return the stored design tokens, typography, colors and variables as JSON. |
| `cognicore_figma_design_system` | read | Return recorded component mappings, project conventions and recorded mistakes. |
| `cognicore_figma_check_component` | read | Check whether a Figma component is already implemented, answering reuse, update or implement. |
| `cognicore_figma_record_implementation` | write | Record which code file implements a Figma component, so later work can reuse it. |
| `cognicore_figma_recommend` | read | Translate stored tokens into instructions for a target tool (`cursor`, `claude`, `elevenlabs`). |

## ElevenLabs preferences (opt-in: `elevenlabs`)

**These tools store and recommend voice settings. They do not call the ElevenLabs API and do not
generate audio.** Use them alongside ElevenLabs' own MCP server or your own API calls: ask
`cognicore_elevenlabs_recall` for settings, generate the audio yourself, then report the outcome
back with `cognicore_elevenlabs_learn` and `cognicore_elevenlabs_feedback`. Over time the stored
ratings make `cognicore_elevenlabs_recommend` more useful. A `voice_id` you pass is stored as given
and is not checked against your ElevenLabs account.

| Tool | Kind | What it does |
|---|---|---|
| `cognicore_elevenlabs_sync` | write | Store voice preferences: `voice_id`, stability, similarity boost, style, speed, model, content type, audience, tone, and custom pronunciations. |
| `cognicore_elevenlabs_recall` | read | Return the stored preferences as ready-to-use API parameters, optionally with usage patterns. |
| `cognicore_elevenlabs_learn` | write | Record that a generation happened, returning a `generation_id` to attach feedback to. |
| `cognicore_elevenlabs_feedback` | write | Attach a rating (1–5), engagement percentage and audience comments to a `generation_id`. |
| `cognicore_elevenlabs_recommend` | read | Recommend a voice and settings from past outcomes and feedback. |

## Cognitive Fabric (opt-in: `figma`)

Derives semantic rules from what you have stored and restates them for the tool you are using.

| Tool | Kind | What it does |
|---|---|---|
| `cognicore_fabric_recommend` | write | Return the active rules and recommendations, translated for a named tool and task. |
| `cognicore_fabric_sync_figma` | external | Sync a Figma file into the Fabric so it can derive design rules from it. |

## Team memory (opt-in: `teams`)

`cognicore_team` and `cognicore_team_remove` share memory between a team's members. See
[Team memory](remote-mcp-server.md#team-memory).

## Not offered

The memory marketplace functions in `cognicore/connectors/remote.py` (listing memories for sale,
discovery, purchase, valuation and reputation) are not registered as tools, so no server offers them
whatever `COGNICORE_TOOLSETS` says.
