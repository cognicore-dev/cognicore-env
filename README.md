# CogniCore

<!-- mcp-name: io.github.cognicore-dev/cognicore-env -->

**Local-first session memory for Claude Code and Codex**

Start a fix in Claude Code. Open Codex in the same project and it can pick up the ticket, the reasoning behind your last change, and the test you still need to write. CogniCore saves that handoff locally without a model API key.

[![PyPI](https://img.shields.io/pypi/v/cognicore-env)](https://pypi.org/project/cognicore-env/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](https://pypi.org/project/cognicore-env/)
[![Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

[Quickstart](#quickstart) · [How it works](#how-it-works) · [Documents and images](#documents-and-images) · [Integrations](#integrations) · [Python SDK](#python-sdk) · [Benchmarks](#benchmarks)

## Quickstart

With Python 3.10+ and either Claude Code or Codex installed, run:

```bash
pipx install "cognicore-env[mcp]"
cognicore install
```

1. Restart Claude Code or Codex. In Codex, run `/hooks` and trust the CogniCore hooks.
2. Work in a project and leave a concrete follow-up, such as “The CSV export handles empty rows. Next, add a regression test for trailing blank lines.” End the session.
3. Open a new session from the same project directory, in either agent. Ask “What should I do next?” The startup brief should include the follow-up and the work that led to it.

If you use uv, install the CLI with `uv tool install "cognicore-env[mcp]"`. Use `cognicore install --agent codex` to set up just Codex, or `cognicore install --dry-run` to preview the installer. [Claude Code marketplace setup and hook configuration](plugins/cognicore/README.md).

**Only want the MCP tools in Claude Code?** Skip the hooks and add the server with one command. You get the memory tools but not automatic capture and resume. Don't run this as well as `cognicore install`, which already registers the server.

```bash
# Local server: memory stays on this machine (needs uv)
claude mcp add cognicore -- uvx --from "cognicore-env[mcp]==0.13.0" cognicore-mcp

# Hosted server: shared with claude.ai, Desktop and mobile (sign in with GitHub)
claude mcp add --transport http cognicore https://mcp.cognicoree.tech/mcp/stream
```

For Cursor, VS Code, Cline and Windsurf, see [Other MCP clients](#other-mcp-clients).

[![Demo showing a Claude Code session handing off work to Codex](docs/launch/kit/cognicore-demo.gif)](docs/launch/kit/cognicore-demo.mp4)

## How it works

1. **Capture.** At the end of a coding session, hooks extract decisions, open tasks, facts, and exact values such as ticket IDs and file paths. The default extractor uses rules. Model-based compression is optional.
2. **Resume.** When you reopen the project, the startup hook supplies a brief with a default budget of 700 tokens.
3. **Recall.** The agent can use `cognicore_recall` to look up details left out of the brief.

### Recall that costs fewer tokens

`cognicore_recall` removes duplicate results and adds neighbouring context only inside a hard token cap: the cost of a plain search for the same `top_k`. Its first results are always the ones a plain search would return, so recall never gets worse to save tokens. On LongMemEval this raised recall by 2.4 points (oracle set) and 1.6 points (S set) while using 19% and 12% fewer tokens.

Pick how much context comes back with the `mode` argument, or set a default with `COGNICORE_RECALL_MODE`:

| Mode | Returns | Use it for |
| --- | --- | --- |
| `lean` | Short excerpts, stitched by session, inside a budget | The fewest tokens |
| `standard` (default) | Full results, deduplicated, with nearby context inside the cap | Everyday use |
| `rich` | Twice as many results | Hard or broad questions |

`COGNICORE_COMPACT_RECALL=0` returns plain search results.

### Search by meaning, without PyTorch

Search fuses keyword ranking (SQLite FTS5) with embeddings, so "how do we retry failed payments?" finds "billing retries failed charges three times". The `[mcp]` install runs the MiniLM model (float16) directly on ONNX Runtime: about 57 MB of packages plus a 43 MB model, instead of a PyTorch install. The local MCP server downloads the model once in the background on first start and uses keyword search until it is ready; run `cognicore models download` to fetch it now and `cognicore models status` to check. Saving never waits for the model: the servers embed new memories on a background thread, and a memory not yet embedded is still found by keyword. Vectors are stored as float16, about 0.75 KB per memory. A memory longer than the model reads (about 200 words) is ranked by its keywords, since its vector covers only the start. On the search benchmark (`scripts/bench_search.py`, 1,000 memories), paraphrased questions found the right memory in the top 5 for 93% of queries, against 43% with keywords alone, with searches around 25 ms.

`COGNICORE_EMBEDDINGS` chooses `auto` (default), `onnx`, `model2vec` (a 30 MB static model), `sentence-transformers` or `off`.

### Facts that change, and what was true when

Saving a fact that is already stored adds nothing. Saving the same sentence with a new value ("Staging deploys on Mondays" after "... on Fridays") stores it as an update: recall shows the new value, and the old one is kept and labelled outdated if it is the only match. Names and identifiers are never treated as values, so "the staging key" and "the prod key" stay two facts. `COGNICORE_CONSOLIDATE=0` turns this off.

Ask "as of" a date and recall answers from what was saved, and still true, by then: "which database did we use as of March 2026?", "the deploy day back in June", "the plan as of last week". Only `as of`, `as at` and `back in` count, so a date that is the subject of a question ("what caused the outage on 1 March?") still finds notes written later.

### File cards: agents stop re-reading files

When Claude Code or Codex reads a project file, the save hook records what the file is for and its outline. The next startup brief lists those files in its leftover budget, so the agent can skip re-reading a file it already learned. A card marks itself as changed when the file is edited. Cards stay in the local database; `COGNICORE_FILE_CARDS=0` turns them off. The `cognicore_file_card` and `cognicore_note_file` tools are in the opt-in `files` group of the local server (`COGNICORE_TOOLSETS`).

Local session memory lives in SQLite under `~/.cognicore/mcp`. Capture uses conversation text and edited file paths, and redacts detected secrets before saving. Open the read-only session viewer with `python -m cognicore.memory.viewer` from a Python environment where CogniCore is installed. [Storage, capture, and configuration](plugins/cognicore/README.md).

### What CogniCore stores and where it sends it

| You use | Stored | Sent off your machine |
| --- | --- | --- |
| The local plugin or `cognicore-mcp` (default) | Session handoffs in SQLite under `~/.cognicore/mcp`: goal, state, open tasks, decisions, facts, exact values and the paths of edited files. Never tool output, file contents or the model's thinking. | Nothing. |
| `cognicore login` (optional sync) | The same, plus a copy in your hosted account | The redacted handoff and the project folder's path, to `https://mcp.cognicoree.tech`. Never the transcript. `cognicore logout` stops it. |
| The hosted connector (`/mcp/stream`) | What you ask it to remember, in your account | Everything sent to the connector goes to `https://mcp.cognicoree.tech`. Sign-in gives it only your GitHub user ID and username, or your Google account ID. |
| `COGNICORE_AI_COMPRESS=auto` (optional, off by default) | An AI summary added to long handoffs | The handoff, to Anthropic's API, with your own Anthropic credentials |
| `cognicore_add_document` on the hosted connector | The document's text, split into sections, in your account. Images and scanned pages are read with OCR on the server. | The file, to `https://mcp.cognicoree.tech`. Images go to Anthropic's API only if the server operator turns on vision. |
| `cognicore history sync enable --consent` (optional) | Your imported ChatGPT archive | A copy of that archive, to your hosted account |

Secrets detected in a handoff are redacted before it's saved or sent. `.cognicore/context.md` is never uploaded; it reaches other people only if you commit and push it. Full details for the hosted service are in [PRIVACY.md](PRIVACY.md).

CogniCore groups sessions by Git repository, including its subfolders and linked worktrees. Outside a repository, it uses the folder where the session started. A repository rooted in your home directory is ignored.

### Keep project decisions in Git

Save standing decisions and rules in `.cognicore/context.md`. CogniCore puts curated context first in the startup brief, and your team can review changes in pull requests.

```bash
cognicore project set goal "Make CSV exports reliable for large reports"
cognicore project add decision "Stream rows" --why "Keep memory usage bounded"
cognicore project add rule "Test empty exports and trailing blank lines"
cognicore project list
```

Run `cognicore project suggestions` to review proposals captured during sessions and `cognicore project accept <id>` to add one to the file.

## Documents and images

Store PDFs, text and Markdown files, images and scanned PDFs in memory. Recall then returns only the sections that answer the question, about 300 tokens each and never crossing a page: 87 to 99% fewer tokens than pasting the whole document.

```bash
pip install "cognicore-env[docs]"     # PDF support (pypdf)
cognicore docs add report.pdf notes.md
cognicore docs list
cognicore docs remove report.pdf
```

On the hosted connector, `cognicore_add_document`, `cognicore_list_documents` and `cognicore_remove_document` do the same:

- **ChatGPT:** attach the file in the chat. It is passed to the tool directly.
- **Claude and other apps:** the tool returns a one-time upload link. It works once, expires after 15 minutes and can only add a document to your account.
- **Images and scanned PDFs:** the server reads the text with Tesseract OCR. Scans longer than two pages are read in the background.

## Team memory (self-hosted, opt-in)

A self-hosted server can offer shared team memory: teams with owner, editor and viewer roles, single-use invite codes and an audit log. Members share facts with `cognicore_team`, and each member's recall includes the team's facts, labelled with the team and who shared them, within the same `top_k`. People without a team pay no extra tokens. Add `teams` to `COGNICORE_TOOLSETS` to offer it; `mcp.cognicoree.tech` does not. [Team memory](docs/remote-mcp-server.md#team-memory)

## Import historical conversations

Import a ChatGPT ZIP or JSON export to search original messages, reconstruct project decisions, and trace claimed outcomes back to their source. Historical records keep their original event times and live in a private local archive. [Retrospective Memory Engine tutorial](docs/history.md)

```bash
cognicore history import chatgpt-export.zip --consent --project DIPY
cognicore history search "DIPY optimization" --project DIPY
cognicore history timeline --project DIPY --kind decision
```

To sync your stored archive across devices, run `cognicore history sync enable --consent` once on the device holding it. Other devices with empty archives restore automatically after you sign in to the same account. [History sync setup](docs/history.md#sync-history-across-devices)

## Integrations

| If you use | Setup | How memory is accessed |
| --- | --- | --- |
| Claude Code or Codex | [Install the hooks](#quickstart) | Automatic capture and resume using a shared local store |
| Claude on web, desktop, or mobile | [Set up the hosted connector](#optional-hosted-sync) | Access hosted memory through the connector |
| Cursor, VS Code, Cline, Windsurf or another MCP client | [Copy the config for your client](#other-mcp-clients) | Use the memory tools from your client |
| Your own Python agent | [Install the SDK](#python-sdk) | Store and retrieve memory directly in your code |

### Optional hosted sync

Add `https://mcp.cognicoree.tech/mcp/stream` as a custom MCP connector in a compatible client and sign in with GitHub. To link your local Claude Code or Codex memory, run `cognicore login` and sign in with the same account. Sync sends the redacted handoff and can pull sessions saved through the connector.

Use `cognicore sync status` to check your connection and `cognicore sync` to sync manually. [Hosted MCP and self-hosting guide](docs/remote-mcp-server.md).

### Other MCP clients

Each client names its config fields differently, so copy the block for yours. Every block runs the **local** server, which keeps memory on your machine and needs [uv](https://docs.astral.sh/uv/) on your PATH. To use the **hosted** server instead, replace the `command` and `args` with the hosted entry shown under each block.

<details>
<summary><b>Cursor</b>: <code>~/.cursor/mcp.json</code>, or <code>.cursor/mcp.json</code> in a project</summary>

```json
{
  "mcpServers": {
    "cognicore": {
      "command": "uvx",
      "args": ["--from", "cognicore-env[mcp]==0.13.0", "cognicore-mcp"]
    }
  }
}
```

Hosted: `"cognicore": { "url": "https://mcp.cognicoree.tech/mcp/stream" }`
</details>

<details>
<summary><b>VS Code</b>: <code>.vscode/mcp.json</code> in a project, or run <b>MCP: Open User Configuration</b></summary>

VS Code uses `servers`, not `mcpServers`, and needs a `type`.

```json
{
  "servers": {
    "cognicore": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "cognicore-env[mcp]==0.13.0", "cognicore-mcp"]
    }
  }
}
```

Hosted: `"cognicore": { "type": "http", "url": "https://mcp.cognicoree.tech/mcp/stream" }`
</details>

<details>
<summary><b>Cline</b>: MCP Servers → Configure → <code>cline_mcp_settings.json</code></summary>

```json
{
  "mcpServers": {
    "cognicore": {
      "command": "uvx",
      "args": ["--from", "cognicore-env[mcp]==0.13.0", "cognicore-mcp"],
      "disabled": false
    }
  }
}
```

Hosted: `"cognicore": { "type": "streamableHttp", "url": "https://mcp.cognicoree.tech/mcp/stream" }`
</details>

<details>
<summary><b>Windsurf</b>: <code>~/.codeium/windsurf/mcp_config.json</code></summary>

```json
{
  "mcpServers": {
    "cognicore": {
      "command": "uvx",
      "args": ["--from", "cognicore-env[mcp]==0.13.0", "cognicore-mcp"]
    }
  }
}
```

Hosted: Windsurf calls the field `serverUrl`, so use `"cognicore": { "serverUrl": "https://mcp.cognicoree.tech/mcp/stream" }`
</details>

For any other client that takes a stdio config, use the Cursor block. To expose fewer tools, add `"env": { "COGNICORE_TOOLSETS": "memory,session,project" }` to the entry. The [hosted MCP tool reference](docs/mcp-tools.md) lists the tools available through the hosted connector and their side effects.

## Python SDK

```bash
pip install cognicore-env
```

Give an agent a searchable SQLite store for what worked, what failed, and why. This example opens the same database twice to show how a later run can recall an earlier result.

```python
from cognicore.memory.base import MemoryEntry
from cognicore.memory.sqlite_backend import SQLiteMemoryBackend

memory = SQLiteMemoryBackend("agent-memory.db")
memory.store(
    MemoryEntry(
        text="CSV export skips trailing blank lines when rows are streamed.",
        category="csv-export",
        correct=True,
    )
)

# A later run can open the same database.
memory = SQLiteMemoryBackend("agent-memory.db")
for result in memory.search("CSV export", top_k=3):
    print(result.entry.text)
```

SQLite search works with the base package. The `[memory]` extra adds dependencies for embedding-based retrieval, and `[mem0]` adds dependencies for signed memory transfer bundles. See the [Python API](docs/api_reference.md), [runnable examples](examples/README.md), and [experience transfer guide](docs/experience-transfer.md) for reflection, replay, and verified memory sharing.

## Benchmarks

### Coding-session handoff

In the November 1, 2026 audit, both CogniCore and Claude-Mem 15.7.0 completed all three deferred follow-ups in each route. The harness withheld the prior transcript and simulated both products’ Codex startup hooks by running their hook commands and passing their output to Codex.

| Handoff | Memory system | New tokens | Memory ready | Recall |
| --- | --- | ---: | ---: | ---: |
| Claude Code → Claude Code | CogniCore | 52,609 | ~1 s | 24/24 |
| Claude Code → Claude Code | Claude-Mem | 215,888 | 70–80 s | 24/24 |
| Claude Code → Codex | CogniCore | 60,310 | ~1 s | 23/24 |
| Claude Code → Codex | Claude-Mem | 146,520 | 80–130 s | 24/24 |

New token counts include background processing. The audit covers three tasks per route and one run per task. [Method, scoring notes, and full results](docs/transfer-audit.md#head-to-head-with-claude-mem-on-current-versions-2026-11-01).

### LongMemEval retrieval

On the repository’s LongMemEval evaluation, multi-hop retrieval reached **85.2% strict recall with five chunks** versus **78.8%** for the zero-shot baseline. Both reached 95.0% at 20 chunks. [Evaluation setup, results, and reproduction steps](docs/benchmarks.md).

Compact recall on all 1,000 LongMemEval questions, compared with plain search at the same `top_k`:

| Set | Recall | Tokens |
| --- | ---: | ---: |
| Oracle | +2.4 points | −19% |
| S | +1.6 points | −12% |

Reproduce with `benchmarks/longmemeval/compare_recall.py`.

### Answer-accuracy gate

`benchmarks/answers/answer_gate.py` checks what a model answering from recall would actually see: across 53 questions (exact lookups, keywords, paraphrases, updated values, "as of" dates, repeated and look-alike facts) among 1,000 other memories, the recalled text must contain the right answer and must not present an outdated value as current. It runs offline with keyword search, and CI fails if accuracy for any kind of question drops or tokens per recall rise by more than 5% against `benchmarks/answers/baseline.json`. Keyword search answers 100% of every kind except paraphrases (43%); that is what the embeddings above are for.

## Documentation and support

- [CLI and configuration](plugins/cognicore/README.md) · [Architecture](docs/architecture.md) · [Integrations guide](docs/integrations.md)
- [Contributing](CONTRIBUTING.md) · [Report an issue](https://github.com/cognicore-dev/cognicore-env/issues) · [Project website](https://www.cognicoree.tech)

## Launches

<p>
  <a href="https://www.producthunt.com/products/cognicore/launches/cognicore-2?embed=true&amp;utm_source=badge-featured&amp;utm_medium=badge&amp;utm_campaign=badge-cognicore-2"><img src="https://api.producthunt.com/widgets/embed-image/v1/featured.svg?post_id=1284310&amp;theme=light&amp;t=1795502699738" alt="CogniCore on Product Hunt" width="250" height="54"></a>
  <a href="https://peerlist.io/kaushalt268/project/cognicore--memory-that-follows-you-between-ai"><img src="docs/launch/kit/peerlist-launch.png" alt="CogniCore on Peerlist Launchpad" width="250" height="131"></a>
</p>

## Program membership

<a href="https://www.nvidia.com/en-us/startups/"><img src="docs/launch/kit/nvidia-inception.png" alt="NVIDIA Inception Program" width="250"></a>

## License

[Apache License 2.0](LICENSE). Built by [Kaushal Trivedi](https://www.linkedin.com/in/kaushal-trivedi-4450a8265), [Durvesh Bhadgaonkar](https://www.linkedin.com/in/durvesh-bhadgaonkar), and [Hassaan Tole](https://www.linkedin.com/in/hassaan-tole/).
