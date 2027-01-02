#!/usr/bin/env bash
# vesma-connector.sh — sync-on-connect shim of the vesma hub plugin.
#
# Runs at every MCP (re)connect: ensures the vesma CLI exists and is at
# least the plugin's parity version, ensures the injector plane answers,
# then execs the CLI stdio<->HTTP bridge. Idempotent, never downgrades,
# never writes config files (the CLI owns configs — ratified design).
set -euo pipefail

log() { printf '[vesma-connector] %s\n' "$*" >&2; }
die() { log "ERROR: $*"; exit 2; }
_OS="$(uname -s 2>/dev/null || echo unknown)"

PLUGIN_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export VESMA_URL="${VESMA_URL:-http://127.0.0.1:8789/mcp/}"

# C2 loopback guard (the mcp_front discipline): the connector ships the
# harness token to its target — a non-loopback VESMA_URL would exfiltrate
# it. Refused BEFORE the token ever moves (same rule as vesma mcp-bridge).
# Pure-bash host extraction: python3 presence must not be assumed this early
# on every host OS (2026-12-30 cross-platform wave, Windows/macOS report).
_up_host="${VESMA_URL#*://}"; _up_host="${_up_host%%/*}"; _up_host="${_up_host%%\?*}"
_up_host="$(printf '%s' "${_up_host%%:*}" | tr 'A-Z' 'a-z')"
case "$_up_host" in
  127.0.0.1|localhost|::1) ;;
  *) die "refusing non-loopback VESMA_URL '${VESMA_URL}' — the connector ships the harness token to its target (loopback http(s) only)" ;;
esac

command -v python3 >/dev/null 2>&1 \
  || die "python3 not found on ${_OS} — the connector needs it; install python3 (Linux/WSL: distro package; macOS: xcode-select --install or brew install python3)"

manifest="$PLUGIN_ROOT/.zcode-plugin/plugin.json"
[ -f "$manifest" ] || manifest="$PLUGIN_ROOT/plugin.json"
PLUGIN_VERSION="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' "$manifest" 2>/dev/null || true)"
[ -n "$PLUGIN_VERSION" ] || PLUGIN_VERSION="0.0.0"

find_cli() {
  command -v vesma 2>/dev/null && return 0
  # macOS pip-user installs land under ~/Library/Python/3.x/bin (2026-12-30 wave)
  for c in "$HOME/.local/bin/vesma" "$HOME/.vesma/venv/bin/vesma" \
           "$HOME/Library/Python/"3*/bin/vesma; do
    [ -x "$c" ] && { printf '%s\n' "$c"; return 0; }
  done
  return 1
}

CLI_BIN="$(find_cli || true)"
if [ -z "$CLI_BIN" ]; then
  log "vesma CLI not found — bootstrap install (pip --user, parity $PLUGIN_VERSION)"
  python3 -m pip install --user -q "vesma==$PLUGIN_VERSION" \
    || die "bootstrap failed — install manually: python3 -m pip install --user vesma"
  CLI_BIN="$(find_cli)" || die "CLI not found after bootstrap"
fi

CLI_VERSION="$("$CLI_BIN" --version 2>/dev/null | awk 'NR==1{print $2}')" || CLI_VERSION=""
[ -n "$CLI_VERSION" ] || die "cannot read CLI version ('$CLI_BIN --version')"

older() { [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -1)" = "$1" ]; }

# Sync-on-connect: CLI older than the plugin parity → self-update (user scope,
# best effort, NEVER a downgrade; a refusal in pipx/uv-tool venvs degrades to
# an honest warning, per the updater's own TOOL_MANAGER contract).
if older "$CLI_VERSION" "$PLUGIN_VERSION"; then
  # The check costs 5–8s of handshake on every window start; while PyPI lags
  # the plugin label it can never succeed, so retry it at most per 6h TTL.
  STAMP="${XDG_DATA_HOME:-$HOME/.local/share}/vesma/.connector-selfupdate.stamp"
  if [ -f "$STAMP" ] && ! find "$STAMP" -mmin +360 2>/dev/null | grep -q .; then
    log "CLI $CLI_VERSION < plugin parity $PLUGIN_VERSION — self-update check cached (TTL 6h)"
  else
    log "CLI $CLI_VERSION < plugin parity $PLUGIN_VERSION — self-update (user scope, best effort)"
    "$CLI_BIN" self-update --scope user --yes >&2 \
      || log "self-update refused or failed — continuing on $CLI_VERSION (no downgrade)"
    CLI_VERSION="$("$CLI_BIN" --version 2>/dev/null | awk 'NR==1{print $2}')" || true
    mkdir -p "$(dirname "$STAMP")" 2>/dev/null && : > "$STAMP"
  fi
fi
if older "$PLUGIN_VERSION" "$CLI_VERSION"; then
  log "CLI $CLI_VERSION > plugin parity $PLUGIN_VERSION — a hub plugin update is available (no downgrade here)"
fi


# House token fallback: the injector requires a Bearer, the harness userConfig
# may be empty and VESMA_TOKEN_FILE (a VESMA_TOKEN= line) may be absent — read
# the rotating raw agent-token file at mount time instead of copying it
# (ADR-0050 rotates it 2x/day; any static copy goes stale within 12h).
if [ -z "${VESMA_TOKEN:-}" ] && [ -z "${VESMA_TOKEN_FILE:-}" ]; then
  _house_token="/var/home/abyss/.secrets/vesma_proxy_listener_zcode.secret"
  [ -f "$_house_token" ] && VESMA_TOKEN="$(cat "$_house_token")" && export VESMA_TOKEN
fi

probe() {
  if [ -n "${VESMA_TOKEN:-}" ]; then
    curl -s -o /dev/null -w '%{http_code}' --max-time 3 \
      -H "Authorization: Bearer ${VESMA_TOKEN}" "$VESMA_URL" 2>/dev/null || true
  else
    curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$VESMA_URL" 2>/dev/null || true
  fi
}
alive() { case "$1" in 200|401|403) return 0 ;; *) return 1 ;; esac; }

CODE="$(probe)"
if ! alive "$CODE"; then
  log "injector $VESMA_URL not answering (code=${CODE:-none})"
  if [ "$_OS" = "Darwin" ]; then
    # macOS has no systemd: the connector never manages services there — the
    # server is the user's to run (launchd agent or foreground) beforehand.
    log "macOS: skipping service bootstrap (no systemd) — start the server first: vesma serve (skill: vesma-bootstrap)"
  else
    log "starting vesma-mcp-injector.service"
    systemctl --user start vesma-mcp-injector.service 2>/dev/null \
      || { command -v distrobox-host-exec >/dev/null 2>&1 \
           && distrobox-host-exec systemctl --user start vesma-mcp-injector.service >/dev/null 2>&1; } \
      || log "could not start the unit from here"
  fi
  # unit-active != port-bound: a single short re-probe raced the injector
  # startup and died (exit 2) before the harness would retry (2026-12-29).
  # Bounded wait instead: probe every 0.5s for up to 15s.
  _deadline=$(( $(date +%s) + 15 ))
  while [ "$(date +%s)" -lt "$_deadline" ]; do
    sleep 0.5
    CODE="$(probe)"
    alive "$CODE" && break
  done
fi
_hint="systemctl --user start vesma-mcp-injector, or: vesma service status"
[ "$_OS" = "Darwin" ] && _hint="start the server (vesma serve, or a launchd agent), or point VESMA_URL at a reachable instance"
alive "$CODE" \
  || die "injector not reachable at $VESMA_URL (code=${CODE:-none}) — hint (${_OS}): ${_hint}"

# The bridge ships with the CLI release that carries the one-organism wave.
if ! "$CLI_BIN" mcp-bridge --help >/dev/null 2>&1; then
  die "CLI $CLI_VERSION has no 'mcp-bridge' — update the CLI to the release that ships it (vesma self-update)"
fi

log "exec bridge (CLI $CLI_VERSION → $VESMA_URL)"
exec "$CLI_BIN" mcp-bridge
