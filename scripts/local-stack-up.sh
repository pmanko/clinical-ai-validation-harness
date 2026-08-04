#!/usr/bin/env bash
# One-shot local dev bring-up after a reboot or Docker Desktop restart.
#
# Assumes the one-time setup is already done: Homebrew, Docker Desktop, uv,
# Maven/Java, Node/yarn, llama.cpp installed; chartsearchai/querystore .omod
# files and the chartsearchai ESM bundle already built into artifacts/;
# .env.chartsearch configured; querystore backend already switched to
# elasticsearch with bootstrap.autostart. This script does NOT rebuild any of
# that — it just starts the processes/containers so the stack (and the
# already-indexed patient data) comes back up as it was.
#
# Re-run anytime; every step is idempotent. For a first setup or after source
# changes, use `make chartsearchai-local` instead.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ROOT}/.env.chartsearch"
COMPOSE_FILE="${ROOT}/compose/openmrs-2.8-refapp.yml"
STARTED_ROUTER=0

cd "${ROOT}"

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || fail "required command not found: $1"
}

validate_timeout() {
  local name="$1"
  local value="$2"
  [[ "${value}" =~ ^[1-9][0-9]*$ ]] || fail "${name} must be a positive integer (got: ${value})"
}

stop_started_router() {
  if [[ "${STARTED_ROUTER}" != 1 ]]; then
    return
  fi
  LLAMA_ROUTER_RUNTIME_DIR="${ROUTER_RUNTIME_DIR}" \
    "${ROOT}/scripts/llama-router-down.sh" >/dev/null 2>&1 || true
  STARTED_ROUTER=0
}

handle_signal() {
  stop_started_router
  fail "startup interrupted; the router started by this run was stopped"
}

trap handle_signal INT TERM

echo "==> Loading local configuration"
[[ -f "${ENV_FILE}" ]] || fail ".env.chartsearch not found; copy .env.chartsearch.example and configure it first"
# This is an operator-owned shell environment file, matching the repository's
# other local launchers. Export its values for host tools and Compose.
set -a
# shellcheck disable=SC1090
. "${ENV_FILE}"
set +a

ROUTER_RUNTIME_DIR="${LLAMA_ROUTER_RUNTIME_DIR:-${ROOT}/artifacts/llama-router}"
ROUTER_LOG_FILE="${ROUTER_RUNTIME_DIR}/router.log"
ROUTER_PORT="${LLAMA_ROUTER_PORT:-8077}"
ROUTER_URL="http://127.0.0.1:${ROUTER_PORT}/v1/models"
DOCKER_TIMEOUT_SECONDS="${LOCAL_STACK_DOCKER_TIMEOUT_SECONDS:-180}"
ROUTER_TIMEOUT_SECONDS="${LOCAL_STACK_ROUTER_TIMEOUT_SECONDS:-60}"

validate_timeout LOCAL_STACK_DOCKER_TIMEOUT_SECONDS "${DOCKER_TIMEOUT_SECONDS}"
validate_timeout LOCAL_STACK_ROUTER_TIMEOUT_SECONDS "${ROUTER_TIMEOUT_SECONDS}"

echo "==> Loading Homebrew environment when installed"
if ! command -v docker >/dev/null 2>&1 || ! command -v llama-server >/dev/null 2>&1; then
  for brew_path in /opt/homebrew/bin/brew /usr/local/bin/brew; do
    if [[ -x "${brew_path}" ]]; then
      eval "$("${brew_path}" shellenv bash)"
      break
    fi
  done
fi

require_command curl
require_command docker
require_command git

echo "==> Checking Docker Desktop"
if ! docker info >/dev/null 2>&1; then
  if docker desktop version >/dev/null 2>&1; then
    echo "    starting Docker Desktop through its CLI..."
    docker desktop start >/dev/null || fail "Docker Desktop reported that it could not start"
  elif [[ "$(uname -s)" == "Darwin" ]] && command -v open >/dev/null 2>&1; then
    echo "    starting Docker Desktop..."
    open -gja Docker || fail "macOS could not launch Docker Desktop"
  else
    fail "Docker is installed but its daemon is unavailable; start Docker and retry"
  fi
  printf '    waiting up to %ss for the daemon' "${DOCKER_TIMEOUT_SECONDS}"
  docker_elapsed=0
  until docker info >/dev/null 2>&1; do
    if (( docker_elapsed >= DOCKER_TIMEOUT_SECONDS )); then
      printf '\n' >&2
      fail "Docker did not become ready within ${DOCKER_TIMEOUT_SECONDS}s"
    fi
    printf '.'
    sleep 2
    docker_elapsed=$((docker_elapsed + 2))
  done
  printf '\n'
fi
echo "    docker is up"

if [[ -z "${HUB_BUILD_REVISION:-}" ]]; then
  HUB_BUILD_REVISION="$(git -C targets/med-agent-hub rev-parse HEAD 2>/dev/null)" \
    || fail "cannot resolve targets/med-agent-hub; initialize the project submodules first"
fi
export HUB_BUILD_REVISION
export COMPOSE_ENV_FILE="${ENV_FILE}"
export COMPOSE_FILE

echo "==> Validating the resolved Docker Compose configuration"
docker compose --env-file "${ENV_FILE}" -f "${COMPOSE_FILE}" config --quiet

echo "==> Checking llama-router (:${ROUTER_PORT})"
if curl --fail --silent --show-error --max-time 3 "${ROUTER_URL}" >/dev/null 2>&1; then
  echo "    already running"
else
  require_command llama-server
  mkdir -p "${ROUTER_RUNTIME_DIR}"
  echo "    starting managed router (log: ${ROUTER_LOG_FILE})"
  STARTED_ROUTER=1
  if ! env \
      LLAMA_MODEL_DIR="${LLAMA_MODEL_DIR:-}" \
      LLAMA_ROUTER_MODELS_MAX="${LLAMA_ROUTER_MODELS_MAX:-2}" \
      LLAMA_ROUTER_PORT="${ROUTER_PORT}" \
      LLAMA_ROUTER_RUNTIME_DIR="${ROUTER_RUNTIME_DIR}" \
      LLAMA_ROUTER_READY_TIMEOUT_SECONDS="${ROUTER_TIMEOUT_SECONDS}" \
      "${ROOT}/scripts/llama-router-up.sh" --daemon; then
    stop_started_router
    fail "managed llama-router startup failed; inspect ${ROUTER_LOG_FILE}"
  fi
  echo "    ready"
fi

echo "==> Bringing up the existing Docker Compose stack (builds disabled)"
if ! "${ROOT}/scripts/stack-up.sh" --wait --no-build; then
  stop_started_router
  fail "Compose startup failed; inspect: docker compose --env-file .env.chartsearch -f compose/openmrs-2.8-refapp.yml logs"
fi

trap - INT TERM

cat <<EOF

Stack is up:
  OpenMRS SPA:   http://localhost:${HARNESS_PROXY_HTTP_PORT:-8088}/openmrs/spa
  llama-router:  http://localhost:${ROUTER_PORT}/v1/models
  Elasticsearch: http://localhost:${QUERYSTORE_ES_PORT:-9200}/_cat/indices?v

Stop everything with: make local-stack-down
EOF
