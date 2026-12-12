#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------------
# mas-manage-graphite-extract.sh — Graphite extraction, in three parts:
#   A. For every resolved MAS core version: copy /graphite/node_modules/@maximo
#      from its graphite-configuration image into
#      MANAGE/<tag>/core-<version>/GRAPHITE/node_modules/@maximo
#   B. For every resolved Manage version: unzip the Graphite app definitions
#      shipped in its SMP tree into MANAGE/<tag>/manage-<version>/GRAPHITE/apps/
#   C. For every resolved add-on: the same for the apps the add-on ships, from
#      MANAGE/<tag>/addon-<key>-<version>/SMP into its GRAPHITE/apps/ (an add-on
#      without Graphite apps is not an error)
# ---------------------------------------------------------------------------
# Versions come from status.operators.<tag>.core / .manage / .addons (written by
# step 2). Parts B and C need step 3 (SMP extract) to have run. Output folders are cleared
# first, so they mirror the images exactly. A core image already extracted in
# another folder (same digest) is copied locally instead of from a container.
#
# Usage: mas-manage-graphite-extract.sh [--tag <operatorTag>]... [--version <version>]...
#        (--version filters core and Manage versions, and the add-ons of a Manage version)
# ---------------------------------------------------------------------------
# Prerequisites:
#   - Container engine (docker | podman)
#   - yq (mikefarah) or python3, for reading the config files
# ---------------------------------------------------------------------------

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=scripts/config-lib.sh
source "${SCRIPT_DIR}/config-lib.sh"
config_init || exit 1     # config.local.yaml over config.defaults.yaml -> CONFIG

# Container engine (docker | podman) chosen by container.engine.
# shellcheck source=scripts/container-runtime.sh
source "${SCRIPT_DIR}/container-runtime.sh"
CONTAINER_ENGINE="$(resolve_container_engine "${CONFIG}")" || exit 1

# Parent run: part A over (tag, core version), part B over (tag, Manage
# version), part C over (tag, add-on, Manage version); one summary table each.
if [[ -z "${MAS_CHILD_TAG:-}" ]]; then
  RUN_HEADING="### Part A — Graphite @maximo framework (MAS core versions)" run_units "${BASH_SOURCE[0]}" core "$@"
  print_run_summary
  echo ""
  RUN_HEADING="### Part B — Graphite app definitions (Manage versions)" run_units "${BASH_SOURCE[0]}" manage "$@"
  print_run_summary
  echo ""
  RUN_HEADING="### Part C — Graphite app definitions (add-ons)" run_units "${BASH_SOURCE[0]}" addons "$@"
  print_run_summary
  exit "${RUN_RC}"
fi

TAG="${MAS_CHILD_TAG}"
KIND="${MAS_CHILD_KIND}"
VERSION="${MAS_CHILD_VERSION}"
UNIT_DIR="$(unit_dir "${REPO_ROOT}" "${TAG}" "${KIND}" "${VERSION}")"
UNIT_REL="${UNIT_DIR#"${REPO_ROOT}/"}"

# ---------------------------------------------------------------------------
# Part A child: one (tag, core version)
# ---------------------------------------------------------------------------
if [[ "${KIND}" == "core" ]]; then
  GRAPHITE_DIR="${UNIT_DIR}/GRAPHITE"
  OUTPUT_DIR="${GRAPHITE_DIR}/node_modules/@maximo"
  MARKER="${UNIT_DIR}/.graphite-source"
  CONTAINER_NAME="mas-manage-graphite-${TAG}-${VERSION}"

  IMAGE="$(status_field "${TAG}" core "${VERSION}" graphite)"
  if [[ -z "${IMAGE}" ]]; then
    echo "ERROR: status.operators.${TAG}.core.${VERSION}.graphite is not set in MANAGE/status.yaml." >&2
    echo "       Run scripts/mas-manage-resolve-image.sh first." >&2
    exit 1
  fi
  echo "Image: ${IMAGE}"
  result "Image" "${IMAGE}"

  REUSE_FROM=""
  for other_marker in "${REPO_ROOT}"/MANAGE/*/core-*/.graphite-source; do
    [[ -f "${other_marker}" ]] || continue
    other_dir="$(dirname "${other_marker}")"
    [[ "${other_dir}" == "${UNIT_DIR}" ]] && continue
    if [[ -d "${other_dir}/GRAPHITE/node_modules/@maximo" && "$(cat "${other_marker}")" == "${IMAGE}" ]]; then
      REUSE_FROM="${other_dir}"
      break
    fi
  done

  rm -f "${MARKER}"
  rm -rf "${GRAPHITE_DIR}"
  mkdir -p "${OUTPUT_DIR}"

  if [[ -n "${REUSE_FROM}" ]]; then
    echo "Same graphite image already extracted in ${REUSE_FROM#"${REPO_ROOT}/"} — copying locally ..."
    cp -Rp "${REUSE_FROM}/GRAPHITE/node_modules/@maximo/." "${OUTPUT_DIR}/"
    CONTAINER_LABEL="(copied from ${REUSE_FROM#"${REPO_ROOT}/"})"
  else
    echo "Pulling image (no-op if already cached) ..."
    "${CONTAINER_ENGINE}" pull "${IMAGE}" 2>&1 | tail -1
    # `<engine> cp` does not handle relative symlinks that point outside the
    # extracted tree (common in node_modules/.bin). tar inside a short-lived
    # --rm container piped to local tar avoids this limitation entirely.
    # Older images (e.g. 1.7.10) have ENTRYPOINT ["npm","run","start:server"],
    # which would receive the tar arguments; --entrypoint runs tar on every image.
    echo "Copying /graphite/node_modules/@maximo from container (this may take a while) ..."
    "${CONTAINER_ENGINE}" run --rm --entrypoint tar --name "${CONTAINER_NAME}" \
      "${IMAGE}" \
      -C /graphite/node_modules -cf - @maximo \
      | tar -xf - -C "$(dirname "${OUTPUT_DIR}")"
    CONTAINER_LABEL="${CONTAINER_NAME} (--rm)"
  fi
  echo "Copy complete."
  printf '%s\n' "${IMAGE}" > "${MARKER}"

  cat > "${UNIT_DIR}/images.yaml" <<EOF
# Generated by mas-agent — what this folder was extracted from.
operatorTag: "${TAG}"
catalogImage: "$(status_get "${TAG}" catalogImage)"
package: ibm-mas
version: "${VERSION}"
requested: "$(status_field "${TAG}" core "${VERSION}" requested)"
channel: "$(status_field "${TAG}" core "${VERSION}" channel)"
bundle: "$(status_field "${TAG}" core "${VERSION}" bundle)"
source: "$(status_field "${TAG}" core "${VERSION}" source)"
graphite: "${IMAGE}"
EOF

  FILE_COUNT="$(find "${OUTPUT_DIR}" -type f 2>/dev/null | wc -l | tr -d ' ')"
  result "Container"        "${CONTAINER_LABEL}"
  result "Files copied"     "${FILE_COUNT}"
  result "Output directory" "${UNIT_REL}/GRAPHITE/node_modules/@maximo"
  exit 0
fi

# ---------------------------------------------------------------------------
# Part B / C child: one (tag, Manage version) or (tag, add-on, Manage version)
# — unzip the app definitions from its SMP
# ---------------------------------------------------------------------------
APPS_SRC="${UNIT_DIR}/SMP/maximo/tools/maximo/en/graphite/apps"
APPS_OUT="${UNIT_DIR}/GRAPHITE/apps"

if [[ "${KIND}" == addon-* && -f "${UNIT_DIR}/.addon-source" && ! -d "${APPS_SRC}" ]]; then
  # Not every add-on ships Graphite apps.
  rm -rf "${APPS_OUT}"
  echo "The add-on ships no Graphite apps."
  result "Source"         "${UNIT_REL}/SMP (no graphite/apps)"
  result "Apps unzipped"  "0"
  result "Apps directory" "—"
  exit 0
fi
if [[ -f "${UNIT_DIR}/.addons-source" ]]; then
  echo "WARNING: ${UNIT_REL}/SMP still has add-ons layered in by an older version of step 3 — rerun" >&2
  echo "         scripts/mas-manage-SMP-extract.sh --tag ${TAG} --version ${VERSION} first; these apps include them." >&2
fi
if [[ ! -d "${APPS_SRC}" ]]; then
  echo "ERROR: Graphite apps source not found at ${APPS_SRC#"${REPO_ROOT}/"}." >&2
  echo "       Run scripts/mas-manage-SMP-extract.sh --tag ${TAG} --version ${VERSION} first." >&2
  exit 1
fi

rm -rf "${APPS_OUT}"
mkdir -p "${APPS_OUT}"
APP_COUNT=0
echo "Unzipping Graphite app definitions from ${APPS_SRC#"${REPO_ROOT}/"} ..."
while IFS= read -r -d '' zip_file; do
  app_name="$(basename "${zip_file}" .zip)"
  dest="${APPS_OUT}/${app_name}"
  mkdir -p "${dest}"
  unzip -q -o "${zip_file}" -d "${dest}"
  APP_COUNT=$((APP_COUNT + 1))
  # Also unzip app-source.zip if present inside the extracted app directory
  if [[ -f "${dest}/app-source.zip" ]]; then
    unzip -q -o "${dest}/app-source.zip" -d "${dest}"
  fi
done < <(find "${APPS_SRC}" -maxdepth 1 -name "*.zip" -print0 | sort -z)
echo "Unzipped ${APP_COUNT} app(s)."

result "Source"         "${UNIT_REL}/SMP/…/graphite/apps"
result "Apps unzipped"  "${APP_COUNT}"
result "Apps directory" "${UNIT_REL}/GRAPHITE/apps"
