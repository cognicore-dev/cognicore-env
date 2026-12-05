# CogniCore Privacy Policy

**Effective date:** 5 December 2026

This policy explains what data the hosted CogniCore service collects, how it is used, and the choices you have. It covers the hosted MCP server at `https://mcp.cognicoree.tech`, which is what you use when you connect CogniCore to Claude, ChatGPT or another AI app.

It does **not** cover the open-source `cognicore-env` Python package when you run it yourself. In that case your data stays on your own machine and nothing is sent to us.

## In short

Historical ChatGPT archives imported through the Retrospective Memory Engine live in a separate SQLite database. When you explicitly enable history sync, the hosted service stores a copy of the archive as imported in your signed-in account so your other devices can restore it. This includes source messages, derived claims, attachment references, and verification receipts. [History sync, redaction, and deletion](docs/history.md#sync-history-across-devices)

- You sign in with Google or GitHub. With Google we receive **your Google account ID only**, not your name, email, contacts, Drive or any other Google data. With GitHub we keep your **GitHub user ID and username** only, not your email, repositories or private data.
- We store **what you ask CogniCore to remember**, in a database that belongs to your account alone.
- We **do not sell** your data, show ads, use analytics trackers, or use your data to train AI models.
- You can delete individual memories at any time, and ask us to delete everything.

## What we collect

**1. Your sign-in identity.** When you connect, you sign in with Google or with GitHub. The two are kept apart: signing in with each gives you two separate CogniCore accounts, and we never link them, including by email address.

*If you sign in with Google:* we ask Google only to confirm who you are (the `openid` permission), not for your name, email address, profile picture, contacts, Drive or any other data. Google tells us one thing: the numeric ID of your Google account, which does not reveal your name or email address. Your account inside CogniCore is identified as `google:<that ID>`. Google also gives us temporary tokens during sign-in; we use them once to confirm the ID and do not store them.

*If you sign in with GitHub:* We request no GitHub permissions beyond your public profile. GitHub returns that public profile, and we keep two things from it: your numeric GitHub user ID and your username. Your account inside CogniCore is identified as `github:<your user ID>`. GitHub gives us a temporary access token during sign-in; we use it once to read your ID and username, and do not store it.

**2. What you store through CogniCore's tools.** This is the content the service exists to keep for you, for example:

- facts and notes you ask it to remember
- session handoffs your AI app saves for you: the goal, current state, decisions, open tasks and facts it writes, not the conversation itself
- documents you add (PDF, image, text or Markdown files), split into sections. Text in images and scanned pages is read on our server; documents are not sent to any other service. If you attach a file in ChatGPT, our server downloads it from OpenAI's file storage.

The hosted service no longer offers its experience, Figma and ElevenLabs tools. Anything you stored with them earlier (recorded experiences, Figma design data, ElevenLabs voice preferences) stays in your account until you delete it or ask us to.

Two other features were removed. Session summaries that the hosted service saved automatically from long conversations remain in your account until you delete them: ask your AI app to recall them (they are labelled `conversation_summary`) and to forget them by ID, or ask us. Marketplace profiles and listings created before the marketplace was removed (your account ID, memory counts and categories, reputation, prices and any purchase records) remain on the server until you ask us to delete them; there is no longer a tool to remove them.

**Sessions synced from your computer, if you turn sync on.** If you run `cognicore login` on your computer, the CogniCore plugin for Claude Code and Codex also uploads each session's handoff to your account. That's the goal, current state, open tasks, decisions with their reasons, facts, exact values such as ticket IDs and versions, the paths of files mentioned, and the project folder's path. It is not the transcript. Secrets detected in it are redacted on your computer and again on our server. Until you sign in this way, the plugin sends us nothing. `cognicore logout` stops it.

**Project context stays on your computer.** `.cognicore/context.md` is a file in your repository, and each item in it records the date, who added it (your git `user.name`, or the agent's name) and the session it came from. Suggested items waiting for you to accept them are kept in `~/.cognicore/mcp/project_suggestions.json`, with a short hash of each item you accepted or dismissed so it isn't suggested again. Neither is uploaded to us. The file reaches other people only if you commit and push it.

**3. Not your conversations.** No CogniCore tool accepts your conversation or its transcript. The server receives only the arguments your AI app passes when it calls a tool, such as the text of a memory to save or a search query. The one exception is history sync, described at the top: if you turn it on, the ChatGPT archives you import, including their messages, are stored in your account.

**4. Technical data.** Server logs: our web server and app record the IP address, time, requested address, status code and any errors for each request. We keep them on our own server for up to 14 days to run and secure the service. We set one short-lived sign-in cookie (up to 10 minutes) and no analytics or advertising cookies.

## How we use it

Only to run the service:

- to sign you in and keep your session active
- to store your memories and return them to you when your AI app asks
- to keep the service secure and to fix problems

We do not sell your data, use it for advertising, or use it to train AI models.

## Where it is stored, and who can see it

Your memories are kept in a separate database for your account, named with a one-way hash of your account ID. Other users cannot read it. The service runs on servers operated by our hosting provider (currently Microsoft Azure, in South Korea), so your data may be stored and processed outside your country.

## Sharing

We share data only in these cases:

- **The AI app you use.** Results of the tools you call are returned to the app you connected (such as Claude or ChatGPT), and that app's own privacy policy applies to them.
- **Services that run CogniCore:**
  - Google and GitHub, for sign-in, depending on which you choose
  - our hosting provider (currently Microsoft Azure), which stores the data and runs the server
  - Cloudflare, which provides the domain name service for `cognicoree.tech` and hosts the website at <https://cognicoree.tech>
- **Sarvam AI (India), for sessions synced with `cognicore login`.** The hosted service currently uses Sarvam AI to shorten long synced sessions. When a session synced from your computer has a long handoff (about 3,000 tokens or more), our server sends the summary part of it to Sarvam AI to be rewritten: the goal, state, decisions, open tasks, facts and file paths, after secrets are redacted, up to about 6,000 tokens. It is not the transcript. The shorter version replaces it in your account, and every ID, version and path must still match the original. Sarvam's own privacy policy applies to that request. Tool calls made directly in claude.ai, ChatGPT or another AI app, including sessions saved there, are never sent to Sarvam AI. The request is sent over an encrypted (HTTPS) connection and obvious secrets such as keys and tokens are removed first; Sarvam receives the remaining text in readable form to produce the summary.
- **When required by law**, or to protect the service and its users from abuse.

## How long we keep it

- **Your memories:** until you delete them or ask us to delete your data.
- **Backups:** we copy the stored databases to our hosting provider's storage nightly, so the service can be restored after a failure, and each backup is deleted automatically after 30 days. Our storage provider can keep a deleted backup for up to 7 more days, so a memory you delete is gone from the live service immediately and from all backups within about 40 days.
- **Sign-in tokens:** expire automatically; access tokens after 1 hour, refresh tokens after 30 days.
- **Server logs:** deleted after 14 days.

If we shut the service down, we will delete the stored data.

## Your choices

- **Delete a memory or document:** ask your AI app to forget it (this uses the `cognicore_forget` or `cognicore_remove_document` tool).
- **Delete or export everything:** email us at the address below. If you signed in with GitHub, write from, or mention, that GitHub account. If you signed in with Google, we do not receive your email address and cannot look your account up by it, so tell us and we will work with you to identify the account. We will act on the request within 30 days.
- **Disconnect:** remove CogniCore in your AI app's connector settings. You can also remove its access in your Google Account under *Security → Your connections to third-party apps & services*, or on GitHub under *Settings → Applications → Authorized OAuth Apps*. Disconnecting stops access but does not delete stored memories; ask us if you want them deleted.

Depending on where you live, you may have further rights over your data, such as access or correction. Contact us to use them.

## Security

Connections use HTTPS. Sign-in uses OAuth 2.1 with PKCE, and access is granted through short-lived signed tokens. Each account's memories are kept in its own database. The server's code is open source, so how it handles data can be checked: <https://github.com/cognicore-dev/cognicore-env>. No system is perfectly secure, but we work to protect your data and will tell affected users about any breach that puts their data at risk.

## Children

CogniCore is not intended for children under 13.

## Changes

If we change this policy, we will update the effective date above. If a change significantly affects how your data is used, we will announce it in the project's repository before it takes effect.

## The website

The website at <https://cognicoree.tech> sets no cookies and uses no analytics. It is hosted on Cloudflare, which keeps standard request logs (such as IP address and requested page) to deliver and secure the site.

## Contact

Email: [contact@cognicoree.tech](mailto:contact@cognicoree.tech)

For questions that are not private, you can also open an issue at <https://github.com/cognicore-dev/cognicore-env/issues>. Please do not post personal data in public issues.
