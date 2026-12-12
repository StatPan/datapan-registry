import copy
import importlib.util
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("health_endpoint", ROOT / "scripts/health_probe_endpoint.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class HealthEndpointTest(unittest.TestCase):
    def inputs(self, endpoint="http://www.korad.or.kr/openapi/service/weatherMoniterSvc"):
        return (
            {"operation_id": "dpr-op-00000007", "endpoint_correction": copy.deepcopy(MODULE.KORAD_CORRECTION)},
            {"id": "15004206"},
            {"endpoint": endpoint, "source": {"raw": {"operation_seq": "6836"}}},
        )

    def test_documented_method_preserves_source_provenance_and_protocol(self):
        result = MODULE.resolve_endpoint(*self.inputs())
        self.assertEqual(result, {"scheme": "http", "host": "www.korad.or.kr", "path": MODULE.KORAD_METHOD, "source_path": MODULE.KORAD_ROOT, "correction_source": MODULE.KORAD_SOURCE})

    def test_corrected_upstream_method_keeps_same_request_identity(self):
        result = MODULE.resolve_endpoint(*self.inputs("https://www.korad.or.kr" + MODULE.KORAD_METHOD))
        self.assertEqual(result["path"], MODULE.KORAD_METHOD)
        self.assertEqual(result["source_path"], MODULE.KORAD_METHOD)
        self.assertEqual(result["scheme"], "https")

    def test_source_query_values_are_never_projected(self):
        result = MODULE.resolve_endpoint(*self.inputs("http://www.korad.or.kr" + MODULE.KORAD_ROOT + "?type=json&serviceKey=secret-marker"))
        self.assertNotIn("secret-marker", str(result))
        self.assertNotIn("?", result["path"])

    def test_missing_method_correction_fails_closed(self):
        selection, dataset, operation = self.inputs()
        selection.pop("endpoint_correction")
        with self.assertRaisesRegex(ValueError, "requires its reviewed operation correction"):
            MODULE.resolve_endpoint(selection, dataset, operation)

    def test_source_and_policy_drift_cannot_reuse_correction(self):
        for field in ("dataset", "sequence", "source_path", "policy_path", "policy_document"):
            with self.subTest(field=field):
                selection, dataset, operation = self.inputs()
                if field == "dataset": dataset["id"] = "other"
                if field == "sequence": operation["source"]["raw"]["operation_seq"] = "other"
                if field == "source_path": operation["endpoint"] += "/other"
                if field == "policy_path": selection["endpoint_correction"]["request_path"] += "/other"
                if field == "policy_document": selection["endpoint_correction"]["source"] = "https://example.test"
                with self.assertRaises(ValueError): MODULE.resolve_endpoint(selection, dataset, operation)

    def test_malformed_transport_rejected(self):
        for endpoint in ("ftp://www.korad.or.kr/x", "http://user@www.korad.or.kr/x", "http://www.korad.or.kr:80/x", "http://www.korad.or.kr//x", "http://www.korad.or.kr/x#fragment", "http://www.korad.or.kr/x\n"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ValueError): MODULE.resolve_endpoint(*self.inputs(endpoint))

    def test_ssis_v2_correction_upgrades_retired_v1_path_and_scheme(self):
        selection = {"operation_id": "dpr-op-00000004", "endpoint_correction": copy.deepcopy(MODULE.SSIS_RESOURCE_V2_CORRECTION)}
        dataset = {"id": "15001839"}
        operation = {"endpoint": "http://apis.data.go.kr" + MODULE.SSIS_RESOURCE_V1_PATH, "source": {"raw": {"operation_seq": "26193"}}}
        result = MODULE.resolve_endpoint(selection, dataset, operation)
        self.assertEqual(result, {
            "scheme": "https",
            "host": "apis.data.go.kr",
            "path": MODULE.SSIS_RESOURCE_V2_PATH,
            "source_path": MODULE.SSIS_RESOURCE_V1_PATH,
            "correction_source": MODULE.SSIS_RESOURCE_SOURCE,
        })
        selection.pop("endpoint_correction")
        with self.assertRaisesRegex(ValueError, "requires its reviewed v2 operation correction"):
            MODULE.resolve_endpoint(selection, dataset, operation)

    def test_ssis_native_v2_retires_correction_provenance(self):
        endpoint = "https://apis.data.go.kr" + MODULE.SSIS_RESOURCE_V2_PATH
        selection = {"operation_id": "dpr-op-00000004", "endpoint_correction": copy.deepcopy(MODULE.SSIS_RESOURCE_V2_CORRECTION)}
        dataset = {"id": "15001839"}
        expected = {"scheme": "https", "host": "apis.data.go.kr", "path": MODULE.SSIS_RESOURCE_V2_PATH}
        for sequence in ("71297", "99991", "26193"):
            with self.subTest(sequence=sequence):
                operation = {"endpoint": endpoint, "source": {"raw": {"operation_seq": sequence}}}
                self.assertEqual(MODULE.resolve_endpoint(selection, dataset, operation), expected)
                self.assertEqual(MODULE.resolve_endpoint({"operation_id": selection["operation_id"]}, dataset, operation), expected)

    def test_ssis_rejects_unreviewed_or_mixed_source_identities(self):
        host = "apis.data.go.kr"
        v1, v2 = MODULE.SSIS_RESOURCE_V1_PATH, MODULE.SSIS_RESOURCE_V2_PATH
        for correction in (None, MODULE.SSIS_RESOURCE_V2_CORRECTION):
            for dataset_id, sequence, endpoint in (
                ("15001839", "71297", f"http://{host}{v1}"),
                ("15001839", "71297", f"http://{host}{v2}"),
                ("15001839", "71297", f"https://{host}{v2}/other"),
                ("15001839", "71297", f"https://{host}{v2}?key=marker"),
                ("15001839", "71297", f"https://other.example{v2}"),
                ("15001840", "71297", f"https://{host}{v2}"),
            ):
                with self.subTest(correction=bool(correction), dataset_id=dataset_id, sequence=sequence, endpoint=endpoint):
                    selection = {"operation_id": "dpr-op-00000004"}
                    if correction:
                        selection["endpoint_correction"] = correction
                    operation = {"endpoint": endpoint, "source": {"raw": {"operation_seq": sequence}}}
                    with self.assertRaises(ValueError):
                        MODULE.resolve_endpoint(selection, {"id": dataset_id}, operation)
