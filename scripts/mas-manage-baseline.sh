#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------------
# mas-manage-baseline.sh — read-only lookup across the extracted versions
# ---------------------------------------------------------------------------
# Not a workflow step: it reads MANAGE/ and never extracts, pulls or writes.
# Runs scripts/mas_baseline.py with python3 on the host, or (when the host has
# none) in a throwaway python container of the configured engine.
#
# Usage:
#   mas-manage-baseline.sh inventory [--details] [--json]
#   mas-manage-baseline.sh find PATTERN [--unit SEL]... [--app APP | --package PKG] ...
#   mas-manage-baseline.sh compare PATH --from SEL --to SEL [--app APP | --package PKG | --area AREA]
#   mas-manage-baseline.sh --help | <command> --help
#
# MAS_MANAGE_DIR (or --manage-dir DIR before the command) reads another
# extraction folder; the container fallback can only read folders inside this
# repository. Exit codes: 0 ok (compare: identical), 1 compare found
# differences, 2 error.
# ---------------------------------------------------------------------------

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=scripts/config-lib.sh
source "${SCRIPT_DIR}/config-lib.sh"

ARGS=("$@")
MANAGE_DIR_ARG=""
for ((i = 0; i < ${#ARGS[@]}; i++)); do
  case "${ARGS[i]}" in
    --manage-dir) MANAGE_DIR_ARG="${ARGS[i + 1]:-}" ;;
    --manage-dir=*) MANAGE_DIR_ARG="${ARGS[i]#--manage-dir=}" ;;
  esac
done
if [[ -z "${MANAGE_DIR_ARG}" && -n "${MAS_MANAGE_DIR:-}" ]]; then
  MANAGE_DIR_ARG="${MAS_MANAGE_DIR}"
  ARGS=(--manage-dir "${MAS_MANAGE_DIR}" "$@")
fi

# The container engine is only needed when the host has no python3.
if ! command -v python3 &>/dev/null; then
  config_init || exit 2
  # shellcheck source=scripts/container-runtime.sh
  source "${SCRIPT_DIR}/container-runtime.sh"
  CONTAINER_ENGINE="$(resolve_container_engine "${CONFIG}")" || exit 2
  if [[ -n "${MANAGE_DIR_ARG}" ]]; then
    dir="$(cd "${MANAGE_DIR_ARG}" 2>/dev/null && pwd || echo "${MANAGE_DIR_ARG}")"
    if [[ "${dir}" != "${REPO_ROOT}" && "${dir}" != "${REPO_ROOT}/"* ]]; then
      echo "ERROR: ${MANAGE_DIR_ARG} is outside ${REPO_ROOT}: without python3 on the host the lookup runs in a container that only sees this repository." >&2
      exit 2
    fi
  fi
fi

run_python "${SCRIPT_DIR}/mas_baseline.py" ${ARGS[@]+"${ARGS[@]}"}
