"""Standalone offline gate; set DATAPAN_RECEIPT_COMPAT_BIN to a trusted CLI build.

For v0.1.44, build cmd/datapan from a separate git archive of verified
commit a0577afc1f863ef4a90b05618782a4f5440c1c98. The same gate can be
run with a later candidate binary without changing a workflow or pin.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import jsonschema


ROOT = Path(__file__).resolve().parents[1]
RUN_ID = "10000000001"
REPO = "StatPan/datapan-registry"
REVISION = "a22ff041959deeee4a72353d0118e3394a7552f7"
RUN_URL = f"https://github.com/{REPO}/actions/runs/{RUN_ID}"
TIME = "2026-12-13T00:00:00Z"
CLI_BIN = os.environ.get("DATAPAN_RECEIPT_COMPAT_BIN")


def load(path: Path) -> dict:
    return json.loads(path.read_bytes())


def write(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(CLI_BIN, "set DATAPAN_RECEIPT_COMPAT_BIN to run the standalone CLI compatibility gate")
class CLIReceiptCompatibilityTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="cli-receipt-compat-"))
        self.scratch = Path(tmp)
        home = self.scratch / "home"
        home.mkdir()
        for directory in ("schemas", "policy"):
            (self.scratch / directory).symlink_to(ROOT / directory, target_is_directory=True)
        # Run outside the checkout so the CLI cannot load its .env file.
        # The explicit approval-required fixtures skip before credential lookup.
        self.cli_env = {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home),
            "TMPDIR": str(self.scratch),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
        }
        self.cli = Path(CLI_BIN).resolve(strict=True)
        self.source = self.scratch / "source.json"
        self.queue = self.scratch / "queue.json"
        self.manifest = self.scratch / "operation-manifest.json"
        self.combined = self.scratch / "combined.json"
        self.report = self.scratch / "sanitized.json"
        self.receipt = self.scratch / "run-receipt.json"
        self.fixture_sources()

    def command(self, *args: object, error: str | None = None) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [str(arg) for arg in args], cwd=self.scratch, env=self.cli_env, text=True,
            capture_output=True, timeout=30,
        )
        if error is None:
            self.assertEqual(result.returncode, 0, f"{args}: {result.stdout}\n{result.stderr}")
        else:
            self.assertEqual(result.returncode, 1, result)
            self.assertIn(error, result.stderr)
        return result

    def script(self, name: str, *args: object, error: str | None = None) -> subprocess.CompletedProcess[str]:
        return self.command(sys.executable, ROOT / "scripts" / name, *args, error=error)

    def fixture_sources(self) -> None:
        datasets, members, queue = [], [], []
        for index in range(2):
            dataset, operation, seq = str(90000000 + index), f"fixture-{index}", str(index + 1)
            endpoint = f"https://apis.data.go.kr/offline/{operation}"
            datasets.append({"id": dataset, "title": operation, "provider": "data.go.kr", "priority": "P2",
                             "operations": [{"name": operation, "endpoint": endpoint, "request_params": [],
                                             "response_params": [], "source": {"system": "data.go.kr", "raw": {
                                                 "operation_seq": seq, "is_confirmed_for_dev_nm": "승인대기",
                                             }}}]})
            members.append({"operation_id": f"offline-{seq}", "protocol": "REST",
                            "transport": {"method": "GET", "endpoint": endpoint},
                            "requirements": {"all_request_parameters": []},
                            "provenance": {"dataset_id": dataset, "upstream_operation_key": seq,
                                           "operation_name": operation, "provider": "data.go.kr",
                                           "source_system": "data.go.kr"}})
            queue.append({"source_id": "data_go_kr", "identity_key": f"data_go_kr:{dataset}:{seq}",
                          "dataset_id": dataset, "operation": operation, "operation_seq": seq,
                          "classification": "never_evidenced", "priority": 2})
        write(self.source, datasets)
        write(self.queue, {"generated_at": TIME, "queue": queue})
        write(self.manifest, {"source_snapshot": {"sha256": sha256(self.source)}, "operations": members})

    def batch(self, shard: int, *, error: str | None = None) -> Path:
        directory = self.scratch / f"shard-{shard}"
        self.script("generate-runtime-freshness-batch.py", "--queue", self.queue, "--registry", self.source,
                    "--operation-manifest", self.manifest, "--rotation-seed", 0, "--shard-index", shard,
                    "--shard-count", 2, "--batch-size", 1, "--output-registry", directory / "registry.json",
                    "--output-plan", directory / "batch-plan.json", error=error)
        return directory

    def verify_and_merge(self) -> list[Path]:
        shards = [self.batch(index) for index in range(2)]
        inputs = []
        for shard in shards:
            verification = shard / "verification.json"
            cli_run = self.command(self.cli, "catalog", "verify", "--registry", shard / "registry.json",
                                   "--limit", 1, "--timeout", "1s", "--output", verification, "--json")
            (shard / "exit-code.txt").write_text(f"{cli_run.returncode}\n", encoding="utf-8")
            [row] = load(verification)["results"]
            self.assertEqual((row["status"], row["reason"]), ("skipped", "approval_required"))
            inputs.extend(("--input", verification))
        self.command(self.cli, "catalog", "verify", "merge", *inputs, "--output", self.combined, "--json")
        return shards

    def consolidate(self, *, run_id: str = RUN_ID, error: str | None = None) -> None:
        self.script("consolidate-runtime-freshness-run.py", "--root", self.scratch, "--combined", self.combined,
                    "--sanitized-output", self.report, "--expected-shards", 2, "--run-id", run_id,
                    "--output", self.receipt, error=error)

    def test_real_cli_reports_are_consolidated_and_admitted(self) -> None:
        shards = self.verify_and_merge()
        self.consolidate()
        receipt = load(self.receipt)
        self.assertEqual(receipt["summary"], {"expected_shards": 2, "shards": 2, "planned_operations": 2,
                                             "reported_results": 2, "verified": 0, "failed": 0,
                                             "skipped": 2, "unknown": 0})
        rows = load(self.report)["results"]
        self.assertEqual(len(rows), len(shards))
        for shard, row, shard_receipt in zip(shards, rows, receipt["shards"], strict=True):
            plan = shard / "batch-plan.json"
            [member] = load(plan)["operations"]
            self.assertEqual(row["identity_key"], member["identity_key"])
            self.assertEqual(row["contract_binding"], {
                **member["contract_binding"], "schema_version": "datapan.runtime-evidence-contract-binding.v1",
                "plan_sha256": sha256(plan), "run_id": RUN_ID,
            })
            self.assertEqual(row["contract_binding"]["source_snapshot_sha256"], sha256(self.source))
            self.assertEqual(shard_receipt["batch_plan"]["sha256"], sha256(plan))
            self.assertEqual(shard_receipt["verification"]["sha256"], sha256(shard / "verification.json"))

        # Re-merge the *bound* rows with the real CLI as in import. Inspect the
        # raw CLI output: the importer restores exact rows, masking #208 otherwise.
        current = self.scratch / "current.json"
        summary = self.scratch / "summary.json"
        bound_merge = self.scratch / "bound-merge.json"
        zero = dict.fromkeys(("total", "verified", "failed", "skipped", "unknown"), 0)
        write(current, {"generated_at": TIME, "provider": "data.go.kr", "limit": 0, "truncated": False,
                        "filtered_count": 0, "summary": zero, "results": []})
        self.command(self.cli, "catalog", "verify", "merge", "--input", current, "--input", self.report,
                     "--output", bound_merge, "--json")
        self.assertEqual(load(bound_merge)["results"], rows)
        jsonschema.Draft202012Validator(load(ROOT / "schemas/datapan.verification.v1.schema.json")).validate(load(bound_merge))

        proposal = self.scratch / "proposal.json"
        self.script("import-runtime-freshness-run.py", "--report", self.report, "--receipt", self.receipt,
                    "--current", current, "--summary", summary, "--datapan-command", shlex.quote(str(self.cli)),
                    "--proposal-output", proposal, "--apply")
        self.assertEqual(load(current)["results"], rows)
        self.assertEqual(load(proposal)["delta"], {**zero, "total": 2, "skipped": 2})
        observations = self.scratch / "observations.json"
        write(observations, {"schema_version": "datapan.failure-observations.v1", "generated_at": TIME,
                             "observations": []})
        import_receipt = Path("reports/runtime-freshness-imports") / f"{RUN_ID}.json"
        admission = Path("reports/runtime-freshness-import-admissions") / f"{RUN_ID}.json"
        self.script("project-runtime-freshness-recovery.py", "--report", self.report, "--run-receipt", self.receipt,
                    "--catalog", ROOT / "reports/data-go-kr/error-action-catalog.json",
                    "--observations", observations, "--observations-output", observations,
                    "--receipt-output", self.scratch / import_receipt)
        self.script("generate-runtime-freshness-import-admission.py", "--root", self.scratch, "--proposal", proposal,
                    "--report", self.report, "--receipt", self.receipt, "--import-receipt", self.scratch / import_receipt,
                    "--producer-repository", REPO, "--producer-revision", REVISION, "--producer-run-id", RUN_ID,
                    "--producer-run-url", RUN_URL, "--output", self.scratch / admission)
        value = load(self.scratch / admission)
        self.assertEqual(value["outcome"], "imported")
        self.assertEqual(value["arithmetic"]["selected"], {**zero, "total": 2, "skipped": 2})
        self.assertEqual(value["inputs"]["planned_identity_set"], receipt["identity_equality"]["planned"])
        self.assertEqual(value["inputs"]["run_receipt_sha256"], sha256(self.receipt))
        self.assertEqual(value["inputs"]["sanitized_report_sha256"], sha256(self.report))
        self.assertEqual(value["inputs"]["import_receipt"]["sha256"], sha256(self.scratch / import_receipt))

        # Use the transaction's actual existing-admission guard, not a copy.
        spec = importlib.util.spec_from_file_location("apply_freshness", ROOT / "scripts/apply-runtime-freshness-import.py")
        assert spec and spec.loader
        apply = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(apply)
        producer = {"repository": REPO, "revision": REVISION, "run_id": RUN_ID, "run_url": RUN_URL}
        replay = {"worktree": self.scratch, "report": self.report, "run_receipt": self.receipt,
                  "import_receipt": import_receipt, "admission": admission}
        self.assertEqual(apply.validate_replay(**replay, producer=producer), value)
        for override in (
            {"revision": "b" * 40},
            {"repository": "example/rebound", "run_url": f"https://github.com/example/rebound/actions/runs/{RUN_ID}"},
        ):
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, "different producer identity"):
                apply.validate_replay(**replay, producer={**producer, **override})
        importer = ("import-runtime-freshness-run.py", "--report", self.report, "--receipt", self.receipt,
                    "--current", current, "--summary", summary, "--dry-run")
        malformed = load(self.receipt)
        del malformed["redaction"]["request_urls_present"]
        write(self.receipt, malformed)
        self.script(*importer, error="receipt does not assert the complete redaction boundary")
        receipt["identity_equality"]["planned"]["sha256"] = "b" * 64
        write(self.receipt, receipt)
        self.script(*importer, error="planned and reported identity sets are not exactly equal")
        with self.assertRaisesRegex(ValueError, "different artifact bytes"):
            apply.validate_replay(**replay, producer=producer)

    def test_producer_rejects_invalid_receipt_and_rebound_member(self) -> None:
        shards = self.verify_and_merge()
        # Unbound rows are allowed; exercise the real receipt schema's run_id
        # check without failing earlier at contract enrichment.
        for shard in shards:
            plan_path = shard / "batch-plan.json"
            plan = load(plan_path)
            plan["operations"][0]["contract_binding"] = None
            write(plan_path, plan)
        self.consolidate(run_id="", error="should be non-empty")
        self.assertFalse(self.receipt.exists())
        # Swap actual CLI shard members; the global set is unchanged.
        first, second = [shard / "verification.json" for shard in shards]
        old_first, old_second = first.read_bytes(), second.read_bytes()
        first.write_bytes(old_second)
        second.write_bytes(old_first)
        self.consolidate(error="result belongs to a different shard plan")
        self.assertFalse(self.receipt.exists())

    def test_batch_rejects_rebound_candidate_source_sha(self) -> None:
        changed = self.source.read_bytes() + b"\n"
        self.source.write_bytes(changed)
        self.batch(0, error="operation manifest is not bound to the exact registry snapshot")
        self.assertFalse((self.scratch / "shard-0/batch-plan.json").exists())
