# OpenCode Mobile — Home Assistant add-on repository

A Home Assistant add-on that puts a mobile-first chat UI for the [OpenCode](https://opencode.ai) CLI inside Home Assistant Ingress, wired to Home Assistant's MCP server.

Licensed under MIT — see [LICENSE](LICENSE).

## Add this repository to Home Assistant

1. **Settings → Add-ons → Add-on Store**.
2. ⋮ (top right) → **Repositories**.
3. Paste `https://github.com/v-komarsky-v/opencode-mobile` → **Add**.
4. Install **OpenCode Mobile**, press **Start**, open **OpenCode** in the sidebar.

Prebuilt images are published for `amd64` and `aarch64`; nothing is built on your machine.

## Documentation

- [Add-on overview](opencode-mobile/README.md)
- [Full manual: sign-in, options, MCP, models, memory](opencode-mobile/DOCS.md)
- [Changelog](opencode-mobile/CHANGELOG.md)

## What is in this repository

| Path | Contents |
| --- | --- |
| `opencode-mobile/` | The add-on: manifest, Dockerfile, ACP bridge, web app and `rootfs/` |
| `tests/` | Python unit tests for the ACP client, credentials, configuration renderer, packaging and frontend invariants |
| `.github/workflows/` | `tests.yml` runs the suite on pushes and pull requests that touch the add-on, the tests or the workflow itself; `build.yml` publishes both architectures to GHCR when the add-on changes on `main` |
