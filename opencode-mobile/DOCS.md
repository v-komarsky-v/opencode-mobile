# OpenCode Mobile — Documentation

**OpenCode Mobile** embeds a mobile-first chat interface for the [OpenCode](https://opencode.ai) CLI directly inside Home Assistant Ingress, powered by the **Agent Client Protocol (`opencode acp`)**. Prebuilt multi-architecture Docker images (`amd64`, `aarch64`) are published to the GitHub Container Registry, so installing does not build anything locally.

This add-on is a fork of an earlier Home Assistant add-on for a different CLI backend, released under the MIT license; the original `LICENSE` is kept in the repository and shipped unchanged.

---

## Security & Permissions (at a glance)

- **Ingress-only, no exposed ports.** The chat UI and the optional `ttyd` terminal are served only through Home Assistant Ingress (`ingress: true`) and Home Assistant authentication. Nothing is published on your network.
- **Approvals by default.** With `permission_mode: ask`, every file edit and every shell command waits for your approval in the chat. `allow` runs them without asking — see the options table.
- **Home Assistant access** is declared explicitly: `homeassistant_api: true`, `hassio_api: true` (`hassio_role: manager`), and the mounts `homeassistant_config:rw` (`/homeassistant`), `app_config:rw`, `share:rw`, `backup:rw`, `ssl:ro`.
- **Credentials stay in `/data`.** The OpenCode CLI keeps its own credential store under `/data/home`; the add-on never shows a key back in the UI and never writes the Supervisor token to disk.

---

## Installation

1. **Settings → Add-ons → Add-on Store**.
2. ⋮ (top right) → **Repositories** → add `https://github.com/v-komarsky-v/opencode-mobile`.
3. Open the new **OpenCode Mobile** entry, press **Install**, then **Start**.
4. Enable **Show in sidebar** if the panel does not appear, and open **OpenCode**.

Because the image is pulled from GHCR, installation is quick and updates arrive with the add-on, not with a rebuild on your machine. Supported architectures: `amd64` and `aarch64` (Home Assistant Green/Yellow and Raspberry Pi 4/5 included).

---

## Signing in to a provider

The add-on ships without credentials: OpenCode needs a provider before the first prompt. Sign in from the UI — no terminal required.

### Option A — import an existing login (recommended)

1. On a computer where OpenCode is already signed in, run:

   ```bash
   opencode auth export
   ```

2. Copy the JSON it prints.
3. In the add-on, open **☰ → Providers** (the dialog titled **Connect a provider**), paste the JSON into **Import an auth export** and press **Import auth JSON**.
4. The provider list refresh shows which providers are connected; the status banner disappears.

The document contains live credentials — paste it only into this add-on, and do not keep it in a shell history or a shared note. A malformed document is reported in red under the fields and leaves the add-on running.

### Option B — log in with an API key

1. Open **☰ → Providers**.
2. In **Connect with an API key**, pick the provider, paste the key and press **Save API key**.
3. The key is sent to the CLI (`opencode auth login --method key`) and the field is cleared the moment it is sent — it is never kept in the page or in the add-on's configuration.

The API key is stored by OpenCode in its own credential store under `/data/home`, which survives add-on restarts and updates.

### Option C — the Terminal tab (interactive fallback)

With `enable_terminal_tab: true`, **☰ → Terminal** opens a shell inside the add-on. There you can run the CLI interactively, for example:

```bash
opencode auth login          # any provider flow the CLI offers
opencode auth list           # what is currently connected
```

The terminal is proxied through Ingress like the chat and is not reachable from the network. Set `enable_terminal_tab: false` to hide the Terminal tab entirely: the **Terminal** button disappears from the UI, the internal `ttyd` does not start, and terminal requests through the proxy are refused.

### Disconnecting

**☰ → Providers** → select the provider → **Disconnect <provider>**. This removes that provider's connections from the CLI's store; the provider list refreshes immediately.

---

## Configuration options

All options live under **Settings → Add-ons → OpenCode Mobile → Configuration**.

| Option | Type | Default | What it does |
| --- | --- | --- | --- |
| `working_directory` | `str` | `/homeassistant` | Directory the agent starts sessions in. It must be an absolute path inside a mounted folder (`/homeassistant`, `/share`, `/ssl`, `/backup` are mounted). An empty, relative or non-existent path is ignored and the session starts in `/homeassistant` instead, because the ACP handshake fails outright on a directory the agent cannot enter. |
| `permission_mode` | `list(ask\|allow)` | `ask` | Tool approval policy written into `opencode.json`. `ask` prompts for `edit` and `bash` (and allows read-only `webfetch`); `allow` runs edits and commands without asking. It is the *default* for new sessions — the mode can still be switched per conversation from the UI. |
| `enable_ha_mcp` | `bool` | `true` | Registers Home Assistant's MCP server in `opencode.json` on every start. Turn it off to keep the agent away from your home entirely; servers you registered yourself are left alone. |
| `enable_terminal_tab` | `bool` | `true` | Runs the internal `ttyd` terminal and shows **☰ → Terminal**. Disable it for a chat-only add-on. |
| `gemini_api_key` | `str` | `""` | Optional Google AI Studio API key for Gemini voice transcription (see below). Empty means browser speech recognition only. |

### Voice transcription (Gemini, with browser fallback)

Tapping the microphone button records audio in the browser and sends it to the add-on, which transcribes it with Gemini speech-to-text (`gemini-transcribe-1` in SMART mode; if that model is unavailable, the add-on retries once with `gemini-3.5-transcribe`). The transcript is appended to the prompt field.

To enable it, create a key in [Google AI Studio](https://aistudio.google.com/app/apikey) (**API keys**) and paste it into the `gemini_api_key` option above, then restart the add-on. A free tier exists (per-project limits, resetting at midnight Pacific). The key stays inside the add-on: it is read from the add-on options at startup, never sent to the browser and never logged, and it is used only for the transcription request.

With no key configured or a quota/network failure, tap the microphone button once more when prompted (“Gemini unavailable — tap the mic again…”) and voice input continues with the browser's own Web Speech recognition (where supported); a browser without `MediaRecorder`/`getUserMedia` goes straight there.

### `opencode.json` is add-on-owned in part

The add-on renders `/data/home/.config/opencode/opencode.json` **on every start**. It owns these keys:

- `$schema`
- `permission` (derived from `permission_mode`)
- `mcp.servers.homeassistant` (present when `enable_ha_mcp` is on, removed when it is off)

**Anything you write into those keys by hand is overwritten at the next start** — including a `permission` block you added yourself, and `$schema` if you pointed it somewhere else. Everything else in the file is preserved: a `model` you chose, your theme, custom providers and your own MCP servers all survive a re-render. If the existing file cannot be parsed, it is moved aside to a timestamped (or `.bak*`) backup instead of being deleted, and the add-on logs where it went.

The default model is `opencode/deepseek-v4.1-flash-free`; the renderer only fills `model` in when the file does not already name one.

---

## Home Assistant MCP tools

With `enable_ha_mcp: true` the renderer adds the server:

```json
{
  "mcp": {
    "servers": {
      "homeassistant": {
        "type": "remote",
        "url": "http://supervisor/core/api/mcp",
        "oauth": false,
        "headers": { "Authorization": "Bearer {env:SUPERVISOR_TOKEN}" }
      }
    }
  }
}
```

`http://supervisor/core/api/mcp` is Home Assistant's own MCP endpoint. `{env:SUPERVISOR_TOKEN}` is a **literal placeholder**: OpenCode substitutes it in-process from the environment the Supervisor injects into every add-on service. The token is never expanded by the add-on and never written to disk — the configuration file, its backups and the `/data` snapshot would otherwise carry a live credential. Set `enable_ha_mcp: false` if you do not run the MCP integration, or do not want the agent to have it.

`oauth: false` is deliberate: the Supervisor already authenticates the add-on, so an OAuth round-trip against its internal endpoint would only fail.

---

## Free models and provider limits

- The default model is **`opencode/deepseek-v4.1-flash-free`**, which needs no sign-in for a first conversation.
- Open the drawer's **Session Controls** (or type `/model`) to switch the model and thinking level of the current session. Switching does not restart the add-on or the agent, and a model without thinking levels simply leaves that selector disabled.
- To change the default model permanently, put your own `"model"` into `opencode.json`: the renderer only fills that key in when the file does not already name one, so your choice is preserved across restarts.
- **Free tiers are limited.** When a provider's free quota is exhausted, the provider's own error text appears in the chat and the turn stops; no fallback model is picked for you. Wait for the quota to reset, pick another model, or connect a paid provider (Option A/B above).

`/usage` shows the connected providers and this session's token use.

---

## Memory budget

The OpenCode ACP backend is a long-lived Node process, and the add-on is meant to run on a Home Assistant OS VM with **at least 2 GB of RAM** (2 GB assigned to the VM, not just 2 GB in the host). On an undersized VM the kernel starts reclaiming memory and the agent is killed mid-turn.

Measured on the acceptance installation (`ps -o rss=,comm= -C opencode` after three prompts):

> **Measured ACP RSS: 172 MB** for the main `opencode acp` process (430 MB across its three processes), measured on the 2 GB HAOS VM on 2026-12-15 after several prompts; also recorded in `CHANGELOG.md`.

If you see the agent restarting during long turns, raise the VM's memory before blaming the add-on.

---

## Slash commands

Type `/` in the composer:

| Command | Action |
| --- | --- |
| `/usage` | Connected providers and this session's token use |
| `/model` | Model and thinking-level selector |
| `/mode` | Session mode selector |
| `/conversations` | Browse, resume, pin, rename or delete conversations |
| `/new`, `/clear` | Start a new conversation |
| `/models` | List the models the agent offers |
| `/version` | Agent version |
| `/terminal` | Switch to the Terminal tab |
| `/restart` | Restart the OpenCode ACP agent |
| `/help` | All commands and keyboard shortcuts |

Home Assistant shortcuts (`/status`, `/debug`, `/reload`, `/toggle`) are prompts to the agent, not add-on features: they only work when Home Assistant MCP is enabled.

---

## What this add-on does **not** support

These are deliberate removals from the fork, not missing features:

- **No built-in account sign-in.** The previous backend's OAuth flow, device-code login and account banner are gone. Authentication is OpenCode's own provider store (import, API key, or the terminal).
- **No approval-bypass mode.** The previous backend's permission-skipping switch does not exist. Approvals are controlled by `permission_mode`, per session, from the UI.
- **No bundled smart-home harness.** The previous backend's extra tools, YAML backup hooks and safety guardrails are not shipped; Home Assistant access goes through the standard MCP server above.
- **No `armv7`/`i386` images.** Only `amd64` and `aarch64` are built.

---

## Troubleshooting

- **The panel is blank after an update.** Reset the Companion App frontend cache once (**Settings → Companion App → Debugging → Reset frontend cache**); the add-on already versions its static assets.
- **"No provider connected".** The CLI has no credentials: import `opencode auth export` or connect a key (see above). The Terminal tab's `opencode auth list` shows what the CLI actually holds.
- **A prompt fails with a quota or model error.** That text is the provider's — the add-on passes it through unchanged. Switch the model or wait for the limit to reset.
- **The add-on log says the configuration could not be rendered.** The line names the file and, when the previous one was moved, the backup path. The add-on keeps running with whatever `opencode.json` it has.
- **The agent restarts mid-turn.** Check the VM memory (see *Memory budget*).
