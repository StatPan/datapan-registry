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

SCOPE_PREFIX = ("data_go_kr:99999999:1", "fixture-api", "v1", "b" * 64)
EVAL = "2026-12-13T16:00:00Z"  # Dec 14 in Seoul
DATE = "cond[BASE_DATE::EQ]"
CODE = "cond[OPN_ATMY_GRP_CD::EQ]"
AUTHORITIES = frozenset({"fixture-provider"})


class Fixture:
    def __init__(self, **slots):
        self.blobs = {}
        self.refs = {}
        rows = [{"name": name, "required": True, "location": "query"} for name in sorted(slots)]
        self.canonical = {"operation_manifest_requirements": {"all_request_parameters": rows, "auth_parameter_names": [],
                                                               "approval_parameter_names": sorted(slots)},
                          "registry_parameters": {"request": rows, "request_names_en": None, "request_names": None,
                                                  "response": [], "response_names_en": None, "response_names": None,
                                                  "default_params": None}}
        self.scope = (*SCOPE_PREFIX, hashlib.sha256(contract.canonical_json(self.canonical)).hexdigest())
        self.add("operation", parameters=slots, access="public_free_unrestricted",
                 effect="reviewed_bounded_read_only", gate="unconditional_exact_query", method="GET",
                 endpoint="https://apis.example.invalid/fixture/list")
        self.add("joint", parameters=list(slots), mode="independent")

    def record(self, role, parameter=None, **payload):
        if role == "operation":
            payload = {"canonical_parameters": self.canonical, "default_params": None, "conditional_parameters": [],
                       "aliases": {}, "smoke": None} | payload
        return dict(role=role, scope=list(self.scope), parameter=parameter,
                    authority="fixture-provider", captured_at="2026-12-01T00:00:00Z",
                    valid_from="2026-12-01T00:00:00Z", valid_until="2027-01-01T00:00:00Z", **payload)

    def raw(self, source):
        raw = source if isinstance(source, bytes) else json.dumps(source).encode()
        sha = hashlib.sha256(raw).hexdigest()
        self.blobs[sha] = raw
        return sha

    def pin(self, role, parameter, document, pointer="/evidence", *, source=None, source_pointer="/original"):
        sha = self.raw(document)
        source_sha = self.raw({"original": document["evidence"]} if source is None else source)
        self.refs[role, parameter] = contract.EvidenceRef(
            role, parameter, "fixture-provider", sha, pointer,
            f"https://docs.example.invalid/fixture/{role}", source_sha, source_pointer,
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
        args = dict(scope=self.scope, evaluation_time=at, authorities=AUTHORITIES,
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
        self.assert_blocked(f.run(scope=(*f.scope[:2], "v2", *f.scope[3:])), "rejected", "evidence_scope_mismatch")
        f.refs["rule", "type"] = replace(f.refs["rule", "type"], pointer="/absent")
        self.assert_blocked(f.run(), "rejected", "unresolved_evidence_pointer")

    def test_untrusted_raw_bytes_are_checked_separately(self):
        f = Fixture(type="format")
        rule = f.record("rule", "type", kind="format", enum=["json"])
        assertion = contract.canonical_json(rule)
        f.pin("rule", "type", {"evidence": rule}, source=b"[" + assertion + b"]",
              source_pointer=f"bytes:1:{len(assertion) + 1}")
        self.assertEqual(f.run()["default_params"], {"type": "json"})
        ref = f.refs["rule", "type"]
        f.refs["rule", "type"] = replace(ref, source_pointer="bytes:1:2000000")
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

    def test_same_source_cannot_independently_prove_operator(self):
        for first, second, source in [("", "bytes:0:10", b'"YYYYMMDD"'),
                                      ("bytes:0:8", "bytes:0:9", b"YYYYMMDD ")]:
            with self.subTest(first=first, second=second):
                f = Fixture(**{DATE: "date"})
                f.date()
                sha = f.raw(source)
                for role, pointer in [("rule", first), ("operator", second)]:
                    ref = f.refs[role, DATE]
                    f.refs[role, DATE] = replace(ref, source_sha256=sha, source_pointer=pointer)
                outcome, operation = f.run(project=True)
                self.assertEqual(outcome["status"], "rejected")
                self.assertIsNone(operation)

    def test_signed_source_conflicts_or_placeholders_cannot_project(self):
        for updates in [{"access": "restricted"}, {"parameters": {"type": "format", "date": "date"}},
                        {"default_params": {"type": "xml"}}, {"conditional_parameters": ["type"]}]:
            with self.subTest(updates=updates):
                f = Fixture(type="format")
                f.add("rule", "type", kind="format", enum=["json"])
                ref = f.refs["operation", None]
                record = json.loads(f.blobs[ref.sha256])["evidence"]
                f.refs["operation", None] = replace(ref, source_sha256=f.raw({"original": record | updates}))
                outcome, operation = f.run(project=True)
                self.assert_blocked(outcome, "rejected", "source_assertion_mismatch")
                self.assertIsNone(operation)
        f = Fixture(type="format")
        f.add("rule", "type", kind="format", enum=["json"])
        ref = f.refs["rule", "type"]
        f.refs["rule", "type"] = replace(ref, source_sha256=f.raw({"original": False}))
        self.assert_blocked(f.run(), "rejected", "source_assertion_mismatch")

    def test_canonical_contract_preimage_and_full_required_scope(self):
        f = Fixture(type="format", extraField="format")
        f.add("rule", "type", kind="format", enum=["json"])
        op = f.refs["operation", None]
        review = json.loads(f.blobs[op.sha256])["evidence"]
        f.pin("operation", None, {"evidence": review | {"parameters": {"type": "format"}}})
        self.assert_blocked(f.run(), "rejected", "canonical_required_scope_mismatch")
        review["canonical_parameters"]["registry_parameters"]["request"][0]["required"] = False
        f.pin("operation", None, {"evidence": review})
        self.assert_blocked(f.run(), "rejected", "canonical_parameter_digest_mismatch")

    def test_malformed_source_diagnostics_are_redacted(self):
        f = Fixture(type="format")
        rule = f.record("rule", "type", kind="format", enum=["json"])
        for raw in (b'{"original":{"test":1e999}}', b'{"original":{"test":"\\ud800"}}'):
            f.pin("rule", "type", {"evidence": rule}, source=raw)
            self.assert_blocked(f.run(), "rejected", "invalid_evidence_json")

    def test_timestamps_never_normalize_invalid_fields(self):
        f = Fixture(type="format")
        f.add("rule", "type", kind="format", enum=["json"])
        for invalid in ["2026-12-12T24:00:00Z", "2026-12-12T16:00:00+00:60",
                        "2026-12-12T23:59:60Z", "2026-12-12T16:00:00.000Z"]:
            self.assert_blocked(f.run(invalid), "rejected", "invalid_timestamp")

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
        f.refs["operator", DATE] = replace(operator, source_url=rule.source_url)
        self.assert_blocked(f.run(), "rejected", "operator_not_independent")

    def test_cli_wire_digest_and_exact_projection(self):
        f = Fixture(**{DATE: "date", CODE: "code"})
        f.date(windows=[["2026-11-20", "2026-11-20"]])
        f.code(value="1234567", valid_from="2026-11-19T00:00:00Z")
        proof, operation = f.run(project=True)
        self.assertEqual(set(operation), {"op_id", "binding_kind", "default_params", "evidence_refs"})
        self.assertEqual(operation["op_id"], f.scope[3])
        self.assertEqual(operation["binding_kind"], "derived")
        self.assertEqual(len(operation["evidence_refs"]), 13)
        self.assertEqual(operation["evidence_refs"], sorted(operation["evidence_refs"]))
        self.assertEqual(hashlib.sha256(contract.canonical_json(operation["default_params"])).hexdigest(),
                         "388f2b5b366d258618c76661a7bbcefa093c4c800b95264f525414f146edc81f")
        proof_digest = hashlib.sha256(contract.proof_bytes(proof)).hexdigest()
        self.assertEqual(proof_digest, "1a8e40bb6fbab6a0536c7d368593830c73a7c2adbc4deafa68b00b431bd3428b")
        self.assertIn(proof_digest, operation["evidence_refs"])
        self.assertEqual(hashlib.sha256(contract.canonical_json(operation)).hexdigest(),
                         "891cad480c4db103c1f50de960584e1a1ba9b78d04b522129c1d6476dd893b54")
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
