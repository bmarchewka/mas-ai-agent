#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------------
# mas-manage-resolve-image.sh — Resolve the selected Manage and MAS core
# versions of every operator catalog tag to image references
# ---------------------------------------------------------------------------
# catalog.operators (config.local.yaml over config.defaults.yaml) selects, per
# operator catalog tag, which versions to extract:
#
#   catalog:
#     operatorImage: icr.io/cpopen/ibm-maximo-operator-catalog
#     operators:
#       v9-260827-amd64:              # nothing set -> manage/core: [latest]
#       v9-261105-amd64:
#         manage: [9.2.x, 9.1.x]      # Manage operator versions (manageadmin image)
#         core:   [9.2.x, 9.1.x]      # MAS core versions (graphite-configuration image)
#         addons:                     # Manage add-ons (manage/extension-<key> images)
#           health: [latest, 9.2.6]   #   per key its own Manage version list
#
# Each manage / core item is `latest` (newest selectable version in the
# package's defaultChannel), a channel (`9.2.x`, `9.2`, `9.3.x-feature` -> newest
# selectable version in it) or an exact version (`9.2.4`). The legacy
# `catalog.operatorTag: [tag, ...]` form means [latest] for both lists.
#
# addons maps add-on keys (default: health), or `all`, to Manage version items
# of the same forms: the add-on is the build that Manage version pins (e.g.
# Manage 9.2.6 -> health 9.2.34), independent of the manage list. A key without
# items, and the list form `addons: [health, hse]`, take the tag's manage
# items; `addons: none` selects no add-on. The add-on images come from the
# bundle's relatedImages, else from the release's ibm-mas-manage-ws operator
# image (roles/managebuild/vars/images-with-digests.yml), which also names the
# add-ons each one depends on (addonverdependency.yaml, for information);
# both are copied out once per release and cached in
# tmp/image-trace/ws-<digest>/. Step 3 extracts every add-on into its own folder.
#
# For each tag the OLM file-based catalog image (<operatorImage>:<tag>) is
# pulled, /catalog/ibm-mas-manage/ and /catalog/ibm-mas/ are copied out and the
# specs are resolved by scripts/catalog_resolve.py. Results are written to the
# generated, gitignored MANAGE/status.yaml:
#
#   status:
#     operators:
#       <tag>:
#         catalogImage: <operatorImage>:<tag>
#         manage:
#           "<version>": {requested, channel, bundle, source, manageadmin}
#         core:
#           "<version>": {requested, channel, bundle, source, graphite}
#         addons:
#           <key>:
#             "<Manage version>": {requested, channel, bundle, build, image,
#                                  source, product, packageDir, dependsOn}
#         skipped:
#           core: <specs>      # core items <= 9.0, which ship no Graphite
#           addons: <key version, ...>   # add-ons a Manage version does not ship
#
# Image sources (`source`):
#   catalog   the bundle's relatedImages list the image (current catalogs)
#   operator  older catalogs (e.g. v9-250403-amd64) and older patch bundles list
#             only the operator images. The image is then traced through the
#             digests the operators pin for their own release:
#               Manage: ibm-mas-manage -> ibm-mas-manage-primary-entity
#                       -> ibm-mas-manage-ws -> manage/manageadmin
#               core:   ibm-mas -> ibm-mas-suite -> ibm-mas-entitymgr
#                       -> mas/graphite-configuration
#             Only small files are copied out of each operator image (via
#             create + cp; nothing is run), images pulled for this are removed
#             again, and results are cached in tmp/image-trace/.
#
# The status file is rebuilt on every run: tags no longer configured are
# dropped, and a tag whose catalog cannot be read keeps its previous entry.
#
# Usage:
#   mas-manage-resolve-image.sh [--tag <operatorTag>]...
#   mas-manage-resolve-image.sh --list-versions [--tag <operatorTag>]...
#       print the selectable Manage / core versions of each catalog;
#       MANAGE/status.yaml is not changed.
# ---------------------------------------------------------------------------
# Prerequisites:
#   - Container engine (docker | podman)
#   - yq (mikefarah) or python3, for reading the config files and writing
#     MANAGE/status.yaml
#   - python3 for catalog resolution (falls back to a python container)
#   - an IBM entitlement login (`<engine> login cp.icr.io`) for tracing images
#     of older catalogs and for reading the add-on images of a Manage release
#     (ibm-mas-manage-ws) — not needed for the default (Health alone) when the
#     bundle lists the add-on images
# ---------------------------------------------------------------------------

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

RESOLVER="${SCRIPT_DIR}/catalog_resolve.py"

# shellcheck source=scripts/config-lib.sh
source "${SCRIPT_DIR}/config-lib.sh"
config_init || exit 1     # config.local.yaml over config.defaults.yaml -> CONFIG

# Container engine (docker | podman) chosen by container.engine.
# shellcheck source=scripts/container-runtime.sh
source "${SCRIPT_DIR}/container-runtime.sh"
CONTAINER_ENGINE="$(resolve_container_engine "${CONFIG}")" || exit 1
export CONTAINER_ENGINE

OPERATOR_IMAGE="$(cfg_get "${CONFIG}" catalog operatorImage)"
if [[ -z "${OPERATOR_IMAGE}" ]]; then
  echo "ERROR: could not read catalog.operatorImage from ${CONFIG_LABEL}" >&2
  exit 1
fi

for arg in "$@"; do
  [[ "${arg}" == "--list-versions" ]] && export MAS_LIST_VERSIONS=1
done

# ---------------------------------------------------------------------------
# Parent run: loop over the operator tags, then rebuild status.operators
# ---------------------------------------------------------------------------
run_units "${BASH_SOURCE[0]}" tag "$@"
if [[ -z "${MAS_CHILD_TAG:-}" ]]; then
  if [[ -n "${MAS_LIST_VERSIONS:-}" ]]; then
    exit "${RUN_RC}"
  fi

  STATUS_ROWS="${RUN_RESULTS_DIR}/status.rows"
  : > "${STATUS_ROWS}"
  KEPT=""
  while IFS= read -r tag; do
    [[ -z "${tag}" ]] && continue
    rows_file="${RUN_RESULTS_DIR}/${tag}.rows"
    if [[ " ${RUN_UNITS}" == *" ${tag} "* && -s "${rows_file}" ]]; then
      cat "${rows_file}" >> "${STATUS_ROWS}"
    else
      # Not run this time, or its catalog could not be read: keep the previous
      # entry when it is in the current (manage/core) format.
      prev="$(cfg_rows "${STATUS_FILE}" status operators "${tag}" | sed 's/^status\t//')"
      if printf '%s\n' "${prev}" | grep -qE $'^operators\t[^\t]+\t(manage|core)\t'; then
        # Without the add-on fields of the older layout (manage.<version>.addons, addonPlan, ...).
        printf '%s\n' "${prev}" \
          | grep -vE $'^operators\t[^\t]+\tmanage\t[^\t]+\t(addons|addonPlan|addonsRequested|addonsSkipped)\t' \
          >> "${STATUS_ROWS}" || true
        KEPT="${KEPT}${tag} "
      fi
    fi
  done <<< "$(operator_tags "${CONFIG}")"
  write_status < "${STATUS_ROWS}"

  echo ""
  echo "Written status.operators to MANAGE/status.yaml.${KEPT:+ Kept previous entries for: ${KEPT}}"
  print_run_summary
  exit "${RUN_RC}"
fi

# ---------------------------------------------------------------------------
# Child run: one operator tag (MAS_CHILD_TAG)
# ---------------------------------------------------------------------------
CATALOG_TAG="${MAS_CHILD_TAG}"
CATALOG_IMAGE="${OPERATOR_IMAGE}:${CATALOG_TAG}"
CONTAINER_NAME="mas-catalog-${CATALOG_TAG}"

echo "Catalog image: ${CATALOG_IMAGE}"
result "Catalog image" "${CATALOG_IMAGE}"

# ---------------------------------------------------------------------------
# 1. Pull catalog image and create (or reuse) a named container
# ---------------------------------------------------------------------------
echo "Pulling catalog image ..."
"${CONTAINER_ENGINE}" pull "${CATALOG_IMAGE}"

if "${CONTAINER_ENGINE}" inspect --type container "${CONTAINER_NAME}" &>/dev/null; then
  echo "Reusing existing container: ${CONTAINER_NAME}"
else
  echo "Creating container from ${CATALOG_IMAGE} ..."
  "${CONTAINER_ENGINE}" create --name "${CONTAINER_NAME}" "${CATALOG_IMAGE}"
fi

# ---------------------------------------------------------------------------
# 2. Copy the Manage and MAS core catalog folders
# ---------------------------------------------------------------------------
# Under the repo's (gitignored) tmp/ rather than /tmp, so the python-container
# fallback of run_python can mount it (Podman on macOS only shares $HOME).
mkdir -p "${REPO_ROOT}/tmp"
CATALOG_DIR="$(mktemp -d "${REPO_ROOT}/tmp/catalog-${CATALOG_TAG}.XXXXXX")"
trap 'rm -rf "${CATALOG_DIR}"' EXIT

# Pre-create the destinations: `podman cp` requires them to exist.
mkdir -p "${CATALOG_DIR}/ibm-mas-manage" "${CATALOG_DIR}/ibm-mas"
echo "Copying /catalog/ibm-mas-manage/ and /catalog/ibm-mas/ from container ..."
"${CONTAINER_ENGINE}" cp "${CONTAINER_NAME}:/catalog/ibm-mas-manage/." "${CATALOG_DIR}/ibm-mas-manage/"
"${CONTAINER_ENGINE}" cp "${CONTAINER_NAME}:/catalog/ibm-mas/." "${CATALOG_DIR}/ibm-mas/"

if [[ -n "${MAS_LIST_VERSIONS:-}" ]]; then
  echo ""
  run_python "${RESOLVER}" list "${CATALOG_DIR}"
  echo "(via operator) = image not listed in this catalog; it is traced from the operator images when selected."
  exit 0
fi

# ---------------------------------------------------------------------------
# Image tracing for bundles whose relatedImages lack the image (older catalogs)
# ---------------------------------------------------------------------------
ENTITLED_REGISTRY="${MAS_ENTITLED_REGISTRY:-cp.icr.io/cp}"
TRACE_CACHE="${REPO_ROOT}/tmp/image-trace"
TRACE_PULLED=""
TRACE_ERROR=""
TRACE_ABSENT=""   # set when a release provably ships no such image (core: no Graphite)
TRACE_MISSING_ENTRY=""

# trace_pull IMAGE — pull unless present; remembers what was pulled for cleanup.
trace_pull() {
  "${CONTAINER_ENGINE}" image inspect "$1" &>/dev/null && return 0
  "${CONTAINER_ENGINE}" pull -q --platform linux/amd64 "$1" >/dev/null || return 1
  TRACE_PULLED="${TRACE_PULLED}$1 "
}

# trace_file IMAGE PATH DEST — copy one file out of IMAGE without running it.
trace_file() {
  local cid err
  trace_pull "$1" || { TRACE_ERROR="cannot pull $1 (logged in to ${ENTITLED_REGISTRY%%/*}?)"; return 1; }
  cid="$("${CONTAINER_ENGINE}" create --platform linux/amd64 "$1" x 2>/dev/null)" \
    || { TRACE_ERROR="cannot create a container from $1"; return 1; }
  if ! err="$("${CONTAINER_ENGINE}" cp "${cid}:$2" "$3" 2>&1 >/dev/null)"; then
    "${CONTAINER_ENGINE}" rm "${cid}" &>/dev/null || true
    # "has no" only for a missing file (cached as such); anything else is an error.
    if [[ "${err}" =~ [Nn]o\ such\ file|[Cc]ould\ not\ find|not\ found ]]; then
      TRACE_ERROR="$1 has no $2"
    else
      TRACE_ERROR="cannot copy $2 out of $1: ${err%%$'\n'*}"
    fi
    return 1
  fi
  "${CONTAINER_ENGINE}" rm "${cid}" &>/dev/null || true
}

# trace_cleanup — remove the operator images pulled only for tracing.
trace_cleanup() {
  local img
  for img in ${TRACE_PULLED}; do
    "${CONTAINER_ENGINE}" rmi "${img}" &>/dev/null || true
  done
  TRACE_PULLED=""
}

# trace_hop IMAGE FILE MODE ARGS... — sets HOP_OUT to the lookup result for FILE
# in IMAGE. (Globals instead of stdout: command substitution would run in a
# subshell and lose TRACE_ERROR / TRACE_PULLED.)
trace_hop() {
  local image="$1" file="$2"; shift 2
  local local_file
  HOP_OUT=""
  local_file="${CATALOG_DIR}/trace/$(basename "${file}")"
  mkdir -p "${CATALOG_DIR}/trace"
  rm -f "${local_file}"
  trace_file "${image}" "${file}" "${local_file}" || return 1
  if ! HOP_OUT="$(run_python "${RESOLVER}" lookup "${local_file}" "$@")"; then
    TRACE_ERROR="$(basename "${file}") in ${image} has no entry for $*"
    TRACE_MISSING_ENTRY=1
    return 1
  fi
}

# trace_absent CACHE_FILE MESSAGE — record (and cache) that the release has no such image.
trace_absent() {
  TRACE_ABSENT="$2"
  mkdir -p "${TRACE_CACHE}"
  printf 'ABSENT:%s\n' "$2" > "$1"
}

# trace_manage_ws VERSION OPERATOR_IMAGE — sets TRACE_WS to the Manage workspace
# operator image (ibm-mas-manage-ws) that Manage operator release pins:
# ibm-mas-manage -> ibm-mas-manage-primary-entity -> ibm-mas-manage-ws.
trace_manage_ws() {
  local version="$1" op="$2" d2 n2
  local cache_file="${TRACE_CACHE}/manage-ws-${version}-${op##*sha256:}"
  TRACE_WS=""
  if [[ -s "${cache_file}" ]]; then
    TRACE_WS="$(cat "${cache_file}")"
    return 0
  fi
  # The operator's map of supported releases, else the image it pins for its own release.
  trace_hop "${op}" /opt/ansible/roles/application/vars/supported-images.yml \
    map manage/ibm-mas-manage-primary-entity "${version}" \
    || trace_hop "${op}" /opt/ansible/roles/application/vars/images-with-digests.yml image primaryEntity \
    || return 1
  HOP_OUT="${HOP_OUT%%$'\t'*}"
  trace_hop "${ENTITLED_REGISTRY}/manage/ibm-mas-manage-primary-entity@${HOP_OUT}" \
    /opt/ansible/roles/primary-entity-application/vars/images-with-digests.yml image workspacemgr || return 1
  IFS=$'\t' read -r d2 _ n2 <<< "${HOP_OUT}"
  TRACE_WS="${ENTITLED_REGISTRY}/${n2:-manage/ibm-mas-manage-ws}@${d2}"
  mkdir -p "${TRACE_CACHE}"
  printf '%s\n' "${TRACE_WS}" > "${cache_file}"
}

# addon_ws_files WS_IMAGE — sets ADDON_WS_DIR to a cached copy of the add-on
# files of that Manage release, read from its ibm-mas-manage-ws image:
# roles/managebuild/vars/images-with-digests.yml (the add-on images it pins)
# and roles/managebuild/vars/addonverdependency.yaml (which add-ons another one
# needs; absent in some releases). The marker names the cache layout, so caches
# of an older layout are read again (a newer one may hold more files).
ADDON_WS_MARKER=.complete-v3
addon_ws_files() {
  local ws="$1"
  local dir="${TRACE_CACHE}/ws-${ws##*sha256:}"
  local roles=/opt/ansible/roles
  ADDON_WS_DIR=""
  TRACE_ERROR=""
  if [[ ! -f "${dir}/${ADDON_WS_MARKER}" ]]; then
    echo "  Reading the add-on images from ${ws%%@*} (once per release, cached in ${dir#"${REPO_ROOT}/"}) ..."
    rm -rf "${dir}"
    mkdir -p "${dir}"
    if ! trace_file "${ws}" "${roles}/managebuild/vars/images-with-digests.yml" "${dir}/images-with-digests.yml"; then
      rm -rf "${dir}"
      return 1
    fi
    # Optional file: only "the image has no such file" is cached as absent.
    if ! trace_file "${ws}" "${roles}/managebuild/vars/addonverdependency.yaml" "${dir}/addonverdependency.yaml"; then
      if [[ "${TRACE_ERROR}" != *" has no "* ]]; then
        rm -rf "${dir}"
        return 1
      fi
      TRACE_ERROR=""
    fi
    : > "${dir}/${ADDON_WS_MARKER}"
  fi
  ADDON_WS_DIR="${dir}"
}

# addon_images VERSION BUNDLE KEY... — sets ADDON_RAW to the resolver's rows for
# the add-on KEYs of one Manage version, ADDON_RC to its exit code. Health alone,
# with its image listed in the bundle, needs nothing from the operator images;
# otherwise the release's ibm-mas-manage-ws image is read (traced when the bundle
# does not list it).
addon_images() {
  local version="$1" bundle="$2" ws op rc
  shift 2
  ADDON_RAW=""
  ADDON_RC=3
  if [[ "$*" == "health" ]]; then
    ADDON_RC=0
    ADDON_RAW="$(run_python "${RESOLVER}" addons "${CATALOG_DIR}" "${bundle}" - \
      --registry "${ENTITLED_REGISTRY}" health)" || ADDON_RC=$?
  fi
  [[ ${ADDON_RC} -eq 3 ]] || return 0
  rc=0
  ws=""
  op=""
  TRACE_ERROR=""
  ws="$(run_python "${RESOLVER}" bundle-image "${CATALOG_DIR}" "${bundle}" ws)" || rc=$?
  if [[ ${rc} -eq 0 && -z "${ws}" ]]; then
    op="$(run_python "${RESOLVER}" bundle-image "${CATALOG_DIR}" "${bundle}" operator)" || rc=$?
    if [[ ${rc} -eq 0 ]]; then
      if [[ -z "${op}" ]]; then
        TRACE_ERROR="no Manage operator image in ${bundle}"
        rc=1
      elif trace_manage_ws "${version}" "${op}" < /dev/null; then
        ws="${TRACE_WS}"
      else
        rc=1
      fi
    fi
    [[ ${rc} -eq 0 ]] || TRACE_ERROR="cannot trace its ibm-mas-manage-ws image: ${TRACE_ERROR:-resolver failed}"
  fi
  if [[ ${rc} -eq 0 ]] && ! addon_ws_files "${ws}" < /dev/null; then
    TRACE_ERROR="cannot read the add-on images: ${TRACE_ERROR:-unknown error}"
    rc=1
  fi
  trace_cleanup
  if [[ ${rc} -ne 0 ]]; then
    ADDON_RC=1
    return 0
  fi
  ADDON_RC=0
  ADDON_RAW="$(run_python "${RESOLVER}" addons "${CATALOG_DIR}" "${bundle}" "${ADDON_WS_DIR}" \
    --registry "${ENTITLED_REGISTRY}" "$@")" || ADDON_RC=$?
}

# resolve_addons — the add-ons of catalog.operators.<tag>.addons: each key's
# version specs are resolved like the manage specs (a Manage version), then each
# key to the add-on image that Manage version pins. Writes the status rows
# (operators.<tag>.addons.<key>.<version>.*, skipped.addons), NOTE / ERROR
# messages and the "Add-ons" summary row. Sets FAILED=1 on errors.
resolve_addons() {
  local pairs specs raw rc work summary="" skipped=""
  local state key spec version channel bundle keys msg
  local kind k sp build image src pkgdir product depends p requested label
  pairs="$(operator_addons "${CONFIG}" "${CATALOG_TAG}")" || { FAILED=1; result "Add-ons" "ERROR"; return; }
  if [[ -z "${pairs}" ]]; then
    echo "  Add-ons: none"
    result "Add-ons" "none"
    return
  fi
  specs="$(printf '%s\n' "${pairs}" | cut -f2 | awk '!seen[$0]++')"
  rc=0
  # shellcheck disable=SC2086
  raw="$(run_python "${RESOLVER}" resolve "${CATALOG_DIR}" manage ${specs})" || rc=$?
  work="${CATALOG_DIR}/addons"
  mkdir -p "${work}"
  printf '%s\n' "${raw}" > "${work}/specs"
  printf '%s\n' "${pairs}" > "${work}/pairs"
  # One row per (key, spec): OK key spec version channel bundle | ERROR key spec message
  awk -F'\t' '
    NR == FNR {
      if ($1 == "OK") { v[$3] = $4; c[$3] = $5; b[$3] = $6 } else if ($1 != "") e[$3] = $4
      next
    }
    $1 != "" {
      if ($2 in v) print "OK\t" $1 "\t" $2 "\t" v[$2] "\t" c[$2] "\t" b[$2]
      else print "ERROR\t" $1 "\t" $2 "\t" (($2 in e) ? e[$2] : "not resolved")
    }' "${work}/specs" "${work}/pairs" > "${work}/rows"

  while IFS=$'\t' read -r state key spec msg; do
    [[ "${state}" == "ERROR" ]] || continue
    echo "ERROR: add-on '${key}' version '${spec}': ${msg}" >&2
    summary="${summary:+${summary}, }${key} ${spec} → ERROR"
    FAILED=1
  done < "${work}/rows"

  # Per resolved Manage version: its add-on keys, resolved to images in one call.
  while IFS=$'\t' read -r version channel bundle; do
    [[ -z "${version}" ]] && continue
    keys="$(awk -F'\t' -v v="${version}" '$1 == "OK" && $4 == v && !seen[$2]++ { print $2 }' "${work}/rows")"
    # shellcheck disable=SC2086
    addon_images "${version}" "${bundle}" ${keys}
    if [[ ${ADDON_RC} -ne 0 ]] && ! printf '%s\n' "${ADDON_RAW}" | grep -q '^ERROR'; then
      echo "ERROR: add-ons of Manage ${version}: ${TRACE_ERROR:-the resolver failed (exit code ${ADDON_RC})}" >&2
      for key in ${keys}; do summary="${summary:+${summary}, }${key} ${version} → ERROR"; done
      FAILED=1
      continue
    fi
    [[ ${ADDON_RC} -eq 0 ]] || FAILED=1
    while IFS=$'\t' read -r kind k sp build image src pkgdir product depends; do
      case "${kind}" in
        ADDON)
          p="operators"$'\t'"${CATALOG_TAG}"$'\t'"addons"$'\t'"${k}"$'\t'"${version}"
          if [[ -s "${work}/written" ]] && grep -qxF "${k}@${version}" "${work}/written"; then
            continue
          fi
          echo "${k}@${version}" >> "${work}/written"
          # The version specs of every config key that selected it ($sp: e.g. all+health).
          requested="$(awk -F'\t' -v keys="+${sp}+" -v v="${version}" '
            $1 == "OK" && $4 == v && index(keys, "+" $2 "+") && !seen[$3]++ { s = s (s ? ", " : "") $3 }
            END { print s }' "${work}/rows")"
          [[ "${depends}" == "-" ]] && depends="none"
          [[ "${depends}" == "?" ]] && depends="unknown"
          {
            printf '%s\trequested\t%s\n'  "${p}" "${requested:-${sp}}"
            printf '%s\tchannel\t%s\n'    "${p}" "${channel}"
            printf '%s\tbundle\t%s\n'     "${p}" "${bundle}"
            printf '%s\tbuild\t%s\n'      "${p}" "${build}"
            printf '%s\timage\t%s\n'      "${p}" "${image}"
            printf '%s\tsource\t%s\n'     "${p}" "${src}"
            printf '%s\tproduct\t%s\n'    "${p}" "${product}"
            printf '%s\tpackageDir\t%s\n' "${p}" "${pkgdir}"
            printf '%s\tdependsOn\t%s\n'  "${p}" "${depends}"
          } >> "${ROWS_FILE}"
          label="${k} ${version} (${build}"
          [[ "${src}" == "operator" ]] && label="${label}, via operator"
          [[ "+${sp}+" != *"+${k}+"* && "+${sp}+" != *"+all+"* ]] && label="${label}, as ${sp//+/, }"
          summary="${summary:+${summary}, }${label})"
          ;;
        NOTE)
          # $k = the spec, $sp = the message
          echo "  NOTE: add-on '${k}' skipped for Manage ${version}: ${sp}"
          skipped="${skipped:+${skipped}, }${k} ${version}"
          ;;
        WARN)
          echo "  WARNING: add-on '${k}' (Manage ${version}): ${sp}"
          ;;
        ERROR)
          echo "ERROR: add-on '${k}' (Manage ${version}): ${sp}" >&2
          summary="${summary:+${summary}, }${k} ${version} → ERROR"
          ;;
      esac
    done <<< "${ADDON_RAW}"
  done < <(awk -F'\t' '$1 == "OK" && !seen[$4]++ { print $4 "\t" $5 "\t" $6 }' "${work}/rows")

  if [[ -n "${skipped}" ]]; then
    printf 'operators\t%s\tskipped\taddons\t%s\n' "${CATALOG_TAG}" "${skipped}" >> "${ROWS_FILE}"
  fi
  echo "  Add-ons: ${summary:-none}${skipped:+ — skipped: ${skipped}}"
  result "Add-ons" "${summary:-none}${skipped:+ — skipped: ${skipped}}"
}

# trace_image KIND VERSION OPERATOR_IMAGE — sets TRACE_REF to the traced image.
trace_image() {
  local kind="$1" version="$2" op="$3"
  local cache_file="${TRACE_CACHE}/${kind}-${version}-${op##*sha256:}"
  TRACE_REF=""
  TRACE_ERROR=""
  TRACE_ABSENT=""
  if [[ -s "${cache_file}" ]]; then
    TRACE_REF="$(cat "${cache_file}")"
    if [[ "${TRACE_REF}" == ABSENT:* ]]; then
      TRACE_ABSENT="${TRACE_REF#ABSENT:}"
      TRACE_REF=""
      return 1
    fi
    return 0
  fi
  local d2 n2 d3 t3 n3
  if [[ "${kind}" == "manage" ]]; then
    trace_manage_ws "${version}" "${op}" || return 1
    trace_hop "${TRACE_WS}" \
      /opt/ansible/roles/managebuild/vars/images-with-digests.yml image manageadmin || return 1
    IFS=$'\t' read -r d3 t3 n3 <<< "${HOP_OUT}"
    n3="${n3:-manage/manageadmin}"
  else
    trace_hop "${op}" /opt/ansible/roles/suite/vars/supported-images.yml \
      map mas/ibm-mas-suite "${version}" \
      || trace_hop "${op}" /opt/ansible/roles/suite/vars/images-with-digests.yml image suite \
      || return 1
    HOP_OUT="${HOP_OUT%%$'\t'*}"
    # A suite without the appcfg manager, or an appcfg without graphiteconfiguration,
    # is a release that ships no Graphite (early 9.1 pre-releases): not an error.
    TRACE_MISSING_ENTRY=""
    if ! trace_hop "${ENTITLED_REGISTRY}/mas/ibm-mas-suite@${HOP_OUT}" \
        /opt/ansible/roles/suite/vars/images-with-digests.yml image appcfg; then
      [[ -n "${TRACE_MISSING_ENTRY}" ]] && trace_absent "${cache_file}" "this MAS core release ships no Graphite (no appcfg manager)"
      return 1
    fi
    IFS=$'\t' read -r d2 _ n2 <<< "${HOP_OUT}"
    TRACE_MISSING_ENTRY=""
    if ! trace_hop "${ENTITLED_REGISTRY}/${n2:-mas/ibm-mas-entitymgr}@${d2}" \
        /opt/ansible/ibm-mas-cfg-app/roles/appcfg/vars/images-with-digests.yml image graphiteconfiguration; then
      [[ -n "${TRACE_MISSING_ENTRY}" ]] && trace_absent "${cache_file}" "this MAS core release ships no Graphite (no graphite-configuration image)"
      return 1
    fi
    IFS=$'\t' read -r d3 t3 n3 <<< "${HOP_OUT}"
    n3="${n3:-mas/graphite-configuration}"
  fi
  TRACE_REF="${ENTITLED_REGISTRY}/${n3}${t3:+:${t3}}@${d3}"
  mkdir -p "${TRACE_CACHE}"
  printf '%s\n' "${TRACE_REF}" > "${cache_file}"
}

# ---------------------------------------------------------------------------
# 3. Resolve the manage and core version specs
# ---------------------------------------------------------------------------
ROWS_FILE="$(result_rows_file)"
: > "${ROWS_FILE}"
printf 'operators\t%s\tcatalogImage\t%s\n' "${CATALOG_TAG}" "${CATALOG_IMAGE}" >> "${ROWS_FILE}"

FAILED=0
for kind in manage core; do
  specs="$(operator_specs "${CONFIG}" "${CATALOG_TAG}" "${kind}")" || exit 1
  # shellcheck disable=SC2086
  raw="$(run_python "${RESOLVER}" resolve "${CATALOG_DIR}" "${kind}" ${specs})" || FAILED=1
  if [[ "${kind}" == "manage" ]]; then image_key="manageadmin"; label="Manage"; else image_key="graphite"; label="Core (graphite)"; fi

  # Trace images the catalog does not list (column 8 = source).
  out=""
  skipped=""
  while IFS=$'\t' read -r state k spec version channel bundle image; do
    [[ -z "${state}" ]] && continue
    case "${state}" in
      OK)
        source="catalog"
        if [[ "${image}" == trace:* ]]; then
          source="operator"
          echo "  Tracing ${kind} ${version} image via the operator images (not listed in this catalog) ..."
          if ! trace_image "${kind}" "${version}" "${image#trace:}" < /dev/null; then
            trace_cleanup
            if [[ -n "${TRACE_ABSENT}" ]]; then
              echo "  NOTE: ${kind} '${spec}' skipped: ${version}: ${TRACE_ABSENT}"
              skipped="${skipped:+${skipped}, }${spec}"
              out="${out}SKIP"$'\t'"${k}"$'\t'"${spec}"$'\n'
              continue
            fi
            FAILED=1
            out="${out}ERROR"$'\t'"${k}"$'\t'"${spec}"$'\t'"${version}: cannot trace the ${image_key} image: ${TRACE_ERROR:-unknown error}"$'\n'
            continue
          fi
          trace_cleanup
          image="${TRACE_REF}"
        fi
        out="${out}OK"$'\t'"${k}"$'\t'"${spec}"$'\t'"${version}"$'\t'"${channel}"$'\t'"${bundle}"$'\t'"${image}"$'\t'"${source}"$'\n'
        ;;
      SKIP)
        # $version holds the message for SKIP / ERROR rows.
        echo "  NOTE: ${kind} '${spec}' skipped: ${version}"
        skipped="${skipped:+${skipped}, }${spec}"
        out="${out}SKIP"$'\t'"${k}"$'\t'"${spec}"$'\n'
        ;;
      *)
        out="${out}${state}"$'\t'"${k}"$'\t'"${spec}"$'\t'"${version}"$'\n'
        ;;
    esac
  done <<< "${raw}"
  out="${out%$'\n'}"
  if [[ -n "${skipped}" ]]; then
    printf 'operators\t%s\tskipped\t%s\t%s\n' "${CATALOG_TAG}" "${kind}" "${skipped}" >> "${ROWS_FILE}"
  fi

  # Report errors; merge specs that resolve to the same version ("latest, 9.2.x").
  while IFS=$'\t' read -r state _ spec message; do
    [[ "${state}" == "ERROR" ]] && echo "ERROR: ${kind} '${spec}': ${message}" >&2
  done <<< "${out}"

  printf '%s\n' "${out}" | awk -F'\t' -v tag="${CATALOG_TAG}" -v kind="${kind}" -v key="${image_key}" '
    $1 == "OK" {
      v = $4
      if (!(v in req)) { order[++n] = v; req[v] = $3; chan[v] = $5; bun[v] = $6; img[v] = $7; src[v] = $8 }
      else req[v] = req[v] ", " $3
    }
    END {
      for (i = 1; i <= n; i++) {
        v = order[i]; p = "operators\t" tag "\t" kind "\t" v "\t"
        print p "requested\t" req[v]; print p "channel\t" chan[v]
        print p "bundle\t" bun[v];    print p "source\t" src[v]
        print p key "\t" img[v]
      }
    }' >> "${ROWS_FILE}"

  summary="$(printf '%s\n' "${out}" | awk -F'\t' '
    $1 == "OK" && !seen[$4]++ {
      build = $7; sub(/@.*/, "", build); sub(/.*:/, "", build); sub(/-(amd64|arm64|ppc64le|s390x)$/, "", build)
      s = s (s ? ", " : "") $4 " (" build ($8 == "operator" ? ", via operator" : "") ")"
    }
    $1 == "SKIP"  { s = s (s ? ", " : "") $3 " → skipped (no Graphite in that core release)" }
    $1 == "ERROR" { s = s (s ? ", " : "") $3 " → ERROR" }
    END { print s }')"
  echo "  ${label}: ${summary:-none requested}"
  result "${label}" "${summary}"
done

# ---------------------------------------------------------------------------
# 4. Add-ons (catalog.operators.<tag>.addons), each with its own versions
# ---------------------------------------------------------------------------
resolve_addons

exit "${FAILED}"
