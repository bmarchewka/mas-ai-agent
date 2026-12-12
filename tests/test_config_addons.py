"""Tests for operator_addons in scripts/config-lib.sh: the forms of
catalog.operators.<tag>.addons, with both config parsers (yq when installed,
and the python3 fallback).

Run: python3 -m unittest discover -s tests
"""
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")

CONFIG = """catalog:
  operators:
    map:
      manage: [9.2.6]
      addons:
        health: [latest, 9.2.6]
        ServiceProvider: [latest]
        hse:
    list:
      manage: [9.1.15, 9.1.x]
      addons: [health, ICD]
    absent:
      manage: [latest]
    nothing:
      addons: none
    mixed:
      addons: [none, health]
    nonekey:
      addons:
        none: [latest]
    emptymap:
      manage: [9.2.6]
      addons: {}
    flowmap:
      manage: [9.2.6]
      addons: {health: [9.2.6, latest], "hse": [latest], civil: }
    block:
      manage:
        - 9.2.x
      addons:
        civil:
          - 9.2.6
          - 9.1.x
"""

EXPECTED = {
    "map": ["health\tlatest", "health\t9.2.6", "serviceprovider\tlatest", "hse\t9.2.6"],
    "list": ["health\t9.1.15", "health\t9.1.x", "icd\t9.1.15", "icd\t9.1.x"],
    "absent": ["health\tlatest"],
    "nothing": [],
    "block": ["civil\t9.2.6", "civil\t9.1.x"],
    "emptymap": ["health\t9.2.6"],
    "flowmap": ["health\t9.2.6", "health\tlatest", "hse\tlatest", "civil\t9.2.6"],
}


class OperatorAddonsTest(unittest.TestCase):
    def setUp(self):
        # A repo tree of its own: config_init writes tmp/config.effective.* next to the scripts.
        self.dir = tempfile.mkdtemp(prefix="mas-config-")
        self.addCleanup(shutil.rmtree, self.dir)
        os.makedirs(os.path.join(self.dir, "scripts"))
        for name in ("config-lib.sh", "config_yaml.py"):
            shutil.copy(os.path.join(SCRIPTS, name), os.path.join(self.dir, "scripts", name))
        with open(os.path.join(self.dir, "config.defaults.yaml"), "w", encoding="utf-8") as fh:
            fh.write("container:\n  engine: docker\n")
        self.lib = os.path.join(self.dir, "scripts", "config-lib.sh")
        self.config = os.path.join(self.dir, "config.local.yaml")
        with open(self.config, "w", encoding="utf-8") as fh:
            fh.write(CONFIG)

    def run_tag(self, tag, parser):
        force_python = "_cfg_has_yq() { return 1; }; " if parser == "python3" else ""
        script = (f'source "{self.lib}"; {force_python}MAS_CONFIG="{self.config}" config_init || exit 9; '
                  f'operator_addons "$CONFIG" "{tag}"')
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        return proc.returncode, [line for line in proc.stdout.splitlines() if line], proc.stderr

    def check(self, parser):
        for tag, expected in EXPECTED.items():
            with self.subTest(parser=parser, tag=tag):
                code, lines, err = self.run_tag(tag, parser)
                self.assertEqual((code, lines), (0, expected), err)
        for tag in ("mixed", "nonekey"):
            with self.subTest(parser=parser, tag=tag):
                code, lines, err = self.run_tag(tag, parser)
                self.assertEqual((code, lines), (1, []))
                self.assertIn("none", err)

    @unittest.skipUnless(shutil.which("python3"), "python3 not installed")
    def test_python_parser(self):
        self.check("python3")

    @unittest.skipUnless(shutil.which("yq") and "mikefarah" in subprocess.run(
        ["yq", "--version"], capture_output=True, text=True).stdout if shutil.which("yq") else False,
        "mikefarah yq not installed")
    def test_yq_parser(self):
        self.check("yq")


if __name__ == "__main__":
    unittest.main()
