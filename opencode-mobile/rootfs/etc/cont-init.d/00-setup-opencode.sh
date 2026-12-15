#!/usr/bin/env bash
# ==============================================================================
# Home Assistant Add-on: OpenCode Mobile
# Prepares persistent OpenCode state under /data/home, renders the global
# opencode.json and reports how many providers are signed in.
# ==============================================================================
set -e

export HOME=/data/home
export PATH="/usr/local/bin:${PATH}"

# bashio helpers ship with the Home Assistant base image.
if [ -f /usr/lib/bashio/bashio.sh ]; then
    # shellcheck disable=SC1091
    source /usr/lib/bashio/bashio.sh
fi

# Plain fallbacks keep the script usable when it is run outside of the image.
if ! declare -F bashio::log.info >/dev/null 2>&1; then
    bashio::log.info() { echo "[opencode-mobile] INFO: $*"; }
fi
if ! declare -F bashio::log.warning >/dev/null 2>&1; then
    bashio::log.warning() { echo "[opencode-mobile] WARNING: $*" >&2; }
fi
if ! declare -F bashio::config >/dev/null 2>&1; then
    bashio::config() { echo "${2:-null}"; }
fi

bashio::log.info "Initializing OpenCode Mobile for Home Assistant..."

# 1. Persistent state: global config, XDG data (auth + session database) and
#    scratch space. Everything lives on /data so it survives add-on restarts.
mkdir -p "${HOME}/.config/opencode"
mkdir -p "${HOME}/.local/share/opencode"
mkdir -p /data/tmp
chmod 0700 /data/tmp

# Home Assistant's configuration directory is mapped to /homeassistant; expose
# it under the conventional /config path as well.
if [ -d /homeassistant ] && [ ! -e /config ]; then
    ln -s /homeassistant /config 2>/dev/null || true
fi

# 2. CLI sanity check
if command -v opencode >/dev/null 2>&1; then
    bashio::log.info "OpenCode CLI version: $(opencode --version 2>/dev/null | head -n1)"
else
    bashio::log.warning "OpenCode CLI not found in PATH; the chat backend will not start."
fi

# 3. Render the global opencode.json. render-opencode-config ships with the
#    image, so it is called directly: a failure here is a real error (bad option
#    value, unreadable or unwritable /data) and the warning below is the
#    operator's signal.  It is deliberately not fatal: without the render,
#    OpenCode still starts and the chat works.  Aborting cont-init would take the
#    whole add-on down over a configuration problem that a warning can report.
#    The script itself reports the precise outcome (file untouched, or moved to a
#    named backup), so this line must not describe the state of the file.
if ! render-opencode-config; then
    bashio::log.warning "opencode.json was not rendered; see the message above for what happened to the existing file."
fi

# 4. Report how many providers are signed in. Only the count is logged, never
#    the credentials themselves. This is diagnostic only: every step is
#    best-effort so a failure here can never abort service startup.
AUTH_SUMMARY="unknown"
if command -v opencode >/dev/null 2>&1; then
    AUTH_JSON=""
    if AUTH_JSON="$(mktemp /data/tmp/opencode-auth.XXXXXX.json 2>/dev/null)"; then
        if opencode auth list --format json >"${AUTH_JSON}" 2>/dev/null; then
            AUTH_SUMMARY="$(python3 - "${AUTH_JSON}" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        data = json.load(handle)
except Exception:
    print("unknown")
    raise SystemExit(0)

if isinstance(data, dict):
    for key in ("providers", "credentials", "auth"):
        if isinstance(data.get(key), (dict, list)):
            data = data[key]
            break

def _connection_count(entries):
    """Connections signed in, summed over providers (not provider entries)."""
    total = 0
    for entry in entries:
        connections = entry.get("connections") if isinstance(entry, dict) else None
        if isinstance(connections, list):
            total += len(connections)
    return total


if isinstance(data, list):
    print(_connection_count(data))
elif isinstance(data, dict):
    print(_connection_count(data.values()))
else:
    print("unknown")
PY
)" || AUTH_SUMMARY="unknown"
        fi
        rm -f "${AUTH_JSON}" 2>/dev/null || true
    else
        AUTH_JSON=""
        bashio::log.info "Could not create a temp file for the auth summary; skipping the provider count."
    fi
fi

case "${AUTH_SUMMARY}" in
    unknown | "")
        bashio::log.info "OpenCode providers signed in: unknown (run 'opencode auth login' in the Terminal tab if needed)."
        ;;
    *)
        bashio::log.info "OpenCode providers signed in: ${AUTH_SUMMARY}."
        ;;
esac

# 5. Environment shared by the web service, the fallback terminal and login shells
#    bashio::config queries the Supervisor API; a single miss must not abort the
#    whole cont-init under `set -e`, so every read has an explicit fallback.
WORK_DIR_VAL="$(bashio::config 'working_directory' '/homeassistant')" || WORK_DIR_VAL="/homeassistant"
if [ -z "${WORK_DIR_VAL}" ] || [ "${WORK_DIR_VAL}" = "null" ]; then
    WORK_DIR_VAL="/homeassistant"
fi
if [ ! -d "${WORK_DIR_VAL}" ]; then
    bashio::log.warning "Configured working_directory '${WORK_DIR_VAL}' does not exist; falling back to /homeassistant."
    WORK_DIR_VAL="/homeassistant"
fi

PERMISSION_VAL="$(bashio::config 'permission_mode' 'ask')" || PERMISSION_VAL="ask"
if [ -z "${PERMISSION_VAL}" ] || [ "${PERMISSION_VAL}" = "null" ]; then
    PERMISSION_VAL="ask"
fi

TERMINAL_VAL="$(bashio::config 'enable_terminal_tab' 'true')" || TERMINAL_VAL="true"
if [ -z "${TERMINAL_VAL}" ] || [ "${TERMINAL_VAL}" = "null" ]; then
    TERMINAL_VAL="true"
fi

# Values are shell-escaped because the generated file is sourced by the service
# scripts and by login shells.
WORK_DIR_Q="$(printf '%q' "${WORK_DIR_VAL}")"
PERMISSION_Q="$(printf '%q' "${PERMISSION_VAL}")"
TERMINAL_Q="$(printf '%q' "${TERMINAL_VAL}")"

cat > /etc/profile.d/opencode-mobile.sh <<EOF
# Generated by 00-setup-opencode.sh on every start; local edits are lost.
# No secrets are persisted here: this file is world-readable, and the Supervisor
# injects the API token into the container environment for every service.
export HOME=/data/home
export PATH="/usr/local/bin:\${PATH}"
export WORK_DIR=${WORK_DIR_Q}
export PERMISSION_MODE=${PERMISSION_Q}
export ENABLE_TERMINAL=${TERMINAL_Q}
EOF
chmod 0644 /etc/profile.d/opencode-mobile.sh

bashio::log.info "OpenCode Mobile initialization complete (workdir: ${WORK_DIR_VAL}, terminal tab: ${TERMINAL_VAL})."
