#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------------
# mas-manage-SMP-extract.sh — Mirror /opt/IBM/SMP/ from the manageadmin image
# of every resolved Manage version into MANAGE/<tag>/manage-<version>/SMP/
# ---------------------------------------------------------------------------
# For each operator tag and each Manage version resolved by step 2
# (status.operators.<tag>.manage.<version>.manageadmin in MANAGE/status.yaml), copies the SMP tree
# verbatim. Files — including compiled .class files — are kept exactly as
# shipped in the image; nothing is transformed. The folder is cleared first,
# so it is an exact mirror of that image.
#
# Add-ons: the add-on layers step 2 resolved (addonPlan, from
# catalog.operators.<tag>.addons) are then applied over the tree the way the
# Manage operator's admin build does it:
#   extension:<key>  unzip -o the /extension.zip of manage/extension-<key>
#                    into SMP/maximo
#   package:<key>    unzip -o SMP/maximo/tools/maximo/en/<dir>/package.zip
#                    into SMP/maximo/tools/maximo
# in the plan's order, so a later layer overwrites a file of an earlier one. The
# add-on images are pulled (by digest) when needed; the zip is copied out of a
# created, never started, container.
#
# If another folder was already extracted from the very same manageadmin image
# and add-on layers (same digests — e.g. the same Manage version in two
# catalogs), the tree is copied locally from there instead of from a container.
#
# Each MANAGE/<tag>/manage-<version>/ also gets an images.yaml manifest, which
# lists every add-on with its image digest.
#
# Usage: mas-manage-SMP-extract.sh [--tag <operatorTag>]... [--version <version>]...
# ---------------------------------------------------------------------------
# Prerequisites:
#   - Container engine (docker | podman)
#   - yq (mikefarah) or python3, for reading the config files
#   - unzip, for the add-on layers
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

# Parent run: loop over (tag, Manage version) and print the combined summary.
run_units "${BASH_SOURCE[0]}" manage "$@"
if [[ -z "${MAS_CHILD_TAG:-}" ]]; then
  print_run_summary
  exit "${RUN_RC}"
fi

# ---------------------------------------------------------------------------
# Child run: one (tag, Manage version)
# ---------------------------------------------------------------------------
TAG="${MAS_CHILD_TAG}"
VERSION="${MAS_CHILD_VERSION}"
UNIT_DIR="$(unit_dir "${REPO_ROOT}" "${TAG}" manage "${VERSION}")"
UNIT_REL="${UNIT_DIR#"${REPO_ROOT}/"}"
OUTPUT_DIR="${UNIT_DIR}/SMP"
MARKER="${UNIT_DIR}/.smp-source"          # manageadmin image; written last, when all layers are in
ADDON_MARKER="${UNIT_DIR}/.addons-source" # the add-on layers applied (absent: none)

# ---------------------------------------------------------------------------
# 1. Image reference from status.operators.<tag>.manage.<version>.manageadmin
# ---------------------------------------------------------------------------
IMAGE="$(status_field "${TAG}" manage "${VERSION}" manageadmin)"
if [[ -z "${IMAGE}" ]]; then
  echo "ERROR: status.operators.${TAG}.manage.${VERSION}.manageadmin is not set in MANAGE/status.yaml." >&2
  echo "       Run scripts/mas-manage-resolve-image.sh first." >&2
  exit 1
fi
echo "Image: ${IMAGE}"
result "Image" "${IMAGE}"

# ---------------------------------------------------------------------------
# 1b. Add-on layers from status.operators.<tag>.manage.<version>.addonPlan
# ---------------------------------------------------------------------------
# ADDON_LAYERS: one line per layer, "extension <key> <image>" or
# "package <key> <path of package.zip below SMP/maximo>" — also the content of
# .addons-source, so two folders match only with the same layers and digests.
ADDON_PLAN="$(status_field "${TAG}" manage "${VERSION}" addonPlan)"
ADDON_REQUESTED="$(status_field "${TAG}" manage "${VERSION}" addonsRequested)"
ADDON_RESOLVED=""
if [[ "${ADDON_PLAN}" == "none" ]]; then    # resolved, nothing to layer
  ADDON_PLAN=""
  ADDON_RESOLVED=1
fi
# Add-ons were requested but step 2 wrote no plan: their resolution failed
# (step 2 reported why). Extracting without them would look like a valid baseline.
if [[ -z "${ADDON_PLAN}" && -z "${ADDON_RESOLVED}" && -n "${ADDON_REQUESTED}" && "${ADDON_REQUESTED}" != "none" ]]; then
  echo "ERROR: the add-ons of ${TAG} / Manage ${VERSION} (${ADDON_REQUESTED}) were not resolved — fix the error step 2 reported and rerun scripts/mas-manage-resolve-image.sh." >&2
  exit 1
fi
ADDON_LAYERS=""
ADDON_KEYS=""
for step in ${ADDON_PLAN}; do
  op="${step%%:*}"
  key="${step#*:}"
  if [[ ! "${key}" =~ ^[a-z0-9]+$ || ( "${op}" != "extension" && "${op}" != "package" ) ]]; then
    echo "ERROR: invalid add-on layer '${step}' in status.operators.${TAG}.manage.${VERSION}.addonPlan — rerun step 2." >&2
    exit 1
  fi
  [[ " ${ADDON_KEYS} " == *" ${key} "* ]] || ADDON_KEYS="${ADDON_KEYS:+${ADDON_KEYS} }${key}"
  if [[ "${op}" == "extension" ]]; then
    ref="$(status_get "${TAG}" manage "${VERSION}" addons "${key}" image)"
    if [[ "${ref}" != *@sha256:* ]]; then
      echo "ERROR: status.operators.${TAG}.manage.${VERSION}.addons.${key}.image is not set — rerun step 2." >&2
      exit 1
    fi
    ADDON_LAYERS="${ADDON_LAYERS}extension ${key} ${ref}"$'\n'
  else
    dir="$(status_get "${TAG}" manage "${VERSION}" addons "${key}" packageDir)"
    ADDON_LAYERS="${ADDON_LAYERS}package ${key} tools/maximo/en/${dir:-${key}}/package.zip"$'\n'
  fi
done
if [[ -n "${ADDON_KEYS}" ]]; then
  echo "Add-on layers: ${ADDON_PLAN}"
elif [[ -z "${ADDON_REQUESTED}" ]]; then
  echo "NOTE: MANAGE/status.yaml has no add-on entries for ${TAG} / ${VERSION} (resolved before add-on support?)."
  echo "      No add-ons are layered — rerun scripts/mas-manage-resolve-image.sh to apply catalog.operators.${TAG}.addons."
else
  echo "Add-on layers: none (addons: ${ADDON_REQUESTED})"
fi

# ---------------------------------------------------------------------------
# 2. Look for another folder already extracted from the same images
# ---------------------------------------------------------------------------
REUSE_FROM=""
for other_marker in "${REPO_ROOT}"/MANAGE/*/manage-*/.smp-source; do
  [[ -f "${other_marker}" ]] || continue
  other_dir="$(dirname "${other_marker}")"
  [[ "${other_dir}" == "${UNIT_DIR}" ]] && continue
  other_layers=""
  [[ -f "${other_dir}/.addons-source" ]] && other_layers="$(cat "${other_dir}/.addons-source")"
  if [[ -d "${other_dir}/SMP" && "$(cat "${other_marker}")" == "${IMAGE}" \
        && "${other_layers}" == "${ADDON_LAYERS%$'\n'}" ]]; then
    REUSE_FROM="${other_dir}"
    break
  fi
done

# ---------------------------------------------------------------------------
# 3. Copy /opt/IBM/SMP/ → MANAGE/<tag>/manage-<version>/SMP/ (fresh mirror)
# ---------------------------------------------------------------------------
# GRAPHITE/apps (step 4) is unzipped from this SMP: when the image or the add-on
# layers change, the old apps no longer match it (an add-on ships its own apps).
PREVIOUS="$(cat "${MARKER}" 2>/dev/null || true)|$(cat "${ADDON_MARKER}" 2>/dev/null || true)"
if [[ -d "${UNIT_DIR}/GRAPHITE/apps" && "${PREVIOUS}" != "${IMAGE}|$(printf '%s' "${ADDON_LAYERS}")" ]]; then
  echo "NOTE: the SMP of ${TAG} / Manage ${VERSION} changes — removing its GRAPHITE/apps; rerun step 4 (scripts/mas-manage-graphite-extract.sh)."
  rm -rf "${UNIT_DIR}/GRAPHITE/apps"
fi
rm -f "${MARKER}" "${ADDON_MARKER}"
rm -rf "${OUTPUT_DIR}"
mkdir -p "${OUTPUT_DIR}"

if [[ -n "${REUSE_FROM}" ]]; then
  echo "Same manageadmin image and add-on layers already extracted in ${REUSE_FROM#"${REPO_ROOT}/"} — copying locally ..."
  cp -Rp "${REUSE_FROM}/SMP/." "${OUTPUT_DIR}/"
  CONTAINER_LABEL="(copied from ${REUSE_FROM#"${REPO_ROOT}/"}/SMP)"
else
  # Container named after the image tag/digest (everything after the last ':').
  IMAGE_TAG="${IMAGE##*:}"
  CONTAINER_NAME="mas-manageadmin-${IMAGE_TAG}"
  if "${CONTAINER_ENGINE}" inspect --type container "${CONTAINER_NAME}" &>/dev/null; then
    echo "Reusing existing container: ${CONTAINER_NAME}"
  else
    echo "Creating container from ${IMAGE} ..."
    "${CONTAINER_ENGINE}" create --name "${CONTAINER_NAME}" "${IMAGE}"
    echo "Container: ${CONTAINER_NAME}"
  fi
  echo "Copying /opt/IBM/SMP/ from container (this may take a while) ..."
  "${CONTAINER_ENGINE}" cp "${CONTAINER_NAME}:/opt/IBM/SMP/." "${OUTPUT_DIR}/"
  CONTAINER_LABEL="${CONTAINER_NAME}"
  echo "Copy complete."

  # -------------------------------------------------------------------------
  # 3b. Add-on layers, in the order of the Manage operator's admin build
  # -------------------------------------------------------------------------
  if [[ -n "${ADDON_LAYERS}" ]]; then
    mkdir -p "${REPO_ROOT}/tmp"
    ZIP_DIR="$(mktemp -d "${REPO_ROOT}/tmp/addons-${TAG}-${VERSION}.XXXXXX")"
    trap 'rm -rf "${ZIP_DIR}"' EXIT
    # unzip: 0 = OK, 1 = warnings (the files are written), > 1 = failed.
    unzip_layer() {
      local rc=0
      unzip -q -o "$1" -d "$2" < /dev/null || rc=$?
      if [[ "${rc}" -gt 1 ]]; then
        echo "ERROR: unzip of $3 failed (exit ${rc})." >&2
        exit 1
      fi
      [[ "${rc}" -eq 1 ]] && echo "  WARNING: unzip reported warnings for $3."
      return 0
    }
    while read -r op key ref; do
      [[ -z "${op}" ]] && continue
      if [[ "${op}" == "extension" ]]; then
        echo "Add-on ${key}: ${ref}"
        if ! "${CONTAINER_ENGINE}" image inspect "${ref}" &>/dev/null; then
          echo "  Pulling ..."
          "${CONTAINER_ENGINE}" pull -q --platform linux/amd64 "${ref}" < /dev/null >/dev/null
        fi
        # The image holds only /extension.zip (no shell): create, copy, remove — never started.
        cid="$("${CONTAINER_ENGINE}" create --platform linux/amd64 "${ref}" x < /dev/null)"
        if ! "${CONTAINER_ENGINE}" cp "${cid}:/extension.zip" "${ZIP_DIR}/${key}.zip" &>/dev/null; then
          "${CONTAINER_ENGINE}" rm "${cid}" &>/dev/null || true
          echo "ERROR: ${ref} has no /extension.zip." >&2
          exit 1
        fi
        "${CONTAINER_ENGINE}" rm "${cid}" &>/dev/null || true
        echo "  extension.zip -> SMP/maximo"
        unzip_layer "${ZIP_DIR}/${key}.zip" "${OUTPUT_DIR}/maximo" "the ${key} extension.zip"
        rm -f "${ZIP_DIR}/${key}.zip"
      else
        echo "Add-on ${key}: ${ref} -> SMP/maximo/tools/maximo"
        if [[ -f "${OUTPUT_DIR}/maximo/${ref}" ]]; then
          unzip_layer "${OUTPUT_DIR}/maximo/${ref}" "${OUTPUT_DIR}/maximo/tools/maximo" "${ref}"
        else
          echo "  WARNING: SMP/maximo/${ref} not found — the ${key} package is not applied."
        fi
      fi
    done <<< "${ADDON_LAYERS}"
  fi
fi
[[ -n "${ADDON_LAYERS}" ]] && printf '%s' "${ADDON_LAYERS}" > "${ADDON_MARKER}"
printf '%s\n' "${IMAGE}" > "${MARKER}"

# ---------------------------------------------------------------------------
# 4. Manifest: MANAGE/<tag>/manage-<version>/images.yaml
# ---------------------------------------------------------------------------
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
# Add-ons layered over the manageadmin SMP, in the order of the Manage
# operator's admin build (addonPlan). Per add-on: the image with its digest and
# what was unzipped from it.
addonsRequested: "${ADDON_REQUESTED}"
addonPlan: "${ADDON_PLAN:-none}"
EOF
if [[ -z "${ADDON_KEYS}" ]]; then
  echo "addons: []" >> "${UNIT_DIR}/images.yaml"
else
  echo "addons:" >> "${UNIT_DIR}/images.yaml"
  for key in ${ADDON_KEYS}; do
    ref="$(status_get "${TAG}" manage "${VERSION}" addons "${key}" image)"
    # What was unzipped; a package.zip the SMP does not contain is marked (missing).
    applied="$(printf '%s' "${ADDON_LAYERS}" | awk -v k="${key}" -v smp="${OUTPUT_DIR}/maximo" '
      $2 == k {
        item = ($1 == "extension") ? "extension.zip" : $3
        if ($1 == "package" && system("test -f \"" smp "/" $3 "\"") != 0) item = item " (missing)"
        s = s (s ? ", " : "") item
      } END { print s }')"
    cat >> "${UNIT_DIR}/images.yaml" <<EOF
  - key: "${key}"
    product: "$(status_get "${TAG}" manage "${VERSION}" addons "${key}" product)"
    role: "$(status_get "${TAG}" manage "${VERSION}" addons "${key}" role)"
    build: "$(status_get "${TAG}" manage "${VERSION}" addons "${key}" build)"
    source: "$(status_get "${TAG}" manage "${VERSION}" addons "${key}" source)"
    image: "${ref}"
    digest: "${ref##*@}"
    applied: "${applied}"
EOF
  done
fi

# ---------------------------------------------------------------------------
# 5. Summary
# ---------------------------------------------------------------------------
CLASS_COUNT="$(find "${OUTPUT_DIR}" -name "*.class" 2>/dev/null | wc -l | tr -d ' ')"
FILE_COUNT="$(find "${OUTPUT_DIR}" -type f 2>/dev/null | wc -l | tr -d ' ')"

echo "Done. ${FILE_COUNT} total files in ${UNIT_REL}/SMP/ (${CLASS_COUNT} .class files kept as-is)."

ADDON_SUMMARY=""
for key in ${ADDON_KEYS}; do
  role="$(status_get "${TAG}" manage "${VERSION}" addons "${key}" role)"
  ADDON_SUMMARY="${ADDON_SUMMARY:+${ADDON_SUMMARY}, }${key} $(status_get "${TAG}" manage "${VERSION}" addons "${key}" build)"
  [[ "${role}" != "selected" ]] && ADDON_SUMMARY="${ADDON_SUMMARY} (${role})"
done

result "Container"        "${CONTAINER_LABEL}"
result "Add-ons"          "${ADDON_SUMMARY:-none}"
result "Class files"      "${CLASS_COUNT}"
result "Total files"      "${FILE_COUNT}"
result "Output directory" "${UNIT_REL}/SMP/"
