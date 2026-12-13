"""Offline contract tests; all admissible documents here are synthetic."""

import csv
import hashlib
import html
import importlib.util
import json
import subprocess
import sys
import unittest
from collections import Counter
from dataclasses import replace
from functools import cache
from pathlib import Path
from typing import NamedTuple


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/operation_derived_request_values.py"
SPEC = importlib.util.spec_from_file_location("operation_derived_request_values", SCRIPT)
contract = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = contract
sys.path.insert(0, str(SCRIPT.parent))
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
        semantic = contract._source_facts(document["evidence"])
        source_sha = self.raw({"original": semantic} if source is None else source)
        self.refs[role, parameter] = contract.EvidenceRef(
            role, parameter, "fixture-provider", sha, pointer,
            f"https://docs.example.invalid/fixture/{role}", source_sha, source_pointer,
        )
        return sha

    def add(self, role, parameter=None, **payload):
        return self.pin(role, parameter, {"evidence": self.record(role, parameter, **payload)})

    def date(self, *, operators=None, windows=None, zone="Asia/Seoul", fmt="YYYYMMDD", parameter=DATE):
        self.add("rule", parameter, kind="date", format=fmt, timezone=zone,
                 windows=windows if windows is not None else [["2026-11-15", "2026-12-16"],
                                                               ["2026-12-10", "2026-12-13"]])
        self.add("operator", parameter, operators=["EQ"] if operators is None else operators,
                 meaning="exact_completed_local_calendar_day", timezone=zone)

    def code(self, *, value="001", member="bounded-member", row_member="bounded-member", duplicate=False, parameter=CODE,
             valid_from="2026-12-01T00:00:00Z"):
        row = self.record("row", parameter, table="official-admin", member=row_member, value=value)
        row["valid_from"] = valid_from
        table = self.record("table", parameter, table="official-admin", rows=[row])
        raw_row = {key: row[key] for key in ("table", "member", "value", "valid_from", "valid_until")}
        self.pin("table", parameter, {"evidence": table}, source={"original": [raw_row] * (2 if duplicate else 1)})
        self.refs["row", parameter] = replace(self.refs["table", parameter], role="row", pointer="/evidence/rows/0",
                                         source_pointer="/original/0")
        self.add("rule", parameter, kind="code", table="official-admin", member=member)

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
        assertion = contract.canonical_json(contract._source_facts(rule))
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
                f.refs["operation", None] = replace(ref, source_sha256=f.raw({"original": contract._source_facts(record) | updates}))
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

    def test_date_operator_conflict_checks_portal_mirror_and_exact_slot(self):
        facts = {"cutoffDay": {"required": True, "pointer": "#/swagger/0/required",
                               "corroborating_pointers": ["#/mirror/0/paramtrDivision"]}}
        source = {"swagger": [{"description": "exact day"}], "mirror": [{"paramtrDc": "기준일 미만"}]}
        self.assertTrue(contract._operator_blocker(facts, source, {"cutoffDay": "date"}))
        self.assertFalse(contract._operator_blocker(facts, source, {"otherDay": "date"}))
        self.assertEqual(contract._operator_blocker(facts, source, {"cutoffDay": "code"}),
                         "unproven_official_eq_semantics")
        eq_facts = {DATE: facts["cutoffDay"]}
        self.assertTrue(contract._operator_blocker(eq_facts, source, {DATE: "code"}))
        source["mirror"][0]["paramtrDc"] = "exact day"
        self.assertFalse(contract._operator_blocker(facts, source, {"cutoffDay": "date"}))

    def test_every_raw_eq_declaration_requires_whole_statement_agreement(self):
        for name, good in [(DATE, "기준일과 일치"), (CODE, "개방자치단체코드")]:
            facts = {name: {"required": True, "pointer": "#/swagger/required",
                            "corroborating_pointers": ["#/mirror/0/required", "#/mirror/1/required"]}}
            source = {"swagger": {"description": good}, "mirror": [{"paramtrDc": good}, {"paramtrDc": good}]}
            self.assertIsNone(contract._operator_blocker(facts, source, {}))
            for text in ("", "≠", "기준일 != 20261213", "기준일과 같지 않음", "기준일(YYYYMMDD) 이전",
                         good + "하지 않음", good + " OR other", "검색값과 품목코드가 일치하는 데이터를 검색"):
                with self.subTest(name=name, text=text):
                    source["mirror"][1]["paramtrDc"] = text
                    self.assertEqual(contract._operator_blocker(facts, source, {}), "unproven_official_eq_semantics")

    def test_portal_eq_slot_and_reviewed_kind_cannot_be_swapped(self):
        for name, wrong in [(DATE, "code"), (CODE, "date")]:
            fixture = Fixture(**{name: wrong})
            getattr(fixture, wrong)(parameter=name)
            self.assertEqual(fixture.run(project=True),
                             ({"status": "rejected", "reason": "official_eq_kind_mismatch"}, None))
        for name, (expected, phrases) in contract._PORTAL_EQ_TEXT.items():
            facts = {name: {"required": True, "pointer": "#/swagger/required"}}
            for phrase in phrases:
                with self.subTest(name=name, phrase=phrase):
                    source = {"swagger": {"description": phrase}}
                    self.assertIsNone(contract._operator_blocker(facts, source, {name: expected}))
                    wrong = "code" if expected == "date" else "date"
                    self.assertEqual(contract._operator_blocker(facts, source, {name: wrong}),
                                     "official_eq_kind_mismatch")

    def test_raw_value_constraints_are_typed_and_fail_closed(self):
        for declaration, kind, value, reason in [
            ({"type": "string", "enum": ["999"]}, "code", "001", "official_value_constraint_conflict"),
            ({"type": "integer", "minimum": 2}, "page", "1", "official_value_constraint_conflict"),
            ({"type": "integer", "exclusiveMinimum": True}, "page_size", "1", "malformed_official_value_constraint"),
            ({"type": "integer", "enum": [True]}, "page_size", "1", "malformed_official_value_constraint"),
            ({"type": "string", "pattern": ".*"}, "code", "001", "unsupported_official_value_constraint"),
            ({"type": "string", "minLength": 4}, "code", "001", "official_value_constraint_conflict"),
        ]:
            with self.subTest(declaration=declaration), self.assertRaisesRegex(contract._Blocked, reason):
                contract._check_official_value(declaration, kind, value)
        contract._check_official_value({"type": "string", "enum": ["001", "002"]}, "code", "001")
        contract._check_official_value({"type": "integer", "minimum": 1, "maximum": 10}, "page", "1")

    def test_swagger_rule_reads_the_exact_pinned_declaration(self):
        f = Fixture(pageNo="page")
        f.add("rule", "pageNo", kind="page", minima=[1], maximum=9)
        f.add("query", parameters={}, operation_pointer="", operation_name="", capture={})
        query = f.refs["query", None]
        rule = f.refs["rule", "pageNo"]
        pins = contract._Evidence(f.scope, contract._timestamp(EVAL), AUTHORITIES, (), {})
        query = replace(query, source_pointer="bytes:1:50")
        pins.query_facts = query, {"parameters": {"pageNo": {"required": True, "pointer": "#/parameters/0/required"}}}
        rule = replace(rule, source_sha256=query.source_sha256, source_url=query.source_url,
                       source_pointer="bytes:1:50#/parameters/0")
        review = f.record("rule", "pageNo", kind="page", minima=[1], maximum=9)
        source = {"name": "pageNo", "type": "integer", "minimum": 1, "maximum": 9}
        self.assertEqual(pins._swagger_rule(rule, review, source), contract._source_facts(review))
        self.assertNotEqual(pins._swagger_rule(rule, review, source | {"minimum": 2}), contract._source_facts(review))
        with self.assertRaisesRegex(contract._Blocked, "swagger_rule_parameter_unbound"):
            pins._swagger_rule(replace(rule, source_pointer="bytes:1:50#/parameters/1"), review, source)

    def test_canonical_semantic_conflicts_and_optional_aliases(self):
        for update, reason in [({"enum_values": ["xml"]}, "canonical_value_conflict"),
                               ({"type": "integer"}, "canonical_value_conflict"),
                               ({"unsupported_constraint": True}, "unsupported_canonical_constraint"),
                               ({}, "parameter_alias_conflict")]:
            with self.subTest(update=update):
                f = Fixture(type="format")
                rows = f.canonical["registry_parameters"]["request"]
                rows[0].update(update)
                if not update:
                    rows.append({"name": "t_ype", "required": False, "location": "query"})
                    f.canonical["operation_manifest_requirements"]["approval_parameter_names"] = ["t_ype", "type"]
                f.scope = (*f.scope[:-1], hashlib.sha256(contract.canonical_json(f.canonical)).hexdigest())
                f.add("operation", parameters={"type": "format"}, access="public_free_unrestricted",
                      effect="reviewed_bounded_read_only", gate="unconditional_exact_query", method="GET",
                      endpoint="https://apis.example.invalid/fixture/list")
                f.add("joint", parameters=["type"], mode="independent")
                f.add("rule", "type", kind="format", enum=["json"])
                self.assert_blocked(f.run(), "rejected", reason)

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
        self.assertEqual(proof_digest, "e565b1e4209a0571fc97523c4cfe3ed7dc3d607a56ce55a963f75429387c998b")
        self.assertIn(proof_digest, operation["evidence_refs"])
        self.assertEqual(hashlib.sha256(contract.canonical_json(operation)).hexdigest(),
                         "ca37b53c426d5efaef2e53b3bfe97e84ec3d0069e419bdc07b648b66de0ff65e")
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


class FrozenOperation(NamedTuple):
    identity: str
    dataset_id: str
    endpoint: str
    operation_id: str
    preimage: dict
    digest: str
    source: dict


@cache
def frozen_operations():
    """Read the actual frozen #998 snapshot without writing or fetching Git LFS."""
    from official_request_requiredness import scope, values
    from runtime_evidence_projection import _parameter_contract, digest, operation_contract

    def pinned(relative, expected):
        raw = (ROOT / relative).read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            git = ("git", "-C", str(ROOT))
            raw = subprocess.check_output((*git, "show", f"dc64d121a66c0073ad844ff9455ca853e90efbf4:{relative}"))
            if raw.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
                common_dir = Path(subprocess.check_output((*git, "rev-parse", "--path-format=absolute",
                                                           "--git-common-dir"), text=True).strip())
                raw = (common_dir / "lfs/objects" / expected[:2] / expected[2:4] / expected).read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"#998 frozen input drift ({relative})")
        return json.loads(raw)

    proof = pinned("contracts/official-request-requiredness/49090621613.json",
                   "5145af7fb9b17fe5a7a6c3bd7b53deac5f0c2720283124bf04aab0860bab9c65")
    by_dataset = {}
    for row in proof["operations"]:
        by_dataset.setdefault(row["dataset_id"], {})[row["operation_seq"]] = row
    manifest = pinned("reports/data-go-kr/operation-manifest.json",
                      "bde9de6189933eff7d269bbf95a37cd8baa0c61f570fe47b13d1c2dfc896eeb7")
    entries = {row["operation_id"]: row for row in manifest["operations"]}
    registry = pinned("data/data-go-kr.registry.json", "68dd80aa372f9e0afcf30972f2a8799d18c014951af998b5e9f470ecc51ea8b9")
    operations = {}
    for dataset in registry:
        by_seq = by_dataset.get(dataset["id"], {})
        for index, op in enumerate(dataset["operations"] if by_seq else []):
            seq = op.get("source", {}).get("raw", {}).get("operation_seq")
            fact = by_seq.get(seq)
            if fact is None:
                continue
            op_id, _ = scope(dataset, op)
            if not values(dataset, op, fact) or dataset.get("smoke") or op.get("default_params"):
                raise ValueError("#998 fixture has an override or unproved catalogue facts")
            entry = entries[op_id]
            preimage = {"operation_manifest_requirements": entry["requirements"],
                        "registry_parameters": _parameter_contract(op, op["source"]["raw"])[0]}
            canonical = operation_contract(dataset, op, index, entry)
            if not canonical["contract_complete"] or digest(preimage) != canonical["parameter_contract_sha256"]:
                raise ValueError("#998 incomplete preimage")
            identity = f"data_go_kr:{dataset['id']}:{seq}"
            row = dict(fact, capture=proof["captures"][dataset["id"]], operation_name=op["name"])
            if identity in operations:
                raise ValueError("#998 duplicate identity")
            operations[identity] = FrozenOperation(identity, dataset["id"], op["endpoint"], op_id,
                                                   preimage, digest(preimage), row)
    if len(operations) != 435:
        raise ValueError("#998 cohort is not 435 operations")
    return operations


class FrozenSnapshotTest(unittest.TestCase):
    def test_native_preimages_reach_requiredness_without_synthesizing_fields(self):
        for identity, expected_digest, names in (
            ("data_go_kr:15154966:64641", "285d64a517c49a807c1cb34ad0ed75748c9b1126d0ec40798fecfc3281ed402e", {DATE, CODE, "pageNo", "numOfRows"}),
            ("data_go_kr:15154966:64640", "58ad8396719db0af4d6953facab3d465631dfb3eca19f2c31b68c2937dc8bfe4", {"pageNo", "numOfRows"}),
            ("data_go_kr:15157485:68005", "d7fdd1272bb18922dd49ba59759849b36e2e1673ff551896a956d4a9d5f9497e",
             {"pageNo", "numOfRows"}),
        ):
            with self.subTest(identity=identity):
                operation = frozen_operations()[identity]
                self.assertEqual(operation.digest, expected_digest)
                flags = {name: row["required"] for name, row in operation.source["parameters"].items()}
                flags_before = contract.canonical_json(operation.preimage)
                self.assertTrue(all("location" not in row and "auth" not in row
                                    for row in operation.preimage["operation_manifest_requirements"]["all_request_parameters"]))
                with self.assertRaisesRegex(contract._Blocked, "missing_official_query_scope") as exc:
                    contract._canonical_parameters(operation.preimage, operation.digest, None, None)
                self.assertEqual(exc.exception.status, "missing_evidence")
                selected, _ = contract._canonical_parameters(operation.preimage, operation.digest, flags, None)
                self.assertEqual(selected, names)
                self.assertEqual(contract.canonical_json(operation.preimage), flags_before)


def read_original_capture(capture_root, dataset_id):
    source = capture_root / "requiredness-downloads" / dataset_id / "page.html"
    if not source.is_file():
        source = capture_root / f"official-{dataset_id}" / "page.html"
    return source.read_bytes()


def portal_pair_fixture(operation, raw, date_kind, mutate=None, *, code_kind="code"):
    row = operation.source
    capture = dict(row["capture"])
    if mutate is not None:
        document = contract._requiredness_extractor().detail(raw, operation.dataset_id, capture)
        mutate(document, row["parameters"])
        start, end = capture["swagger_byte_range"]
        payload = html.escape(json.dumps(document, ensure_ascii=False)).replace("`", "&#96;").encode()
        raw = raw[:start] + payload + raw[end:]
        capture.update(swagger_byte_range=[start, start + len(payload)], sha256=hashlib.sha256(raw).hexdigest())
    slots = {DATE: date_kind, CODE: code_kind, "pageNo": "page", "numOfRows": "page_size"}
    f = Fixture(**slots)
    f.scope = (operation.identity, row["official_operation_id"], "v1", operation.operation_id, operation.digest)
    f.canonical = operation.preimage
    f.add("operation", parameters=slots, access="public_free_unrestricted", effect="reviewed_bounded_read_only",
          gate="unconditional_exact_query", method="GET", endpoint=operation.endpoint)
    f.add("joint", parameters=list(slots), mode="independent")
    for name in (DATE, CODE):
        if slots[name] == "date":
            f.date(parameter=name)
        else:
            f.code(parameter=name)
    f.add("rule", "pageNo", kind="page", minima=[1], maximum=10)
    f.add("rule", "numOfRows", kind="page_size", minima=[1], maximum=100)
    query = f.record("query", **{name: row[name] for name in ("parameters", "operation_pointer", "operation_name")},
                     capture=capture)
    query["captured_at"] = capture["retrieved_at"]
    f.pin("query", None, {"evidence": query}, source=raw,
          source_pointer="bytes:%d:%d" % tuple(capture["swagger_byte_range"]))
    f.refs["query", None] = replace(f.refs["query", None], source_url=capture["url"])
    return f


def assert_original_pair_blocks(capture_root):
    """Exercise full evaluation on an authentic source and adversarially modified copies."""
    operation = frozen_operations()["data_go_kr:15154966:64641"]
    raw = read_original_capture(capture_root, operation.dataset_id)

    def change(document, fields, *, description="기준일과 일치", mirror="기준일과 일치", updates=None, code_mirror=None):
        for name, fact in fields.items():
            pointer = fact["pointer"].removeprefix("#").removesuffix("/required")
            parameter = contract._pointer(document, pointer)
            if name == DATE:
                parameter["description"] = description
                for check in fact.get("corroborating_pointers", []):
                    contract._pointer(document, check.removeprefix("#").rsplit("/", 1)[0])["paramtrDc"] = mirror
            if name == CODE and code_mirror is not None:
                for check in fact.get("corroborating_pointers", []):
                    contract._pointer(document, check.removeprefix("#").rsplit("/", 1)[0])["paramtrDc"] = code_mirror
            parameter.update((updates or {}).get(name, {}))

    status = "이상 여부 코드(001: 정상, 002: 이상)"
    cases = [
        (None, "conflicting_date_operator"),
        (lambda d, f: change(d, f), None),
        (lambda d, f: change(d, f, mirror="기준일 이전"), "unproven_official_eq_semantics"),
        (lambda d, f: change(d, f, mirror="≠"), "unproven_official_eq_semantics"),
        (lambda d, f: change(d, f, code_mirror="≠"), "unproven_official_eq_semantics"),
        (lambda d, f: change(d, f, updates={CODE: {"description": "개방자치단체코드 ≠ 001"}}),
         "unproven_official_eq_semantics"),
        (lambda d, f: change(d, f, description=["기준일 미만"]), "malformed_official_parameter_description"),
        (lambda d, f: change(d, f, updates={CODE: {"enum": ["999"]}}), "official_value_constraint_conflict"),
        (lambda d, f: change(d, f, updates={DATE: {"enum": ["999"]}}), "official_value_constraint_conflict"),
        (lambda d, f: change(d, f, updates={"pageNo": {"type": "integer", "minimum": 2, "maximum": 10}}),
         "official_value_constraint_conflict"),
        (lambda d, f: change(d, f, updates={CODE: {"pattern": "[0-9]+"}}), "unsupported_official_value_constraint"),
        (lambda d, f: change(d, f, updates={CODE: {"description": status}}), "unproven_official_eq_semantics"),
        (lambda d, f: change(d, f, code_mirror=status), "unproven_official_eq_semantics"),
        (lambda d, f: change(d, f, updates={CODE: {"description": status}}, code_mirror=status), None),
    ]
    for text in ("기준일 < 20261201", "기준일 != 20261213", "기준일 ≠ 20261213", "기준일과 같지 않음",
                 "기준일(YYYYMMDD) 이전", "기준일과 일치 또는 이후", ""):
        cases.append((lambda d, f, text=text: change(d, f, description=text), "unproven_official_eq_semantics"))
    for date_kind, code_kind in (("date", "code"), ("code", "code"), ("date", "date"), ("code", "date")):
        for mutate, reason in cases:
            if (date_kind, code_kind) != ("date", "code") and reason in (
                    None, "official_value_constraint_conflict", "unsupported_official_value_constraint"):
                reason = "official_eq_kind_mismatch"
            f = portal_pair_fixture(operation, raw, date_kind, mutate, code_kind=code_kind)
            outcome, projection = f.run(project=True)
            if reason is None:
                if outcome["status"] != "derived_complete" or projection is None:
                    raise AssertionError("non-comparative code label rejected a synthetic admissible binding")
            elif outcome != {"status": "rejected", "reason": reason} or projection is not None:
                raise AssertionError(f"full source regression expected {reason}, got {outcome.get('reason', outcome['status'])}")


def replay_cohort(capture_root, prior_tsv, output):
    """Recheck every actual preimage and original source; never grant an operation review."""
    assert_original_pair_blocks(capture_root)
    prior = prior_tsv.read_bytes()
    if hashlib.sha256(prior).hexdigest() != "77e8c4471c5e94aebf31112742cbabc2cdee1dc86894ec970116e4751512451a":
        raise ValueError("historical pair census digest changed")
    pairs = {row["identity"] for row in csv.DictReader(prior.decode("utf-8").splitlines(), delimiter="\t")
             if DATE in row["slot_classes"] and CODE in row["slot_classes"]}
    operations = frozen_operations()
    if len(pairs) != 123 or not pairs <= operations.keys():
        raise ValueError("historical 123-pair cohort does not match the frozen set")
    table = []
    for identity, operation in sorted(operations.items()):
        row = operation.source
        capture = row["capture"]
        group = "date_admin_pair" if identity in pairs else "other_998"
        start, end = capture["swagger_byte_range"]
        disposition, scope_status = "rejected", "not_verified"
        try:
            raw = read_original_capture(capture_root, operation.dataset_id)
            flags, blockers, _ = contract._verified_query(operation.dataset_id, row["official_operation_id"],
                                                                  operation.endpoint, row, raw, capture["sha256"],
                                                                  capture["url"], f"bytes:{start}:{end}",
                                                              kinds={DATE: "date", CODE: "code"} if identity in pairs else {})
            mandatory, _ = contract._canonical_parameters(operation.preimage, operation.digest, flags, None)
            scope_status = "verified"
            if identity in pairs and not {DATE, CODE} <= mandatory:
                raise ValueError("required date/admin pair does not match the #998 proof")
            if blockers:
                reason = blockers[0]
            elif identity in pairs:
                reason = "missing_independent_date_operator"
            elif not mandatory:
                reason = "no_required_non_auth_parameters"
            else:
                reason = "missing_reviewed_operation_and_value_evidence"
        except FileNotFoundError:
            reason = "missing_original_source_bytes"
        except contract._Blocked as blocked:
            reason = blocked.reason
        table.append((identity, operation.operation_id, operation.digest, group, scope_status, disposition, reason,
                      capture["sha256"], row["operation_pointer"]))
    with output.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(("identity", "operation_id", "parameter_contract_sha256", "cohort", "scope", "disposition",
                         "reason", "source_sha256", "source_operation_pointer"))
        writer.writerows(table)
    for outcome, count in sorted(Counter((row[3], row[4], row[5], row[6]) for row in table).items()):
        print(*outcome, count, sep="\t")


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--replay-cohort":
        replay_cohort(*(Path(value).resolve() for value in sys.argv[2:]))
    else:
        unittest.main()
