#!/usr/bin/env python3
"""Unit tests for static registry endpoint URL validation and ratchet gate."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts/validate-registry-endpoint-urls.py"
SPEC = importlib.util.spec_from_file_location("validate_registry_endpoint_urls", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class RegistryEndpointUrlValidationTests(unittest.TestCase):
    def test_audit_endpoint_url_detects_all_defect_types(self) -> None:
        self.assertEqual(MOD.audit_endpoint_url("REST", "https://apis.data.go.kr/v1/ok"), [])
        self.assertEqual(
            MOD.audit_endpoint_url("REST", "http://data.jeju.go.kr/rest/ jejurest"),
            ["whitespace_in_url"],
        )
        self.assertEqual(
            MOD.audit_endpoint_url("REST", "http://example.com/api/%20bad"),
            ["whitespace_in_url"],
        )
        # Query-string %20 in LINK URLs is not flagged as path whitespace defect.
        self.assertEqual(
            MOD.audit_endpoint_url("LINK", "https://www.culture.go.kr/view.do?keyword=a%20b"),
            [],
        )
        self.assertEqual(
            MOD.audit_endpoint_url("REST", "openapi.kpx.or.kr/openapi/test"),
            ["missing_scheme"],
        )
        self.assertEqual(
            MOD.audit_endpoint_url("REST", "/ApplyhomeInfoDetailSvc/v1/getAPT"),
            ["relative_path_only"],
        )
        self.assertEqual(
            MOD.audit_endpoint_url("REST", "https:///missing-host/path"),
            ["empty_host"],
        )
        self.assertEqual(
            MOD.audit_endpoint_url("REST", "https://www.data.go.kr/data/12345/openapi.do"),
            ["portal_html_url_in_rest"],
        )
        self.assertEqual(
            MOD.audit_endpoint_url("REST", "https://example.org/guide/index.html"),
            ["portal_html_url_in_rest"],
        )
        # LINK pointing to .do/.html portal pages is expected for LINK type.
        self.assertEqual(
            MOD.audit_endpoint_url("LINK", "https://www.data.go.kr/data/12345/file.html"),
            [],
        )

    def test_suggest_normalized_url(self) -> None:
        self.assertEqual(
            MOD.suggest_normalized_url("http://data.jeju.go.kr/rest/ jejurest"),
            "http://data.jeju.go.kr/rest/jejurest",
        )
        self.assertEqual(
            MOD.suggest_normalized_url("openapi.kpx.or.kr/openapi/test"),
            "https://openapi.kpx.or.kr/openapi/test",
        )
        self.assertIsNone(MOD.suggest_normalized_url("/relative/path"))

    def test_ratchet_passes_baseline_and_fails_new_offender(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            reg_ok = root / "reg-ok.json"
            reg_ok.write_text(
                json.dumps(
                    [
                        {
                            "id": "1001",
                            "source": {"raw": {"api_type": "REST"}},
                            "operations": [{"name": "ok", "endpoint": "https://apis.data.go.kr/ok"}],
                        },
                        {
                            "id": "15001189",
                            "source": {"raw": {"api_type": "REST"}},
                            "operations": [{"name": "ws", "endpoint": "http://data.jeju.go.kr/rest/ jejurest"}],
                        },
                    ]
                ),
                encoding="utf-8",
            )
            baseline = root / "baseline.json"
            baseline.write_text(
                json.dumps(
                    {
                        "baseline_version": "test-v1",
                        "defect_types": {
                            "empty_host": {"max_dataset_count": 0, "max_operation_count": 0, "allowed_dataset_ids": []},
                            "missing_scheme": {"max_dataset_count": 0, "max_operation_count": 0, "allowed_dataset_ids": []},
                            "portal_html_url_in_rest": {"max_dataset_count": 0, "max_operation_count": 0, "allowed_dataset_ids": []},
                            "relative_path_only": {"max_dataset_count": 0, "max_operation_count": 0, "allowed_dataset_ids": []},
                            "whitespace_in_url": {
                                "max_dataset_count": 1,
                                "max_operation_count": 1,
                                "allowed_dataset_ids": ["15001189"],
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                MOD.main(["--registry", str(reg_ok), "--baseline", str(baseline), "--check-ratchet"]),
                0,
            )

            # Adding a new REST dataset with portal HTML URL must fail exit 1.
            reg_bad = root / "reg-bad.json"
            reg_bad.write_text(
                json.dumps(
                    [
                        {
                            "id": "9999",
                            "source": {"raw": {"api_type": "REST"}},
                            "operations": [{"name": "bad", "endpoint": "https://www.data.go.kr/data/9999.html"}],
                        }
                    ]
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                MOD.main(["--registry", str(reg_bad), "--baseline", str(baseline), "--check-ratchet"]),
                1,
            )

            # Fallback fields `url` and `full_url` must also be audited by ratchet.
            for field in ("url", "full_url"):
                reg_fallback = root / f"reg-{field}.json"
                reg_fallback.write_text(
                    json.dumps(
                        [
                            {
                                "id": f"8888-{field}",
                                "source": {"raw": {"api_type": "REST"}},
                                "operations": [{"name": "alt", field: "http://example.com/api/%20space"}],
                            }
                        ]
                    ),
                    encoding="utf-8",
                )
                self.assertEqual(
                    MOD.main(["--registry", str(reg_fallback), "--baseline", str(baseline), "--check-ratchet"]),
                    1,
                )


if __name__ == "__main__":
    unittest.main()
