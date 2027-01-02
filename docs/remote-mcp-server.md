# Remote MCP server (Claude connector)

`cognicore/connectors/remote.py` is the hosted MCP server behind the CogniCore Claude connector and the `cognicore-memory` plugin. Users sign in with Google or GitHub, and each account gets its own memory database.

This page covers sign-in, configuration and deployment. For what the server's tools do (10 by default, more in opt-in groups), see [the tool reference](mcp-tools.md).

The server stores only what a tool call passes it. No tool accepts the conversation or its transcript, and nothing is saved unless a tool that writes is called.

## How sign-in works

The server is its own OAuth 2.1 authorization server (`cognicore/connectors/oauth.py`) and hands the actual sign-in to Google or GitHub:

1. Claude calls the MCP URL without a token and gets `401` with a `WWW-Authenticate` header pointing at `/.well-known/oauth-protected-resource/...`.
2. Claude reads the metadata, registers itself at `/register`, and opens `/authorize` with PKCE.
3. The user sees a consent page with a button for each configured provider (Google first), and returns to `/oauth/google/callback` or `/oauth/github/callback`.
4. The server identifies the user and issues its own access and refresh tokens:
   - **Google:** OpenID Connect with only the `openid` scope, PKCE and a nonce. The server verifies the ID token (Google's signing keys, RS256 only, issuer, audience, authorized party, expiry, nonce), reads its `sub`, and sets `sub = google:<sub>`. No email or profile is requested, and no Google token is stored.
   - **GitHub:** the server reads the numeric GitHub ID, sets `sub = github:<id>`, and discards the GitHub token.
5. Every MCP call carries the access token; the server maps `sub` to `memory_<sha256(sub)>.db`.

Accounts are never linked or matched by email: `google:123` and `github:123` are different users with different databases. A person who signs in with Google one day and GitHub the next sees two separate memories, which the consent page says.

No user database or Supabase project is involved.

## Endpoints

| URL | Purpose |
|---|---|
| `/mcp/stream` | Streamable HTTP transport. Use this as the connector URL. |
| `/mcp/sse` | Legacy SSE transport, still supported by Claude but deprecated. |
| `/health` | Health check for the platform. |
| `PUT /sync/sessions`, `GET /sync/sessions?since=` | Session sync for `cognicore login` on local machines (`cognicore/sync.py`). The same bearer tokens as MCP; a handoff is at most 512 KB, and a newer revision always wins. |
| `GET /documents/upload`, `PUT /documents/upload?name=` | One-time document upload links (see below). The page is static; the PUT takes the file as the body and the link's token in the `X-CogniCore-Upload-Token` header. |

## Documents

`cognicore_add_document` adds a PDF, image, `.txt` or `.md` file (up to 25 MB) to the signed-in user's memory, split into sections that recall returns with the document's name and page.

Images, and PDF pages without a text layer (scans), are read with OCR on this server by Tesseract. The image carries only the Tesseract files it loads (about 28 MB, under `/opt/tesseract`); build with `--build-arg WITH_OCR=0` to leave them out. A dense A4 page takes about 5 seconds, so a document that needs OCR on more than `COGNICORE_INLINE_OCR_PAGES` pages is read in the background: the tool or upload returns at once, `cognicore_list_documents` shows it as being read (or why it failed), and it is searchable when done. At most 3 documents per account wait at a time; `COGNICORE_OCR_WORKERS` (default 1) read at once. Up to 100 scanned pages per PDF are read. With `COGNICORE_VISION_PROVIDER` set, images in which OCR finds little text are also described by a vision model. An image with nothing readable is refused, not stored empty.

- **Attached in ChatGPT:** the tool declares its `file` argument in `_meta["openai/fileParams"]`, so ChatGPT passes an attached file as a temporary download link. The server fetches it only over HTTPS, only from hosts in `COGNICORE_DOCUMENT_FILE_HOSTS` that resolve to public addresses, without following redirects, and reads at most 25 MB. ChatGPT has been reported to drop the file on a minority of calls; the tool then returns an upload link instead.
- **Any other app (and ChatGPT without a file):** the tool returns a link `<COGNICORE_PUBLIC_URL>/documents/upload#t=<token>`. The user opens it in a browser and picks the file. The token is signed with `COGNICORE_JWT_SECRET`, names one account, works once, expires after 15 minutes and only allows adding a document. It sits in the `#fragment`, which browsers do not send, so it never appears in proxy or server logs. Used links are recorded in `$COGNICORE_DATA_DIR/remote/upload_links.db` (pruned as they expire), so a link stays used across restarts.
- **claude.ai code execution:** Claude can send a file to the link from its sandbox only if the sandbox is allowed to reach this server's domain. Otherwise the user opens the link in a browser, which always works.

Sections are stored in the user's own database (`category = document:<name>`, `session_id = doc:<id>`); `cognicore_remove_document` deletes all of a document's sections. Each account holds at most `COGNICORE_MAX_DOCUMENTS` documents.

## Team memory

A shared memory that a team's members read and write from any of their AI apps (`cognicore/connectors/teams.py`). The tools are in the opt-in `teams` toolset: list it in `COGNICORE_TOOLSETS` (or set `all`) to offer them, since every tool's definition costs every user tokens on every turn.

- `cognicore_team`: share facts to a team (owners and editors; secrets are redacted first), create a team, create a single-use invite code (owners; valid 7 days, stored hashed), join with a code, list teams and members, change roles (owners), read the audit log.
- `cognicore_team_remove`: leave, remove a member (owners), or delete the team with its shared memory, members, invites and log (owners).
- `cognicore_recall` searches the user's teams too and labels those results with the team and who shared them; personal and team results share one `top_k`, so recall returns no more results than before. `cognicore_forget("team:<team>:<id>")` deletes a team memory (owners any, editors their own).
- `cognicore_remember`, `cognicore_recall` and `cognicore_forget` keep their signatures and descriptions, so people who do not use teams pay no extra tokens; recall output for them is unchanged.
- **Session handoffs** (`cognicore_team` actions, no new tools or parameters):
  - `handoff` copies one of the user's own saved sessions to the team: its goal, state, decisions, open tasks and exact values. Owners and editors can do this. `text` is a session id or topic; without it, the latest session is shared. Secrets are redacted again. Only the project's folder name is kept, never its full path. Sharing the same session again updates the team's copy if the session changed, and does nothing otherwise.
  - `handoffs` lists the team's handoffs with who shared each.
  - `resume` returns one for a teammate's agent to continue from, headed with who shared it. Any member can resume. `text` is a handoff id or topic; without it, the newest is returned.
  - `unshare` removes a handoff. Owners can remove any; editors only their own.
  - Recall finds a handoff's facts labelled with the team and the sharer.
  - At most 500 handoffs per team. Each share and unshare is in the audit log.
- **Shared facts stay current.** `share` merges facts the way `cognicore_remember` does (`cognicore/memory/consolidate.py`):
  - A fact the team already has is not stored again. The reply names the existing id, and nothing is added to the audit log.
  - A fact whose values changed ("Staging runs on port 8000" → "… 8100") replaces the old one, whoever shared it. The old fact is kept but marked replaced. Recall shows the new version in its place, or the old one labelled outdated (with the replacement's `team:` id) when only the old one matches.
  - Names and identifiers never count as changed values, so "ticket ENG-4127" and "ticket ENG-4128" stay two facts.
  - When a share replaces a value a teammate shared after the sharer's last look at `news`, the reply says so and quotes that value ("Note: … replaced a value Alice shared on 2027-01-02, after your last look at the team's news: …"). The share still happens, because it may be a deliberate change; the note catches an agent working from an old value.
- **`recall`** (`team`, `text`: the query, optional `category`) searches one team's memory only: not the user's other teams, and not their personal memory. Any member can use it.
- **`news`** (`team`, or empty for all the user's teams) lists what teammates did since the user's last look:
  - facts shared, in their current version, marked `[updated, was "<old value>"]` when they replaced one;
  - handoffs shared or updated, and documents shared (once per document, not per section);
  - people who joined, left or were removed.
  - The user's own actions are left out. At most 10 are listed per team, and the rest are counted. Asking counts as a look, so the same updates are not listed again. The first time, the newest are listed.
  - Each member's last look is stored in `teams.db` (`seen`). It is removed when they leave or the team is deleted.
- **Team documents.** `share_document` (`team`, `text`: the id `cognicore_list_documents` shows; editors and owners) copies one of the user's own documents into the team's memory, section by section, with secrets redacted. The team's `recall` then finds its sections with the document name and page. `documents` (`team`; any member) lists them with who shared each; `unshare_document` (`team`, `text`: document id) removes one (owners any, editors their own). Sharing the same document again adds nothing. At most 200 documents per team.
- **Linked tools** (`cognicore/connectors/team_links.py`): a team's owner links where the project lives, and what happens there reaches that team's `news` and `recall`, and no other team's.
  - `link` (`team`, `text`; owners) takes:
    - GitHub: `github owner/repo` or a github.com URL;
    - Figma: a figma.com file URL or `figma <file key>`;
    - Slack: a channel link (`https://<workspace>.slack.com/archives/C…`) or `slack <channel id> [name]`;
    - Linear: a team URL (`https://linear.app/<org>/team/ENG/…`) or `linear ENG`;
    - Jira: a URL on the project's site (`https://acme.atlassian.net/browse/PAY-1` or `…/jira/software/projects/PAY`).
  - It returns a webhook URL (`$COGNICORE_PUBLIC_URL/hooks/teams/<link id>`) and setup steps. GitHub and Figma get a secret made by this server, shown once (GitHub repository Settings > Webhooks, events "Pull requests" and "Releases"; Figma `POST /v2/webhooks` with `context: "file"`, one webhook per event type, the secret as `passcode`). Unlink and link again for a new one.
  - Slack, Linear and Jira make their own signing secret. The reply links to a single-use page (`/hooks/teams/secret`, valid 30 minutes) where the owner pastes it, so it never passes through a chat. Until then the link answers 409. `secret` (`team`, `text`: link id; owners) gives a new page, to rotate the secret. Saving checks again that the user still owns the link's team.
  - `links` (`team`; any member) lists links without secrets, and which are still waiting for one. `unlink` (`team`, `text`: link id; owners) stops the webhook; what it added stays, shown as from "an unlinked tool".
  - Only events that change what a teammate should know are kept:
    - GitHub: a pull request merged, a release published;
    - Figma: a version saved with a name, a library published, a Dev Mode status change, a file deleted;
    - Slack, in the linked channel: a message pinned, a person's message that starts with "Decision:" (or "Decided:");
    - Linear: an issue of the linked team moved to a completed or canceled state, with its description ("It asked for: …");
    - Jira: an issue of the linked project moved to a status in the Done category, with its description.
  - Everything else is acknowledged and dropped: pushes, comments, opened pull requests, unnamed versions, other Slack messages, bots' and edited messages, other Linear states. One Slack app or Linear webhook may serve several channels or teams, so their events for other channels or teams are dropped, not refused, which would make those tools retry.
  - `POST /hooks/teams/<link id>` needs no sign-in. Each delivery must carry the link's secret: GitHub's `X-Hub-Signature-256` or Jira's `X-Hub-Signature` HMAC, Figma's `passcode`, Slack's `X-Slack-Signature` over `v0:<timestamp>:<body>`, or Linear's `Linear-Signature`. Slack and Linear deliveries more than 5 minutes old are refused. A delivery must name the linked repository, file or project, or it is refused (401 or 403; an unknown link is 404). Slack's URL check (`url_verification`) is answered with its challenge once signed. A delivery seen in the last 7 days is dropped (GitHub, Linear and Jira delivery ids, Slack's `event_id`). Each link keeps at most 200 events a day (429 after that), and bodies over 2 MB are refused. Event text has secrets redacted and is capped at 600 characters.
  - Links and recent delivery ids are kept in `teams.db` (`links`, `link_deliveries`). The secrets are stored as given, because checking a signature needs them; protect the data folder accordingly. Deleting the team removes its links.
  - Deliveries are rate-limited per IP like other unauthenticated requests (`COGNICORE_RATE_LIMIT_IP`). GitHub sends from shared addresses, so a very busy server may need a higher limit.
- **Team news for local agents.** `GET /sync/team-news` (same OAuth access token as `/sync/sessions`) returns `{"teams": [{"team", "team_id", "updates"}], "text"}`: per team, how many updates teammates shared since the user's last look, and the `news` text for the teams with any. With `?mark=true` it counts as a look. It is empty where the server offers no team tools. A Claude Code or Codex session-start hook can show `text`; the hook itself lives in the plugin.
- Where the `teams` toolset is offered, `cognicore_resume_session` (text format) ends with one line naming the user's teams that have updates, such as "Team updates since your last look: Acme (3)." It only counts them, and marks nothing as seen. People in no team, and servers without team tools, see no change.

Roles: owner, editor, viewer. Each team's memory is its own database (`team_<hash>.db`); the registry of teams, members, invites and the audit log is `teams.db`, both under `$COGNICORE_DATA_DIR/remote`. Every operation takes the signed-in user from the request and checks membership; a team the user is not in is reported as not found. Limits: 20 teams created per user, 50 members per team, 20 unused invites per team.

## Environment variables

| Variable | Required | Value |
|---|---|---|
| `COGNICORE_JWT_SECRET` | Yes | Long random string, e.g. `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Changing it signs everyone out. |
| `GITHUB_CLIENT_ID` | Yes | From the GitHub OAuth App. |
| `GITHUB_CLIENT_SECRET` | Yes | From the GitHub OAuth App. |
| `GOOGLE_CLIENT_ID` | No | From the Google OAuth client. Google sign-in is offered only when this and the secret are set. |
| `GOOGLE_CLIENT_SECRET` | No | From the Google OAuth client. |
| `COGNICORE_PUBLIC_URL` | Yes | Public origin, e.g. `https://mcp.cognicoree.tech`. Must match the origin of the provider callback URLs. |
| `COGNICORE_DATA_DIR` | Set by the Dockerfile | `/data/cognicore`. Memories go to `$COGNICORE_DATA_DIR/remote`, so mount a persistent volume at `/data`. |
| `COGNICORE_USE_SEMANTIC` | No | `0` to skip loading sentence-transformers. When it loads, search fuses keyword and embedding rankings (RRF), embeds memories when they are saved, and embeds older memories a batch per search (or all at once with `SQLiteMemoryBackend.backfill_embeddings()`). |
| `COGNICORE_EMBEDDINGS` | No | Embedding provider for search: `auto` (default: sentence-transformers if installed, then MiniLM (float16) on ONNX Runtime, then model2vec), `onnx`, `model2vec`, `sentence-transformers` or `off`. The hosted image installs none of them today, so it searches by keyword. |
| `COGNICORE_EMBEDDINGS_DOWNLOAD` | No | `0` stops the server from downloading a missing embedding model in the background. |
| `COGNICORE_MAX_DOCUMENTS` | No | Documents per account. Default `100`. |
| `COGNICORE_DOCUMENT_FILE_HOSTS` | No | Comma-separated host suffixes the server may download attached files from. Default `oaiusercontent.com,openai.com`. |
| `COGNICORE_IMAGE_OCR` | No | `0` turns off OCR of images and scanned PDF pages. On by default; it runs on this server and nothing leaves it. |
| `COGNICORE_OCR_LANG` | No | Tesseract languages, e.g. `eng+deu` (each needs its `tesseract-ocr-<lang>` package). Default `eng`. |
| `COGNICORE_INLINE_OCR_PAGES` | No | Documents needing OCR on more pages than this are read in the background. Default `2`. |
| `COGNICORE_OCR_WORKERS` | No | Background OCR jobs run at once. Default `1`, so OCR never takes over the server's CPU. |
| `COGNICORE_VISION_PROVIDER` | No | `anthropic` to have Claude describe images that OCR cannot read (diagrams, charts, photos). Off by default. When on, those images are sent to Anthropic and each costs an API call; update the privacy policy before turning it on. |
| `COGNICORE_VISION_MODEL` | No | Vision model. Default `claude-haiku-5-5`. |
| `COGNICORE_VISION_WHEN` | No | `little_text` (default): describe an image only when OCR found under 200 characters. `always`: describe every image. |
| `ANTHROPIC_API_KEY` | With vision | API key for `COGNICORE_VISION_PROVIDER=anthropic`. |
| `COGNICORE_EXTRA_REDIRECT_URIS` | No | Comma-separated extra OAuth redirect URIs accepted at `/register`, on top of Claude's callbacks and RFC 8252 loopback. Add one per MCP client that needs to register dynamically — e.g. `https://connect.smithery.ai/oauth/callback` for Smithery. |
| `COGNICORE_TOOLSETS` | No | Comma-separated tool groups to offer (`memory`, `session`, `documents`, `experience`, `figma`, `elevenlabs`, `teams`) or `all`. Default: `memory,session,documents`; the others are opt-in. The marketplace is not registered and cannot be turned on here. |
| `COGNICORE_FIGMA_WEBHOOK_PASSCODE` | No | Turns on `POST /webhooks/figma`, which stores Figma file-change events. Off (404) when unset. Use the same value as the `passcode` you give Figma when creating the webhook; events without it are refused with 403. |
| `COGNICORE_RATE_LIMIT_USER` | No | Requests per minute per signed-in user. Default `120`; `0` turns it off. |
| `COGNICORE_RATE_LIMIT_IP` | No | Requests per minute per IP address for requests without a valid token (sign-in steps, scans). Default `120`; `0` turns it off. Signed-in users are never limited per IP, because Claude and ChatGPT share IP ranges. |

## GitHub OAuth App

GitHub → Settings → Developer settings → OAuth Apps → New OAuth App:

- **Homepage URL:** `https://mcp.cognicoree.tech`
- **Authorization callback URL:** `https://mcp.cognicoree.tech/oauth/github/callback`

The callback URL must use the same origin as `COGNICORE_PUBLIC_URL`.

The server code runs with Google alone, GitHub alone, or both; the authorization server is
switched off only when neither is configured, and each provider's routes return `404` when it is
not. `deploy/docker-compose.yml` requires the GitHub variables and treats the Google ones as
optional, so production keeps working if Google is not set up.

## Google OAuth client

In the [Google Cloud Console](https://console.cloud.google.com/), in a project for CogniCore:

1. **APIs & Services → OAuth consent screen** (Google Auth Platform → Branding/Audience).
   - User type **External**.
   - App name `CogniCore Memory`, support email, app home page `https://cognicoree.tech`,
     privacy policy link (the published `PRIVACY.md`), and authorized domain `cognicoree.tech`.
   - **Data access / scopes:** add nothing. The server asks only for `openid`, which needs no
     verification and shows users the shortest possible Google consent screen.
2. **APIs & Services → Credentials → Create credentials → OAuth client ID**, application type
   **Web application**, with these **Authorized redirect URIs**:
   - `https://mcp.cognicoree.tech/oauth/google/callback`
   - `http://localhost:8000/oauth/google/callback` (local development; better in a separate
     development client)
3. Put the client ID and secret in `deploy/.env` as `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.
4. **Audience → Publish app**, moving it from **Testing** to **In production**. While an app is in
   Testing, only listed test users can sign in and their sign-ins expire after 7 days, which
   signs them out of CogniCore.

Changing `deploy/docker-compose.yml` or `deploy/.env` is a host-level change, so it is deployed by
a person rather than by the automatic deploy (see below). After editing `deploy/.env`, restart the
server with `docker compose ... up -d` for the new values to take effect.

For tests and staging, `COGNICORE_GOOGLE_AUTHORIZE_URL`, `COGNICORE_GOOGLE_TOKEN_URL` and
`COGNICORE_GOOGLE_JWKS_URL` replace Google's endpoints. Leave them unset in production.

## Deploying on a VM (Docker Compose)

Production runs on a single Linux VM with `deploy/docker-compose.yml`: the server plus Caddy, which terminates TLS with an automatic Let's Encrypt certificate and passes the client address in `X-Real-IP`.

1. Attach a data disk and prepare the host (Docker, swap, firewall, disk mounted at `/mnt/cognicore-data`):

   ```bash
   sudo bash deploy/setup-host.sh /dev/sdb
   ```

   SQLite needs a local filesystem; do not put the data directory on SMB or NFS, and turn off host disk caching.

   This step also installs `deploy/logrotate-docker.conf` as `/etc/logrotate.d/cognicore-docker`, which deletes container logs after 14 days. Caddy's access log records visitor IP addresses, and `PRIVACY.md` promises that window, so an existing host needs the same file installed:

   ```bash
   sudo install -m 644 deploy/logrotate-docker.conf /etc/logrotate.d/cognicore-docker
   ```
2. Copy `deploy/.env.example` to `deploy/.env`, fill in the variables above, and `chmod 600` it.
3. Point an `A` record for `mcp` at the VM's public IP. Keep the Cloudflare proxy off (DNS only); if you turn it on, Caddy must forward `CF-Connecting-IP` instead, or the rate limiter sees Cloudflare's address.
4. Start it:

   ```bash
   docker compose -f deploy/docker-compose.yml --env-file deploy/.env up -d --build
   ```

5. Verify:

   ```bash
   python scripts/checks/verify_remote_mcp.py https://mcp.cognicoree.tech
   ```

6. In Claude, add a custom connector with URL `https://mcp.cognicoree.tech/mcp/stream` and sign in with Google or GitHub.

`railway.toml` is kept for platforms that build from the Dockerfile; set the variables and mount a volume at `/data` there instead.

## Automatic deploys

Merging to `main` deploys the server. Nobody needs access to the VM.

A systemd timer on the VM runs the deploy script every 3 minutes. When `main`
has a new commit, it:

1. **holds** the commit if it changes anything under `deploy/` other than
   `requirements.in` / `requirements.txt`. Those files set the container's
   confinement and the host's configuration, so a person deploys them (below);
2. reads the workflow runs for that exact commit and continues only if
   `.github/workflows/ci.yml`, run by the push to `main` of this repository,
   **succeeded**. A result from any other workflow, a fork, a pull request or a
   manual run does not count, and other workflows (Pages, dashboards, scanners)
   cannot block a deploy. If CI is still running it waits for the next tick;
3. checks the exact commit out and runs `docker compose up -d --build`;
4. waits up to 4 minutes for the container's health check, then requests
   `https://$COGNICORE_DOMAIN/health`. If either fails it restores the previous
   commit, checks that *it* is healthy, and does not try the failed commit
   again until a newer one lands or someone runs `--retry`.

Git runs as the checkout's owner rather than root, and a deploy stops before
anything restarts if a source file is unreadable to the container's user.

### What this does and does not protect

- The VM pulls. No port is opened for GitHub and no credential is stored in
  GitHub or on the VM; the CI lookup is unauthenticated because the repository
  is public.
- Root runs a copy of the script installed in `/usr/local/sbin`, not the one in
  the checkout, so a commit cannot change what root executes.
- Git runs with hooks and fsmonitor disabled, so the checkout's own config
  cannot make root run anything.
- **Anyone who can merge to `main` can change the code running in the
  container**, which holds every user's memories and the server's secrets. That
  is the remaining trust boundary, and it is protected only by GitHub account
  security: require two-factor authentication for the organization, and protect
  `main` so it accepts only reviewed pull requests whose CI passed.

### Is my merge live?

Every commit on `main` gets a **deploy/live** status, set by the *Deployed*
workflow (`.github/workflows/deployed.yml`). After CI passes it reads
`https://mcp.cognicoree.tech/health`, which reports the running commit, for up
to 15 minutes:

- **success**: that commit, or a later one containing it, is live;
- **failure**: it is not, with the likely reason: held because it changes
  `deploy/`, rolled back, or the server did not answer. GitHub notifies whoever
  merged it;
- **error**: CI failed, so it was never deployed.

Nobody needs VM access to answer "is it live?".

### Install it (once)

The first deploy runs through the script too, so it gets the same health check
and rollback. Do not `git pull` first: the script would see the checkout at
`main` and report it as already deployed.

```bash
cd /opt/cognicore-env && git fetch origin main
git show origin/main:deploy/auto-deploy.sh > /tmp/cognicore-deploy
sudo install -o root -g root -m 0755 /tmp/cognicore-deploy /usr/local/sbin/cognicore-deploy
for unit in cognicore-deploy.service cognicore-deploy.timer; do
    git show "origin/main:deploy/systemd/$unit" | sudo tee "/etc/systemd/system/$unit" >/dev/null
done
sudo systemctl daemon-reload
sudo cognicore-deploy --dry-run --allow-infra   # what it would deploy
sudo cognicore-deploy --allow-infra             # the first deploy
sudo systemctl enable --now cognicore-deploy.timer
```

`--allow-infra` is needed here because the commits being deployed add the
deploy files themselves.

### Deploy a held change

The journal shows which files caused the hold. Read the diff, then deploy it:

```bash
cd /opt/cognicore-env && git fetch origin main
git diff HEAD origin/main -- deploy/
sudo cognicore-deploy --allow-infra
```

If the change is to `deploy/auto-deploy.sh` or `deploy/systemd/`, reinstall
them first with the `git show` lines from "Install it".

### Operate it

| Task | Command |
|---|---|
| Watch deploys | `journalctl -u cognicore-deploy -f` |
| Last result | `systemctl status cognicore-deploy` |
| Next check | `systemctl list-timers cognicore-deploy.timer` |
| Deploy now | `sudo systemctl start cognicore-deploy` |
| Pause deploys | `sudo systemctl stop cognicore-deploy.timer` |
| Resume deploys | `sudo systemctl start cognicore-deploy.timer` |
| Retry a commit whose deploy failed | `sudo cognicore-deploy --retry` |

### If a deploy fails

The journal ends with one of:

- `rolled back to <sha>; the server is running it`: users are unaffected. Find
  the cause with `sudo docker compose -f deploy/docker-compose.yml --env-file deploy/.env logs mcp`
  and merge a fix; the next commit deploys normally.
- `ROLLBACK FAILED - THE SERVER IS DOWN`: stop the timer
  (`sudo systemctl stop cognicore-deploy.timer`), read the same logs, and
  restore by hand.

To withdraw a bad commit that passed CI, revert it on `main`; the revert
deploys like any other commit.

## Testing locally

`tests/test_remote_oauth.py` covers the OAuth flow with GitHub stubbed out, and
`tests/test_remote_google_oauth.py` covers Google sign-in against a fake Google that signs its own
ID tokens. To run the server locally:

```bash
COGNICORE_JWT_SECRET=dev-secret GITHUB_CLIENT_ID=... GITHUB_CLIENT_SECRET=... \
GOOGLE_CLIENT_ID=... GOOGLE_CLIENT_SECRET=... \
COGNICORE_PUBLIC_URL=http://localhost:8000 \
uvicorn cognicore.connectors.remote:app --port 8000
```

A local GitHub OAuth App needs the callback `http://localhost:8000/oauth/github/callback`, and a
Google client the redirect URI `http://localhost:8000/oauth/google/callback`. Either provider can
be left out.
