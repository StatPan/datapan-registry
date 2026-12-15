#!/usr/bin/env python3
"""The completeness rollup's schema-validation memo must never change a verdict."""

from __future__ import annotations

import importlib.util
import pathlib
import unittest
from unittest import mock

import jsonschema

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/generate-completeness-proof-rollup.py"
SPEC = importlib.util.spec_from_file_location("completeness_rollup_memo_under_test", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)

SCHEMA = {
    "type": "object",
    "required": ["items"],
    "properties": {"items": {"type": "array", "items": {"type": "integer"}}},
    "additionalProperties": False,
}


class SchemaValidationMemoTest(unittest.TestCase):
    def setUp(self) -> None:
        MODULE._SCHEMA_VALIDATION_SUCCESS_MEMO.clear()

    def _count_validator_builds(self):
        return mock.patch.object(
            MODULE.jsonschema,
            "Draft202012Validator",
            wraps=MODULE.jsonschema.Draft202012Validator,
        )

    def test_identical_valid_instance_is_validated_once(self) -> None:
        with self._count_validator_builds() as built:
            MODULE.validate_schema_value({"items": [1, 2]}, SCHEMA, "doc")
            MODULE.validate_schema_value({"items": [1, 2]}, SCHEMA, "doc")
            MODULE.validate_schema_strict({"items": [1, 2]}, SCHEMA)
            MODULE._MEMOIZING_JSONSCHEMA.Draft202012Validator(
                SCHEMA, format_checker=MODULE._MEMOIZING_JSONSCHEMA.FormatChecker()
            ).validate({"items": [1, 2]})
        self.assertEqual(built.call_count, 1)

    def test_mutated_instance_after_cached_success_is_rejected(self) -> None:
        value = {"items": [1, 2]}
        MODULE.validate_schema_value(value, SCHEMA, "doc")
        value["items"].append("three")
        with self.assertRaisesRegex(ValueError, r"doc schema: items/2: 'three' is not of type 'integer'"):
            MODULE.validate_schema_value(value, SCHEMA, "doc")
        with self.assertRaises(jsonschema.ValidationError):
            MODULE.validate_schema_strict(value, SCHEMA)
        with self.assertRaises(jsonschema.ValidationError):
            MODULE._MEMOIZING_JSONSCHEMA.Draft202012Validator(
                SCHEMA, format_checker=jsonschema.FormatChecker()
            ).validate(value)

    def test_failures_are_never_memoized(self) -> None:
        with self._count_validator_builds() as built:
            for _ in range(2):
                with self.assertRaises(ValueError):
                    MODULE.validate_schema_value({"items": "x"}, SCHEMA, "doc")
                with self.assertRaises(jsonschema.ValidationError):
                    MODULE.validate_schema_strict({"items": "x"}, SCHEMA)
        self.assertEqual(built.call_count, 4)
        self.assertEqual(MODULE._SCHEMA_VALIDATION_SUCCESS_MEMO, set())

    def test_schema_change_invalidates_memo(self) -> None:
        MODULE.validate_schema_value({"items": [1]}, SCHEMA, "doc")
        stricter = {**SCHEMA, "properties": {"items": {"type": "array", "maxItems": 0}}}
        with self.assertRaises(ValueError):
            MODULE.validate_schema_value({"items": [1]}, stricter, "doc")
        with self.assertRaises(jsonschema.ValidationError):
            MODULE._MEMOIZING_JSONSCHEMA.Draft202012Validator(
                stricter, format_checker=jsonschema.FormatChecker()
            ).validate({"items": [1]})

    def test_non_json_native_values_bypass_memo(self) -> None:
        # A tuple serializes like a list but jsonschema does not treat it as an array.
        with self.assertRaises(ValueError):
            MODULE.validate_schema_value({"items": (1, 2)}, SCHEMA, "doc")
        MODULE.validate_schema_value({"items": [1, 2]}, SCHEMA, "doc")
        with self.assertRaises(ValueError):
            MODULE.validate_schema_value({"items": (1, 2)}, SCHEMA, "doc")
        with self.assertRaises(jsonschema.ValidationError):
            MODULE.validate_schema_strict({"items": (1, 2)}, SCHEMA)
        self.assertIsNone(MODULE._canonical_json_sha256({1: "int-key"}))
        self.assertIsNone(MODULE._canonical_json_sha256(float("nan")))

    def test_memo_proxy_delegates_custom_args_without_memoizing(self) -> None:
        with self._count_validator_builds() as built:
            MODULE._MEMOIZING_JSONSCHEMA.Draft202012Validator(SCHEMA).validate({"items": [7]})
            MODULE._MEMOIZING_JSONSCHEMA.Draft202012Validator(SCHEMA).validate({"items": [7]})
        # Without format_checker, calls go directly to the underlying validator.
        self.assertEqual(built.call_count, 2)
        self.assertEqual(MODULE._SCHEMA_VALIDATION_SUCCESS_MEMO, set())


if __name__ == "__main__":
    unittest.main()
