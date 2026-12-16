# Changelog

All notable changes to **OpenCode Mobile for Home Assistant** are documented in this file.

Licensed under MIT — see LICENSE.

## 0.1.3

- **Ingress source check**: the web server now rejects any request whose remote address is not the Home Assistant Supervisor ingress proxy (`172.30.32.2`) or loopback, so another add-on on the hassio network can no longer connect to the agent unauthenticated.
- **Responsive chat connection**: slow WebSocket commands (voice transcription, local CLI info commands, provider sign-in/out and ACP restart) now run as background tasks per connection, so Stop, model/mode switches, sync and session actions stay responsive while they run; pending tasks are cancelled when the client disconnects, and provider-auth changes are serialized with a lock.
- **`ha-api` hardening**: concurrent state-cache refreshes use unique temporary files instead of one shared `.tmp`, and the `states` command no longer uses `eval` — cache paths containing spaces now work.
- **Terminal proxy headers**: the terminal (ttyd) proxy forwards only an allowlist of headers upstream instead of passing through ingress cookies/authorization headers.

## 0.1.2

- **Gemini voice transcription**: the microphone button now records audio in the browser (`MediaRecorder`), sends it to the add-on, and the server transcribes it with Gemini (`gemini-transcribe-1`, SMART mode, with one retry on `gemini-3.5-transcribe`). The result is appended to the prompt field. Configure it with the new optional `gemini_api_key` add-on option (a Google AI Studio key; a free tier exists) — the key stays inside the add-on and is never sent to the browser.
- **Web Speech fallback**: when no key is configured, the Gemini quota is exhausted, or recording/transcription fails for any reason, the next microphone tap (prompted with “Gemini unavailable — tap the mic again…”) continues with the previous browser Web Speech recognition path.

## 0.1.1

- **Voice input in the composer**: a microphone button records via the Web Speech API and fills the prompt field (Chrome/Edge and Android Chrome; other browsers show a clear unsupported notice).
- **OpenCode branding**: the add-on icon and logo now use the official OpenCode mark.
- **Documented memory budget**: measured ACP RSS recorded from the acceptance run (172 MB main process, ~430 MB across all three).

## 0.1.0

First release of the OpenCode-based add-on. The ACP backend is the OpenCode CLI (`opencode acp`, pinned to `2.5.1` in the image); everything below was re-pointed or rewritten for it.

- **New ACP backend**: the add-on speaks the Agent Client Protocol to `opencode acp`, maps its `configOptions` (`model`, `effort`/`thought_level`, `mode`) into the UI selectors and answers permission requests in the session's configured mode.
- **Provider sign-in from the UI**: a **Connect a provider** dialog imports the JSON from `opencode auth export`, saves an API key per provider (`opencode auth login --method key`), lists the connected providers and can disconnect one. Secrets are wiped from the fields as soon as they are sent or when the dialog closes; the add-on never reads a key back.
- **`opencode.json` is rendered on every start** from the add-on options: `$schema`, the `permission` block derived from `permission_mode`, and the Home Assistant MCP server. Hand-written `model`, theme, providers and your own MCP servers are preserved; an unparsable file is moved aside to a `.bak*` backup instead of being deleted, and the disposition is logged.
- **Home Assistant MCP**: `http://supervisor/core/api/mcp` is registered with `Authorization: Bearer {env:SUPERVISOR_TOKEN}`. The placeholder is resolved by the CLI in-process — the token is never written to disk.
- **Free-tier default model**: `opencode/deepseek-v4.1-flash-free`, switchable from the drawer without restarting the add-on; a provider quota error is shown in the chat as the provider sent it.
- **Mobile-first Ingress UI**: streaming Markdown with tables, code blocks, collapsible reasoning, grouped tool calls and inline diffs; multi-session drawer with pin/rename/delete, mid-turn follow-up queueing and on-demand loading of older history.
- **Optional Terminal tab** (`ttyd`, Ingress-only) as the interactive fallback for `opencode auth login` and raw CLI work.
- **Slash commands**: `/usage`, `/model`, `/mode`, `/conversations`, `/new`, `/clear`, `/models`, `/version`, `/terminal`, `/restart`, `/help`, plus Home Assistant shortcuts that go through the MCP server.
- **Packaging**: prebuilt multi-arch GHCR images (`ghcr.io/v-komarsky-v/opencode-mobile-amd64`, `…-aarch64`), CI for the unit tests and the frontend syntax check, and a build workflow that tags the image with the version from `config.yaml`.
- **Removed**: the previous sign-in flow (device-code login), the unsafe permission-skip mode, the bundled smart-home harness with its slash commands, and the previous workflows.

**Measured ACP RSS: 172 MB** for the main `opencode acp` process (430 MB across its three processes: 176480, 174492 and 78596 KB), measured on the 2 GB HAOS VM on 2026-12-15 after several prompts (`ps -o rss=,comm= -C opencode`); see `DOCS.md → Memory budget`.
