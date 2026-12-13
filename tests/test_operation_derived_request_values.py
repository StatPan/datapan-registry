"""Offline contract tests; all admissible documents here are synthetic."""

import hashlib
import importlib.util
import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/operation_derived_request_values.py"
SPEC = importlib.util.spec_from_file_location("operation_derived_request_values", SCRIPT)
contract = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = contract
SPEC.loader.exec_module(contract)

SCOPE = ("data_go_kr:99999999:1", "fixture-api", "v1", "b" * 64, "a" * 64)
EVAL = "2026-12-13T16:00:00Z"  # Dec 14 in Seoul
DATE = "cond[BASE_DATE::EQ]"
CODE = "cond[OPN_ATMY_GRP_CD::EQ]"
AUTHORITIES = frozenset({"fixture-provider"})


class Fixture:
    def __init__(self, **slots):
        self.blobs = {}
        self.refs = {}
        self.add("operation", parameters=slots, access="public_free_unrestricted",
                 effect="reviewed_bounded_read_only", gate="unconditional_exact_query", method="GET",
                 endpoint="https://apis.example.invalid/fixture/list")
        self.add("joint", parameters=list(slots), mode="independent")

    def record(self, role, parameter=None, **payload):
        return dict(role=role, scope=list(SCOPE), parameter=parameter,
                    authority="fixture-provider", captured_at="2026-12-01T00:00:00Z",
                    valid_from="2026-12-01T00:00:00Z", valid_until="2027-01-01T00:00:00Z", **payload)

    def raw(self, source):
        raw = source if isinstance(source, bytes) else json.dumps(source).encode()
        sha = hashlib.sha256(raw).hexdigest()
        self.blobs[sha] = raw
        return sha

    def pin(self, role, parameter, document, pointer="/evidence", *, source=None, source_pointer="/original"):
        sha = self.raw(document)
        source_sha = self.raw({"original": [role, parameter]} if source is None else source)
        self.refs[role, parameter] = contract.EvidenceRef(
            role, parameter, "fixture-provider", sha, pointer,
            "https://docs.example.invalid/fixture", source_sha, source_pointer,
        )
        return sha

    def add(self, role, parameter=None, **payload):
        return self.pin(role, parameter, {"evidence": self.record(role, parameter, **payload)})

    def date(self, *, operators=None, windows=None, zone="Asia/Seoul", fmt="YYYYMMDD"):
        self.add("rule", DATE, kind="date", format=fmt, timezone=zone,
                 windows=windows if windows is not None else [["2026-11-15", "2026-12-16"],
                                                               ["2026-12-10", "2026-12-13"]])
        self.add("operator", DATE, operators=["EQ"] if operators is None else operators,
                 meaning="exact_completed_local_calendar_day", timezone=zone)

    def code(self, *, value="001", member="bounded-member", row_member="bounded-member", duplicate=False,
             valid_from="2026-12-01T00:00:00Z"):
        row = self.record("row", CODE, table="official-admin", member=row_member, value=value)
        row["valid_from"] = valid_from
        table = self.record("table", CODE, table="official-admin", rows=[row])
        raw_row = {key: row[key] for key in ("table", "member", "value", "valid_from", "valid_until")}
        self.pin("table", CODE, {"evidence": table}, source={"original": [raw_row] * (2 if duplicate else 1)})
        self.refs["row", CODE] = replace(self.refs["table", CODE], role="row", pointer="/evidence/rows/0",
                                         source_pointer="/original/0")
        self.add("rule", CODE, kind="code", table="official-admin", member=member)

    def run(self, at=EVAL, *, project=False, **overrides):
        args = dict(scope=SCOPE, evaluation_time=at, authorities=AUTHORITIES,
                    refs=tuple(self.refs.values()), blobs=self.blobs)
        evaluator = contract.evaluate_for_rotation if project else contract.evaluate
        return evaluator(**(args | overrides))


class DerivedValuesTest(unittest.TestCase):
    def assert_blocked(self, result, state, reason):
        self.assertEqual(result, {"status": state, "reason": reason})

    def test_paging_and_format_native_binder_value_shape(self):
        f = Fixture(pageNo="page", numOfRows="page_size", type="format")
        for name, kind in [("pageNo", "page"), ("numOfRows", "page_size")]:
            f.add("rule", name, kind=kind, minima=[1], maximum=25)
        f.add("rule", "type", kind="format", enum=["json"])
        r = f.run()
        self.assertEqual(r["status"], "derived_complete")
        self.assertEqual(r["binding_kind"], "derived")
        self.assertEqual(r["default_params"], {"numOfRows": "1", "pageNo": "1", "type": "json"})
        self.assertEqual(len(r["evidence_refs"]), 5)
        self.assertEqual(r, f.run(refs=tuple(reversed(f.refs.values()))))

    def test_code_and_date_jointly_complete_and_local_midnight(self):
        f = Fixture(**{DATE: "date", CODE: "code"})
        f.date()
        f.code()
        f.add("joint", parameters=[DATE, CODE], mode="fixed", values={DATE: "20261213", CODE: "001"})
        self.assertEqual(f.run()["default_params"], {DATE: "20261213", CODE: "001"})
        self.assert_blocked(f.run("2026-12-13T14:59:59Z"), "rejected", "joint_values_mismatch")
        f.add("joint", parameters=[DATE, CODE], mode="independent")
        self.assertEqual(f.run("2026-12-13T14:59:59Z")["default_params"][DATE], "20261212")

    def test_123_pair_disposition_is_not_derivable(self):
        f = Fixture(**{DATE: "date", CODE: "code"})
        f.date(operators=["EQ", "미만"], windows=[])
        self.assert_blocked(f.run(), "rejected", "operator_unproven")
        f.date(windows=[])
        self.assert_blocked(f.run(), "missing_evidence", "missing_date_windows")
        f.date()
        self.assert_blocked(f.run(), "missing_evidence", "missing_evidence_ref")

    def test_date_empty_intersections_invalid_bounds_zone_and_format(self):
        f = Fixture(**{DATE: "date"})
        for windows, reason in [
            ([["2026-12-15", "2026-12-17"]], "empty_date_intersection"),
            ([["2026-12-01", "2026-12-02"], ["2026-12-03", "2026-12-04"]], "empty_date_intersection"),
            ([["2026-11-31", "2026-12-10"]], "invalid_calendar_date"),
            ([["2026-12-1", "2026-12-10"]], "invalid_calendar_date"),
        ]:
            with self.subTest(windows=windows):
                f.date(windows=windows)
                self.assert_blocked(f.run(), "rejected", reason)
        f.date(zone="Mars/Base")
        self.assert_blocked(f.run(), "rejected", "invalid_timezone")
        f.date(fmt="YYYYMM")
        self.assert_blocked(f.run(), "rejected", "unsupported_date_format")
        f.date()
        self.assert_blocked(f.run("2026-12-13 16:00:00Z"), "rejected", "invalid_timestamp")

    def test_code_is_named_not_selected_from_unbound_or_unsafe_rows(self):
        f = Fixture(**{CODE: "code"})
        f.code(row_member="another")
        self.assert_blocked(f.run(), "rejected", "code_row_mismatch")
        f.code(value="https://example.invalid")
        self.assert_blocked(f.run(), "rejected", "unsafe_code")
        f.code(duplicate=True)
        self.assert_blocked(f.run(), "rejected", "ambiguous_code_member")
        f.code()
        row = f.refs["row", CODE]
        f.add("row", CODE, table="official-admin", member="bounded-member", value="001")
        self.assert_blocked(f.run(), "rejected", "code_row_not_in_table")
        f.refs["row", CODE] = replace(row, pointer="/evidence/rows/1")
        self.assert_blocked(f.run(), "rejected", "unresolved_evidence_pointer")

    def test_byte_digest_pointer_and_scope_are_independent_checks(self):
        f = Fixture(type="format")
        sha = f.add("rule", "type", kind="format", enum=["json"])
        raw = f.blobs.pop(sha)
        self.assert_blocked(f.run(), "missing_evidence", "missing_evidence_bytes")
        f.blobs[sha] = raw.replace(b'"json"', b'"xml"')
        self.assert_blocked(f.run(), "rejected", "evidence_digest_mismatch")
        f.blobs[sha] = raw
        self.assert_blocked(f.run(authorities=frozenset()), "rejected", "unknown_authority")
        self.assert_blocked(f.run(scope=(*SCOPE[:2], "v2", *SCOPE[3:])), "rejected", "evidence_scope_mismatch")
        f.refs["rule", "type"] = replace(f.refs["rule", "type"], pointer="/absent")
        self.assert_blocked(f.run(), "rejected", "unresolved_evidence_pointer")

    def test_untrusted_raw_bytes_are_checked_separately(self):
        f = Fixture(type="format")
        rule = f.record("rule", "type", kind="format", enum=["json"])
        f.pin("rule", "type", {"evidence": rule}, source=b"[json]", source_pointer="bytes:1:5")
        self.assertEqual(f.run()["default_params"], {"type": "json"})
        ref = f.refs["rule", "type"]
        f.refs["rule", "type"] = replace(ref, source_pointer="bytes:1:50")
        self.assert_blocked(f.run(), "rejected", "invalid_source_byte_range")
        f.refs["rule", "type"] = ref
        f.blobs[ref.source_sha256] = b"[xml]"
        self.assert_blocked(f.run(), "rejected", "evidence_digest_mismatch")
        f.blobs.pop(ref.source_sha256)
        self.assert_blocked(f.run(), "missing_evidence", "missing_evidence_bytes")

    def test_conflicting_or_unsafe_inputs(self):
        f = Fixture(type="format")
        f.add("rule", "type", kind="format", enum=["json", "xml"])
        self.assert_blocked(f.run(), "rejected", "ambiguous_format")
        f.add("rule", "type", kind="format", enum=["json"])
        self.assert_blocked(f.run(refs=(*f.refs.values(), f.refs["rule", "type"])), "rejected", "duplicate_evidence_ref")
        f.add("operation", parameters={"type": "format"}, access="restricted",
              effect="reviewed_bounded_read_only", gate="unconditional_exact_query", method="GET",
                 endpoint="https://apis.example.invalid/fixture/list")
        self.assert_blocked(f.run(), "rejected", "operation_not_admitted")
        f = Fixture(serviceKey="code")
        self.assert_blocked(f.run(), "rejected", "unsafe_parameter")
        f = Fixture(numOfRows="page_size")
        f.add("rule", "numOfRows", kind="page_size", minima=[11], maximum=99)
        self.assert_blocked(f.run(), "rejected", "unsafe_paging_minimum")
        f.add("rule", "numOfRows", kind="page_size", minima=[1, 2], maximum=99)
        self.assert_blocked(f.run(), "rejected", "ambiguous_paging_minimum")

    def test_validity_does_not_excuse_an_old_capture(self):
        f = Fixture(type="format")
        rule = f.record("rule", "type", kind="format", enum=["json"])
        rule["captured_at"] = "2026-11-01T00:00:00Z"
        f.pin("rule", "type", {"evidence": rule})
        self.assert_blocked(f.run(), "rejected", "stale_evidence_capture")

    def test_separate_operator_and_aliases(self):
        f = Fixture(**{DATE: "date", "baseDate": "date"})
        self.assert_blocked(f.run(), "rejected", "parameter_alias_conflict")
        f = Fixture(**{DATE: "date"})
        f.date()
        operator = f.refs["operator", DATE]
        rule = f.refs["rule", DATE]
        f.refs["operator", DATE] = replace(operator, source_sha256=rule.source_sha256)
        self.assert_blocked(f.run(), "rejected", "operator_not_independent")

    def test_cli_wire_digest_and_exact_projection(self):
        f = Fixture(**{DATE: "date", CODE: "code"})
        f.date(windows=[["2026-11-20", "2026-11-20"]])
        f.code(value="1234567", valid_from="2026-11-19T00:00:00Z")
        proof, operation = f.run(project=True)
        self.assertEqual(set(operation), {"op_id", "binding_kind", "default_params", "evidence_refs"})
        self.assertEqual(operation["op_id"], SCOPE[3])
        self.assertEqual(operation["binding_kind"], "derived")
        self.assertEqual(len(operation["evidence_refs"]), 13)
        self.assertEqual(operation["evidence_refs"], sorted(operation["evidence_refs"]))
        self.assertEqual(hashlib.sha256(contract.canonical_json(operation["default_params"])).hexdigest(),
                         "388f2b5b366d258618c76661a7bbcefa093c4c800b95264f525414f146edc81f")
        proof_digest = hashlib.sha256(contract.proof_bytes(proof)).hexdigest()
        self.assertEqual(proof_digest, "5aa55ed813e5b9a9fcc07c2bd65586e860297a2c6590192a4c495de21d3b11f3")
        self.assertIn(proof_digest, operation["evidence_refs"])
        self.assertEqual(hashlib.sha256(contract.canonical_json(operation)).hexdigest(),
                         "562a03bf47653e154d488daf469a1f7e2208933b06235c7eaf24e914130eefb9")
        outcome, projection = f.run("2027-01-01T00:00:00Z", project=True)
        self.assert_blocked(outcome, "rejected", "evidence_not_current")
        self.assertIsNone(projection)

    def test_joint_and_current_validity_are_required(self):
        f = Fixture(**{DATE: "date", CODE: "code"})
        f.date()
        f.code()
        f.add("joint", parameters=[CODE], mode="independent")
        self.assert_blocked(f.run(), "rejected", "joint_scope_mismatch")
        f.add("joint", parameters=[DATE, CODE], mode="independent")
        f.code(valid_from="2026-12-13T00:00:00Z")  # already nine hours into the derived local day
        self.assert_blocked(f.run(), "rejected", "incompatible_code_date_validity")
        f.code()
        self.assert_blocked(f.run("2027-01-01T00:00:00Z"), "rejected", "evidence_not_current")
        record = f.record("operator", DATE, operators=["EQ"], meaning="exact_completed_local_calendar_day",
                          timezone="Asia/Seoul")
        record["valid_until"] = "2026-12-13T15:59:59Z"
        f.pin("operator", DATE, {"evidence": record})
        self.assert_blocked(f.run(), "rejected", "evidence_not_current")


if __name__ == "__main__":
    unittest.main()
