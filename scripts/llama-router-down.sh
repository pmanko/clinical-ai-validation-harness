#!/usr/bin/env bash
# Stop only the managed local llama.cpp router recorded by `llama-router-up.sh --daemon`.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="${LLAMA_ROUTER_RUNTIME_DIR:-${ROOT}/artifacts/llama-router}"
PID_FILE="${RUNTIME_DIR}/router.pid"
PORT_FILE="${RUNTIME_DIR}/router.port"
LABEL_FILE="${RUNTIME_DIR}/router.label"
SHUTDOWN_TIMEOUT_SECONDS="${LLAMA_ROUTER_SHUTDOWN_TIMEOUT_SECONDS:-10}"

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
  local value="$1"
  validate_positive_integer LLAMA_ROUTER_PORT "${value}"
  (( 10#${value} <= 65535 )) \
    || fail "LLAMA_ROUTER_PORT must be at most 65535 (got: ${value})"
}

clear_ownership() {
  rm -f "${PID_FILE}" "${PORT_FILE}" "${LABEL_FILE}"
}

pid_is_alive() {
  local pid="$1"
  kill -0 "${pid}" >/dev/null 2>&1
}

wait_for_pid_exit() {
  local pid="$1" deadline=$((SECONDS + SHUTDOWN_TIMEOUT_SECONDS))
  while pid_is_alive "${pid}"; do
    (( SECONDS >= deadline )) && return 1
    sleep 1
  done
}

validate_positive_integer LLAMA_ROUTER_SHUTDOWN_TIMEOUT_SECONDS "${SHUTDOWN_TIMEOUT_SECONDS}"

if [ ! -e "${PID_FILE}" ] && [ ! -e "${PORT_FILE}" ] && [ ! -e "${LABEL_FILE}" ]; then
  echo "no managed llama.cpp router recorded; leaving externally managed routers running"
  exit 0
fi

ROUTER_PORT="${LLAMA_ROUTER_PORT:-8077}"
if [ -s "${PORT_FILE}" ]; then
  ROUTER_PORT="$(cat "${PORT_FILE}")"
fi
validate_port "${ROUTER_PORT}"

ROUTER_PID=""
PID_IS_VALID=1
if [ -e "${PID_FILE}" ]; then
  ROUTER_PID="$(cat "${PID_FILE}")"
  if ! [[ "${ROUTER_PID}" =~ ^[1-9][0-9]*$ ]]; then
    PID_IS_VALID=0
  fi
fi

PLATFORM="$(uname -s)"
if [ "${PLATFORM}" = "Darwin" ] && [ -s "${LABEL_FILE}" ]; then
  command -v launchctl >/dev/null 2>&1 || fail "launchctl is required to stop the recorded macOS router"
  LABEL="$(cat "${LABEL_FILE}")"
  [[ "${LABEL}" =~ ^[A-Za-z0-9._-]+$ ]] \
    || fail "invalid launchd label in ${LABEL_FILE}: ${LABEL}"
  SERVICE_TARGET="gui/$(id -u)/${LABEL}"
  if [ "${PID_IS_VALID}" != 1 ]; then
    echo "WARN: ignoring invalid optional launchd PID in ${PID_FILE}: ${ROUTER_PID}" >&2
    ROUTER_PID=""
  fi

  if ! launchctl print "${SERVICE_TARGET}" >/dev/null 2>&1; then
    if [ -n "${ROUTER_PID}" ] && pid_is_alive "${ROUTER_PID}"; then
      fail "launchd job ${LABEL} is missing but recorded PID ${ROUTER_PID} is still running"
    fi
    clear_ownership
    echo "managed llama.cpp router was already stopped"
    exit 0
  fi

  if ! launchctl remove "${LABEL}" >/dev/null 2>&1; then
    fail "launchctl could not remove managed job ${LABEL}; ownership files were retained"
  fi

  deadline=$((SECONDS + SHUTDOWN_TIMEOUT_SECONDS))
  while launchctl print "${SERVICE_TARGET}" >/dev/null 2>&1 \
      || { [ -n "${ROUTER_PID}" ] && pid_is_alive "${ROUTER_PID}"; }; do
    if (( SECONDS >= deadline )); then
      fail "managed launchd job ${LABEL} did not stop within ${SHUTDOWN_TIMEOUT_SECONDS}s; ownership files were retained"
    fi
    sleep 1
  done

  clear_ownership
  echo "llama.cpp router stopped on :${ROUTER_PORT} (${LABEL})"
  exit 0
fi

if [ "${PID_IS_VALID}" != 1 ]; then
  fail "invalid managed router PID in ${PID_FILE}: ${ROUTER_PID}"
fi

if [ -z "${ROUTER_PID}" ]; then
  fail "managed router ownership is incomplete: ${PID_FILE} is missing"
fi

ROUTER_COMMAND="$(ps -ww -p "${ROUTER_PID}" -o command= 2>/dev/null || true)"
if [ -z "${ROUTER_COMMAND}" ]; then
  if pid_is_alive "${ROUTER_PID}"; then
    fail "refusing to stop unverified PID ${ROUTER_PID}; ownership files were retained"
  fi
  clear_ownership
  echo "managed llama.cpp router was already stopped"
  exit 0
fi

case "${ROUTER_COMMAND}" in
  *llama-server*"--models-preset ${ROOT}/scripts/llama-router.ini"*"--port ${ROUTER_PORT}"*) ;;
  *)
    fail "refusing to stop unverified PID ${ROUTER_PID}; ownership files were retained (command: ${ROUTER_COMMAND})"
    ;;
esac

if ! kill "${ROUTER_PID}" >/dev/null 2>&1 && pid_is_alive "${ROUTER_PID}"; then
  fail "could not signal managed router PID ${ROUTER_PID}; ownership files were retained"
fi

if ! wait_for_pid_exit "${ROUTER_PID}"; then
  echo "WARN: router PID ${ROUTER_PID} did not stop within ${SHUTDOWN_TIMEOUT_SECONDS}s; sending SIGKILL" >&2
  if ! kill -KILL "${ROUTER_PID}" >/dev/null 2>&1 && pid_is_alive "${ROUTER_PID}"; then
    fail "could not kill managed router PID ${ROUTER_PID}; ownership files were retained"
  fi
  if ! wait_for_pid_exit "${ROUTER_PID}"; then
    fail "managed router PID ${ROUTER_PID} remained alive after SIGKILL; ownership files were retained"
  fi
fi

clear_ownership
echo "llama.cpp router stopped on :${ROUTER_PORT} (pid ${ROUTER_PID})"
