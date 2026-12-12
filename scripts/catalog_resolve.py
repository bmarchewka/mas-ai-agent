#!/usr/bin/env python3
"""catalog_resolve.py — resolve Manage / MAS core versions in an operator catalog.

Works on the OLM file-based catalog folders copied out of the IBM Maximo
Operator Catalog image (stdlib only, no PyYAML):

  <root>/ibm-mas-manage/   package.yaml, channel-*.yaml, objects/<bundle>.yaml
  <root>/ibm-mas/          (MAS core — supplies the graphite-configuration image)

A bundle is *selectable* when its relatedImages contain the image we extract
(manage/manageadmin for Manage, mas/graphite-configuration for core), or when
they at least contain the bundle's operator image (icr.io/cpopen/ibm-mas-manage
or icr.io/cpopen/ibm-mas). Older catalogs (and older patch bundles in newer
ones) list only the operator images; for those the image is reported as
`trace:<operator image>` and mas-manage-resolve-image.sh reads the pinned image
digest out of the operator images themselves (see `lookup`). MAS core <= 9.0
has no Graphite at all, so those core versions are listed but never selectable.

Version specs (per item of catalog.operators.<tag>.manage / .core):
  latest         newest selectable bundle in the package's defaultChannel
  9.2.x | 9.2    newest selectable bundle in channel 9.2.x
  9.3.x-feature  any channel name works the same way
  9.2.4          that exact bundle version (ibm-mas-manage.v9.2.4)

Usage:
  catalog_resolve.py list    ROOT
  catalog_resolve.py resolve ROOT KIND SPEC [SPEC ...]     KIND = manage | core
      prints one TSV row per spec:
        OK<TAB>kind<TAB>requested<TAB>version<TAB>channel<TAB>bundle<TAB>image
        ERROR<TAB>kind<TAB>requested<TAB>message
        SKIP<TAB>kind<TAB>requested<TAB>message   (core <= 9.0: no Graphite exists)
      image is either the image reference or trace:<operator image>.
      exit code 1 if any spec failed.
  catalog_resolve.py lookup FILE map MAPNAME KEY
      FILE is an operator vars file (supported-images.yml); prints the value of
      supportedImages.<MAPNAME>.<KEY> (a digest).
  catalog_resolve.py lookup FILE image KEY
      FILE is an operator images-with-digests.yml; prints
      digest<TAB>tag<TAB>name of images.<KEY> (tag from digest_info, may be empty).
      exit code 1 when not found.
  catalog_resolve.py bundle-image ROOT BUNDLE ws|operator
      prints the Manage workspace operator image (manage/ibm-mas-manage-ws) or the
      Manage operator image a bundle lists; nothing when it lists none.
  catalog_resolve.py addons ROOT BUNDLE WS_DIR [--registry R] SPEC [SPEC ...]
      Manage add-ons (industry solutions) of one Manage bundle: which add-on
      images the Manage operator's admin build layers over manageadmin, in its
      order. SPEC is an add-on key (health, hse, ...), `all` or `none`. WS_DIR
      holds files of the release's ibm-mas-manage-ws image: the managebuild
      vars images-with-digests.yml (add-on digests, used when the bundle does
      not list them) and addonverdependency.yaml (the dependency matrix,
      optional), the workspace vars target-components-manage.yml (the order
      the operator hands the add-ons to its build in, optional) and the
      managebuild template manage-admin-dockerfile.j2 (whether the release
      layers Health unselected, optional).
      WS_DIR `-` (no such files): exit code 3 unless SPEC is health alone and
      the bundle lists Health's image with its tag — the one case that needs
      none of them.
      prints TSV rows:
        ADDON<TAB>key<TAB>role<TAB>build<TAB>image<TAB>source<TAB>packageDir<TAB>product
                                                      (packageDir `-`: no package layer)
        PLAN<TAB>extension:<key> package:<key> ...   (the layers, in order; `none`: nothing to layer)
        NOTE<TAB>spec<TAB>message                     (not part of this release)
        WARN<TAB>-<TAB>message
        ERROR<TAB>spec<TAB>message
      exit code 1 if any spec failed.
"""
import os
import re
import sys

PACKAGES = {
    "manage": ("ibm-mas-manage", "manage/manageadmin:", "manageadmin"),
    "core": ("ibm-mas", "mas/graphite-configuration:", "graphite"),
}

# The bundle's operator image, used to trace the image when relatedImages lacks it.
OPERATOR_IMAGES = {
    "manage": "icr.io/cpopen/ibm-mas-manage@",
    "core": "icr.io/cpopen/ibm-mas@",
}

# MAS core releases older than this ship no Graphite (graphite-configuration).
CORE_MIN_GRAPHITE = (9, 1)

# Manage add-ons and industry solutions: one manage/extension-<key> image each,
# pinned per Manage operator release. The image holds a single /extension.zip
# whose paths are relative to /opt/IBM/SMP/maximo. Product names as their
# product XML (applications/maximo/properties/product/*.xml) states them.
ADDON_PRODUCTS = {
    "acm": "IBM Maximo Asset Configuration Manager",
    "aip": "IBM Maximo Asset Investment Planning",
    "aviation": "IBM Maximo Aviation",
    "civil": "IBM Maximo Civil Infrastructure",
    "collaborate": "IBM Maximo Collaborate",
    "envizi": "IBM Maximo Connector for Envizi Applications",
    "health": "IBM Maximo Health",
    "hse": "IBM Maximo Health, Safety and Environment",
    "icd": "IBM Maximo IT",
    "nuclear": "IBM Maximo Nuclear",
    "oilandgas": "IBM Maximo Oil and Gas",
    "oracleadapter": "IBM Maximo Connector for Oracle Applications",
    "sapadapter": "IBM Maximo Connector for SAP Applications",
    "serviceprovider": "IBM Maximo Service Provider",
    "spatial": "IBM Maximo Spatial",
    "strategize": "IBM Maximo Reliability Strategies",
    "transportation": "IBM Maximo Transportation",
    "tririga": "IBM Maximo Integration for TRIRIGA",
    "utilities": "IBM Maximo Utilities",
    "vegm": "IBM Maximo Vegetation Management",
    "workday": "IBM Maximo Connector for Workday Applications",
}

# Folder of an add-on's package.zip under tools/maximo/en/ when it differs from
# the key (the Manage operator's admin build, manage-admin-dockerfile.j2).
ADDON_PACKAGE_DIRS = {
    "acm": "aviation",
    "aviation": "mama",
    "health": "assethealth",
    "oracleadapter": "oa12",
    "sapadapter": "sap2005",
    "utilities": "tnd",
    "anywhere": "anywhereadmin_pmp",
}

# Since 9.1 the admin build layers Health in every Manage image, selected or
# not (the `includehealth` logic of its manage-admin-dockerfile.j2; 9.0 layers
# Health only when selected).
ALWAYS_ADDON = "health"

# Keys the operator accepts that build another add-on's image: spatialesri
# (Spatial with Esri) is built as spatial, at spatialesri's place in the order.
ADDON_ALIASES = {"spatialesri": "spatial"}

# The order the Manage operator hands the enabled add-ons to its admin build:
# the key order of targetComponents in roles/workspace/vars/
# target-components-manage.yml (read per release; this order, the union of the
# 9.0–9.3 files, is the fallback when a release's file cannot be read). Add-ons
# missing from it come last, by key.
ADDON_ORDER = ("health", "acm", "hse", "oilandgas", "aviation", "serviceprovider", "transportation",
               "nuclear", "spatial", "strategize", "utilities", "oracleadapter", "sapadapter", "civil",
               "anywhere", "workday", "tririga", "envizi", "icd", "spatialesri", "aip", "vegm", "collaborate")

ADDON_IMAGE_RE = re.compile(
    r"^\s*-?\s*image:\s*(\S+/manage/extension-([a-z0-9]+)(?::[^@\s]+)?@sha256:[0-9a-f]{64})\s*$", re.M)
WS_IMAGE_RE = re.compile(
    r"^\s*-?\s*image:\s*(\S+/manage/ibm-mas-manage-ws(?::[^@\s]+)?@sha256:[0-9a-f]{64})\s*$", re.M)


class Skip(ValueError):
    """The requested version range has nothing to extract by design (not an error)."""


def version_key(version):
    """Sort key: numeric parts first; a pre-release sorts before its release."""
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)(.*)$", version)
    if not m:
        return (0, 0, 0, 0, version)
    major, minor, patch, rest = int(m[1]), int(m[2]), int(m[3]), m[4]
    # The suffix sorts naturally (-pre.stable-17064 after -pre.stable-6856).
    return (major, minor, patch, 0 if rest else 1, channel_key(rest))


def channel_key(name):
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", name)]


def image_build(image):
    """cp.icr.io/cp/manage/manageadmin:9.2.265-amd64@sha256:... -> 9.2.265; "" without a tag."""
    name = image.split("@")[0]
    if ":" not in name.rsplit("/", 1)[-1]:
        return ""
    tag = name.rsplit(":", 1)[-1]
    return re.sub(r"-(amd64|arm64|ppc64le|s390x)$", "", tag)


class Package:
    def __init__(self, root, kind):
        self.kind = kind
        self.name, self.prefix, self.image_label = PACKAGES[kind]
        self.dir = os.path.join(root, self.name)
        if not os.path.isdir(self.dir):
            raise SystemExit(f"ERROR: catalog folder {self.dir} not found")
        self.default_channel = None
        pkg = os.path.join(self.dir, "package.yaml")
        if os.path.isfile(pkg):
            m = re.search(r"^defaultChannel:\s*(\S+)", open(pkg).read(), re.M)
            self.default_channel = m[1].strip("'\"") if m else None

        # channel name -> [bundle names in file order]
        self.channels = {}
        for fname in os.listdir(self.dir):
            if not (fname.startswith("channel") and fname.endswith(".yaml")):
                continue
            text = open(os.path.join(self.dir, fname)).read()
            m = re.search(r"^name:\s*(\S+)", text, re.M)
            if not m:
                continue
            entries = re.findall(r"^-\s+name:\s*(\S+)", text, re.M)
            self.channels[m[1].strip("'\"")] = [e.strip("'\"") for e in entries]

        self._images = {}
        self._operators = {}

    def version_of(self, bundle):
        return bundle[len(self.name) + 2:] if bundle.startswith(self.name + ".v") else bundle

    def image(self, bundle):
        """The extracted image for a bundle, or None if the bundle lacks it."""
        if bundle in self._images:
            return self._images[bundle]
        found = None
        path = os.path.join(self.dir, "objects", bundle + ".yaml")
        if os.path.isfile(path):
            lines = open(path).read().splitlines()
            for i, line in enumerate(lines):
                if re.match(r"^\s+name:\s+" + re.escape(self.prefix), line):
                    for j in range(i - 1, max(i - 3, -1), -1):
                        m = re.match(r"^\s*-?\s*image:\s*(\S+)", lines[j])
                        if m:
                            found = m[1]
                            break
                    break
        self._images[bundle] = found
        return found

    def operator_image(self, bundle):
        """The bundle's operator image (icr.io/cpopen/<operator>@sha256:...), or None."""
        if bundle in self._operators:
            return self._operators[bundle]
        found = None
        path = os.path.join(self.dir, "objects", bundle + ".yaml")
        if os.path.isfile(path):
            prefix = re.escape(OPERATOR_IMAGES[self.kind])
            m = re.search(r"^\s*-?\s*image:\s*(" + prefix + r"sha256:[0-9a-f]{64})\s*$",
                          open(path).read(), re.M)
            found = m[1] if m else None
        self._operators[bundle] = found
        return found

    def traceable(self, version):
        """False for MAS core versions (or channels such as 9.0.x) older than 9.1."""
        if self.kind == "core":
            m = re.match(r"^(\d+)\.(\d+)(\.|$)", version)
            if not m or (int(m[1]), int(m[2])) < CORE_MIN_GRAPHITE:
                return False
        return True

    def candidate(self, bundle):
        """The image for a bundle: listed image, trace:<operator image>, or None."""
        img = self.image(bundle)
        if img:
            return img
        op = self.operator_image(bundle)
        if op and self.traceable(self.version_of(bundle)):
            return "trace:" + op
        return None

    def selectable(self, channel):
        """[(version, bundle, image)] newest first, only bundles with a usable image."""
        out = []
        for bundle in self.channels.get(channel, []):
            img = self.candidate(bundle)
            if img:
                out.append((self.version_of(bundle), bundle, img))
        out.sort(key=lambda r: version_key(r[0]), reverse=True)
        return out

    def no_image_reason(self, channel=None):
        if self.kind == "core" and channel and not self.traceable(channel):
            return ("MAS core <= 9.0 ships no Graphite (graphite-configuration); Manage <= 9.0 "
                    "Graphite apps still come from its SMP folder")
        return f"no {self.image_label} image or {self.name} operator image in this catalog"

    def channel_of(self, bundle):
        for name, entries in self.channels.items():
            if bundle in entries:
                return name
        return None

    def sorted_channels(self):
        return sorted(self.channels, key=channel_key, reverse=True)

    def describe_channel(self, channel, limit=8):
        rows = self.selectable(channel)
        if not rows:
            return f"channel {channel} has no selectable {self.name} version ({self.no_image_reason(channel)})"
        shown = ", ".join(r[0] for r in rows[:limit])
        more = f" (+{len(rows) - limit} older)" if len(rows) > limit else ""
        return f"selectable in {channel}: {shown}{more}"

    def resolve(self, spec):
        """-> (version, channel, bundle, image) or raises ValueError."""
        spec = spec.strip()
        low = spec.lower()
        if low in ("", "latest"):
            if not self.default_channel:
                raise ValueError(f"{self.name} has no defaultChannel")
            channel = self.default_channel
        elif spec in self.channels:
            channel = spec
        elif re.match(r"^\d+\.\d+(\.x)?$", low) and (re.sub(r"(\.x)?$", ".x", low, count=1) in self.channels):
            channel = re.sub(r"(\.x)?$", ".x", low, count=1)
        else:
            channel = None

        if channel is not None:
            rows = self.selectable(channel)
            if not rows:
                if not self.traceable(channel):
                    raise Skip(self.describe_channel(channel))
                raise ValueError(self.describe_channel(channel))
            version, bundle, img = rows[0]
            return version, channel, bundle, img

        # Exact version.
        bundle = f"{self.name}.v{spec}"
        channel = self.channel_of(bundle)
        if channel is None:
            chans = ", ".join(self.sorted_channels())
            raise ValueError(f"{self.name} version '{spec}' is not in this catalog (channels: {chans})")
        img = self.candidate(bundle)
        if not img and not self.traceable(spec):
            raise Skip(f"{bundle}: " + self.no_image_reason(spec))
        if not img:
            reason = self.no_image_reason(spec) if not self.traceable(spec) else \
                f"has no {self.image_label} image or operator image in this catalog"
            raise ValueError(f"{bundle} is listed in channel {channel} but {reason}; "
                             + self.describe_channel(channel))
        return spec, channel, bundle, img


def _read(path):
    with open(path) as fh:
        return fh.read()


def bundle_text(pkg, bundle):
    path = os.path.join(pkg.dir, "objects", bundle + ".yaml")
    return _read(path) if os.path.isfile(path) else ""


def bundle_addons(pkg, bundle):
    """{key: image} of the add-on images a Manage bundle lists (first per key)."""
    found = {}
    for image, key in ADDON_IMAGE_RE.findall(bundle_text(pkg, bundle)):
        found.setdefault(key, image)
    return found


def catalog_addon_keys(pkg):
    """Every add-on key any Manage bundle of this catalog lists."""
    keys = set()
    objects = os.path.join(pkg.dir, "objects")
    if os.path.isdir(objects):
        for fname in os.listdir(objects):
            if fname.endswith(".yaml"):
                keys.update(k for _, k in ADDON_IMAGE_RE.findall(_read(os.path.join(objects, fname))))
    return keys


def ws_addons(path, registry):
    """{key: image} of the manage/extension-<key> entries of an images-with-digests.yml."""
    found = {}
    if not os.path.isfile(path):
        return found
    for key, block in _blocks(_read(path).splitlines(), "images").items():
        digest, tag, name = _image_entry(block)
        m = re.match(r"^manage/extension-([a-z0-9]+)$", name)
        if m and digest:
            found[m[1]] = f"{registry}/{name}{':' + tag if tag else ''}@{digest}"
    return found


def load_matrix(path):
    """addonverdependency.yaml -> {addon: [ {version, dependency: version, ...}, ... ]} (key order kept)."""
    matrix = {}
    if not os.path.isfile(path):
        return matrix
    inside, cur, row = False, None, None
    for line in _read(path).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if re.match(r"^\S", line):
            inside = re.match(r"^addOnsVersions:\s*$", line) is not None
            continue
        if not inside:
            continue
        m = re.match(r"^  (\w+):\s*$", line)
        if m:
            cur = m[1]
            matrix[cur] = []
            continue
        m = re.match(r"^\s*(-\s+)?(\w+):\s*['\"]?([^'\"\s#]+)", line)
        if m and cur:
            if m[1]:
                row = {}
                matrix[cur].append(row)
            if row is not None:
                row[m[2]] = m[3]
    return matrix


def load_component_order(path):
    """target-components-manage.yml -> add-on keys in targetComponents key order.

    base is not an add-on; spatialesri keeps its own place (see ADDON_ALIASES).
    None when the file is missing or unreadable.
    """
    if not os.path.isfile(path):
        return None
    order, inside, indent = [], False, None
    for line in _read(path).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            if inside:
                break
            inside = re.match(r"^targetComponents:\s*$", line) is not None
            continue
        if not inside:
            continue
        width = len(line) - len(line.lstrip())
        if indent is None:
            indent = width
        if width != indent:
            continue
        m = re.match(r"^\s*([a-z0-9]+):", line)
        if m and m[1] != "base" and m[1] not in order:
            order.append(m[1])
    return tuple(order) or None


def load_always_health(path):
    """manage-admin-dockerfile.j2 -> True when it layers Health unselected
    (its `includehealth` logic), False when not, None when missing."""
    if not os.path.isfile(path):
        return None
    return "includehealth" in _read(path)


def _base_version(version):
    return re.split(r"[_-]", version, maxsplit=1)[0]


def addon_dependencies(matrix, key, build):
    """Add-ons the admin build layers before KEY at BUILD: the dependency keys of
    the matrix rows for that build (manage-admin-dockerfile.j2). The build always
    uses the release's own pinned image of each dependency."""
    newversion = None
    if "-pre." in build:
        major, minor, patch = (build.split("-")[0].split(".") + ["0", "0", "0"])[:3]
        p = int(patch) if patch.isdigit() else 0
        newversion = f"{major}.{minor}.{p - 1 if p > 0 else p}"
    deps = []
    for row in matrix.get(key, []):
        version = row.get("version", "")
        if version == build or version == newversion or _base_version(version) == _base_version(build):
            deps.extend(k for k in row if k != "version")
    return deps


def addon_plan(offered, specs, matrix, release, catalog_keys=(), order=ADDON_ORDER, always_health=True):
    """-> (layers, roles, notes, errors) for the selected add-on SPECs.

    layers: [(op, key)] with op extension (unzip /extension.zip over SMP/maximo)
    or package (unzip tools/maximo/en/<dir>/package.zip into tools/maximo), in
    the order of the Manage operator's admin build:
      1. Health's extension, unless Health is selected (then it comes in 3.) —
         only when ALWAYS_HEALTH (the release's build layers Health always)
      2. the extensions of the dependencies of the selected add-ons
      3. each selected add-on in ORDER (the order the operator hands the
         enabled components to its build in): its extension unless already
         layered as a dependency, then its package
    """
    notes, errors, selected, place = [], [], [], {}
    lowered = list(dict.fromkeys(s.strip().lower() for s in specs if s.strip()))
    if "none" in lowered:
        if len(lowered) > 1:
            errors.append(("none", "`none` cannot be combined with other add-ons"))
        return [], {}, notes, errors
    known = set(ADDON_PRODUCTS) | set(ADDON_ALIASES) | set(offered) | set(catalog_keys)

    def note(key, message):
        if (key, message) not in notes:
            notes.append((key, message))

    for spec in lowered:
        key = ADDON_ALIASES.get(spec, spec)
        if spec == "all":
            selected.extend(offered)
        elif key in offered:
            selected.append(key)
            # An alias takes its own place in the order unless the key itself is selected.
            if spec == key or key not in place:
                place[key] = spec if key not in lowered else key
        elif spec in known:
            note(spec, f"{ADDON_PRODUCTS.get(key, key)} is not part of Manage {release}")
        else:
            errors.append((spec, f"unknown add-on key '{spec}'; keys: {', '.join(sorted(known))}"))
    rank = {key: i for i, key in enumerate(order or ADDON_ORDER)}
    selected = sorted(set(selected), key=lambda k: (rank.get(place.get(k, k), len(rank)), k))

    deps = []
    for key in selected:
        for dep in addon_dependencies(matrix, key, image_build(offered[key])):
            if dep not in deps:
                deps.append(dep)
    for dep in deps:
        if dep not in offered:
            errors.append((dep, f"required by {', '.join(k for k in selected if dep in addon_dependencies(matrix, k, image_build(offered[k])))} "
                                f"but not part of Manage {release}"))
    if errors:
        return [], {}, notes, errors

    layers, roles = [], {}

    def role(key, name):
        roles.setdefault(key, [])
        if name not in roles[key]:
            roles[key].append(name)

    if always_health and (ALWAYS_ADDON not in selected or ALWAYS_ADDON in deps):
        if ALWAYS_ADDON in offered:
            layers.append(("extension", ALWAYS_ADDON))
            role(ALWAYS_ADDON, "always")
        else:
            note(ALWAYS_ADDON, f"{ADDON_PRODUCTS[ALWAYS_ADDON]} is not part of Manage {release}")
    for dep in deps:
        layers.append(("extension", dep))
        role(dep, "dependency")
    for key in selected:
        if key not in deps:
            layers.append(("extension", key))
        layers.append(("package", key))
        role(key, "selected")
    return layers, roles, notes, errors


def cmd_bundle_image(root, bundle, which):
    pkg = Package(root, "manage")
    if which == "ws":
        m = WS_IMAGE_RE.search(bundle_text(pkg, bundle))
        ref = m[1] if m else None
    elif which == "operator":
        ref = pkg.operator_image(bundle)
    else:
        raise SystemExit(__doc__)
    if ref:
        print(ref)
    return 0


def cmd_addons(root, bundle, ws_dir, args):
    registry = "cp.icr.io/cp"
    if len(args) >= 2 and args[0] == "--registry":
        registry, args = args[1], args[2:]
    if not args:
        raise SystemExit(__doc__)
    pkg = Package(root, "manage")
    release = pkg.version_of(bundle)
    offered, source = bundle_addons(pkg, bundle), "catalog"
    unknown_build = set()
    if ws_dir == "-":
        # Without the operator's files: only Health alone needs neither the
        # dependency matrix, the order nor the build template — and only when the
        # bundle lists Health's image with its tag (the build).
        if ({s.strip().lower() for s in args} - {ALWAYS_ADDON}
                or not image_build(offered.get(ALWAYS_ADDON, ""))):
            return 3
        matrix, order, always_health = {}, None, True
    else:
        pinned = ws_addons(os.path.join(ws_dir, "images-with-digests.yml"), registry)
        if not offered:
            offered, source = pinned, "operator"
        # Some bundles (e.g. 9.1.3, 9.1.4) list the add-on images by digest only;
        # the operator's file names the tag (the build) of the same digest.
        for key, ref in list(offered.items()):
            if image_build(ref):
                continue
            pin = pinned.get(key, "")
            if pin.split("@")[-1] == ref.split("@")[-1] and image_build(pin):
                offered[key] = pin
            else:
                unknown_build.add(key)
        matrix = load_matrix(os.path.join(ws_dir, "addonverdependency.yaml"))
        order_file = os.path.join(ws_dir, "target-components-manage.yml")
        order = load_component_order(order_file)
        if order is None:
            print("\t".join(["WARN", "-", f"cannot read the add-on order ({os.path.basename(order_file)}); "
                                           "using the built-in order"]))
        always_health = load_always_health(os.path.join(ws_dir, "manage-admin-dockerfile.j2"))
        if always_health is None:
            always_health = version_key(release) >= version_key("9.1.0")
            print("\t".join(["WARN", "-", "cannot read the admin build template (manage-admin-dockerfile.j2); "
                                           f"assuming Health is {'always' if always_health else 'only when selected'} "
                                           f"layered in Manage {release}"]))
    layers, roles, notes, errors = addon_plan(offered, args, matrix, release, catalog_addon_keys(pkg), order,
                                              always_health)
    for key in dict.fromkeys(k for _, k in layers):
        if key in unknown_build:
            print("\t".join(["WARN", key, f"{offered[key]} has no tag and the operator pins another digest; "
                                           "its build and dependencies are unknown"]))
    for key in dict.fromkeys(k for op, k in layers if op == "package"):
        # The operator matches a dependency row by the add-on's exact build and
        # silently layers no dependencies without one; say so.
        if matrix.get(key) and not addon_dependencies(matrix, key, image_build(offered[key])):
            versions = ", ".join(str(r.get("version")) for r in matrix[key])
            print("\t".join(["WARN", key, f"{key} {image_build(offered[key])} has no row in the dependency matrix "
                                           f"(rows: {versions}); like the operator, no dependencies are layered"]))
    if not errors:
        for key in dict.fromkeys(k for _, k in layers):
            # "-" for no package: an empty field would collapse in a shell `IFS=$'\t' read`.
            pkg_dir = ADDON_PACKAGE_DIRS.get(key, key) if ("package", key) in layers else "-"
            print("\t".join(["ADDON", key, "+".join(roles[key]), image_build(offered[key]) or "?", offered[key],
                             source, pkg_dir, ADDON_PRODUCTS.get(key, key)]))
        # "none": resolved, nothing to layer (an empty field would read as "not resolved").
        print("\t".join(["PLAN", " ".join(f"{op}:{key}" for op, key in layers) or "none"]))
    for spec, message in notes:
        print("\t".join(["NOTE", spec, message]))
    for spec, message in errors:
        print("\t".join(["ERROR", spec, message]))
    return 1 if errors else 0


def list_addons(pkg):
    """Add-ons (with builds) of the newest selectable version of each Manage channel."""
    print("ibm-mas-manage add-ons  (addons: in catalog.operators.<tag>; builds of each channel's newest version)")
    for channel in pkg.sorted_channels():
        rows = pkg.selectable(channel)
        if not rows:
            continue
        version, bundle, _ = rows[0]
        offered = bundle_addons(pkg, bundle)
        if offered:
            items = ", ".join(f"{k} {image_build(v) or '(untagged)'}" for k, v in sorted(offered.items()))
        else:
            items = "via operator (resolved by step 2 when selected)"
        print(f"  {channel:<15} {version:<9} {items}")
    keys = sorted(set(ADDON_PRODUCTS) | catalog_addon_keys(pkg))
    print("  keys: " + ", ".join(f"{k} ({ADDON_PRODUCTS.get(k, '?')})" for k in keys))
    print()


def cmd_list(root):
    for kind in ("manage", "core"):
        pkg = Package(root, kind)
        print(f"{pkg.name}  ({kind}: {pkg.image_label} image)  defaultChannel: {pkg.default_channel}")
        latest = None
        try:
            latest = pkg.resolve("latest")[2]
        except ValueError:
            pass
        for channel in pkg.sorted_channels():
            rows = pkg.selectable(channel)
            total = len(pkg.channels[channel])
            label = f"  {channel:<15} {len(rows):>2}/{total:<2} selectable"
            if not rows:
                print(f"{label}   — none ({pkg.no_image_reason(channel)})")
                continue
            items = []
            for version, bundle, img in rows:
                mark = " ← latest" if bundle == latest else ""
                build = "via operator" if img.startswith("trace:") else (image_build(img) or "untagged")
                items.append(f"{version} ({build}){mark}")
            print(f"{label}   " + ", ".join(items))
        print()
        if kind == "manage":
            list_addons(pkg)


def cmd_resolve(root, kind, specs):
    if kind not in PACKAGES:
        raise SystemExit(f"ERROR: kind must be manage or core, not {kind!r}")
    pkg = Package(root, kind)
    failed = False
    for spec in specs:
        try:
            version, channel, bundle, img = pkg.resolve(spec)
            print("\t".join(["OK", kind, spec, version, channel, bundle, img]))
        except Skip as exc:
            print("\t".join(["SKIP", kind, spec, str(exc)]))
        except ValueError as exc:
            failed = True
            print("\t".join(["ERROR", kind, spec, str(exc)]))
    return 1 if failed else 0


def _blocks(lines, parent):
    """Children (2-space keys) of the top-level key `parent`: {key: [lines]}."""
    out, cur, inside = {}, None, False
    for line in lines:
        if re.match(r"^\S", line):
            inside = re.match(r"^" + re.escape(parent) + r":\s*$", line) is not None
            cur = None
            continue
        if not inside:
            continue
        m = re.match(r"^  ['\"]?([^'\"\s:][^'\":]*?)['\"]?:\s*(.*)$", line)
        if m:
            cur = m[1]
            out[cur] = [m[2]] if m[2] else []
        elif cur is not None:
            out[cur].append(line)
    return out


def _norm(version):
    return re.sub(r"[+_]", "-", version.strip())


def cmd_lookup(path, mode, args):
    lines = open(path).read().splitlines()
    if mode == "map" and len(args) == 2:
        block = _blocks(lines, "supportedImages").get(args[0], [])
        for line in block:
            m = re.match(r"^\s+['\"]?([^'\":]+?)['\"]?:\s*['\"]?(sha256:[0-9a-f]{64})", line)
            # OLM bundle versions use "-" where the operator writes "+" / "_"
            # (9.1.0-pre.stable-9992 vs 9.1.0-pre.stable+9992).
            if m and _norm(m[1]) == _norm(args[1]):
                print(m[2])
                return 0
        return 1
    if mode == "image" and len(args) == 1:
        block = _blocks(lines, "images").get(args[0])
        if block is None:
            return 1
        digest, tag, name = _image_entry(block)
        if not digest:
            return 1
        print("\t".join([digest, tag, name]))
        return 0
    raise SystemExit(__doc__)


def _image_entry(block):
    """(digest, tag, name) of one images.<key> block of an images-with-digests.yml;
    digest is "" when the block has no valid one."""
    digest = name = ""
    tags = []
    in_info = False
    for line in block:
        m = re.match(r"^    (\w+):\s*(.*)$", line)
        if m:
            in_info = m[1] == "digest_info"
            val = m[2].strip().strip("'\"")
            if m[1] == "digest":
                digest = val
            elif m[1] == "name":
                name = val
            continue
        m = re.match(r"^      ['\"]?([^'\":]+?)['\"]?:\s*['\"]?(sha256:[0-9a-f]{64})", line)
        if in_info and m:
            tags.append((m[1], m[2]))
    if not digest and tags:
        digest = tags[0][1]
    if not re.match(r"^sha256:[0-9a-f]{64}$", digest):
        return "", "", name
    tag = next((t for t, d in tags if d == digest), "")
    return digest, tag, name


def main(argv):
    if len(argv) >= 4 and argv[1] == "lookup":
        return cmd_lookup(argv[2], argv[3], argv[4:])
    if len(argv) == 5 and argv[1] == "bundle-image":
        return cmd_bundle_image(argv[2], argv[3], argv[4])
    if len(argv) >= 6 and argv[1] == "addons":
        return cmd_addons(argv[2], argv[3], argv[4], argv[5:])
    if len(argv) >= 3 and argv[1] == "list":
        cmd_list(argv[2])
        return 0
    if len(argv) >= 5 and argv[1] == "resolve":
        return cmd_resolve(argv[2], argv[3], argv[4:])
    raise SystemExit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
