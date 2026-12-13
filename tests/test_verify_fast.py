from __future__ import annotations

import contextlib
import io
import pathlib
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
with mock.patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    verify_derived = runpy.run_path(str(ROOT / "scripts/verify-fast.py"))["verify_derived"]


class VerifyFastTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.stale = self.root / "rollup.json"
        self.stale.write_bytes(b"stale\n")
        subprocess.run(["git", "-C", str(self.root), "add", "rollup.json"], check=True)

    @staticmethod
    def regenerate(tree, env):
        assert env["GIT_WORK_TREE"] == str(tree)
        (tree / "rollup.json").write_bytes(b"fresh\n")
        (tree / "rollup.md").write_bytes(b"fresh\n")
        return True

    def test_check_names_byte_drift_and_new_output_without_touching_checkout(self) -> None:
        output = io.StringIO()
        with mock.patch.dict(verify_derived.__globals__, {"generate_once": self.regenerate}), contextlib.redirect_stderr(output):
            self.assertEqual(verify_derived(self.root, write=False), 1)
        self.assertIn("rollup.json", output.getvalue())
        self.assertIn("rollup.md", output.getvalue())
        self.assertIn("make regen", output.getvalue())
        self.assertEqual(self.stale.read_bytes(), b"stale\n")
        self.assertFalse((self.root / "rollup.md").exists())

    def test_write_publishes_fixed_point_and_is_idempotent(self) -> None:
        with mock.patch.dict(verify_derived.__globals__, {"generate_once": self.regenerate}):
            self.assertEqual(verify_derived(self.root, write=True), 0)
            subprocess.run(["git", "-C", str(self.root), "add", "rollup.md"], check=True)
            before = {name: (self.root / name).read_bytes() for name in ("rollup.json", "rollup.md")}
            self.assertEqual(verify_derived(self.root, write=True), 0)
            self.assertEqual(before, {name: (self.root / name).read_bytes() for name in before})
            self.assertEqual(verify_derived(self.root, write=False), 0)
        self.assertEqual(before, {"rollup.json": b"fresh\n", "rollup.md": b"fresh\n"})

    def test_unconverged_write_leaves_checkout_untouched(self) -> None:
        def append(tree, env):
            with (tree / "rollup.json").open("ab") as output:
                output.write(b"unstable\n")
            return True

        with mock.patch.dict(verify_derived.__globals__, {"generate_once": append, "MAX_PASSES": 2}):
            with self.assertRaisesRegex(ValueError, "did not converge"):
                verify_derived(self.root, write=True)
        self.assertEqual(self.stale.read_bytes(), b"stale\n")

    def test_failed_generator_removes_the_owned_regeneration_tree(self) -> None:
        scope = verify_derived.__globals__
        inventory = sys.modules["release_generator_inventory"]
        # Real, tiny child: record its cwd outside the scratch tree, then fail.
        witness = self.root / "scratch-path"
        command = inventory.Command((
            sys.executable, "-c", "from pathlib import Path; import sys; "
            "Path(sys.argv[1]).write_text(str(Path.cwd())); sys.exit(37)", str(witness),
        ))
        with mock.patch.dict(scope, {"FAST_WRITE_BATCHES": ((command,),)}):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                verify_derived(self.root, write=False)
        self.assertEqual(caught.exception.returncode, 37)
        scratch = pathlib.Path(witness.read_text()).parent
        self.assertTrue(scratch.name.startswith("registry-regen-"))
        self.assertFalse(scratch.exists())
        self.assertEqual(self.stale.read_bytes(), b"stale\n")

    def test_identical_untracked_output_fails_until_staged(self) -> None:
        self.stale.write_bytes(b"fresh\n")
        markdown = self.root / "rollup.md"
        markdown.write_bytes(b"fresh\n")
        output = io.StringIO()
        with mock.patch.dict(verify_derived.__globals__, {"generate_once": self.regenerate}):
            with contextlib.redirect_stderr(output):
                self.assertEqual(verify_derived(self.root, write=False), 1)
            self.assertIn("rollup.md", output.getvalue())
            self.assertIn("make regen", output.getvalue())
            subprocess.run(["git", "-C", str(self.root), "add", "rollup.md"], check=True)
            self.assertEqual(verify_derived(self.root, write=False), 0)
