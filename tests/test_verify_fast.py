from __future__ import annotations

import contextlib
import hashlib
import io
import json
import pathlib
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
with mock.patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    VERIFY_FAST = runpy.run_path(str(ROOT / "scripts/verify-fast.py"))
    verify_derived = VERIFY_FAST["verify_derived"]
    validate_registry_git_pointer = VERIFY_FAST["validate_registry_git_pointer"]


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


class RegistryPointerGuardTests(unittest.TestCase):
    REGISTRY = "data/data-go-kr.registry.json"

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "data").mkdir()
        self.payload = b'[{"dataset_id":"fixture"}]\n'
        self.pointer = (
            "version https://huggingface.co/datasets/StatPan/datapan-registry/spec/v1\n"
            f"oid sha256:{hashlib.sha256(self.payload).hexdigest()}\n"
            f"size {len(self.payload)}\n"
        )

    def stage(self) -> None:
        subprocess.run(["git", "-C", str(self.root), "add", "data", "manifest.json", ".gitattributes"], check=True)

    def write_manifest(self, payload: bytes) -> None:
        (self.root / "manifest.json").write_text(
            json.dumps({"artifacts": [{
                "path": self.REGISTRY, "kind": "registry", "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }]}), encoding="utf-8",
        )

    def test_exact_pointer_matching_manifest_and_no_lfs_filter_passes(self) -> None:
        (self.root / self.REGISTRY).write_text(self.pointer, encoding="utf-8")
        (self.root / ".gitattributes").write_text("# pointer blob only\n", encoding="utf-8")
        self.write_manifest(self.payload)
        self.stage()
        result = validate_registry_git_pointer(self.root)
        self.assertEqual(result["bytes"], len(self.payload))

    def test_materialized_payload_in_index_is_rejected(self) -> None:
        large = b'[' + b' ' * 2048 + b']\n'
        (self.root / self.REGISTRY).write_bytes(large)
        (self.root / ".gitattributes").write_text("# pointer blob only\n", encoding="utf-8")
        self.write_manifest(large)
        self.stage()
        with self.assertRaisesRegex(ValueError, "pointer no larger"):
            validate_registry_git_pointer(self.root)

    def test_lfs_filter_attribute_is_rejected(self) -> None:
        (self.root / self.REGISTRY).write_text(self.pointer, encoding="utf-8")
        (self.root / ".gitattributes").write_text(f"{self.REGISTRY} filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
        self.write_manifest(self.payload)
        self.stage()
        with self.assertRaisesRegex(ValueError, "LFS filter"):
            validate_registry_git_pointer(self.root)

    def test_legacy_git_lfs_pointer_is_rejected(self) -> None:
        legacy = self.pointer.replace(
            "https://huggingface.co/datasets/StatPan/datapan-registry/spec/v1",
            "https://git-lfs.github.com/spec/v1",
        )
        (self.root / self.REGISTRY).write_text(legacy, encoding="utf-8")
        (self.root / ".gitattributes").write_text("# pointer blob only\n", encoding="utf-8")
        self.write_manifest(self.payload)
        self.stage()
        with self.assertRaisesRegex(ValueError, "legacy Git LFS pointer"):
            validate_registry_git_pointer(self.root)

    def test_pointer_manifest_mismatch_is_rejected(self) -> None:
        (self.root / self.REGISTRY).write_text(self.pointer, encoding="utf-8")
        (self.root / ".gitattributes").write_text("# pointer blob only\n", encoding="utf-8")
        self.write_manifest(b"different payload\n")
        self.stage()
        with self.assertRaisesRegex(ValueError, "release manifest"):
            validate_registry_git_pointer(self.root)
