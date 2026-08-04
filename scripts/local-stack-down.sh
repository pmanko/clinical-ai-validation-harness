#!/usr/bin/env bash
# Stop the local dev stack started by scripts/local-stack-up.sh.
#
# Leaves Docker volumes intact (patient data, ES index, module state) so the
# next local-stack-up.sh brings everything back exactly as it was. Does not
# stop Docker Desktop itself or uninstall anything.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ROOT}/.env.chartsearch"
COMPOSE_FILE="${ROOT}/compose/openmrs-2.8-refapp.yml"
cd "${ROOT}"

echo "==> Loading local configuration when available"
if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "${ENV_FILE}"
  set +a
else
  echo "WARNING: .env.chartsearch is missing; Compose teardown may lack required interpolation values" >&2
fi
ROUTER_RUNTIME_DIR="${LLAMA_ROUTER_RUNTIME_DIR:-${ROOT}/artifacts/llama-router}"

if ! command -v docker >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1; then
  for brew_path in /opt/homebrew/bin/brew /usr/local/bin/brew; do
    if [[ -x "${brew_path}" ]]; then
      eval "$("${brew_path}" shellenv bash)"
      break
    fi
  done
fi

if [[ -z "${HUB_BUILD_REVISION:-}" ]]; then
  HUB_BUILD_REVISION="$(git -C targets/med-agent-hub rev-parse HEAD 2>/dev/null || printf 'local-stack-down')"
fi
export HUB_BUILD_REVISION
export COMPOSE_FILE
if [[ -f "${ENV_FILE}" ]]; then
  export COMPOSE_ENV_FILE="${ENV_FILE}"
fi

result=0
echo "==> Stopping the Docker Compose stack (named volumes preserved)"
if ! "${ROOT}/scripts/stack-down.sh"; then
  echo "WARNING: Docker Compose teardown failed; continuing with router cleanup" >&2
  result=1
fi

echo "==> Stopping llama-router"
if ! LLAMA_ROUTER_RUNTIME_DIR="${ROUTER_RUNTIME_DIR}" \
    "${ROOT}/scripts/llama-router-down.sh"; then
  echo "WARNING: managed llama-router teardown failed; ownership files were retained" >&2
  result=1
fi

echo "Done."
exit "${result}"
