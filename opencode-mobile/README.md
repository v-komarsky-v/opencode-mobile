# OpenCode Mobile for Home Assistant

A **mobile-first native chat Web UI** for the [OpenCode](https://opencode.ai) CLI, running directly inside **Home Assistant Ingress** (Companion App and browser), powered by the **Agent Client Protocol (`opencode acp`)** with an optional Terminal tab and the Home Assistant MCP server wired in.

Licensed under MIT — see [LICENSE](../LICENSE). The agent backend is the OpenCode CLI (`opencode acp`).

## Highlights

- **Mobile-first native UI** designed for the Home Assistant iOS/Android Companion App and desktop browsers
- **Prebuilt multi-arch GHCR images** (`amd64` and `aarch64`) — no local build, fast installs and updates
- **Ingress-only** — no host ports are opened; the chat and the optional terminal are both served behind Home Assistant authentication
- **Provider sign-in from the UI** — paste the JSON from `opencode auth export`, or connect a provider with an API key
- **Free models out of the box** — starts on `opencode/deepseek-v4.1-flash-free`, and the model can be switched from the drawer without restarting the add-on
- **Live streaming** with Markdown, tables, copyable code blocks, collapsible reasoning, grouped tool calls and inline diffs
- **Home Assistant MCP tools** — the agent can read and change your home through Home Assistant's own MCP endpoint
- **Multi-session drawer** — switch chats without cancelling a run, pin, rename, delete, queue follow-ups mid-turn
- **Optional Terminal tab** for raw CLI work (`opencode auth login`, logs, `opencode` itself)

## Install

1. In Home Assistant: **Settings → Add-ons → Add-on Store**.
2. Open the ⋮ menu (top right) → **Repositories**.
3. Paste `https://github.com/v-komarsky-v/opencode-mobile` and add it.
4. Install **OpenCode Mobile**, then press **Start**.
5. Open **OpenCode** in the sidebar and connect a provider when the chat asks for one.

The full manual — sign-in, options, MCP, model limits, memory budget, what is not supported — is in the **Documentation** tab of the add-on (`DOCS.md`).
