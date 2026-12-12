#!/usr/bin/env python3
"""mas_baseline.py — read-only lookup across extracted IBM Manage / MAS core baselines.

Answers "what did IBM ship in each version?" from the folders the workflow
(steps 3-4) extracted into MANAGE/. It never extracts, downloads, connects to
a database or writes anything; it only reads what is already on disk.

Commands:
  inventory [--details] [--json]
      Every extracted unit with its provenance, versions and completeness.
  find PATTERN [--unit SEL]... [--app APP] [--package PKG] [--area AREA]...
       [--regex] [--ignore-case] [--max N] [--json]
      Lines matching PATTERN, labelled with the unit and version they come from.
  compare PATH --from SEL --to SEL [--app APP | --package PKG | --area smp] [--json]
      Differences of a file or folder between two units (exit 1 when they differ).
      PATH is relative to the app, package or area; without one it starts with SMP/ or GRAPHITE/.

Units (one folder each):
  MANAGE/<tag>/manage-<version>/   a Manage version (SMP + Graphite apps), images.yaml manifest
  MANAGE/<tag>/core-<version>/     a MAS core version (Graphite @maximo framework), images.yaml
  MANAGE/<tag>/addon-<key>-<version>/
                                   one add-on as Manage <version> pins it (its SMP files and
                                   Graphite apps, without the Manage SMP), images.yaml
  MANAGE/<tag>/                    older layout: SMP and Graphite of one tag, images by build only
  MANAGE/                          oldest layout: SMP/ and GRAPHITE/ without any provenance

Manage and MAS core versions are identified independently: a Manage unit and a
core unit with the same number are never assumed to belong together.

Selectors (SEL):
  <unit id>                    v9-261105-amd64/manage-9.2.6, v9-260527-amd64, legacy
  manage@<version>             Manage operator version (9.2.6)
  core@<version>               MAS core operator version (9.2.6)
  addon-<key>@<version>        add-on of a Manage version (addon-health@9.2.6)
  extension-<key>@<build>      add-on image build (extension-health@9.2.34)
  manageadmin@<build>          manageadmin image build (9.1.197)
  graphite@<build>             graphite-configuration image build (1.7.80)
  <APP>@<app version>          a Graphite app version (MANAGEINSPFORM@9.1.90.0)
A selector matching several units with different images is an error.

Exit codes: 0 ok (compare: identical), 1 compare found differences, 2 error.
"""
import argparse
import difflib
import fnmatch
import hashlib
import json
import os
import re
import sys

AREAS = ("apps", "framework", "smp")
DEFAULT_AREAS = ("apps", "framework")
MAX_TEXT_BYTES = 5 * 1024 * 1024
UNIT_DIR = re.compile(r"^(manage|core|addon-[a-z0-9]+)-(\d+(?:\.\d+)*)$")
# Add-on keys extracted under another key's folder (step 2: spatialesri uses the spatial image).
ADDON_ALIASES = {"spatialesri": "spatial"}
APP_DIR = re.compile(r"^(.+?)__ver-(.+)$")
IMAGE_BUILD = re.compile(r":(\d+(?:\.\d+)*)(?:-[^@]*)?(?:@|$)")


class LookupError_(Exception):
    pass


def natural_key(text):
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", str(text))]


def _manifest_value(text):
    return text.strip().strip('"').strip("'")


def read_manifest(path):
    """images.yaml written by the extraction scripts: top-level `key: "value"`
    lines, plus `addons:` as a list of flat maps (`  - key: ...` items)."""
    data, addons, item, in_addons = {}, [], None, False
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.rstrip("\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or ":" not in stripped:
                continue
            if not line[0].isspace():
                key, value = stripped.split(":", 1)
                in_addons = key.strip() == "addons" and _manifest_value(value) in ("", "[]")
                if not in_addons:
                    data[key.strip()] = _manifest_value(value)
                continue
            if not in_addons:
                continue
            if stripped.startswith("- "):
                item = {}
                addons.append(item)
                stripped = stripped[2:]
            if item is not None:
                key, value = stripped.split(":", 1)
                item[key.strip()] = _manifest_value(value)
    if addons or "addonPlan" in data:
        data["addons"] = addons
    return data


def read_marker(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return None


def image_build(image):
    match = IMAGE_BUILD.search(image or "")
    return match.group(1) if match else None


class Unit:
    def __init__(self, uid, kind, root, provenance):
        self.id = uid
        self.kind = kind            # manage | core | addon | combined | legacy
        self.addon = None           # the add-on key of an addon unit
        self.root = root
        self.provenance = provenance  # manifest | image-marker | unknown
        self.version = None
        self.tag = None
        self.images = {}
        self.addons = []            # add-ons an older mas-agent layered over the SMP (images.yaml addons)
        self.apps = {}
        self.packages = {}
        self.problems = []

    def addon_label(self):
        if self.addon:
            return self.addon
        if not self.addons:
            return "-"
        keys = [a.get("key", "?") for a in self.addons]
        return ", ".join(keys) if len(keys) <= 3 else f"{len(keys)} add-ons"

    def identity(self):
        """What a unit was built from: its images and add-on layers (digests and what was unzipped)."""
        return (tuple(sorted(self.images.items())),
                tuple((a.get("key"), a.get("digest"), a.get("applied")) for a in self.addons))

    @property
    def builds(self):
        return {name: image_build(ref) for name, ref in self.images.items() if image_build(ref)}

    @property
    def status(self):
        return "incomplete" if self.problems else "complete"

    def label(self):
        if self.version and self.addon:
            build = self.builds.get("extension")
            return f"addon {self.addon} {self.version}" + (f" (build {build})" if build else "")
        if self.version:
            return f"{self.kind} {self.version}"
        builds = self.builds
        if builds:
            return ", ".join(f"{name} build {build}" for name, build in sorted(builds.items()))
        return "provenance unknown"

    def area_root(self, area):
        return {
            "apps": os.path.join(self.root, "GRAPHITE", "apps"),
            "framework": os.path.join(self.root, "GRAPHITE", "node_modules", "@maximo"),
            "smp": os.path.join(self.root, "SMP"),
        }[area]

    def has_area(self, area):
        return os.path.isdir(self.area_root(area))

    def to_json(self, details=False):
        data = {
            "id": self.id, "kind": self.kind, "tag": self.tag, "version": self.version, "addon": self.addon,
            "provenance": self.provenance, "status": self.status, "problems": self.problems,
            "images": self.images, "builds": self.builds, "path": self.root,
            "areas": [area for area in AREAS if self.has_area(area)],
            "addons": [{k: a.get(k) for k in ("key", "role", "build", "image", "digest")} for a in self.addons],
        }
        if details:
            data["apps"] = {app: info["version"] for app, info in sorted(self.apps.items())}
            data["packages"] = {pkg: info["version"] for pkg, info in sorted(self.packages.items())}
        else:
            data["appCount"] = len(self.apps)
            data["packageCount"] = len(self.packages)
        return data


def scan_contents(unit):
    apps_root = unit.area_root("apps")
    if os.path.isdir(apps_root):
        for name in sorted(os.listdir(apps_root), key=natural_key):
            path = os.path.join(apps_root, name)
            match = APP_DIR.match(name)
            if os.path.isdir(path) and match:
                app = match.group(1).upper()
                if app in unit.apps:
                    unit.problems.append(f"several versions of app {app} in one unit")
                unit.apps[app] = {"version": match.group(2), "path": path}
    framework = unit.area_root("framework")
    if os.path.isdir(framework):
        for name in sorted(os.listdir(framework)):
            path = os.path.join(framework, name)
            if not os.path.isdir(path):
                continue
            version = None
            try:
                with open(os.path.join(path, "package.json"), encoding="utf-8") as fh:
                    version = json.load(fh).get("version")
            except (OSError, ValueError):
                pass
            unit.packages[name] = {"version": version, "path": path}


def check_marker(unit, marker_name, image_key, area, step):
    image = unit.images.get(image_key)
    marker = read_marker(os.path.join(unit.root, marker_name))
    if not unit.has_area(area):
        unit.problems.append(f"{area} folder missing (run {step})")
    elif marker is None:
        unit.problems.append(f"{marker_name} missing: extraction did not finish (rerun {step})")
    elif image and marker != image:
        unit.problems.append(f"{marker_name} does not match images.yaml {image_key}")


def load_versioned(path, tag, kind, dirname):
    addon = kind[len("addon-"):] if kind.startswith("addon-") else None
    unit = Unit(f"{tag}/{dirname}", "addon" if addon else kind, path, "manifest")
    unit.tag = tag
    unit.addon = addon
    unit.version = UNIT_DIR.match(dirname).group(2)
    manifest_file = os.path.join(path, "images.yaml")
    if os.path.isfile(manifest_file):
        manifest = read_manifest(manifest_file)
        for key in ("manageadmin", "graphite"):
            if manifest.get(key):
                unit.images[key] = manifest[key]
        if addon and manifest.get("image"):
            unit.images["extension"] = manifest["image"]
        unit.addons = manifest.get("addons", [])
        if manifest.get("addonPlan", "none") != "none" or os.path.exists(os.path.join(path, ".addons-source")):
            unit.problems.append("add-ons layered into this SMP by an older mas-agent "
                                 "(rerun scripts/mas-manage-SMP-extract.sh)")
        if manifest.get("version") and manifest["version"] != unit.version:
            unit.problems.append(f"images.yaml version {manifest['version']} does not match folder name")
        if addon and manifest.get("addon") and manifest["addon"] != addon:
            unit.problems.append(f"images.yaml addon {manifest['addon']} does not match folder name")
    else:
        unit.provenance = "unknown"
        unit.problems.append("images.yaml missing: provenance unknown")
    if addon:
        check_marker(unit, ".addon-source", "extension", "smp", "scripts/mas-manage-SMP-extract.sh")
        shipped = os.path.join(unit.area_root("smp"), "maximo", "tools", "maximo", "en", "graphite", "apps")
        if os.path.isdir(shipped) and not unit.has_area("apps"):
            unit.problems.append("Graphite apps not unzipped (run scripts/mas-manage-graphite-extract.sh)")
    elif kind == "manage":
        check_marker(unit, ".smp-source", "manageadmin", "smp", "scripts/mas-manage-SMP-extract.sh")
        if unit.has_area("smp") and not unit.has_area("apps"):
            unit.problems.append("Graphite apps not unzipped (run scripts/mas-manage-graphite-extract.sh)")
    else:
        check_marker(unit, ".graphite-source", "graphite", "framework", "scripts/mas-manage-graphite-extract.sh")
    scan_contents(unit)
    return unit


def load_combined(path, tag):
    unit = Unit(tag, "combined", path, "image-marker")
    unit.tag = tag
    manifest_file = os.path.join(path, "images.yaml")
    manifest = read_manifest(manifest_file) if os.path.isfile(manifest_file) else {}
    for key, marker in (("manageadmin", ".smp-source"), ("graphite", ".graphite-source")):
        image = manifest.get(key) or read_marker(os.path.join(path, marker))
        if image:
            unit.images[key] = image
    if not unit.images:
        unit.provenance = "unknown"
        unit.problems.append("no images.yaml or source markers: provenance unknown")
    if unit.has_area("smp"):
        check_marker(unit, ".smp-source", "manageadmin", "smp", "scripts/mas-manage-SMP-extract.sh")
    if unit.has_area("framework"):
        check_marker(unit, ".graphite-source", "graphite", "framework", "scripts/mas-manage-graphite-extract.sh")
    scan_contents(unit)
    return unit


def load_inventory(manage_dir):
    if not os.path.isdir(manage_dir):
        raise LookupError_(f"{manage_dir} does not exist: run the extraction workflow first")
    units = []
    for entry in sorted(os.listdir(manage_dir), key=natural_key):
        path = os.path.join(manage_dir, entry)
        if not os.path.isdir(path) or entry in ("SMP", "GRAPHITE", "DBSCHEMA") or entry.startswith("."):
            continue
        versioned = False
        for child in sorted(os.listdir(path), key=natural_key):
            match = UNIT_DIR.match(child)
            if match and os.path.isdir(os.path.join(path, child)):
                versioned = True
                units.append(load_versioned(os.path.join(path, child), entry, match.group(1), child))
        if os.path.isdir(os.path.join(path, "SMP")) or os.path.isdir(os.path.join(path, "GRAPHITE")):
            units.append(load_combined(path, entry))
        elif not versioned:
            continue
    if os.path.isdir(os.path.join(manage_dir, "SMP")) or os.path.isdir(os.path.join(manage_dir, "GRAPHITE")):
        legacy = Unit("legacy", "legacy", manage_dir, "unknown")
        legacy.problems.append("oldest layout (MANAGE/SMP, MANAGE/GRAPHITE): provenance unknown")
        scan_contents(legacy)
        units.append(legacy)
    return units


def select(units, selector):
    matches = [u for u in units if u.id == selector]
    if not matches and "@" in selector:
        key, value = selector.split("@", 1)
        lower = key.lower()
        if lower in ("manage", "core"):
            matches = [u for u in units if u.kind == lower and u.version == value]
        elif lower.startswith(("addon-", "extension-")):
            addon = lower.split("-", 1)[1]
            addon = ADDON_ALIASES.get(addon, addon)
            if lower.startswith("addon-"):
                matches = [u for u in units if u.addon == addon and u.version == value]
            else:
                matches = [u for u in units if u.addon == addon and u.builds.get("extension") == value]
        elif lower in ("manageadmin", "graphite"):
            matches = [u for u in units if u.builds.get(lower) == value]
        else:
            matches = [u for u in units if u.apps.get(key.upper(), {}).get("version") == value]
    if not matches:
        known = ", ".join(u.id for u in units) or "none"
        raise LookupError_(f"no extracted unit matches '{selector}' (units: {known}); "
                           "extract the missing version first, nothing is substituted")
    images = {u.identity() for u in matches}
    if len(matches) > 1 and (len(images) > 1 or not matches[0].images):
        raise LookupError_(f"'{selector}' is ambiguous: {', '.join(u.id for u in matches)}; select a unit id")
    return matches[0]


def is_binary(path):
    try:
        with open(path, "rb") as fh:
            return b"\0" in fh.read(8192)
    except OSError:
        return True


def within(root, path):
    root = os.path.realpath(root)
    return os.path.commonpath([root, os.path.realpath(path)]) == root


def search_roots(unit, areas, app, package):
    roots = []
    for area in areas:
        if area == "apps" and app:
            info = unit.apps.get(app.upper())
            if info:
                roots.append(info["path"])
        elif area == "framework" and package:
            info = unit.packages.get(package)
            if info:
                roots.append(info["path"])
        elif area == "apps" and package:
            continue
        elif area == "framework" and app:
            continue
        elif unit.has_area(area):
            roots.append(unit.area_root(area))
    return roots


def cmd_inventory(args, units):
    if args.json:
        print(json.dumps({"manageDir": args.manage_dir, "units": [u.to_json(args.details) for u in units]}, indent=2))
        return 0
    if not units:
        print(f"No extracted units in {args.manage_dir}")
        return 0
    rows = [("UNIT", "KIND", "VERSION / BUILD", "PROVENANCE", "STATUS", "ADD-ONS", "APPS", "@MAXIMO")]
    for u in units:
        react = u.packages.get("react-components", {}).get("version")
        rows.append((u.id, u.kind, u.label(), u.provenance, u.status, u.addon_label(), str(len(u.apps)),
                     f"{len(u.packages)}" + (f" (react-components {react})" if react else "")))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    for u in units:
        for problem in u.problems:
            print(f"WARNING: {u.id}: {problem}")
        if args.details:
            for addon in u.addons:
                print(f"  {u.id}: add-on {addon.get('key')} {addon.get('build')} ({addon.get('role')}) "
                      f"{addon.get('digest')}")
            for app, info in sorted(u.apps.items()):
                print(f"  {u.id}: app {app} {info['version']}")
            for pkg, info in sorted(u.packages.items()):
                print(f"  {u.id}: @maximo/{pkg} {info['version'] or '?'}")
    return 0


def cmd_find(args, units):
    if args.max < 1:
        raise LookupError_("--max must be at least 1")
    selected = [select(units, s) for s in args.unit] if args.unit else units
    areas = args.area or (["apps"] if args.app else ["framework"] if args.package else list(DEFAULT_AREAS))
    flags = re.IGNORECASE if args.ignore_case else 0
    pattern = re.compile(args.pattern if args.regex else re.escape(args.pattern), flags)
    glob = args.glob
    results, skipped, searched = [], {"binary": 0, "large": 0}, []
    for unit in selected:
        roots = search_roots(unit, areas, args.app, args.package)
        item = {"unit": unit.id, "label": unit.label(), "status": unit.status, "roots": roots,
                "matches": 0, "truncated": False}
        searched.append(item)
        truncated = False
        for root in roots:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames.sort()
                for name in sorted(filenames):
                    path = os.path.join(dirpath, name)
                    rel = os.path.relpath(path, unit.root)
                    if glob and not fnmatch.fnmatch(name, glob) and not fnmatch.fnmatch(rel, glob):
                        continue
                    if not os.path.isfile(path) or not within(unit.root, path):
                        continue
                    if os.path.getsize(path) > MAX_TEXT_BYTES:
                        skipped["large"] += 1
                        continue
                    if is_binary(path):
                        skipped["binary"] += 1
                        continue
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        for number, line in enumerate(fh, 1):
                            if pattern.search(line):
                                results.append({"unit": unit.id, "label": unit.label(), "path": rel,
                                                "line": number, "text": line.rstrip("\n")[:240]})
                                item["matches"] += 1
                                if item["matches"] >= args.max:
                                    truncated = item["truncated"] = True
                                    break
                    if truncated:
                        break
                if truncated:
                    break
            if truncated:
                break
    if args.json:
        print(json.dumps({"pattern": args.pattern, "areas": areas, "searched": searched, "matches": results,
                          "skipped": skipped}, indent=2))
        return 0
    for item in searched:
        note = "" if item["roots"] else "  (nothing to search: area, app or package not extracted)"
        limit = f", first {args.max} shown (raise --max)" if item["truncated"] else ""
        print(f"# {item['unit']} [{item['label']}, {item['status']}]: {item['matches']} match(es){limit}{note}")
    for r in results:
        print(f"{r['unit']}:{r['path']}:{r['line']}: {r['text']}")
    print(f"{len(results)} match(es); skipped {skipped['binary']} binary and {skipped['large']} large file(s)")
    return 0


def compare_base(unit, args):
    if args.app:
        info = unit.apps.get(args.app.upper())
        if not info:
            raise LookupError_(f"{unit.id} has no Graphite app {args.app.upper()}")
        return info["path"], f"{args.app.upper()}@{info['version']}"
    if args.package:
        info = unit.packages.get(args.package)
        if not info:
            raise LookupError_(f"{unit.id} has no @maximo/{args.package}")
        return info["path"], f"@maximo/{args.package}@{info['version'] or '?'}"
    if args.area:
        return unit.area_root(args.area), args.area
    return unit.root, ""


def own_path(path):
    """Without --app/--package/--area a path must stay in the unit's own SMP/ or GRAPHITE/ tree:
    the folders of the legacy and older layouts also hold other units."""
    parts = os.path.normpath(path).split(os.sep)
    if parts[0] not in ("SMP", "GRAPHITE"):
        raise LookupError_(f"{path} is not in a unit's SMP/ or GRAPHITE/ folder; "
                           "start it with SMP/ or GRAPHITE/, or use --app, --package or --area")


def file_digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def text_lines(text):
    """Lines split only at \\n (as diff and patch do), each keeping its line ending."""
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def unified_text(diff):
    """A unified diff as patch reads it: a line without a final newline is followed by the marker."""
    out = []
    for line in diff:
        out.append(line)
        if not line.endswith("\n"):
            out.append("\n\\ No newline at end of file\n")
    return "".join(out)


def list_files(root):
    files = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.isfile(path) and within(root, path):
                files[os.path.relpath(path, root)] = path
    return files


def cmd_compare(args, units):
    if args.area and (args.app or args.package):
        raise LookupError_("use one of --app, --package or --area")
    if not (args.app or args.package or args.area):
        own_path(args.path)
    sides = []
    for selector in (args.from_, args.to):
        unit = select(units, selector)
        base, scope = compare_base(unit, args)
        target = os.path.normpath(os.path.join(base, args.path))
        if not within(base, target):
            raise LookupError_(f"{args.path} leaves the compared folder")
        sides.append({"unit": unit, "target": target,
                      "label": "/".join(p for p in (unit.id, scope, args.path) if p and p != ".")})
    for side in sides:
        side["exists"] = os.path.exists(side["target"])
        side["is_dir"] = os.path.isdir(side["target"])
    report = {"from": sides[0]["label"], "to": sides[1]["label"],
              "fromStatus": sides[0]["unit"].status, "toStatus": sides[1]["unit"].status}
    if not any(side["exists"] for side in sides):
        raise LookupError_(f"{args.path} exists in neither {sides[0]['label']} nor {sides[1]['label']}")
    if sides[0]["is_dir"] or sides[1]["is_dir"]:
        before = list_files(sides[0]["target"]) if sides[0]["is_dir"] else {}
        after = list_files(sides[1]["target"]) if sides[1]["is_dir"] else {}
        report["added"] = sorted(set(after) - set(before), key=natural_key)
        report["removed"] = sorted(set(before) - set(after), key=natural_key)
        report["changed"] = sorted((f for f in set(before) & set(after)
                                    if file_digest(before[f]) != file_digest(after[f])), key=natural_key)
        differs = bool(report["added"] or report["removed"] or report["changed"])
        if args.json:
            print(json.dumps({**report, "type": "directory", "differs": differs}, indent=2))
        else:
            print(f"--- {report['from']} [{report['fromStatus']}]\n+++ {report['to']} [{report['toStatus']}]")
            for key, mark in (("removed", "-"), ("added", "+"), ("changed", "~")):
                for f in report[key]:
                    print(f"{mark} {f}")
            print(f"{len(report['removed'])} removed, {len(report['added'])} added, {len(report['changed'])} changed")
        return 1 if differs else 0
    texts, binary = [], False
    for side in sides:
        if not side["exists"]:
            texts.append([])
        elif is_binary(side["target"]):
            binary = True
            texts.append(None)
        else:
            with open(side["target"], encoding="utf-8", errors="replace", newline="") as fh:
                texts.append(text_lines(fh.read()))
    if binary:
        differs = not all(s["exists"] for s in sides) or file_digest(sides[0]["target"]) != file_digest(sides[1]["target"])
        diff = ""
    else:
        diff = unified_text(difflib.unified_diff(texts[0], texts[1], fromfile=sides[0]["label"], tofile=sides[1]["label"]))
        differs = bool(diff)
    missing = [side["label"] for side in sides if not side["exists"]]
    if args.json:
        print(json.dumps({**report, "type": "binary" if binary else "file", "differs": differs,
                          "missing": missing, "diff": diff}, indent=2))
    else:
        for label in missing:
            print(f"NOTE: {label} does not exist")
        if binary:
            print(f"Binary files {'differ' if differs else 'are identical'}: {report['from']} and {report['to']}")
        elif diff:
            sys.stdout.write(diff)
        else:
            print(f"Identical: {report['from']} and {report['to']}")
    return 1 if differs else 0


def parser():
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = argparse.ArgumentParser(description="Read-only lookup across extracted IBM Manage / MAS core baselines.")
    p.add_argument("--manage-dir", default=os.environ.get("MAS_MANAGE_DIR", os.path.join(repo, "MANAGE")),
                   help="extraction folder (default: MAS_MANAGE_DIR or <repo>/MANAGE)")
    sub = p.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("inventory", help="list extracted units")
    inv.add_argument("--details", action="store_true", help="list apps and @maximo packages")
    inv.add_argument("--json", action="store_true")
    find = sub.add_parser("find", help="search text across units")
    find.add_argument("pattern")
    find.add_argument("--unit", action="append", help="selector; repeat for several (default: all units)")
    find.add_argument("--app", help="limit to one Graphite app (MANAGEINSPFORM)")
    find.add_argument("--package", help="limit to one @maximo package (react-components)")
    find.add_argument("--area", action="append", choices=AREAS, help="apps, framework, smp (default: apps, framework)")
    find.add_argument("--glob", help="file name or unit-relative path pattern (*.xml)")
    find.add_argument("--regex", action="store_true")
    find.add_argument("--ignore-case", "-i", action="store_true")
    find.add_argument("--max", type=int, default=50, help="matches shown per unit (default 50)")
    find.add_argument("--json", action="store_true")
    comp = sub.add_parser("compare", help="compare a file or folder between two units")
    comp.add_argument("path", help="relative to --app, --package or --area; otherwise starting with SMP/ or GRAPHITE/")
    comp.add_argument("--from", dest="from_", required=True, metavar="SEL")
    comp.add_argument("--to", required=True, metavar="SEL")
    comp.add_argument("--app")
    comp.add_argument("--package")
    comp.add_argument("--area", choices=AREAS)
    comp.add_argument("--json", action="store_true")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        units = load_inventory(args.manage_dir)
        return {"inventory": cmd_inventory, "find": cmd_find, "compare": cmd_compare}[args.command](args, units)
    except LookupError_ as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
