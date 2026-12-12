#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------------
# mas-manage-SMP-extract.sh — Extract the SMP files of every resolved Manage
# version and of every resolved add-on, each into its own folder
# ---------------------------------------------------------------------------
# Part A — for each operator tag and each Manage version resolved by step 2
# (status.operators.<tag>.manage.<version>.manageadmin in MANAGE/status.yaml),
# copies /opt/IBM/SMP/ of the manageadmin image verbatim into
# MANAGE/<tag>/manage-<version>/SMP/. Files — including compiled .class files —
# are kept exactly as shipped in the image; nothing is transformed and no add-on
# is mixed in. The folder is cleared first, so it is an exact mirror.
#
# Part B — for each add-on and Manage version resolved by step 2
# (status.operators.<tag>.addons.<key>.<version>.image), the files of that
# add-on alone go to MANAGE/<tag>/addon-<key>-<version>/SMP/maximo, unzipped
# the way the Manage operator's admin build unzips them over /opt/IBM/SMP/maximo:
#   1. /extension.zip of the manage/extension-<key> image -> SMP/maximo
#   2. its tools/maximo/en/<packageDir>/package.zip       -> SMP/maximo/tools/maximo
# so every path matches the path of the same file in a Manage SMP. The add-on
# image is pulled (by digest) when needed and kept (like the manageadmin images;
# remove them with `<engine> rmi` when no longer needed); the zip is copied out
# of a created, never started, container.
#
# If another folder was already extracted from the very same image (same
# digest — e.g. the same version in two catalogs), the tree is copied locally
# from there instead of from a container. When a folder's image changes, its
# GRAPHITE/apps (step 4) no longer matches and is removed.
#
# Each folder also gets an images.yaml manifest: the image with its digest (and
# for an add-on, what was unzipped).
#
# Usage: mas-manage-SMP-extract.sh [--tag <operatorTag>]... [--version <version>]...
#        (--version selects Manage versions and the add-ons resolved for them)
# ---------------------------------------------------------------------------
# Prerequisites:
#   - Container engine (docker | podman)
#   - yq (mikefarah) or python3, for reading the config files
#   - unzip, for the add-ons
#   - an IBM entitlement login (`<engine> login cp.icr.io`) for the images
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

# Parent run: part A over (tag, Manage version), then part B over
# (tag, add-on, Manage version); one summary table each.
if [[ -z "${MAS_CHILD_TAG:-}" ]]; then
  RUN_HEADING="### Part A — Manage SMP (manageadmin images)" run_units "${BASH_SOURCE[0]}" manage "$@"
  print_run_summary
  echo ""
  RUN_HEADING="### Part B — Add-ons (manage/extension-<key> images, one folder each)" run_units "${BASH_SOURCE[0]}" addons "$@"
  print_run_summary
  exit "${RUN_RC}"
fi

TAG="${MAS_CHILD_TAG}"
KIND="${MAS_CHILD_KIND}"
VERSION="${MAS_CHILD_VERSION}"
UNIT_DIR="$(unit_dir "${REPO_ROOT}" "${TAG}" "${KIND}" "${VERSION}")"
UNIT_REL="${UNIT_DIR#"${REPO_ROOT}/"}"
OUTPUT_DIR="${UNIT_DIR}/SMP"

# drop_stale_apps MARKER IMAGE — GRAPHITE/apps (step 4) is unzipped from this
# SMP: when the image changes, the old apps no longer match it.
drop_stale_apps() {
  local previous
  previous="$(cat "$1" 2>/dev/null || true)"
  # A Manage folder of an older version of this script had add-ons layered in.
  [[ -f "${UNIT_DIR}/.addons-source" ]] && previous="${previous}+addons"
  if [[ -d "${UNIT_DIR}/GRAPHITE/apps" && "${previous}" != "$2" ]]; then
    echo "NOTE: the SMP of ${UNIT_REL} changes — removing its GRAPHITE/apps; rerun step 4 (scripts/mas-manage-graphite-extract.sh)."
    rm -rf "${UNIT_DIR}/GRAPHITE/apps"
    rmdir "${UNIT_DIR}/GRAPHITE" 2>/dev/null || true
  fi
}

# ---------------------------------------------------------------------------
# Part B child: one (tag, add-on, Manage version)
# ---------------------------------------------------------------------------
if [[ "${KIND}" == addon-* ]]; then
  KEY="${KIND#addon-}"
  MARKER="${UNIT_DIR}/.addon-source"     # the add-on image; written last
  addon() { status_get "${TAG}" addons "${KEY}" "${VERSION}" "$1"; }

  IMAGE="$(addon image)"
  if [[ -z "${IMAGE}" ]]; then
    echo "ERROR: status.operators.${TAG}.addons.${KEY}.${VERSION}.image is not set in MANAGE/status.yaml." >&2
    echo "       Run scripts/mas-manage-resolve-image.sh first." >&2
    exit 1
  fi
  if [[ ! "${IMAGE}" =~ ^[^[:space:]@]+@sha256:[0-9a-f]{64}$ ]]; then
    echo "ERROR: status.operators.${TAG}.addons.${KEY}.${VERSION}.image is not an image reference with a digest: ${IMAGE}" >&2
    echo "       Rerun scripts/mas-manage-resolve-image.sh (never edit MANAGE/status.yaml by hand)." >&2
    exit 1
  fi
  PACKAGE_DIR="$(addon packageDir)"
  PACKAGE_ZIP="tools/maximo/en/${PACKAGE_DIR:-${KEY}}/package.zip"
  echo "Image: ${IMAGE}"
  result "Image" "${IMAGE}"

  REUSE_FROM=""
  for other_marker in "${REPO_ROOT}"/MANAGE/*/addon-*/.addon-source; do
    [[ -f "${other_marker}" ]] || continue
    other_dir="$(dirname "${other_marker}")"
    [[ "${other_dir}" == "${UNIT_DIR}" ]] && continue
    if [[ -d "${other_dir}/SMP" && "$(cat "${other_marker}")" == "${IMAGE}" ]]; then
      REUSE_FROM="${other_dir}"
      break
    fi
  done

  # unzip: 0 = OK, 1 = warnings (the files are written), > 1 = failed.
  unzip_into() {
    local rc=0
    unzip -q -o "$1" -d "$2" < /dev/null || rc=$?
    if [[ "${rc}" -gt 1 ]]; then
      echo "ERROR: unzip of $3 failed (exit ${rc})." >&2
      exit 1
    fi
    [[ "${rc}" -eq 1 ]] && echo "  WARNING: unzip reported warnings for $3."
    return 0
  }

  # Fetch /extension.zip before the old folder is cleared, so a failed pull
  # (registry down, login expired) keeps the previous extraction.
  if [[ -z "${REUSE_FROM}" ]]; then
    mkdir -p "${REPO_ROOT}/tmp"
    ZIP_DIR="$(mktemp -d "${REPO_ROOT}/tmp/addon-${TAG}-${KEY}-${VERSION}.XXXXXX")"
    trap 'rm -rf "${ZIP_DIR}"' EXIT
    if ! "${CONTAINER_ENGINE}" image inspect "${IMAGE}" &>/dev/null; then
      echo "Pulling ..."
      if ! "${CONTAINER_ENGINE}" pull -q --platform linux/amd64 "${IMAGE}" < /dev/null >/dev/null; then
        echo "ERROR: cannot pull ${IMAGE} (logged in to ${IMAGE%%/*}?) — ${UNIT_REL} is left as it was." >&2
        exit 1
      fi
    fi
    # The image holds only /extension.zip (no shell): create, copy, remove — never started.
    cid="$("${CONTAINER_ENGINE}" create --platform linux/amd64 "${IMAGE}" x < /dev/null)"
    if ! "${CONTAINER_ENGINE}" cp "${cid}:/extension.zip" "${ZIP_DIR}/extension.zip" &>/dev/null; then
      "${CONTAINER_ENGINE}" rm "${cid}" &>/dev/null || true
      echo "ERROR: ${IMAGE} has no /extension.zip — ${UNIT_REL} is left as it was." >&2
      exit 1
    fi
    "${CONTAINER_ENGINE}" rm "${cid}" &>/dev/null || true
    CONTAINER_LABEL="${cid:0:12} (created, removed)"
  fi

  drop_stale_apps "${MARKER}" "${IMAGE}"
  rm -f "${MARKER}"
  rm -rf "${OUTPUT_DIR}"
  mkdir -p "${OUTPUT_DIR}/maximo"

  if [[ -n "${REUSE_FROM}" ]]; then
    echo "Same add-on image already extracted in ${REUSE_FROM#"${REPO_ROOT}/"} — copying locally ..."
    cp -Rp "${REUSE_FROM}/SMP/." "${OUTPUT_DIR}/"
    CONTAINER_LABEL="(copied from ${REUSE_FROM#"${REPO_ROOT}/"}/SMP)"
  else
    echo "extension.zip -> SMP/maximo"
    unzip_into "${ZIP_DIR}/extension.zip" "${OUTPUT_DIR}/maximo" "the ${KEY} extension.zip"
    if [[ -f "${OUTPUT_DIR}/maximo/${PACKAGE_ZIP}" ]]; then
      echo "${PACKAGE_ZIP} -> SMP/maximo/tools/maximo"
      unzip_into "${OUTPUT_DIR}/maximo/${PACKAGE_ZIP}" "${OUTPUT_DIR}/maximo/tools/maximo" "${PACKAGE_ZIP}"
    else
      echo "WARNING: the ${KEY} extension.zip has no ${PACKAGE_ZIP} — no package unzipped."
    fi
  fi
  printf '%s\n' "${IMAGE}" > "${MARKER}"

  # What was unzipped; a package.zip the extension does not contain is marked (missing).
  APPLIED="extension.zip, ${PACKAGE_ZIP}"
  [[ -f "${OUTPUT_DIR}/maximo/${PACKAGE_ZIP}" ]] || APPLIED="${APPLIED} (missing)"

  cat > "${UNIT_DIR}/images.yaml" <<EOF
# Generated by mas-agent — what this folder was extracted from: the files of one
# Manage add-on, at the paths they have below /opt/IBM/SMP in a Manage image.
operatorTag: "${TAG}"
catalogImage: "$(status_get "${TAG}" catalogImage)"
package: ibm-mas-manage
addon: "${KEY}"
product: "$(addon product)"
version: "${VERSION}"
requested: "$(addon requested)"
channel: "$(addon channel)"
bundle: "$(addon bundle)"
build: "$(addon build)"
source: "$(addon source)"
image: "${IMAGE}"
digest: "${IMAGE##*@}"
dependsOn: "$(addon dependsOn)"
applied: "${APPLIED}"
EOF

  CLASS_COUNT="$(find "${OUTPUT_DIR}" -name "*.class" 2>/dev/null | wc -l | tr -d ' ')"
  FILE_COUNT="$(find "${OUTPUT_DIR}" -type f 2>/dev/null | wc -l | tr -d ' ')"
  echo "Done. ${FILE_COUNT} total files in ${UNIT_REL}/SMP/ (${CLASS_COUNT} .class files kept as-is)."

  result "Container"        "${CONTAINER_LABEL}"
  result "Add-on"           "$(addon product) $(addon build)"
  result "Applied"          "${APPLIED}"
  result "Class files"      "${CLASS_COUNT}"
  result "Total files"      "${FILE_COUNT}"
  result "Output directory" "${UNIT_REL}/SMP/"
  exit 0
fi

# ---------------------------------------------------------------------------
# Part A child: one (tag, Manage version)
# ---------------------------------------------------------------------------
MARKER="${UNIT_DIR}/.smp-source"          # manageadmin image; written last

IMAGE="$(status_field "${TAG}" manage "${VERSION}" manageadmin)"
if [[ -z "${IMAGE}" ]]; then
  echo "ERROR: status.operators.${TAG}.manage.${VERSION}.manageadmin is not set in MANAGE/status.yaml." >&2
  echo "       Run scripts/mas-manage-resolve-image.sh first." >&2
  exit 1
fi
echo "Image: ${IMAGE}"
result "Image" "${IMAGE}"
if [[ -n "$(status_field "${TAG}" manage "${VERSION}" addonPlan)" ]]; then
  # MANAGE/status.yaml of an older version of these scripts: its add-ons were
  # layered into this SMP and have no folders of their own yet.
  echo "WARNING: MANAGE/status.yaml is in an older format (add-ons layered into the SMP): this SMP is now" >&2
  echo "         extracted without them. Rerun scripts/mas-manage-resolve-image.sh, then this step, to get" >&2
  echo "         each add-on in its own MANAGE/${TAG}/addon-<key>-<version>/ folder." >&2
fi

# Another folder already extracted from the same image — but not one an older
# version of this script layered add-ons into (.addons-source).
REUSE_FROM=""
for other_marker in "${REPO_ROOT}"/MANAGE/*/manage-*/.smp-source; do
  [[ -f "${other_marker}" ]] || continue
  other_dir="$(dirname "${other_marker}")"
  [[ "${other_dir}" == "${UNIT_DIR}" ]] && continue
  [[ -f "${other_dir}/.addons-source" ]] && continue
  if [[ -d "${other_dir}/SMP" && "$(cat "${other_marker}")" == "${IMAGE}" ]]; then
    REUSE_FROM="${other_dir}"
    break
  fi
done

# Create (or reuse) the container before the old folder is cleared, so a failed
# pull (registry down, login expired) keeps the previous extraction.
if [[ -z "${REUSE_FROM}" ]]; then
  # Container named after the image tag/digest (everything after the last ':').
  IMAGE_TAG="${IMAGE##*:}"
  CONTAINER_NAME="mas-manageadmin-${IMAGE_TAG}"
  if "${CONTAINER_ENGINE}" inspect --type container "${CONTAINER_NAME}" &>/dev/null; then
    echo "Reusing existing container: ${CONTAINER_NAME}"
  else
    echo "Creating container from ${IMAGE} ..."
    if ! "${CONTAINER_ENGINE}" create --name "${CONTAINER_NAME}" "${IMAGE}"; then
      echo "ERROR: cannot create a container from ${IMAGE} (logged in to ${IMAGE%%/*}?) — ${UNIT_REL} is left as it was." >&2
      exit 1
    fi
    echo "Container: ${CONTAINER_NAME}"
  fi
fi

drop_stale_apps "${MARKER}" "${IMAGE}"
rm -f "${MARKER}" "${UNIT_DIR}/.addons-source"
rm -rf "${OUTPUT_DIR}"
mkdir -p "${OUTPUT_DIR}"

if [[ -n "${REUSE_FROM}" ]]; then
  echo "Same manageadmin image already extracted in ${REUSE_FROM#"${REPO_ROOT}/"} — copying locally ..."
  cp -Rp "${REUSE_FROM}/SMP/." "${OUTPUT_DIR}/"
  CONTAINER_LABEL="(copied from ${REUSE_FROM#"${REPO_ROOT}/"}/SMP)"
else
  echo "Copying /opt/IBM/SMP/ from container (this may take a while) ..."
  "${CONTAINER_ENGINE}" cp "${CONTAINER_NAME}:/opt/IBM/SMP/." "${OUTPUT_DIR}/"
  CONTAINER_LABEL="${CONTAINER_NAME}"
  echo "Copy complete."
fi
printf '%s\n' "${IMAGE}" > "${MARKER}"

cat > "${UNIT_DIR}/images.yaml" <<EOF
# Generated by mas-agent — what this folder was extracted from.
operatorTag: "${TAG}"
catalogImage: "$(status_get "${TAG}" catalogImage)"
package: ibm-mas-manage
version: "${VERSION}"
requested: "$(status_field "${TAG}" manage "${VERSION}" requested)"
channel: "$(status_field "${TAG}" manage "${VERSION}" channel)"
bundle: "$(status_field "${TAG}" manage "${VERSION}" bundle)"
source: "$(status_field "${TAG}" manage "${VERSION}" source)"
manageadmin: "${IMAGE}"
EOF

CLASS_COUNT="$(find "${OUTPUT_DIR}" -name "*.class" 2>/dev/null | wc -l | tr -d ' ')"
FILE_COUNT="$(find "${OUTPUT_DIR}" -type f 2>/dev/null | wc -l | tr -d ' ')"

echo "Done. ${FILE_COUNT} total files in ${UNIT_REL}/SMP/ (${CLASS_COUNT} .class files kept as-is)."

result "Container"        "${CONTAINER_LABEL}"
result "Class files"      "${CLASS_COUNT}"
result "Total files"      "${FILE_COUNT}"
result "Output directory" "${UNIT_REL}/SMP/"
