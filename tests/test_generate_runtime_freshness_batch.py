from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy


SCRIPT = pathlib.Path(__file__).parents[1] / "scripts" / "generate-runtime-freshness-batch.py"
SPEC = importlib.util.spec_from_file_location("generate_runtime_freshness_batch", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

import runtime_freshness_offline_selector as OFFLINE


def queue(count: int) -> dict:
    return {"queue": [{"source_id": "data_go_kr", "identity_key": f"data_go_kr:d:{i}", "dataset_id": "d", "operation": f"o{i}", "operation_seq": str(i), "classification": "never_evidenced", "priority": 2} for i in range(count)]}


class RuntimeFreshnessBatchTest(unittest.TestCase):
    def test_selection_rotates_by_seed_and_shard(self) -> None:
        first, meta = MODULE.select(queue(20), rotation_seed=0, shard_index=1, shard_count=2, batch_size=3)
        second, _ = MODULE.select(queue(20), rotation_seed=1, shard_index=1, shard_count=2, batch_size=3)
        self.assertEqual(meta["offset"], 3)
        self.assertEqual([row["operation_seq"] for row in first], ["3", "4", "5"])
        self.assertEqual([row["operation_seq"] for row in second], ["9", "10", "11"])

    def test_selection_wraps_without_duplicates(self) -> None:
        selected, meta = MODULE.select(queue(7), rotation_seed=1, shard_index=1, shard_count=2, batch_size=4)
        self.assertTrue(meta["wrapped"])
        self.assertEqual([row["operation_seq"] for row in selected], ["5", "6", "0", "1"])
        self.assertEqual(len({row["identity_key"] for row in selected}), 4)

    def test_selection_skips_operations_without_a_complete_current_contract(self) -> None:
        value = queue(4)
        value["queue"][0]["classification"] = "unsupported_current_binding"
        selected, meta = MODULE.select(value, rotation_seed=0, shard_index=0, shard_count=1, batch_size=2)
        self.assertEqual(meta["eligible_operations"], 3)
        self.assertEqual([row["operation_seq"] for row in selected], ["1", "2"])

    def test_materialized_registry_exactly_matches_selection(self) -> None:
        selected = queue(2)["queue"]
        registry = [{"id": "d", "operations": [{"name": "o0", "source": {"raw": {"operation_seq": "0"}}}, {"name": "o1", "source": {"raw": {"operation_seq": "1"}}}, {"name": "other", "source": {"raw": {"operation_seq": "2"}}}]}]
        result = MODULE.materialize(registry, selected)
        self.assertEqual([row["name"] for row in result[0]["operations"]], ["o0", "o1"])


class DatasetFirstOfflineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.queue = {"generated_at": "2026-12-13T00:00:00Z", "queue": []}
        self.registry = []
        self.manifest = {"operations": []}
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.paths = [pathlib.Path(self.folder.name) / name for name in ("queue", "registry", "manifest")]

    def add(self, dataset_id, sequence, *, params=("serviceKey", "pageNo"), status=None, **overrides):
        dataset = next((spec for spec in self.registry if spec["id"] == dataset_id), None)
        if dataset is None:
            raw = {"api_type": "REST", "is_confirmed_for_dev_nm": "자동승인", "is_confirmed_for_prod_nm": "자동승인"}
            dataset = {"id": dataset_id, "source": {"raw": raw}, "operations": []}
            self.registry.append(dataset)
        operation = {
            "name": f"operation-{sequence}", "endpoint": f"https://apis.data.go.kr/test/{sequence}",
            "source": {"system": "data.go.kr", "raw": {"operation_seq": sequence}},
            "request_params": [{"name": name} for name in params], "response_params": [],
            **overrides,
        }
        dataset["operations"].append(operation)
        row = {
            "source_id": "data_go_kr", "identity_key": f"data_go_kr:{dataset_id}:{sequence}",
            "dataset_id": dataset_id, "operation": operation["name"], "operation_seq": sequence,
            "classification": "never_evidenced", "priority": 2, "last_status": status,
        }
        self.queue["queue"].append(row)
        generator = OFFLINE._manifest_generator()
        generator.REGISTRY = self.paths[1]
        generator.REGISTRY.write_bytes(b"[]")
        # Use the producer for the happy-path fixture; leave explicit corruptions
        # to the individual tests.
        entry = generator.build([{**dataset, "operations": [{
            **operation, "request_params": operation.get("request_params") or [],
        }]}])["operations"][0]
        self.manifest["operations"].append(entry)
        return row, operation, entry

    def write_inputs(self, *, wrong_hash=False):
        self.paths[0].write_text(json.dumps(self.queue), encoding="utf-8")
        self.paths[1].write_text(json.dumps(self.registry), encoding="utf-8")
        self.manifest["source_snapshot"] = {"sha256": "wrong" if wrong_hash else MODULE.file_sha256(self.paths[1])}
        self.paths[2].write_text(json.dumps(self.manifest), encoding="utf-8")

    def ring(self, *, wrong_hash=False):
        self.write_inputs(wrong_hash=wrong_hash)
        return OFFLINE.dataset_first_ring_offline(*self.paths)

    @staticmethod
    def slice(ring, seed, shard, count=2, size=2):
        return OFFLINE.select_dataset_first_offline(ring, rotation_seed=seed, shard_index=shard, shard_count=count, batch_size=size)

    def test_executable_generator_stays_byte_identical_to_pinned_producer(self):
        # Producer revision is re-proved from trusted checkout bytes by #994.
        self.assertEqual(
            hashlib.sha256(SCRIPT.read_bytes()).hexdigest(),
            "a63350c6ae81edd0d92f954ec048e0b4f5dbee87caae63fd9e0b54129ac0e723",
        )
        self.assertNotIn("select_dataset_first_offline", vars(MODULE))

    def test_dataset_first_and_skip_fallback_rotate_deterministically(self):
        self.add("a", "1", status="skipped")
        self.add("a", "2")
        self.add("b", "3", status="skipped")
        self.add("c", "4")
        self.add("c", "5")
        ring = self.ring()
        self.assertEqual([row["operation_seq"] for row in ring], ["2", "4", "3", "5", "1"])
        self.queue["queue"].reverse()
        self.registry.reverse()
        self.manifest["operations"].reverse()
        reversed_ring = self.ring()
        self.assertEqual([r["identity_key"] for r in ring], [r["identity_key"] for r in reversed_ring])
        for seed in range(5):
            left, right = (self.slice(ring, seed, shard) for shard in range(2))
            self.assertEqual(len({r["identity_key"] for r in left + right}), 4)
        picked = {r["identity_key"] for seed in range(2) for shard in range(2) for r in self.slice(ring, seed, shard)}
        self.assertEqual(picked, {r["identity_key"] for r in ring})
        with self.assertRaisesRegex(ValueError, "do not fit"):
            self.slice(ring, 0, 0, size=3)

    def test_only_known_transport_or_already_populated_parameters(self):
        self.add("a", "1", params=("serviceKey", "year"))  # Existing CLI guesses a year; do not rely on it.
        self.add("a", "2", params=("serviceKey", "year"), default_params={"year": "2020"})
        self.add("a", "3", params=("serviceKey", "year"), default_params={"year": " "})
        self.add("a", "4", request_params=None)
        self.add("a", "5", default_params={"serviceKey": "not-allowed"})
        self.add("a", "6", default_params={"unlisted": "anything"})
        self.add("a", "7", endpoint="https://external.example.test/7")
        self.add("a", "8", http_method="POST")
        row, _, _ = self.add("a", "9")
        row["classification"] = "unsupported_current_binding"
        _, _, entry = self.add("a", "10")
        entry["transport"]["endpoint"] += "/different"
        self.add("b", "11")
        self.registry[-1]["source"]["raw"]["is_confirmed_for_prod_nm"] = "심의승인"
        self.registry[-1]["operations"][0]["source"]["raw"]["is_confirmed_for_prod_nm"] = "자동승인"
        self.add("c", "12")
        self.registry[-1]["smoke"] = {"params": {"pageNo": "2"}}
        self.add("d", "13")
        self.registry[-1]["source"]["raw"].pop("is_confirmed_for_prod_nm")
        _, op, _ = self.add("a", "14", params=("customCredential",), default_params={"customCredential": "not-allowed"})
        op["request_params"][0]["auth"] = True
        before = deepcopy((self.registry, self.queue))
        self.assertEqual([r["operation_seq"] for r in self.ring()], ["2"])
        self.assertEqual((self.registry, self.queue), before)

    def test_rejects_credential_defaults_manifest_drift_bad_id_and_invalid_escape(self):
        self.add("a", "1")
        _, _, authorization = self.add("a", "2", params=("Authorization",), default_params={"Authorization": "not-allowed"})
        self.assertEqual(authorization["requirements"]["auth_parameter_names"], ["Authorization"])
        _, _, page = self.add("a", "3")
        page["requirements"]["all_request_parameters"][1]["location"] = "path"
        _, _, blank = self.add("a", "4")
        blank["operation_id"] = ""
        self.add("a", "5", endpoint="https://apis.data.go.kr/test/%ZZ")
        _, _, wrong = self.add("a", "6")
        wrong["operation_id"] = "0" * 64
        _, _, alias = self.add("a", "7", params=("pageNo",), default_params={"pageNo": "1"})
        alias["requirements"]["auth_parameter_names"] = ["pageNo"]
        self.add("a", "8", endpoint="https://apis.data.go.kr/test/%41")
        self.assertEqual([r["operation_seq"] for r in self.ring()], ["1", "8"])

    def test_offline_cli_eight_shards_reconcile_against_existing_consolidator(self):
        for dataset in range(801):
            self.add(str(dataset), "1")
        self.write_inputs()
        root = pathlib.Path(self.folder.name)
        cli = SCRIPT.with_name("generate-runtime-freshness-offline-batch.py")
        results = []
        identities = set()
        queue_sha256, registry_sha256, manifest_sha256 = (hashlib.sha256(path.read_bytes()).hexdigest() for path in self.paths)
        ring = OFFLINE.dataset_first_ring_offline(*self.paths)
        cohort_sha256 = hashlib.sha256(
            json.dumps([row["identity_key"] for row in ring], ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
        for index in range(8):
            output = root / f"shard-{index}"
            args = [
                "--queue", self.paths[0], "--registry", self.paths[1], "--operation-manifest", self.paths[2],
                "--rotation-seed", "1", "--shard-index", str(index), "--shard-count", "8", "--batch-size", "100",
                "--output-dir", output,
            ]
            subprocess.run([sys.executable, cli, "generate", *args], check=True, capture_output=True)
            subprocess.run([sys.executable, cli, "check", *args], check=True, capture_output=True)
            plan_path = output / "batch-plan.json"
            registry_path = output / "registry.json"
            receipt_path = output / "selector-receipt.json"
            plan, selected_registry, receipt = [MODULE.load(path) for path in (plan_path, registry_path, receipt_path)]
            expected_ids = [row["identity_key"] for row in self.slice(ring, 1, index, count=8, size=100)]
            self.assertEqual([row["identity_key"] for row in plan["operations"]], expected_ids)
            self.assertEqual(plan["registry_snapshot"], {"source_sha256": registry_sha256, "operation_manifest_sha256": manifest_sha256})
            self.assertTrue(identities.isdisjoint(expected_ids))
            self.assertEqual(set(expected_ids), {
                MODULE.operation_identity(dataset["id"], operation)
                for dataset in selected_registry for operation in dataset["operations"]
            })
            self.assertEqual(sum(len(dataset["operations"]) for dataset in selected_registry), 100)
            self.assertFalse(any("default_params" in op for dataset in selected_registry for op in dataset["operations"]))
            self.assertEqual(receipt["selector"], "dataset-first-callable.v1")
            self.assertFalse(receipt["execution_authorized"])
            self.assertEqual(receipt["selection"], plan["selection"])
            self.assertEqual(receipt["cohort_sha256"], cohort_sha256)
            self.assertEqual(receipt["inputs"], {"queue_sha256": queue_sha256, "registry_sha256": registry_sha256, "operation_manifest_sha256": manifest_sha256})
            self.assertEqual(receipt["outputs"], {"batch_plan_sha256": MODULE.file_sha256(plan_path), "batch_registry_sha256": MODULE.file_sha256(registry_path)})
            identities.update(expected_ids)
            shard_results = [{"dataset_id": row["dataset_id"], "operation": row["operation"], "status": "skipped"} for row in plan["operations"]]
            results.extend(shard_results)
            (output / "verification.json").write_text(json.dumps({"results": shard_results}), encoding="utf-8")
            (output / "exit-code.txt").write_text("0\n", encoding="utf-8")
            if index == 0:
                for artifact in (receipt_path, registry_path, plan_path):
                    original = artifact.read_bytes()
                    artifact.write_bytes(original + b" ")
                    failure = subprocess.run([sys.executable, cli, "check", *args], capture_output=True, text=True)
                    self.assertNotEqual(failure.returncode, 0)
                    self.assertIn(artifact.name, failure.stderr)
                    artifact.write_bytes(original)
                original = receipt_path.read_bytes()
                receipt_path.unlink()
                failure = subprocess.run([sys.executable, cli, "check", *args], capture_output=True, text=True)
                self.assertNotEqual(failure.returncode, 0)
                self.assertIn("selector-receipt.json", failure.stderr)
                receipt_path.write_bytes(original)
        self.assertEqual(len(identities), 800)
        combined, sanitized, receipt = (root / name for name in ("combined.json", "sanitized.json", "fixture-run-receipt.json"))
        combined.write_text(json.dumps({"results": results}), encoding="utf-8")
        subprocess.run([
            sys.executable, SCRIPT.with_name("consolidate-runtime-freshness-run.py"),
            "--root", root, "--combined", combined, "--sanitized-output", sanitized,
            "--run-id", "synthetic-offline", "--output", receipt,
        ], check=True, capture_output=True)
        run = MODULE.load(receipt)
        self.assertTrue(run["identity_equality"]["equal"])
        self.assertEqual(run["summary"]["reported_results"], 800)
        self.assertEqual(run["summary"]["verified"], 0)
        self.assertEqual({row["identity_key"] for row in MODULE.load(sanitized)["results"]}, identities)

    def test_exact_binding_preserved_and_changed_snapshot_rejected(self):
        self.add("a", "1")
        row, = self.ring()
        binding = row["contract_binding"]
        self.assertEqual(binding["source_snapshot_sha256"], hashlib.sha256(self.paths[1].read_bytes()).hexdigest())
        self.assertEqual(binding["operation_manifest_sha256"], hashlib.sha256(self.paths[2].read_bytes()).hexdigest())
        self.assertEqual(binding["identity_key"], row["identity_key"])
        value = MODULE.load(self.paths[0]); value["generated_at"] = "2026-12-13T00:00:00Z"
        self.paths[0].write_text(json.dumps(value), encoding="utf-8")
        _, legacy = MODULE.build(self.paths[0], self.paths[1], rotation_seed=0, shard_index=0, shard_count=1, batch_size=1, operation_manifest_path=self.paths[2])
        self.assertEqual(binding, legacy["operations"][0]["contract_binding"])
        with self.assertRaisesRegex(ValueError, "exact registry snapshot"):
            self.ring(wrong_hash=True)

    def test_rejects_mismatched_and_ambiguous_identities(self):
        row, operation, entry = self.add("a", "1")
        self.manifest["operations"].append(deepcopy(entry))
        self.assertEqual(self.ring(), [])
        self.manifest["operations"].pop()
        row["operation"] = "wrong name"
        with self.assertRaisesRegex(ValueError, "canonical registry metadata"):
            self.ring()
        row["operation"] = operation["name"]
        self.registry[0]["operations"].append(deepcopy(operation))
        with self.assertRaisesRegex(ValueError, "ambiguous canonical registry identity"):
            self.ring()
        self.queue["queue"].append(deepcopy(row))
        with self.assertRaisesRegex(ValueError, "non-empty and unique"):
            self.ring()


if __name__ == "__main__":
    unittest.main()
