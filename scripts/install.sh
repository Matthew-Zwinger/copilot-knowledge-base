#!/usr/bin/env bash
# Start the knowledge base containers and wire it into Copilot CLI for this user (macOS/Linux).
#   - creates .env with a random DB password if missing (KB_HOST_ROOT = --host-root, default: parent of this repo)
#     and a random KB_TOKEN (required by /hook and /mcp) if .env has none
#   - docker compose up -d --build, waits for /health
#   - sets COPILOT_HOOK_ALLOW_LOCALHOST=1 for shells (~/.zshrc, ~/.bash_profile) and, on macOS,
#     for GUI apps like VS Code (launchctl + a LaunchAgent so it survives reboots)
#   - writes ~/.copilot/hooks/knowledge-base.json (hook URLs carry the token)
#   - registers the MCP server "knowledge-base" (with an Authorization header) in ~/.copilot/mcp-config.json
#   - appends the knowledge base section to ~/.copilot/copilot-instructions.md (once)
# Re-running is safe. Windows: use scripts\install.ps1.
set -euo pipefail

usage() { echo "usage: $0 [--skip-build] [--host-root DIR]"; }
skip_build=false
host_root=""
while [ $# -gt 0 ]; do
  case "$1" in
    --skip-build) skip_build=true ;;
    --host-root) host_root="${2:?--host-root needs a directory}"; shift ;;
    -h | --help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
copilot_home="${COPILOT_HOME:-$HOME/.copilot}"
command -v docker >/dev/null || { echo "Docker Desktop is required (docker not found on PATH)" >&2; exit 1; }

cd "$root"
if [ ! -f .env ]; then
  host_root="$(cd "${host_root:-$(dirname "$root")}" && pwd)"
  pw="$(openssl rand -hex 16)"
  sed -e "s|^KB_DB_PASSWORD=.*|KB_DB_PASSWORD=$pw|" -e "s|^KB_HOST_ROOT=.*|KB_HOST_ROOT=$host_root|" .env.example >.env
  chmod 600 .env
  echo "Created .env (KB_HOST_ROOT=$host_root)"
fi
# Shared secret required by /hook and /mcp; added to older .env files on upgrade.
token="$(sed -n 's/^KB_TOKEN=//p' .env | tail -n 1 | tr -d '[:space:]')"
if [ -z "$token" ]; then
  token="$(openssl rand -hex 32)"
  grep -v '^KB_TOKEN=' .env >.env.tmp || true
  echo "KB_TOKEN=$token" >>.env.tmp
  mv .env.tmp .env
  chmod 600 .env
  echo "Generated KB_TOKEN in .env"
fi
port="$(sed -n 's/^KB_API_PORT=//p' .env | tr -d '[:space:]')"
port="${port:-8765}"

if $skip_build; then docker compose up -d; else docker compose up -d --build; fi

health=""
for _ in $(seq 45); do
  sleep 2
  if health="$(curl -fsS --max-time 3 "http://127.0.0.1:$port/health" 2>/dev/null)" && [[ "$health" == *'"ok"'* ]]; then
    break
  fi
  health=""
done
[ -n "$health" ] || { echo "knowledge base API not healthy on port $port" >&2; exit 1; }
echo "API healthy: $health"

# HTTP hooks to 127.0.0.1 are blocked unless this is set in the Copilot CLI process.
line='export COPILOT_HOOK_ALLOW_LOCALHOST=1  # copilot-knowledge-base'
for rc in "$HOME/.zshrc" "$HOME/.bash_profile"; do
  if [ "$rc" = "$HOME/.zshrc" ] || [ -f "$rc" ]; then
    grep -qF 'COPILOT_HOOK_ALLOW_LOCALHOST=1' "$rc" 2>/dev/null || printf '\n%s\n' "$line" >>"$rc"
  fi
done
if [ "$(uname -s)" = "Darwin" ]; then
  launchctl setenv COPILOT_HOOK_ALLOW_LOCALHOST 1
  agent="$HOME/Library/LaunchAgents/com.copilot-knowledge-base.env.plist"
  mkdir -p "$(dirname "$agent")"
  cat >"$agent" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.copilot-knowledge-base.env</string>
  <key>ProgramArguments</key>
  <array><string>/bin/launchctl</string><string>setenv</string><string>COPILOT_HOOK_ALLOW_LOCALHOST</string><string>1</string></array>
  <key>RunAtLoad</key><true/>
</dict>
</plist>
PLIST
fi

mkdir -p "$copilot_home/hooks"
sed -e "s|127\.0\.0\.1:8765|127.0.0.1:$port|g" -e "s|/hook/KB_TOKEN/|/hook/$token/|g" \
  install/knowledge-base.hooks.json >"$copilot_home/hooks/knowledge-base.json"
chmod 600 "$copilot_home/hooks/knowledge-base.json"

# Merge the MCP server entry with the API image's Python, so the host needs no Python or jq.
docker run --rm -i --user "$(id -u):$(id -g)" -e KB_PORT="$port" -e KB_TOKEN="$token" -v "$copilot_home:/copilot" \
  --entrypoint /app/.venv/bin/python copilot-kb-api:latest - <<'PY'
import json, os, pathlib
p = pathlib.Path("/copilot/mcp-config.json")
cfg = json.loads(p.read_text() or "{}") if p.exists() else {}
cfg.setdefault("mcpServers", {})["knowledge-base"] = {
    "type": "http", "url": f"http://127.0.0.1:{os.environ['KB_PORT']}/mcp", "tools": ["*"],
    "headers": {"Authorization": f"Bearer {os.environ['KB_TOKEN']}"},
}
p.write_text(json.dumps(cfg, indent=2) + "\n")
p.chmod(0o600)
PY

instructions="$copilot_home/copilot-instructions.md"
if ! grep -qF '<!-- knowledge-base v1 -->' "$instructions" 2>/dev/null; then
  { echo; cat install/copilot-instructions.md; } >>"$instructions"
fi

echo "Installed. Quit and reopen your terminals and VS Code, then start Copilot CLI to pick up hooks and MCP."
