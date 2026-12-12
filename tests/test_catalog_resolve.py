"""Tests for the Manage add-on resolution in scripts/catalog_resolve.py, on
generated fixtures (no IBM content).

Run: python3 -m unittest discover -s tests
"""
import contextlib
import hashlib
import importlib.util
import io
import os
import shutil
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location("catalog_resolve", os.path.join(HERE, "..", "scripts", "catalog_resolve.py"))
catalog_resolve = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(catalog_resolve)

REG = "cp.icr.io/cp"
BUILDS = {"acm": "9.2.32", "aviation": "9.2.20", "civil": "9.2.70", "health": "9.2.34", "hse": "9.2.45",
          "serviceprovider": "9.2.27", "spatial": "9.2.45", "transportation": "9.2.23", "utilities": "9.2.13"}


def digest(key):
    return "sha256:" + hashlib.sha256(key.encode()).hexdigest()


def extension(key, build):
    return f"{REG}/manage/extension-{key}:{build}-amd64@{digest(key)}"


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def bundle(version, images):
    lines = [f"name: ibm-mas-manage.v{version}", "relatedImages:"]
    for image in images:
        name = image.split("/", 2)[2].split("@")[0]
        lines += [f"- image: {image}", f"  name: {name}"]
    return "\n".join(lines) + "\n"


MATRIX = """## Is/Add-ons dependency yaml

addOnsVersions:
  aviation:
  - version: 9.2.19
    acm: 9.2.30
    hse: 9.2.45
  - version: 9.2.20
    acm: 9.2.32
    serviceprovider: 9.2.27
    hse: 9.2.45
    transportation: 9.2.23
  civil:
  - version: 9.2.70
    hse: 9.2.45
    spatial: 9.2.45
"""


class AddonTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="mas-catalog-")
        self.addCleanup(shutil.rmtree, self.root)
        pkg = os.path.join(self.root, "ibm-mas-manage")
        write(os.path.join(pkg, "package.yaml"), "defaultChannel: 9.2.x\nname: ibm-mas-manage\n")
        write(os.path.join(pkg, "channel-9.2.x.yaml"),
              "name: 9.2.x\nentries:\n- name: ibm-mas-manage.v9.2.6\n- name: ibm-mas-manage.v9.2.0\n")
        self.ws = f"{REG}/manage/ibm-mas-manage-ws:9.2.6-amd64@sha256:" + "c" * 64
        images = [f"{REG}/manage/manageadmin:9.2.265-amd64@sha256:" + "a" * 64, self.ws]
        images += [extension(k, b) for k, b in BUILDS.items()]
        write(os.path.join(pkg, "objects", "ibm-mas-manage.v9.2.6.yaml"), bundle("9.2.6", images))
        # An older bundle that lists only the operator image: add-ons come from the ws vars.
        write(os.path.join(pkg, "objects", "ibm-mas-manage.v9.2.0.yaml"),
              bundle("9.2.0", ["icr.io/cpopen/ibm-mas-manage@sha256:" + "d" * 64]))
        self.ws_dir = os.path.join(self.root, "ws")
        write(os.path.join(self.ws_dir, "addonverdependency.yaml"), MATRIX)
        entries = ["images:"]
        for key in ("health", "hse"):
            entries += [f"  {key}:", f"    digest: {digest(key)}", "    digest_info:",
                        f"      9.2.0-amd64: {digest(key)}", f"    name: manage/extension-{key}",
                        "    tag: '{{ x }}-{{ targetPlatform }}'"]
        entries += ["  manageadmin:", "    digest: sha256:" + "a" * 64, "    name: manage/manageadmin"]
        write(os.path.join(self.ws_dir, "images-with-digests.yml"), "defaultTags:\n  hse: 9.2.0\n" + "\n".join(entries) + "\n")

    def run_addons(self, *specs, bundle_name="ibm-mas-manage.v9.2.6", ws=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = catalog_resolve.main(["catalog_resolve.py", "addons", self.root, bundle_name,
                                         self.ws_dir if ws is None else ws, *specs])
        rows = [line.split("\t") for line in out.getvalue().splitlines()]
        addons = {r[1]: r for r in rows if r[0] == "ADDON"}
        plan = next(([] if r[1] == "none" else r[1].split() for r in rows if r[0] == "PLAN"), None)
        return code, addons, plan, rows

    def test_health_alone_is_its_extension_and_package(self):
        code, addons, plan, _ = self.run_addons("health")
        self.assertEqual(code, 0)
        self.assertEqual(plan, ["extension:health", "package:health"])
        self.assertEqual(addons["health"][2], "selected")
        self.assertEqual(addons["health"][6], "assethealth")
        self.assertEqual(addons["health"][4], extension("health", "9.2.34"))

    def test_health_is_layered_first_even_when_not_selected(self):
        _, addons, plan, _ = self.run_addons("utilities")
        self.assertEqual(plan, ["extension:health", "extension:utilities", "package:utilities"])
        self.assertEqual(addons["health"][2], "always")
        self.assertEqual(addons["health"][6], "-")         # no package for the always-on Health
        self.assertEqual(addons["utilities"][6], "tnd")

    def test_dependencies_come_from_the_matrix_row_of_the_pinned_build(self):
        _, addons, plan, _ = self.run_addons("aviation")
        self.assertEqual(plan, ["extension:health", "extension:acm", "extension:serviceprovider", "extension:hse",
                                "extension:transportation", "extension:aviation", "package:aviation"])
        self.assertEqual(addons["acm"][2], "dependency")
        self.assertEqual(addons["acm"][3], "9.2.32")       # the release's pinned image, not a matrix version

    def test_a_selected_dependency_gets_only_its_package_later_and_selection_is_in_operator_order(self):
        # Built-in order (no target-components-manage.yml): hse comes before civil, not alphabetically.
        _, addons, plan, _ = self.run_addons("civil", "hse")
        self.assertEqual(plan, ["extension:health", "extension:hse", "extension:spatial",
                                "package:hse", "extension:civil", "package:civil"])
        self.assertEqual(addons["hse"][2], "dependency+selected")

    def test_the_order_comes_from_the_operator_target_components(self):
        write(os.path.join(self.ws_dir, "target-components-manage.yml"),
              "---\ntargetComponents:\n  base:\n    enabled: x\n  utilities:\n    enabled: x\n"
              "  spatialesri:\n    enabled: x\n  health:\n    enabled: x\n    url: y\n  hse:\n    enabled: x\n"
              "other:\n  acm: 1\n")
        self.assertEqual(catalog_resolve.load_component_order(os.path.join(self.ws_dir, "target-components-manage.yml")),
                         ("utilities", "spatialesri", "health", "hse"))
        _, _, plan, _ = self.run_addons("hse", "health", "spatialesri", "utilities", "acm")
        # utilities, spatialesri (built as spatial), health, hse from the file; acm is not in it: last.
        self.assertEqual(plan, ["extension:utilities", "package:utilities", "extension:spatial", "package:spatial",
                                "extension:health", "package:health", "extension:hse", "package:hse",
                                "extension:acm", "package:acm"])
        # spatial itself is not in this file, so selected by its own key it comes last.
        _, _, plan, _ = self.run_addons("spatial", "hse")
        self.assertEqual(plan[-2:], ["extension:spatial", "package:spatial"])

    def test_every_add_on_row_has_eight_non_empty_fields(self):
        # The shell reads the rows with IFS=$'\t', which collapses empty fields.
        _, _, _, rows = self.run_addons("aviation", "civil")
        addon_rows = [r for r in rows if r[0] == "ADDON"]
        self.assertTrue(addon_rows)
        for row in addon_rows:
            self.assertEqual(len(row), 8, row)
            self.assertTrue(all(row), row)
        self.assertEqual({r[1]: r[7] for r in addon_rows}["acm"], "IBM Maximo Asset Configuration Manager")

    def test_health_alone_needs_no_operator_files_when_the_bundle_lists_the_images(self):
        code, addons, plan, _ = self.run_addons("health", ws="-")
        self.assertEqual((code, plan), (0, ["extension:health", "package:health"]))
        self.assertEqual(addons["health"][5], "catalog")
        self.assertEqual(self.run_addons("hse", ws="-")[0], 3)                       # needs the rules
        self.assertEqual(self.run_addons("health", ws="-", bundle_name="ibm-mas-manage.v9.2.0")[0], 3)  # needs the pins

    def test_the_order_file_parser_skips_comments_and_any_indent(self):
        path = os.path.join(self.ws_dir, "target-components-manage.yml")
        write(path, "# header\ntargetComponents:\n# a comment at column 0\n    base:\n        enabled: x\n"
                    "    hse:\n        enabled: x\n\n    acm:\n        version: y\nnext: 1\n")
        self.assertEqual(catalog_resolve.load_component_order(path), ("hse", "acm"))
        write(path, "something: else\n")
        self.assertIsNone(catalog_resolve.load_component_order(path))
        _, _, _, rows = self.run_addons("hse")
        self.assertTrue(any(r[0] == "WARN" for r in rows))

    def test_a_build_without_a_matrix_row_layers_no_dependencies_with_a_warning(self):
        write(os.path.join(self.ws_dir, "addonverdependency.yaml"), MATRIX.replace("9.2.70", "9.2.69"))
        _, _, plan, rows = self.run_addons("civil")
        self.assertEqual(plan, ["extension:health", "extension:civil", "package:civil"])
        self.assertTrue(any(r[0] == "WARN" and r[1] == "civil" for r in rows), rows)
        self.assertFalse(any(r[0] == "WARN" and r[1] != "-" for r in self.run_addons("aviation")[3]))

    def test_untagged_bundle_images_take_their_build_from_the_operator_pins(self):
        # 9.1.3 / 9.1.4 style: extension images listed by digest only.
        untagged = [f"{REG}/manage/extension-{k}@{digest(k)}" for k in ("health", "hse")]
        untagged.append(f"{REG}/manage/extension-civil@sha256:" + "9" * 64)    # the operator pins no such digest
        write(os.path.join(self.root, "ibm-mas-manage", "objects", "ibm-mas-manage.v9.2.1.yaml"), bundle("9.2.1", untagged))
        code, addons, plan, rows = self.run_addons("hse", bundle_name="ibm-mas-manage.v9.2.1")
        self.assertEqual(code, 0)
        self.assertEqual(addons["hse"][3:6], ["9.2.0", f"{REG}/manage/extension-hse:9.2.0-amd64@{digest('hse')}", "catalog"])
        self.assertEqual(plan, ["extension:health", "extension:hse", "package:hse"])
        self.assertFalse(any(r[0] == "WARN" and r[1] == "civil" for r in rows), rows)   # civil is not layered
        code, addons, _, rows = self.run_addons("civil", bundle_name="ibm-mas-manage.v9.2.1")
        self.assertEqual(addons["civil"][3], "?")
        self.assertTrue(any(r[0] == "WARN" and r[1] == "civil" for r in rows), rows)
        self.assertEqual(self.run_addons("health", ws="-", bundle_name="ibm-mas-manage.v9.2.1")[0], 3)
        self.assertEqual(catalog_resolve.image_build(untagged[0]), "")

    def test_health_is_layered_unselected_only_when_the_release_template_says_so(self):
        template = os.path.join(self.ws_dir, "manage-admin-dockerfile.j2")
        write(template, "{% for addOn in addOns %}{% if addOn.name == 'health' %}{% endif %}{% endfor %}\n")  # 9.0 style
        self.assertIs(catalog_resolve.load_always_health(template), False)
        code, addons, plan, rows = self.run_addons("utilities")
        self.assertEqual(plan, ["extension:utilities", "package:utilities"])
        self.assertNotIn("health", addons)
        write(template, "{% set ns = namespace(includehealth = true) -%}\n")                                # 9.1+ style
        self.assertEqual(self.run_addons("utilities")[2][0], "extension:health")

    def test_a_release_without_health_resolves_to_an_empty_plan_and_one_note(self):
        write(os.path.join(self.root, "ibm-mas-manage", "objects", "ibm-mas-manage.v9.2.2.yaml"),
              bundle("9.2.2", [extension("hse", "9.2.45")]))
        code, addons, plan, rows = self.run_addons("health", bundle_name="ibm-mas-manage.v9.2.2")
        self.assertEqual((code, addons, plan), (0, {}, []))
        self.assertIn(["PLAN", "none"], rows)
        self.assertEqual(sum(r[0] == "NOTE" for r in rows), 1)

    def test_pre_release_versions_sort_numerically(self):
        versions = ["9.2.0-pre.stable-17064", "9.2.0-pre.stable-6856", "9.2.0", "9.1.9"]
        self.assertEqual(sorted(versions, key=catalog_resolve.version_key),
                         ["9.1.9", "9.2.0-pre.stable-6856", "9.2.0-pre.stable-17064", "9.2.0"])

    def test_none_and_all(self):
        code, addons, plan, _ = self.run_addons("none")
        self.assertEqual((code, addons, plan), (0, {}, []))
        code, _, _, rows = self.run_addons("none", "hse")
        self.assertEqual(code, 1)
        self.assertTrue(any(r[0] == "ERROR" for r in rows))
        _, addons, plan, _ = self.run_addons("all")
        self.assertEqual(set(addons), set(BUILDS))
        # Selected Health is not layered up front: dependencies first, then Health leads the selected ones.
        self.assertNotIn("extension:health", plan[:1])
        self.assertEqual(plan.count("extension:health"), 1)
        self.assertEqual([p for p in plan if p.startswith("package:")][0], "package:health")

    def test_unknown_keys_fail_and_keys_of_other_releases_are_notes(self):
        code, _, _, rows = self.run_addons("hse", "vegm")
        self.assertEqual(code, 0)
        self.assertIn(["NOTE", "vegm", "IBM Maximo Vegetation Management is not part of Manage 9.2.6"], rows)
        code, _, plan, rows = self.run_addons("hse", "nosuchaddon")
        self.assertEqual((code, plan), (1, None))
        self.assertTrue(any(r[0] == "ERROR" and r[1] == "nosuchaddon" for r in rows))

    def test_a_missing_dependency_is_an_error(self):
        os.remove(os.path.join(self.root, "ibm-mas-manage", "objects", "ibm-mas-manage.v9.2.6.yaml"))
        images = [extension(k, b) for k, b in BUILDS.items() if k != "spatial"]
        write(os.path.join(self.root, "ibm-mas-manage", "objects", "ibm-mas-manage.v9.2.6.yaml"), bundle("9.2.6", images))
        code, _, _, rows = self.run_addons("civil")
        self.assertEqual(code, 1)
        self.assertTrue(any(r[0] == "ERROR" and r[1] == "spatial" for r in rows))

    def test_a_bundle_without_add_on_images_uses_the_operator_pins(self):
        code, addons, plan, _ = self.run_addons("hse", bundle_name="ibm-mas-manage.v9.2.0")
        self.assertEqual(code, 0)
        self.assertEqual(plan, ["extension:health", "extension:hse", "package:hse"])
        self.assertEqual(addons["hse"][4], f"{REG}/manage/extension-hse:9.2.0-amd64@{digest('hse')}")
        self.assertEqual(addons["hse"][5], "operator")

    def test_bundle_image_and_list(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            catalog_resolve.main(["catalog_resolve.py", "bundle-image", self.root, "ibm-mas-manage.v9.2.6", "ws"])
            catalog_resolve.main(["catalog_resolve.py", "bundle-image", self.root, "ibm-mas-manage.v9.2.0", "operator"])
            catalog_resolve.list_addons(catalog_resolve.Package(self.root, "manage"))
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], self.ws)
        self.assertEqual(lines[1], "icr.io/cpopen/ibm-mas-manage@sha256:" + "d" * 64)
        self.assertTrue(any("9.2.6" in line and "hse 9.2.45" in line for line in lines), lines)


if __name__ == "__main__":
    unittest.main()
