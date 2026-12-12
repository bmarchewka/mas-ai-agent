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
        return code, addons, rows

    # ADDON row: 0 ADDON, 1 key, 2 spec, 3 build, 4 image, 5 source, 6 packageDir, 7 product, 8 dependsOn

    def test_health_alone(self):
        code, addons, rows = self.run_addons("health")
        self.assertEqual(code, 0)
        self.assertEqual(list(addons), ["health"])
        self.assertEqual(addons["health"][3:], ["9.2.34", extension("health", "9.2.34"), "catalog", "assethealth",
                                                "IBM Maximo Health", "-"])

    def test_only_the_selected_add_ons_no_health_and_no_dependencies(self):
        # The operator's admin build would also layer Health and acm, hse, ...;
        # each add-on is extracted on its own, so only aviation itself is listed.
        code, addons, _ = self.run_addons("aviation")
        self.assertEqual((code, list(addons)), (0, ["aviation"]))
        self.assertEqual(addons["aviation"][6], "mama")

    def test_dependencies_are_reported_from_the_matrix_row_of_the_pinned_build(self):
        _, addons, _ = self.run_addons("aviation", "civil", "utilities")
        self.assertEqual(addons["aviation"][8], "acm, serviceprovider, hse, transportation")
        self.assertEqual(addons["civil"][8], "hse, spatial")
        self.assertEqual(addons["utilities"][8], "-")          # no matrix rows: depends on nothing

    def test_selection_keeps_the_listed_order_without_duplicates(self):
        _, addons, rows = self.run_addons("hse", "civil", "hse", "HSE")
        self.assertEqual([r[1] for r in rows if r[0] == "ADDON"], ["hse", "civil"])
        self.assertEqual(addons["hse"][2], "hse")

    def test_every_add_on_row_has_nine_non_empty_fields(self):
        # The shell reads the rows with IFS=$'\t', which collapses empty fields.
        _, _, rows = self.run_addons("aviation", "civil", "health", "utilities")
        addon_rows = [r for r in rows if r[0] == "ADDON"]
        self.assertEqual(len(addon_rows), 4)
        for row in addon_rows:
            self.assertEqual(len(row), 9, row)
            self.assertTrue(all(row), row)
        self.assertEqual({r[1]: r[7] for r in addon_rows}["civil"], "IBM Maximo Civil Infrastructure")

    def test_health_alone_needs_no_operator_files_when_the_bundle_lists_the_images(self):
        code, addons, _ = self.run_addons("health", ws="-")
        self.assertEqual((code, addons["health"][5], addons["health"][8]), (0, "catalog", "-"))
        self.assertEqual(self.run_addons("hse", ws="-")[0], 3)                       # needs the matrix
        self.assertEqual(self.run_addons("health", "hse", ws="-")[0], 3)
        self.assertEqual(self.run_addons("all", ws="-")[0], 3)
        self.assertEqual(self.run_addons("health", ws="-", bundle_name="ibm-mas-manage.v9.2.0")[0], 3)  # needs the pins

    def test_a_build_without_a_matrix_row_has_unknown_dependencies_with_a_warning(self):
        write(os.path.join(self.ws_dir, "addonverdependency.yaml"), MATRIX.replace("9.2.70", "9.2.69"))
        code, addons, rows = self.run_addons("civil", "aviation")
        self.assertEqual(code, 0)
        self.assertEqual(addons["civil"][8], "?")
        self.assertTrue(any(r[0] == "WARN" and r[1] == "civil" for r in rows), rows)
        self.assertFalse(any(r[0] == "WARN" and r[1] == "aviation" for r in rows), rows)

    def test_a_release_without_a_matrix_has_no_dependencies(self):
        os.remove(os.path.join(self.ws_dir, "addonverdependency.yaml"))
        code, addons, rows = self.run_addons("civil")
        self.assertEqual((code, addons["civil"][8]), (0, "-"))
        self.assertFalse(any(r[0] == "WARN" for r in rows), rows)

    def test_untagged_bundle_images_take_their_build_from_the_operator_pins(self):
        # 9.1.3 / 9.1.4 style: extension images listed by digest only.
        untagged = [f"{REG}/manage/extension-{k}@{digest(k)}" for k in ("health", "hse")]
        untagged.append(f"{REG}/manage/extension-civil@sha256:" + "9" * 64)    # the operator pins no such digest
        write(os.path.join(self.root, "ibm-mas-manage", "objects", "ibm-mas-manage.v9.2.1.yaml"), bundle("9.2.1", untagged))
        code, addons, rows = self.run_addons("hse", bundle_name="ibm-mas-manage.v9.2.1")
        self.assertEqual(code, 0)
        self.assertEqual(addons["hse"][3:6], ["9.2.0", f"{REG}/manage/extension-hse:9.2.0-amd64@{digest('hse')}", "catalog"])
        self.assertFalse(any(r[0] == "WARN" for r in rows), rows)              # civil is not selected
        code, addons, rows = self.run_addons("civil", bundle_name="ibm-mas-manage.v9.2.1")
        self.assertEqual((addons["civil"][3], addons["civil"][8]), ("?", "?"))
        self.assertTrue(any(r[0] == "WARN" and r[1] == "civil" for r in rows), rows)
        self.assertEqual(self.run_addons("health", ws="-", bundle_name="ibm-mas-manage.v9.2.1")[0], 3)
        self.assertEqual(catalog_resolve.image_build(untagged[0]), "")

    def test_a_release_without_the_add_on_is_one_note(self):
        write(os.path.join(self.root, "ibm-mas-manage", "objects", "ibm-mas-manage.v9.2.2.yaml"),
              bundle("9.2.2", [extension("hse", "9.2.45")]))
        code, addons, rows = self.run_addons("health", bundle_name="ibm-mas-manage.v9.2.2")
        self.assertEqual((code, addons), (0, {}))
        self.assertEqual(rows, [["NOTE", "health", "IBM Maximo Health is not part of Manage 9.2.2"]])

    def test_pre_release_versions_sort_numerically(self):
        versions = ["9.2.0-pre.stable-17064", "9.2.0-pre.stable-6856", "9.2.0", "9.1.9"]
        self.assertEqual(sorted(versions, key=catalog_resolve.version_key),
                         ["9.1.9", "9.2.0-pre.stable-6856", "9.2.0-pre.stable-17064", "9.2.0"])

    def test_all_and_none(self):
        code, addons, _ = self.run_addons("all")
        self.assertEqual((code, set(addons)), (0, set(BUILDS)))
        self.assertTrue(all(r[2] == "all" for r in addons.values()))
        # A key selected by `all` and by itself names both (step 2 merges their version specs).
        _, addons, _ = self.run_addons("all", "health")
        self.assertEqual(addons["health"][2], "all+health")
        code, _, rows = self.run_addons("none")
        self.assertEqual(code, 1)
        self.assertTrue(any(r[0] == "ERROR" and r[1] == "none" for r in rows))

    def test_spatialesri_selects_the_spatial_image(self):
        _, addons, _ = self.run_addons("spatialesri")
        self.assertEqual(list(addons), ["spatial"])
        self.assertEqual(addons["spatial"][2:4], ["spatialesri", "9.2.45"])
        _, addons, rows = self.run_addons("spatial", "spatialesri")
        self.assertEqual([r[1] for r in rows if r[0] == "ADDON"], ["spatial"])
        self.assertEqual(addons["spatial"][2], "spatial+spatialesri")

    def test_unknown_keys_fail_and_keys_of_other_releases_are_notes(self):
        code, _, rows = self.run_addons("hse", "vegm")
        self.assertEqual(code, 0)
        self.assertIn(["NOTE", "vegm", "IBM Maximo Vegetation Management is not part of Manage 9.2.6"], rows)
        code, addons, rows = self.run_addons("hse", "nosuchaddon")
        self.assertEqual(code, 1)
        self.assertIn("hse", addons)
        self.assertTrue(any(r[0] == "ERROR" and r[1] == "nosuchaddon" for r in rows))

    def test_a_bundle_without_add_on_images_uses_the_operator_pins(self):
        code, addons, _ = self.run_addons("hse", bundle_name="ibm-mas-manage.v9.2.0")
        self.assertEqual(code, 0)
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
