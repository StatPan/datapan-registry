import copy
import importlib.util
import pathlib
import subprocess
import sys
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("health_catalog", ROOT / "scripts/validate-health-probe-catalog.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
sys.path.insert(0, str(ROOT / "scripts"))
SPEC.loader.exec_module(MODULE)
sys.path.pop(0)

GENERATOR_SPEC = importlib.util.spec_from_file_location("health_catalog_generator", ROOT / "scripts/generate-health-probe-catalog.py")
GENERATOR = importlib.util.module_from_spec(GENERATOR_SPEC)
assert GENERATOR_SPEC.loader
GENERATOR_SPEC.loader.exec_module(GENERATOR)


class HealthProbeCatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = MODULE.load(ROOT / "reports/health-probe-catalog.json")
        cls.schema = MODULE.load(ROOT / "schemas/datapan.health-probe-catalog.v1.schema.json")
        cls.registry = MODULE.load(ROOT / "data/data-go-kr.registry.json")
        cls.manifest = MODULE.load(ROOT / "manifest.json")
        cls.fixture = MODULE.load(ROOT / "fixtures/health-probe-catalog/cli-health-probe-v1.json")

    def validate(self, catalog=None, fixture=None):
        MODULE.validate_catalog(catalog or self.catalog, self.schema, self.registry, self.manifest, fixture or self.fixture)

    def test_checked_in_catalog(self):
        self.validate()

    def test_generated_catalog_and_fixture_are_in_sync(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "generate-health-probe-catalog.py"), "--check"],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_duplicate_operation_identity_rejected(self):
        value = copy.deepcopy(self.catalog)
        value["entries"][1]["operation_id"] = value["entries"][0]["operation_id"]
        with self.assertRaisesRegex(ValueError, "operation_id must be unique"):
            self.validate(value)

    def test_scheme_drift_rejected(self):
        value = copy.deepcopy(self.catalog)
        value["entries"][0]["endpoint"]["scheme"] = "http" if value["entries"][0]["endpoint"]["scheme"] == "https" else "https"
        with self.assertRaisesRegex(ValueError, "endpoint transport or correction drift"):
            self.validate(value)

    def test_reviewed_ssis_native_route_uses_new_sequence_and_same_cli_key(self):
        policy = MODULE.load(ROOT / "policy/health-probe-canaries.json")
        canary = next(item for item in policy["canaries"] if item["operation_id"] == "dpr-op-00000004")
        policy["canaries"] = [canary]
        dataset = copy.deepcopy(next(item for item in self.registry if item["id"] == "15001839"))
        operation = next(item for item in dataset["operations"] if item["name"] == canary["operation_name"])
        operation["endpoint"] = "https://apis.data.go.kr" + canary["endpoint_correction"]["request_path"]
        operation["source"]["raw"]["operation_seq"] = "71297"

        catalog, fixture = GENERATOR.build(policy, [dataset])
        entry, = catalog["entries"]
        checked_in = next(item for item in self.catalog["entries"] if item["operation_id"] == canary["operation_id"])
        self.assertEqual(entry["aliases"]["upstream_operation_seq"], "71297")
        self.assertEqual(entry["aliases"]["cli_operation_key"], checked_in["aliases"]["cli_operation_key"])
        self.assertNotIn("correction_source", entry["endpoint"])
        self.assertNotIn("source_path", entry["endpoint"])
        self.assertEqual(fixture["cases"][0]["expected"]["operation_key"], checked_in["aliases"]["cli_operation_key"])

    def test_ssis_v2_correction_regression_rejected(self):
        value = copy.deepcopy(self.catalog)
        next(e for e in value["entries"] if e["operation_id"] == "dpr-op-00000004")["endpoint"]["path"] = "/B554287/resrceInfoInqireService/getPrvateResrcByProvdServiceInfoInqire"
        with self.assertRaisesRegex(ValueError, "endpoint transport or correction drift"):
            self.validate(value)

    def test_old_korad_selector_cannot_replace_current_gateway(self):
        value = copy.deepcopy(self.catalog)
        entry = next(e for e in value["entries"] if e["operation_id"] == "dpr-op-00000007")
        entry["aliases"]["dataset_id"] = "15004206"
        with self.assertRaisesRegex(ValueError, "selected operation selector drift"):
            self.validate(value)

    def test_old_sisul_selector_cannot_replace_current_gateway(self):
        value = copy.deepcopy(self.catalog)
        entry = next(e for e in value["entries"] if e["operation_id"] == "dpr-op-00000009")
        entry["aliases"]["dataset_id"] = "15109030"
        with self.assertRaisesRegex(ValueError, "selected operation selector drift"):
            self.validate(value)

    def test_changed_selector_rejects_previous_policy_version(self):
        value = copy.deepcopy(self.catalog)
        entry = next(e for e in value["entries"] if e["operation_id"] == "dpr-op-00000009")
        self.assertEqual(entry["policy"]["version"], 2)
        entry["policy"]["version"] = 1
        with self.assertRaisesRegex(ValueError, "selected policy version drift"):
            self.validate(value)

    def test_generator_rejects_invalid_policy_versions(self):
        for version in (0, -1, True, "2"):
            with self.subTest(version=version):
                policy = MODULE.load(ROOT / "policy/health-probe-canaries.json")
                policy["canaries"][0]["policy_version"] = version
                with self.assertRaisesRegex(ValueError, "policy version must be a positive integer"):
                    GENERATOR.build(policy, self.registry)

    def test_selector_drift_rejected(self):
        value = copy.deepcopy(self.fixture)
        value["cases"][0]["selector"]["operation"] = "renamed"
        with self.assertRaisesRegex(ValueError, "fixture selector drift"):
            self.validate(fixture=value)

    def test_auth_parameter_rejected(self):
        value = copy.deepcopy(self.catalog)
        value["entries"][0]["execution"]["safe_parameters"][0]["name"] = "ServiceKey"
        with self.assertRaisesRegex(ValueError, "unsafe or unknown parameter"):
            self.validate(value)

    def test_underspecified_freshness_rejected(self):
        value = copy.deepcopy(self.catalog)
        value["entries"][0]["response_freshness"] = {"mode": "asserted"}
        with self.assertRaises(Exception):
            self.validate(value)

    def test_not_asserted_freshness_requires_documented_reason(self):
        value = copy.deepcopy(self.catalog)
        value["entries"][0]["response_freshness"] = {"mode": "not_asserted"}
        with self.assertRaises(Exception):
            self.validate(value)

    def test_unsafe_status_cannot_retain_execution_policy(self):
        value = copy.deepcopy(self.catalog)
        value["entries"][0]["eligibility"] = {"status": "unsupported", "reason_code": "unsafe_parameters"}
        with self.assertRaises(Exception):
            self.validate(value)

    def test_mutable_receipt_rejected(self):
        value = copy.deepcopy(self.catalog)
        value["entries"][0]["receipt"] = {}
        with self.assertRaises(Exception):
            self.validate(value)

    def test_mutable_execution_data_keys_are_rejected(self):
        for key in ("credentials", "query_value", "response_rows", "receipt", "live_status"):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, "forbidden mutable field"):
                    MODULE.reject_mutable_keys({key: "not-release-data"})


if __name__ == "__main__":
    unittest.main()
