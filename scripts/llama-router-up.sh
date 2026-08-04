#!/usr/bin/env bash
# Launch the llama.cpp Router Mode server behind med-agent-hub profiles
# (GGUF + OpenAI-compatible API on :8077). Product clients never call it directly.
#
# Why HF_HOME is redirected to an empty dir: build 9430's router auto-publishes
# EVERY model in the HF cache as an extra preset on top of scripts/llama-router.ini
# (with default/untuned settings — no DRY, no seed), and there is no flag to disable
# it. All INI sections use local model= paths (stable symlinks under
# LLAMA_MODEL_DIR -> the real GGUF files), so pointing HF_HOME at an empty dir costs
# nothing at runtime and makes /v1/models == exactly the INI's sections.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EMPTY_HF="${HOME}/.cache/llama-router-emptyhf"
ROUTER_PORT="${LLAMA_ROUTER_PORT:-8077}"
MODEL_DIR="${LLAMA_MODEL_DIR:-${HOME}/.cache/llama-router-models}"
RUNTIME_DIR="${LLAMA_ROUTER_RUNTIME_DIR:-${ROOT}/artifacts/llama-router}"
RUNTIME_MODELS="${RUNTIME_DIR}/models"
PID_FILE="${RUNTIME_DIR}/router.pid"
PORT_FILE="${RUNTIME_DIR}/router.port"
LABEL_FILE="${RUNTIME_DIR}/router.label"
READY_TIMEOUT_SECONDS="${LLAMA_ROUTER_READY_TIMEOUT_SECONDS:-60}"
DAEMON=0

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

validate_positive_integer() {
  local name="$1" value="$2"
  [[ "${value}" =~ ^[1-9][0-9]*$ ]] \
    || fail "${name} must be a positive integer (got: ${value})"
}

validate_port() {
  validate_positive_integer LLAMA_ROUTER_PORT "${ROUTER_PORT}"
  (( 10#${ROUTER_PORT} <= 65535 )) \
    || fail "LLAMA_ROUTER_PORT must be at most 65535 (got: ${ROUTER_PORT})"
}

launchd_label() {
  local configured="${LLAMA_ROUTER_LAUNCHD_LABEL:-}" identity checksum
  if [ -n "${configured}" ]; then
    [[ "${configured}" =~ ^[A-Za-z0-9._-]+$ ]] \
      || fail "LLAMA_ROUTER_LAUNCHD_LABEL contains unsupported characters"
    printf '%s\n' "${configured}"
    return
  fi
  identity="${ROOT}:${RUNTIME_DIR}:${ROUTER_PORT}"
  checksum="$(printf '%s' "${identity}" | cksum | awk '{print $1}')"
  printf 'org.openclinai.llama-router.%s.%s\n' "${ROUTER_PORT}" "${checksum}"
}

if [ "${1:-}" = "--daemon" ]; then
  DAEMON=1
elif [ "$#" -gt 0 ]; then
  echo "usage: $0 [--daemon]" >&2
  exit 2
fi

validate_port
if [ "${DAEMON}" = "1" ]; then
  validate_positive_integer LLAMA_ROUTER_READY_TIMEOUT_SECONDS "${READY_TIMEOUT_SECONDS}"
fi

if [ ! -d "${MODEL_DIR}" ]; then
  echo "ERROR: LLAMA_MODEL_DIR does not exist: ${MODEL_DIR}" >&2
  echo "Place GGUF files there using the filenames in scripts/llama-router.ini," >&2
  echo "or set LLAMA_MODEL_DIR to an existing model directory." >&2
  exit 1
fi

mkdir -p "${EMPTY_HF}" "${RUNTIME_DIR}"
if [ -e "${RUNTIME_MODELS}" ] && [ ! -L "${RUNTIME_MODELS}" ]; then
  echo "ERROR: ${RUNTIME_MODELS} exists and is not a symlink." >&2
  exit 1
fi
ln -sfn "${MODEL_DIR}" "${RUNTIME_MODELS}"
cd "${ROOT}"

if [ "${DAEMON}" = "1" ]; then
  command -v curl >/dev/null 2>&1 || fail "curl is not on PATH"
  if curl -fsS --max-time 3 "http://127.0.0.1:${ROUTER_PORT}/v1/models" >/dev/null 2>&1; then
    echo "llama.cpp router already reachable on :${ROUTER_PORT}"
    exit 0
  fi

  command -v llama-server >/dev/null 2>&1 || fail "llama-server is not on PATH"
  mkdir -p "${RUNTIME_DIR}"

  if [ -e "${PID_FILE}" ] || [ -e "${PORT_FILE}" ] || [ -e "${LABEL_FILE}" ]; then
    LLAMA_ROUTER_RUNTIME_DIR="${RUNTIME_DIR}" \
      "${ROOT}/scripts/llama-router-down.sh" \
      || fail "could not stop the router already recorded in ${RUNTIME_DIR}"
  fi

  PLATFORM="$(uname -s)"
  if [ "${PLATFORM}" = "Darwin" ]; then
    LABEL="$(launchd_label)"
    command -v launchctl >/dev/null 2>&1 || {
      echo "ERROR: launchctl is required for managed macOS startup" >&2
      exit 1
    }
    printf '%s\n' "${ROUTER_PORT}" >"${PORT_FILE}"
    printf '%s\n' "${LABEL}" >"${LABEL_FILE}"
    if ! launchctl submit \
        -l "${LABEL}" \
        -o "${RUNTIME_DIR}/router.stdout.log" \
        -e "${RUNTIME_DIR}/router.log" \
        -- /usr/bin/env \
        HOME="${HOME}" \
        PATH="${PATH}" \
        LLAMA_MODEL_DIR="${MODEL_DIR}" \
        LLAMA_ROUTER_RUNTIME_DIR="${RUNTIME_DIR}" \
        LLAMA_ROUTER_MODELS_MAX="${LLAMA_ROUTER_MODELS_MAX:-4}" \
        LLAMA_ROUTER_PORT="${ROUTER_PORT}" \
        "${ROOT}/scripts/llama-router-up.sh"; then
      rm -f "${PORT_FILE}" "${LABEL_FILE}"
      fail "launchctl could not submit ${LABEL}"
    fi
  else
    printf '%s\n' "${ROUTER_PORT}" >"${PORT_FILE}"
    nohup env \
      LLAMA_MODEL_DIR="${MODEL_DIR}" \
      LLAMA_ROUTER_RUNTIME_DIR="${RUNTIME_DIR}" \
      LLAMA_ROUTER_MODELS_MAX="${LLAMA_ROUTER_MODELS_MAX:-4}" \
      LLAMA_ROUTER_PORT="${ROUTER_PORT}" \
      "${ROOT}/scripts/llama-router-up.sh" \
      >"${RUNTIME_DIR}/router.log" 2>&1 &
    echo "$!" >"${PID_FILE}"
  fi

  READY_DEADLINE=$((SECONDS + READY_TIMEOUT_SECONDS))
  while (( SECONDS < READY_DEADLINE )); do
    READY_REMAINING=$((READY_DEADLINE - SECONDS))
    CURL_TIMEOUT=3
    if (( READY_REMAINING < CURL_TIMEOUT )); then
      CURL_TIMEOUT="${READY_REMAINING}"
    fi
    if curl -fsS --max-time "${CURL_TIMEOUT}" \
        "http://127.0.0.1:${ROUTER_PORT}/v1/models" >/dev/null 2>&1; then
      if [ "${PLATFORM}" = "Darwin" ]; then
        ROUTER_PID="$(launchctl print "gui/$(id -u)/${LABEL}" 2>/dev/null \
          | awk '/pid =/ {print $3; exit}' || true)"
        [ -z "${ROUTER_PID}" ] || printf '%s\n' "${ROUTER_PID}" >"${PID_FILE}"
      fi
      echo "llama.cpp router ready on :${ROUTER_PORT}"
      exit 0
    fi
    (( SECONDS >= READY_DEADLINE )) && break
    sleep 1
  done

  echo "ERROR: llama.cpp router was not ready within ${READY_TIMEOUT_SECONDS}s on :${ROUTER_PORT}" >&2
  if [ -f "${RUNTIME_DIR}/router.stdout.log" ]; then
    echo "--- ${RUNTIME_DIR}/router.stdout.log" >&2
    tail -n 40 "${RUNTIME_DIR}/router.stdout.log" >&2 || true
  fi
  if [ -f "${RUNTIME_DIR}/router.log" ]; then
    echo "--- ${RUNTIME_DIR}/router.log" >&2
  fi
  tail -n 40 "${RUNTIME_DIR}/router.log" >&2 2>/dev/null || true
  LLAMA_ROUTER_RUNTIME_DIR="${RUNTIME_DIR}" \
    "${ROOT}/scripts/llama-router-down.sh" \
    || echo "WARN: failed to clean up the unready managed router; ownership files were retained" >&2
  exit 1
fi

# LLAMA_ROUTER_MODELS_MAX caps how many model instances stay co-resident, and it MUST be
# set per-workload — the tiers have wildly different footprints on this 64G host (Metal
# working-set limit ~48G), and one router can only be tuned for one of them at a time:
#
#   LOW / MED (interactive) — DEFAULT 4. Each turn cycles 4 distinct role-models
#     (orchestrator · expert · synthesizer · validator), all small/mid: LOW ~20G of weights,
#     MED ~34G — both fit co-resident, so 4 keeps every role-switch AND the next turn warm
#     (zero reloads). Anything LESS thrashes: with 4 distinct models cycled in order,
#     max=1/2/3 evicts the very model needed next, so every call reloads from disk (max=1
#     is why even the LOW team was painfully slow).
#
#   HIGH (benchmark) — set LLAMA_ROUTER_MODELS_MAX=1. Its 3 big GGUFs (19G/17G/29G) can't
#     co-reside: any two (~46-48G weights + KV) blow past the ~48G Metal limit and the
#     router thrashes (spawn -> child OOM-dies -> 500). One at a time loads each alone.
#
# Note: on a 64G host you cannot serve LOW/MED co-resident AND HIGH loaded at once
# (LOW+MED weights ~41G + one HIGH model ~29G > 64G) — pick the workload, restart to switch.
exec env HF_HOME="${EMPTY_HF}" llama-server \
  --models-preset "${ROOT}/scripts/llama-router.ini" \
  --models-max "${LLAMA_ROUTER_MODELS_MAX:-4}" --port "${ROUTER_PORT}" --host 0.0.0.0
