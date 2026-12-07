#!/usr/bin/env bash
# Interactive installer for glofas-mcp (Copernicus CEMS GloFAS MCP Server).
#
# Supports:
#   - Local clone installation (builds Docker image locally by default)
#   - Remote one-liner installation (pulls GHCR image, falling back to clone+build)
#   - Configuring ~/.cdsapirc with EWDS URL and Personal Access Token
#   - Generating/registering stdio MCP config for Claude Code, Antigravity, Codex, OpenCode
set -euo pipefail

DEFAULT_EWDS_URL="https://ewds.climate.copernicus.eu/api"
DEFAULT_IMAGE_LOCAL="glofas-mcp:latest"
DEFAULT_REPO="FrontierDevelopmentLab/cems-glofas-mcp"

IMAGE=""
MODE="auto"   # auto | build | pull
REPO="${GLOFAS_GITHUB_REPO:-}"
API_URL=""
API_KEY=""
RC_FILE="${HOME}/.cdsapirc"
CACHE_DIR="${HOME}/.cache/glofas-mcp"
AGENTS=""
SKIP_AUTH_CHECK="false"
NON_INTERACTIVE="false"

usage() {
  cat <<'EOF'
Usage: install.sh [OPTIONS]

Options:
  --build                 Build Docker image locally from the repository
  --pull                  Pull prebuilt Docker image from GHCR
  --image <name:tag>      Docker image name/tag to use
  --repo <owner/repo>     GitHub repository (default: FrontierDevelopmentLab/cems-glofas-mcp)
  --api-url <url>         EWDS/CDS API URL (default: https://ewds.climate.copernicus.eu/api)
  --api-key <token>       EWDS/CDS Personal Access Token
  --rc-file <path>        Path to credentials file (default: ~/.cdsapirc)
  --cache-dir <path>      Host directory for cached forecast files (default: ~/.cache/glofas-mcp)
  --agent <list>          Comma-separated agents: claude,antigravity,codex,opencode,all,none
  --skip-auth-check       Skip live EWDS credential check after setup
  --non-interactive       Do not prompt (use flags/defaults)
  -h, --help              Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --build) MODE="build"; shift ;;
    --pull) MODE="pull"; shift ;;
    --image) IMAGE="$2"; shift 2 ;;
    --repo) REPO="$2"; shift 2 ;;
    --api-url) API_URL="$2"; shift 2 ;;
    --api-key) API_KEY="$2"; shift 2 ;;
    --rc-file) RC_FILE="$2"; shift 2 ;;
    --cache-dir) CACHE_DIR="$2"; shift 2 ;;
    --agent) AGENTS="$2"; shift 2 ;;
    --skip-auth-check) SKIP_AUTH_CHECK="true"; shift ;;
    --non-interactive) NON_INTERACTIVE="true"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

log() { printf '\033[1;34m[glofas-mcp]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[glofas-mcp]\033[0m %s\n' "$*" >&2; }
err() { printf '\033[1;31m[glofas-mcp]\033[0m %s\n' "$*" >&2; }

prompt_read() {
  local _var="$1"
  local _prompt="$2"
  local _silent="${3:-false}"
  local _val=""
  if [[ ! -t 0 && -r /dev/tty ]]; then
    if [[ "${_silent}" == "true" ]]; then
      read -r -s -p "${_prompt}" _val </dev/tty
    else
      read -r -p "${_prompt}" _val </dev/tty
    fi
  else
    if [[ "${_silent}" == "true" ]]; then
      read -r -s -p "${_prompt}" _val
    else
      read -r -p "${_prompt}" _val
    fi
  fi
  printf -v "${_var}" '%s' "${_val}"
}

# 1. Verify Docker availability
if ! command -v docker >/dev/null 2>&1; then
  err "Docker is required but was not found on PATH."
  err "Install Docker Desktop or Docker Engine first: https://docs.docker.com/get-docker/"
  exit 1
fi

if ! docker info >/dev/null 2>&1; then
  err "Docker daemon is not running or not accessible by the current user."
  exit 1
fi

# Detect whether we are running inside a local git checkout of the repo
SCRIPT_DIR=""
REPO_ROOT=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [[ -f "${SCRIPT_DIR}/../Dockerfile" ]]; then
    REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
  elif [[ -f "${SCRIPT_DIR}/Dockerfile" ]]; then
    REPO_ROOT="${SCRIPT_DIR}"
  fi
fi

# Try inferring owner/repo from git origin when inside a local clone (supports forks),
# then fall back to DEFAULT_REPO for remote one-liner installs.
if [[ -z "${REPO}" && -n "${REPO_ROOT}" ]] && command -v git >/dev/null 2>&1; then
  ORIGIN_URL="$(git -C "${REPO_ROOT}" remote get-url origin 2>/dev/null || true)"
  if [[ "${ORIGIN_URL}" =~ github\.com[:/]([^/]+/[^/.]+)(\.git)?$ ]]; then
    REPO="${BASH_REMATCH[1]}"
  fi
fi
REPO="${REPO:-${DEFAULT_REPO}}"

# 2. Acquire Docker image (hybrid: local build vs GHCR pull)
GHCR_IMAGE=""
if [[ -n "${REPO}" ]]; then
  REPO_LOWER="$(printf '%s' "${REPO}" | tr '[:upper:]' '[:lower:]')"
  GHCR_IMAGE="ghcr.io/${REPO_LOWER}:latest"
fi

if [[ "${MODE}" == "auto" ]]; then
  if [[ -n "${REPO_ROOT}" ]]; then
    MODE="build"
  elif [[ -n "${GHCR_IMAGE}" ]]; then
    MODE="pull"
  else
    err "Cannot determine image source outside a local clone without --repo <owner/repo> or --image <ref>."
    exit 1
  fi
fi

if [[ "${MODE}" == "pull" ]]; then
  IMAGE="${IMAGE:-${GHCR_IMAGE}}"
  if [[ -z "${IMAGE}" ]]; then
    err "--pull requires --image <ref> or --repo <owner/repo>."
    exit 1
  fi
  log "Pulling Docker image ${IMAGE}..."
  if ! docker pull "${IMAGE}"; then
    warn "Could not pull ${IMAGE} from registry."
    if [[ -n "${REPO_ROOT}" ]]; then
      warn "Falling back to local docker build from ${REPO_ROOT}..."
      IMAGE="${DEFAULT_IMAGE_LOCAL}"
      docker build -t "${IMAGE}" "${REPO_ROOT}"
    elif [[ -n "${REPO}" ]] && command -v git >/dev/null 2>&1; then
      warn "Falling back to shallow-cloning https://github.com/${REPO}.git and building locally..."
      TMP_CLONE="$(mktemp -d)"
      trap 'rm -rf "${TMP_CLONE}"' EXIT
      git clone --depth 1 "https://github.com/${REPO}.git" "${TMP_CLONE}"
      IMAGE="${DEFAULT_IMAGE_LOCAL}"
      docker build -t "${IMAGE}" "${TMP_CLONE}"
    else
      err "Fallback build unavailable. Clone the repository and rerun ./scripts/install.sh --build."
      exit 1
    fi
  fi
else
  IMAGE="${IMAGE:-${DEFAULT_IMAGE_LOCAL}}"
  if [[ -z "${REPO_ROOT}" ]]; then
    err "--build must be run from a local clone containing Dockerfile."
    exit 1
  fi
  log "Building Docker image ${IMAGE} from ${REPO_ROOT}..."
  docker build -t "${IMAGE}" "${REPO_ROOT}"
fi

# 3. Configure ~/.cdsapirc (or custom RC file)
write_rc_file() {
  local target_file="$1"
  local url="$2"
  local key="$3"
  mkdir -p "$(dirname "${target_file}")"
  umask 077
  cat > "${target_file}" <<EOF
url: ${url}
key: ${key}
EOF
  chmod 600 "${target_file}"
  log "Saved EWDS/CDS credentials to ${target_file} (mode 600)."
}

configure_credentials() {
  if [[ -n "${API_KEY}" ]]; then
    API_URL="${API_URL:-${DEFAULT_EWDS_URL}}"
    write_rc_file "${RC_FILE}" "${API_URL}" "${API_KEY}"
    return
  fi

  local existing_url=""
  if [[ -f "${RC_FILE}" ]]; then
    existing_url="$(grep -iE '^[[:space:]]*url[[:space:]]*:' "${RC_FILE}" | head -n1 | cut -d: -f2- | xargs || true)"
  fi

  if [[ "${NON_INTERACTIVE}" == "true" ]]; then
    if [[ -f "${RC_FILE}" ]]; then
      log "Using existing credentials file ${RC_FILE} (url: ${existing_url:-unknown})."
      return
    fi
    err "Non-interactive mode requires --api-key or an existing ${RC_FILE}."
    exit 1
  fi

  if [[ -f "${RC_FILE}" ]]; then
    echo ""
    log "Found existing credentials file: ${RC_FILE} (url: ${existing_url:-<unset>})"
    if [[ "${existing_url}" == *"ewds.climate.copernicus.eu"* ]]; then
      local keep_choice=""
      prompt_read keep_choice "Keep existing ${RC_FILE}? [Y/n]: "
      if [[ -z "${keep_choice}" || "${keep_choice}" =~ ^[Yy]$ ]]; then
        return
      fi
    else
      warn "${RC_FILE} currently points to '${existing_url:-<unset>}', not EWDS (${DEFAULT_EWDS_URL})."
      echo "Choose an option:"
      echo "  1) Overwrite ${RC_FILE} with your EWDS credentials"
      echo "  2) Keep ${RC_FILE} untouched and save EWDS credentials to ${HOME}/.ewdsapirc"
      echo "  3) Use existing ${RC_FILE} as-is"
      local rc_choice=""
      prompt_read rc_choice "Selection [1/2/3] (default 1): "
      case "${rc_choice:-1}" in
        2) RC_FILE="${HOME}/.ewdsapirc" ;;
        3) return ;;
        *) ;;
      esac
    fi
  fi

  echo ""
  log "Enter your Copernicus EWDS API credentials."
  echo "  Obtain your Personal Access Token at: https://ewds.climate.copernicus.eu/profile"
  echo "  Ensure you have accepted the cems-glofas-forecast licence at:"
  echo "  https://ewds.climate.copernicus.eu/datasets/cems-glofas-forecast"
  echo ""

  local input_url=""
  prompt_read input_url "CDS/EWDS API URL [${DEFAULT_EWDS_URL}]: "
  API_URL="${input_url:-${DEFAULT_EWDS_URL}}"

  local input_key=""
  while [[ -z "${input_key}" ]]; do
    prompt_read input_key "CDS/EWDS API Key (hidden): " "true"
    echo ""
    if [[ -z "${input_key}" ]]; then
      warn "API key cannot be empty."
    fi
  done

  write_rc_file "${RC_FILE}" "${API_URL}" "${input_key}"
}

configure_credentials

# 4. Prepare persistent host cache directory
mkdir -p "${CACHE_DIR}"

# Build exact Docker run arguments (absolute paths + host UID:GID on Linux so chmod 600 RC file is readable)
DOCKER_USER_ARGS=()
if [[ "$(uname -s)" == "Linux" ]]; then
  DOCKER_USER_ARGS=(--user "$(id -u):$(id -g)")
fi

DOCKER_STDIO_ARGS=(
  run -i --rm
  "${DOCKER_USER_ARGS[@]}"
  -e HOME=/home/mcp
  -e GLOFAS_CACHE_DIR=/data/cache
  -v "${RC_FILE}:/home/mcp/.cdsapirc:ro"
  -v "${CACHE_DIR}:/data/cache"
  "${IMAGE}"
)

# 5. Auth smoke-test
if [[ "${SKIP_AUTH_CHECK}" != "true" ]]; then
  log "Verifying credentials against EWDS..."
  if docker run --rm \
      "${DOCKER_USER_ARGS[@]}" \
      -e HOME=/home/mcp \
      -v "${RC_FILE}:/home/mcp/.cdsapirc:ro" \
      "${IMAGE}" --check-auth; then
    log "Credentials verified successfully."
  else
    warn "EWDS authentication check failed. You can still finish agent registration and fix ${RC_FILE} later."
    warn "Remember to accept the dataset Terms of Use at: https://ewds.climate.copernicus.eu/datasets/cems-glofas-forecast"
  fi
fi

# 6. Register with selected coding agent(s)
if [[ -z "${AGENTS}" && "${NON_INTERACTIVE}" != "true" ]]; then
  echo ""
  echo "Which coding agent(s) would you like to configure?"
  echo "  1) Claude Code"
  echo "  2) Antigravity"
  echo "  3) Codex"
  echo "  4) OpenCode"
  echo "  5) All of the above"
  echo "  6) None (just print config snippets)"
  agent_input=""
  prompt_read agent_input "Enter comma-separated choices [1-6] (default 6): "
  case "${agent_input:-6}" in
    *5*) AGENTS="claude,antigravity,codex,opencode" ;;
    *6*) AGENTS="none" ;;
    *)
      selected=()
      [[ "${agent_input}" == *1* ]] && selected+=("claude")
      [[ "${agent_input}" == *2* ]] && selected+=("antigravity")
      [[ "${agent_input}" == *3* ]] && selected+=("codex")
      [[ "${agent_input}" == *4* ]] && selected+=("opencode")
      AGENTS="$(IFS=,; echo "${selected[*]}")"
      ;;
  esac
fi

[[ "${AGENTS}" == "all" ]] && AGENTS="claude,antigravity,codex,opencode"

configure_json_mcp() {
  local target_path="$1"
  local root_key="$2"
  local style="$3"   # standard | antigravity | opencode
  if ! command -v python3 >/dev/null 2>&1; then
    warn "python3 not found on host; skipping automatic JSON update for ${target_path}."
    return 1
  fi
  python3 - "${target_path}" "${root_key}" "${style}" "${DOCKER_STDIO_ARGS[@]}" <<'PY'
import json
import os
import sys
from pathlib import Path

target = Path(sys.argv[1]).expanduser()
root_key = sys.argv[2]
style = sys.argv[3]
docker_args = sys.argv[4:]

target.parent.mkdir(parents=True, exist_ok=True)
data = {}
if target.is_file():
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"Cannot safely parse existing JSON at {target}: {exc}", file=sys.stderr)
        sys.exit(1)

section = data.setdefault(root_key, {})
if style == "opencode":
    section["glofas"] = {
        "type": "local",
        "command": ["docker", *docker_args],
        "enabled": True,
    }
elif style == "antigravity":
    section["glofas"] = {
        "command": "docker",
        "args": docker_args,
        "disabled": False,
        "timeoutSeconds": 600,
    }
else:
    section["glofas"] = {
        "command": "docker",
        "args": docker_args,
    }

tmp = target.with_suffix(target.suffix + ".tmp")
tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
os.replace(tmp, target)
PY
  log "Updated ${target_path}."
}

configure_codex_toml() {
  local target_path="${HOME}/.codex/config.toml"
  if ! command -v python3 >/dev/null 2>&1; then
    warn "python3 not found on host; skipping automatic Codex config update."
    return 1
  fi
  python3 - "${target_path}" "${DOCKER_STDIO_ARGS[@]}" <<'PY'
import json
import os
import re
import sys
from pathlib import Path

target = Path(sys.argv[1]).expanduser()
docker_args = sys.argv[2:]
target.parent.mkdir(parents=True, exist_ok=True)

args_toml = ", ".join(json.dumps(a) for a in docker_args)
block = (
    "[mcp_servers.glofas]\n"
    'command = "docker"\n'
    f"args = [{args_toml}]\n"
)

content = target.read_text(encoding="utf-8") if target.is_file() else ""
pattern = re.compile(r"(?ms)^\[mcp_servers\.glofas\]\n.*?(?=^\[|\Z)")
if pattern.search(content):
    new_content = pattern.sub(block + "\n", content)
else:
    sep = "\n" if content and not content.endswith("\n\n") else ""
    new_content = content + sep + block

tmp = target.with_suffix(".toml.tmp")
tmp.write_text(new_content, encoding="utf-8")
os.replace(tmp, target)
PY
  log "Updated ${target_path}."
}

IFS=',' read -r -a AGENT_LIST <<< "${AGENTS}"
for agent in "${AGENT_LIST[@]}"; do
  case "${agent}" in
    claude)
      if command -v claude >/dev/null 2>&1; then
        log "Registering glofas with Claude Code CLI..."
        claude mcp remove glofas >/dev/null 2>&1 || true
        claude mcp add --transport stdio glofas -- docker "${DOCKER_STDIO_ARGS[@]}"
      else
        configure_json_mcp "${HOME}/.claude.json" "mcpServers" "standard"
      fi
      ;;
    antigravity)
      configure_json_mcp "${HOME}/.gemini/config/mcp_config.json" "mcpServers" "antigravity"
      ;;
    codex)
      configure_codex_toml
      ;;
    opencode)
      configure_json_mcp "${HOME}/.config/opencode/opencode.json" "mcp" "opencode"
      ;;
    none|"")
      ;;
    *)
      warn "Unknown agent '${agent}', skipping."
      ;;
  esac
done

echo ""
log "Installation complete!"
echo "Stdio command registered for MCP clients:"
printf '  docker'
for arg in "${DOCKER_STDIO_ARGS[@]}"; do
  printf ' %q' "${arg}"
done
echo ""
