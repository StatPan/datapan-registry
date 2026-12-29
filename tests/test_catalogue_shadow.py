import datetime as dt
import importlib
import json
import multiprocessing
import os
import signal
import zipfile
import subprocess
import textwrap
from pathlib import Path
from copy import deepcopy
from email.message import Message
from io import BytesIO
import sys
from unittest.mock import patch
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
shadow = importlib.import_module("reconcile-catalogue-shadow")
detail = importlib.import_module("catalogue_shadow_detail")
requiredness_contract = importlib.import_module("official_request_requiredness")
URL = "https://apis.data.go.kr/service/getStuff1"


def row(identity, title="title"):
    return {"id": identity, "title": title, "enrichment": "keep", "source": {"raw": {
        "list_title": title, "api_type": "REST"}}, "operations": [{"name": "getStuff", "endpoint": URL}]}


class ShadowTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.calls = []

    def fetch(self, identity, kind, absent, budget, **_):
        budget.get(URL, 0)
        self.calls.append(identity)
        return {"kind": "upstream_present"} if absent else {"kind": "rest", "operations": [
            {"url": URL, "verified_url": URL, "method": "GET"}]}

    def run_shadow(self, base, incoming, *, observation="a", digest="base", complete=True, budget=20, count=None, previous_count=0,
                   fresh=False, rotate=False, transport=lambda *_: (200, "", None), deadline=None,
                   observed_at="2026-12-09T04:49:10Z", requiredness=None):
        clock = [0]

        def sleep(delay):
            clock[0] += delay

        def setup_budget(maximum, debit, **kwargs):
            return detail.Budget(maximum, debit, transport, sleep=sleep, clock=lambda: clock[0], **kwargs)

        with patch.object(shadow, "Budget", setup_budget):
            return shadow.reconcile(self.root, shadow.rows_by_id(base), shadow.rows_by_id(incoming),
                                    {"snapshot": {"records": len(incoming) if count is None else count},
                                     "collection": {"complete": complete}, "baseline": {"records": previous_count}},
                                    {"observation_id": observation, "observed_at": observed_at},
                                    digest, budget, self.fetch, fresh=fresh, rotate=rotate, deadline=deadline,
                                    requiredness=requiredness)

    def read(self, name):
        return json.loads((self.root / name).read_bytes())

    def requiredness_fixture(self, identity):
        baseline = row(identity)
        op, = baseline["operations"]
        op.update(request_params=[{"name": "Want", "required": True}, {"name": "Skip", "required": False},
                                  {"name": "Unknown"}],
                  source={"system": "data.go.kr", "url": "official", "raw": {
                      **requiredness_contract.ADMITTED_ACCESS, "id": f"uddi:{identity}", "api_type": "REST",
                      "list_id": identity, "operation_seq": "5", "operation_url": URL, "operation_nm": op["name"]}})
        operation_id, scope = requiredness_contract.scope(baseline, op)
        proof = {"5": {"operation_id": operation_id, "scope_sha256": scope,
                       "parameters": {"Want": {"required": True}, "Skip": {"required": False}}}}
        incoming = deepcopy(baseline)
        for param in incoming["operations"][0]["request_params"]:
            param.pop("required", None)
        return baseline, incoming, proof

    def test_attached_rotation_uses_exact_proof_without_manufacturing_delta(self):
        baseline, incoming, proof = self.requiredness_fixture("1")
        changed = row("2")
        report = self.run_shadow([baseline, changed], [incoming, row("2", "changed")], fresh=True,
                                 rotate=True, requiredness={"1": proof})
        self.assertEqual(self.calls, ["2", "1"])
        self.assertEqual(set(report["per_id"]), {"2"})
        self.assertEqual(self.read(shadow.ROTATION_REPORT)["per_id"]["1"]["status"], "verified_unchanged")
        self.assertEqual(self.read("candidate.registry.json")[0], baseline)
        self.assertNotIn("required", incoming["operations"][0]["request_params"][2])

    def test_delta_diagnostic_checks_observed_proof_without_changing_promotion(self):
        baseline, _, proof = self.requiredness_fixture("1")
        incoming = deepcopy(baseline)  # Explicit flags still match the pinned proof.
        incoming["operations"][0]["source"]["url"] = "different_proof_scope"
        shadow.raw(incoming)["list_title"] = "changed"
        base, observed, proofs = {"1": baseline}, {"1": incoming}, {"1": proof}

        original_root = self.root
        self.root = original_root / "promotion"
        original = self.run_shadow([baseline], [incoming], fresh=True, requiredness=proofs)
        shadow.promotion_report(self.root, original, base)
        expected_candidate = (self.root / "candidate.registry.json").read_bytes()
        expected_promotion = self.read("promotion-diff.json")["1"]["after"]

        self.root = original_root / "attached"
        attached = self.run_shadow([baseline], [incoming], fresh=True, rotate=True, requiredness=proofs)
        shadow.promotion_report(self.root, attached, base)
        self.assertEqual((self.root / "candidate.registry.json").read_bytes(), expected_candidate)
        self.assertEqual(self.read("promotion-diff.json")["1"]["after"], expected_promotion)
        self.assertEqual(attached["per_id"]["1"]["disposition"], "verified_update")
        linked = self.read(shadow.ROTATION_REPORT)["per_id"]["1"]
        self.assertEqual(linked["phase"], "delta")

        self.root = original_root / "standalone"
        self.root.mkdir()
        rotation = shadow.DetailRotation(self.root, attached["observation"], usable_list=True)
        budget = detail.Budget(None, lambda: None, lambda *_: (200, "", None))
        standalone = shadow.rotate_details(rotation, base, observed, budget, self.fetch, set(), {},
                                           requiredness=proofs)["per_id"]["1"]
        expected = ("unverified", "official_requiredness_scope_requires_review")
        self.assertEqual((standalone["status"], standalone.get("reason")), expected)
        self.assertEqual((linked["status"], linked.get("reason")), expected)

    def test_standalone_rotation_classifies_mixed_proof_and_resumes_cursor(self):
        base, observed, proofs = {}, {}, {}
        for identity in ("1", "2", "3"):
            base[identity], observed[identity], proofs[identity] = self.requiredness_fixture(identity)
        observed["2"]["operations"][0]["request_params"][0]["required"] = False
        observed["3"]["operations"][0]["source"]["url"] = "different_proof_scope"
        observed["4"] = base["4"] = row("4")
        before = deepcopy((base, observed))
        for observation, maximum in (("a", 2), ("b", None)):
            proof = {"observation_id": observation, "observed_at": "2026-12-09T04:49:10Z"}
            rotation = shadow.DetailRotation(self.root, proof, usable_list=True)
            budget = detail.Budget(maximum, lambda: None, lambda *_: (200, "", None), sleep=lambda _: None)
            report = shadow.rotate_details(rotation, base, observed, budget, self.fetch, set(), {},
                                           requiredness=proofs)
            if observation == "a":
                self.assertEqual((report["attempted"], report["remaining"]), (2, 2))
        outcomes = report["per_id"]
        self.assertEqual((report["cycle"], report["attempted"], report["remaining"]), (1, 4, 0))
        self.assertEqual(outcomes["1"]["status"], "verified_unchanged")
        self.assertEqual(outcomes["4"]["status"], "verified_unchanged")
        for identity in ("2", "3"):
            self.assertEqual((outcomes[identity]["status"], outcomes[identity]["reason"]),
                             ("unverified", "official_requiredness_scope_requires_review"))
        self.assertCountEqual(self.calls, base)
        self.assertEqual((base, observed), before)
        self.assertFalse((self.root / "candidate.registry.json").exists())
        self.assertFalse((self.root / "promotion-diff.json").exists())

    def test_workflow_restores_cursor_past_a_full_page_of_dry_runs(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/catalogue-reconcile-shadow.yml").read_text()
        step = workflow.split("      - name: Restore the latest trusted detail rotation cursor\n", 1)[1]
        restore = textwrap.dedent(step.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0])
        common = {"head_repository": {"full_name": "test/repo"}, "repository": {"full_name": "test/repo"},
                  "path": ".github/workflows/catalogue-reconcile-shadow.yml", "run_attempt": 1}
        dry_runs = [{**common, "id": 1000 - i, "event": "workflow_dispatch",
                     "display_title": "Catalogue shadow dry run"} for i in range(100)]
        for page, rows in enumerate((dry_runs, [{**common, "id": 900, "event": "schedule"}]), 1):
            (self.root / f"page-{page}.json").write_text(json.dumps({"total_count": 101, "workflow_runs": rows}))
        mock = r"""
        gh() {
          case "$*" in
            'api --paginate -X GET '*'/runs '*'-f created=>='*)
              jq -r "${@: -1}" "$RUNNER_TEMP/page-1.json" "$RUNNER_TEMP/page-2.json";;
            'api --paginate repos/test/repo/actions/runs/900/artifacts?'*)
              printf 'catalogue-detail-rotation-900-1\t2026-12-13T02:00:00Z\t901\n';;
            'run download 900 -n catalogue-detail-rotation-900-1 -D '*)
              mkdir -p "$7"; echo restored > "$7/detail-rotation-cursor.jsonl";;
            *) return 99;;  # Any per-run request for a dry run fails the test.
          esac
        }
        python() { grep -qx restored "${@: -1}"; }
        """
        out = self.root / "rotation-output"
        env = {**os.environ, "GITHUB_REPOSITORY": "test/repo", "GITHUB_REF_NAME": "main", "GITHUB_RUN_ID": "2000",
               "GITHUB_RUN_ATTEMPT": "1", "RUNNER_TEMP": str(self.root), "OUTPUT": str(out)}
        subprocess.run(["bash", "-c", textwrap.dedent(mock) + restore], env=env, check=True)
        cursor = out / shadow.ROTATION_CURSOR
        self.assertEqual(cursor.read_text(), "restored\n")

        cursor.unlink()
        (self.root / "page-1.json").write_text(json.dumps({"total_count": 1000, "workflow_runs": dry_runs}))
        capped = subprocess.run(["bash", "-c", textwrap.dedent(mock) + restore], env=env, check=False)
        self.assertNotEqual(capped.returncode, 0)
        self.assertFalse(cursor.exists())

    def test_rotation_resumes_across_observations_and_never_counts_omissions(self):
        rows = [row(str(i)) for i in range(1, 6)]
        for item in rows:
            shadow.raw(item["operations"][0])["operation_url"] = URL
        self.run_shadow(rows, rows, fresh=True, rotate=True, budget=None, deadline=2)
        first = self.read(shadow.ROTATION_REPORT)
        self.assertEqual((first["attempted"], first["remaining"], first["stop_reason"]), (2, 3, "wall_time"))
        self.assertEqual(first["counts"]["verified_unchanged"], 2)
        self.assertEqual(first["rotation_portal_slots_at_start"], 2)
        omitted = self.calls[0]
        latest = [item for item in rows if item["id"] != omitted]
        self.run_shadow(latest, latest, fresh=True, rotate=True, observation="b", budget=10)
        second = self.read(shadow.ROTATION_REPORT)
        self.assertNotIn(omitted, second["per_id"])
        self.assertEqual((second["cycle"], second["attempted"], second["remaining"]), (1, 4, 0))
        self.assertEqual(len(set(self.calls)), len(self.calls))
        self.assertIsNotNone(second["cycle_completed_at"])
        self.run_shadow(latest, latest, fresh=True, rotate=True, observation="b", budget=10)
        self.assertEqual(len(self.calls), 5)
        self.run_shadow(latest, latest, fresh=True, rotate=True, observation="c", budget=1)
        self.assertEqual(self.read(shadow.ROTATION_REPORT)["cycle"], 2)

    def test_delta_first_and_rotation_has_no_promotion_authority(self):
        stable, changed = row("1"), row("2")
        base = [stable, changed, row("3")]
        incoming = [stable, row("2", "changed")]
        self.run_shadow(base, incoming, fresh=True, rotate=True, budget=2)
        self.assertEqual(set(self.calls), {"2", "3"})  # Both promotion deltas before stable.
        first = self.read(shadow.ROTATION_REPORT)
        self.assertEqual(first["delta_attempted"], 2)
        self.assertNotIn("3", first["per_id"])
        self.assertEqual(first["per_id"]["1"]["status"], "not_attempted")
        report = self.run_shadow(base, incoming, fresh=True, rotate=True, budget=2)
        shadow.promotion_report(self.root, report, shadow.rows_by_id(base))
        self.assertEqual(self.calls[-1], "1")
        self.assertEqual(set(report["per_id"]), {"2", "3"})
        self.assertEqual(set(self.read("promotion-diff.json")), {"2"})
        self.assertEqual(self.read("candidate.registry.json")[0], stable)
        self.assertEqual(self.read(shadow.ROTATION_REPORT)["per_id"]["1"]["status"], "verified_unchanged")
        self.assertEqual(self.read("checkpoint.json")["requests"], 2)
        self.assertEqual(len(list((self.root / "details").glob("*.json"))), 2)

    def test_rotation_new_ids_join_behind_existing_queue(self):
        rows = [row("1"), row("2"), row("3")]
        self.run_shadow(rows, rows, fresh=True, rotate=True, budget=1)
        later = [*rows, row("4")]
        self.run_shadow(later, later, fresh=True, rotate=True, observation="b", budget=2)
        self.assertEqual(set(self.calls), {"1", "2", "3"})
        self.assertEqual(self.read(shadow.ROTATION_REPORT)["per_id"]["4"]["status"], "not_attempted")

    def test_rotation_deadline_during_accounting_leaves_row_queued(self):
        rows = [row("1")]
        proof = {"observation_id": "a", "observed_at": "2026-12-09T04:49:10Z"}
        cursor = shadow.DetailRotation(self.root, proof, usable_list=True)
        now = [0]
        requests = []
        budget = detail.Budget(None, lambda: None, lambda *_: requests.append(True),
                               clock=lambda: now[0], deadline=1)
        begin = cursor.begin

        def slow_begin(identity):
            begin(identity)
            now[0] = 1

        with patch.object(cursor, "begin", slow_begin):
            report = shadow.rotate_details(cursor, {"1": rows[0]}, {"1": rows[0]}, budget,
                                           self.fetch, set(), {})
        self.assertEqual((report["attempted"], report["remaining"], report["cycle_completed_at"]), (0, 1, None))
        self.assertEqual(requests, [])
        self.run_shadow(rows, rows, fresh=True, rotate=True)
        self.assertEqual(self.calls, ["1"])

    def test_rotation_yields_to_aged_promotion_replay(self):
        now = dt.datetime(2026, 12, 13, tzinfo=dt.timezone.utc)
        budget = detail.Budget(None, lambda: None, clock=lambda: 100, deadline=3700)
        results = {"1": {"disposition": "verified_update",
                         "verified_at": (now - dt.timedelta(hours=23, minutes=30)).isoformat()},
                   "2": {"disposition": "retry_pending"}}
        self.assertTrue(shadow.reserve_promotion_freshness(budget, results, now=now))
        self.assertEqual(budget.remaining_portal_slots(), 0)
        self.assertEqual(results["1"]["disposition"], "verified_update")

    def test_deeply_nested_portal_json_is_classified_without_losing_delta(self):
        stable, prior = row("1"), row("2")
        normal = self.fetch

        def fetch(identity, kind, absent, budget, **kwargs):
            if identity == "1":
                return detail.fetch_detail(identity, kind, absent, budget, **kwargs)
            return normal(identity, kind, absent, budget, **kwargs)

        self.fetch = fetch
        report = self.run_shadow([stable, prior], [stable, row("2", "changed")], fresh=True, rotate=True,
                                 transport=lambda *_: (200, "[" * 15000 + "]" * 15000, None))
        shadow.promotion_report(self.root, report, {"1": stable, "2": prior})
        self.assertEqual(set(self.read("promotion-diff.json")), {"2"})
        self.assertEqual(self.read(shadow.ROTATION_REPORT)["unverified_by_reason"], {"catalog_invalid_json": 1})

    def test_rotation_recovers_open_attempt_without_repeating_it(self):
        proof = {"observation_id": "a", "observed_at": "2026-12-09T04:49:10Z"}
        cursor = shadow.DetailRotation(self.root, proof, usable_list=True)
        cursor.begin("1")  # Simulate process loss before the outcome can be appended.
        rows = [row("1"), row("2")]
        self.run_shadow(rows, rows, fresh=True, rotate=True)
        self.assertEqual(self.calls, ["2"])
        status = self.read(shadow.ROTATION_REPORT)["per_id"]["1"]
        self.assertEqual((status["status"], status["reason"], status["requests"]),
                         ("incomplete", "attempt_interrupted", None))

    def test_rotation_does_not_rollback_or_restart_on_older_observation(self):
        stable = row("1")
        self.run_shadow([stable], [stable], fresh=True, rotate=True, observation="b",
                        observed_at="2026-12-10T04:49:10Z")
        cursor = (self.root / shadow.ROTATION_CURSOR).read_bytes()
        self.run_shadow([stable], [stable], fresh=True, rotate=True, observation="a")
        self.assertEqual(self.read(shadow.ROTATION_REPORT)["stop_reason"], "older_observation")
        self.assertEqual((self.root / shadow.ROTATION_CURSOR).read_bytes(), cursor)
        self.assertEqual(self.calls, ["1"])

    def test_rotation_drift_does_not_edit_stable_rows(self):
        stable = row("1")
        fetch = self.fetch

        def drift(identity, kind, absent, budget, **kwargs):
            record = fetch(identity, kind, absent, budget, **kwargs)
            record["operations"][0]["verified_url"] = "https://apis.data.go.kr/unlisted"
            return record

        self.fetch = drift
        report = self.run_shadow([stable], [stable], fresh=True, rotate=True)
        self.assertEqual(report["per_id"], {})
        self.assertEqual(self.read("candidate.registry.json"), [stable])
        self.assertEqual(self.read(shadow.ROTATION_REPORT)["unverified_by_reason"], {"detail_differs_from_canonical": 1})

    def test_rotation_rejects_partial_list_without_erasing_cursor(self):
        rows = [row("1"), row("2")]
        self.run_shadow(rows, rows, fresh=True, rotate=True, budget=1)
        cursor = (self.root / shadow.ROTATION_CURSOR).read_bytes()
        self.run_shadow(rows, rows[:1], fresh=True, rotate=True, observation="b", complete=False)
        self.assertEqual(self.read(shadow.ROTATION_REPORT)["stop_reason"], "incomplete_list")
        self.assertEqual((self.root / shadow.ROTATION_CURSOR).read_bytes(), cursor)
        self.assertEqual(len(self.calls), 1)

    def test_rotation_throttle_stops_all_later_requests(self):
        rows = [row("1"), row("2")]
        requests = []

        def throttle(url, _):
            requests.append(url)
            return 429, "do not expose the body", "10"

        self.run_shadow(rows, rows, fresh=True, rotate=True, transport=throttle)
        result = self.read(shadow.ROTATION_REPORT)
        self.assertEqual((result["attempted"], result["remaining"], result["stop_reason"]),
                         (1, 1, "upstream_throttled"))
        self.assertEqual(result["unverified_by_reason"], {"upstream_throttled": 1})
        self.assertEqual(requests, [URL])

    def test_rotation_mid_detail_timeout_preserves_outcome_and_resumes(self):
        rows = [row("1"), row("2")]
        original_fetch = self.fetch

        def fetch(identity, kind, absent, budget, **kwargs):
            value = original_fetch(identity, kind, absent, budget, **kwargs)
            budget.get(URL, 0)
            return value

        self.fetch = fetch
        self.run_shadow(rows, rows, fresh=True, rotate=True, budget=None, deadline=1)
        first_attempt = self.calls[0]
        result = self.read(shadow.ROTATION_REPORT)
        self.assertEqual(result["per_id"][first_attempt]["status"], "incomplete")
        self.assertEqual(result["per_id"][first_attempt]["reason"], "wall_time")
        cursor = self.root / shadow.ROTATION_CURSOR
        with cursor.open("ab") as output:
            output.write(b'{"partial')
        self.run_shadow(rows, rows, fresh=True, rotate=True, observation="b", budget=2)
        self.assertEqual(len(set(self.calls)), 2)
        self.assertEqual(self.read(shadow.ROTATION_REPORT)["remaining"], 0)

    def test_diagnostic_rights_and_exception_text_never_change_candidate(self):
        baseline, observed = row("1"), row("1")
        baseline["rights"] = {"policy": "byo_local_only"}
        observed["rights"] = {"policy": "hosted_pack_ok"}
        report = self.run_shadow([baseline], [observed], fresh=True, rotate=True)
        self.assertEqual(report["per_id"], {})
        self.assertEqual(self.read(shadow.ROTATION_REPORT)["unverified_by_reason"], {"license_or_rights_change": 1})
        self.assertEqual(self.read("candidate.registry.json"), [baseline])
        self.assertEqual(shadow.rotation_reason("sensitive upstream response"), "unclassified_detail_failure")

    def test_resume_uses_pinned_collector_even_when_a_newer_observation_exists(self):
        collector = importlib.import_module("catalogue_shadow_input")
        old = {"id": 41, "run_started_at": "2026-12-11T23:00:00Z"}
        new = {"id": 42, "run_started_at": "2026-12-12T13:00:00Z"}
        with patch.object(collector.handoff, "_run_rows", return_value=(10, [new, old])), \
                patch.object(collector.handoff, "_trusted_completed_summary", return_value=True), \
                patch.object(collector.handoff, "gh_api_json", return_value={"artifacts": [
                    {"name": "upstream-catalog-refresh-41", "expired": False}]}), \
                patch.object(collector.handoff, "_exact_observation", side_effect=ValueError("stop after selection")) as exact:
            with self.assertRaisesRegex(ValueError, "stop after selection"):
                collector.latest_observation("StatPan/datapan-registry", "main", "41")
            self.assertEqual(exact.call_args.args[1], old)

    def test_promotion_report_marks_unchanged_pending_set(self):
        updated = row("1", "new")
        report = self.run_shadow([row("1")], [updated], budget=0)
        baseline = {"1": row("1")}
        shadow.promotion_report(self.root, report, baseline, deepcopy(report))
        self.assertTrue(report["pending_unchanged"])
        shadow.promotion_report(self.root, report, baseline, {
            "key": report["key"], "per_id": {"2": {"disposition": "retry_pending"}},
        })
        self.assertFalse(report["pending_unchanged"])

    def test_list_diff_ignores_volatile_and_curated_data(self):
        baseline = row("1")
        updated = row("1")
        updated["enrichment"] = "different"
        shadow.raw(updated)["request_cnt"] = 42
        self.assertEqual(shadow.list_diff({"1": baseline}, {"1": updated}), {})
        self.assertEqual(shadow.list_diff({"1": baseline, "2": row("2")},
                                          {"1": row("1", "new"), "3": row("3")}),
                         {"1": "changed", "2": "possibly_removed", "3": "added"})

    def test_date_unicode_keywords_and_approval(self):
        baseline = row("1", "café station")
        updated = row("1", "cafe\u0301  station")
        shadow.raw(baseline).update(updated_at="2025-01-01", keywords="alpha,beta")
        shadow.raw(updated).update(updated_at="2026-01-01", keywords=" beta, alpha , ")
        self.assertEqual(shadow.list_diff({"1": baseline}, {"1": updated}), {})
        shadow.raw(baseline)["is_confirmed_for_dev_nm"] = "자동승인"
        shadow.raw(updated)["is_confirmed_for_dev_nm"] = "심의승인"
        self.assertEqual(shadow.list_diff({"1": baseline}, {"1": updated}), {"1": "changed"})

    def test_count_match_cannot_establish_completeness_or_delete(self):
        def marker(*_, **__):
            return {"kind": "upstream_missing"}

        self.fetch = marker
        base = [row(str(i)) for i in range(1000)]
        report = self.run_shadow(base, base[:950], complete=None, budget=100)
        self.assertEqual((report["status"], report["list_integrity"], report["list_completeness"]),
                         ("pending", "count_matched", "unknown"))
        self.assertEqual(sum(item["disposition"] == "needs_review" and item["list_diff"] == "possibly_removed"
                             for item in report["per_id"].values()), 50)
        self.assertEqual(len(self.read("candidate.registry.json")), 1000)

    def test_replay_drains_actionable_work_without_repeating_review_or_retention(self):
        live = self.fetch

        def fetch(identity, kind, absent, budget, **_):
            if identity == "3":
                budget.get(URL, 0)
                self.calls.append(identity)
                raise detail.Unverified("unsupported_detail_kind")
            return live(identity, kind, absent, budget)

        self.fetch = fetch
        first = self.run_shadow([row("1")], [row("2"), row("3")], budget=2)
        self.assertEqual(first["pending"], 1)
        second = self.run_shadow([row("1")], [row("2"), row("3")], budget=1)
        third = self.run_shadow([row("1")], [row("2"), row("3")], budget=1)
        self.assertEqual(second["dispositions"], {"checked_retained": 1, "verified_update": 1, "needs_review": 1})
        self.assertEqual(second["per_id"], third["per_id"])
        self.assertEqual(third["requests_used"], 0)
        self.assertEqual(sorted(self.calls), ["1", "2", "3"])

    def test_known_link_reports_unsupported_even_without_request_budget(self):
        incoming = row("1")
        shadow.raw(incoming)["api_type"] = "LINK"
        report = self.run_shadow([], [incoming], budget=0)
        self.assertEqual((report["pending"], report["requests_used"], report["dispositions"]),
                         (0, 0, {"unsupported_coverage": 1}))

    def test_first_throttle_stops_global_budget(self):
        sent = []
        now = [0]

        def send(url, _limit):
            sent.append((url, now[0]))
            return 429, "", "3"

        def sleep(delay):
            now[0] += delay

        budget = detail.Budget(5, lambda: None, send, clock=lambda: now[0], sleep=sleep)
        with self.assertRaises(detail.Throttled):
            budget.get(URL, 1024)
        with self.assertRaises(detail.Throttled):
            budget.get("https://www.data.go.kr", 1024)
        self.assertEqual(sent, [(URL, 0)])

    def test_per_host_pacing_for_successful_requests(self):
        now, starts = [0], []

        def send(url, _limit):
            starts.append(now[0])
            return 200, "", None

        def sleep(delay):
            now[0] += delay

        budget = detail.Budget(4, lambda: None, send, clock=lambda: now[0], sleep=sleep)
        for url in (URL, "https://www.data.go.kr/", URL, URL):
            budget.get(url, 1024)
        self.assertEqual(starts, [0, 0, 1, 2])

    def test_catalog_missing_and_conflicting_identifiers(self):
        for identity, reason in ((None, "missing"), ("2", "conflicting")):
            budget = detail.Budget(1, lambda: None, lambda *_: (200, json.dumps({
                "@type": "Dataset", "identifier": identity}), None))
            with self.assertRaisesRegex(detail.Unverified, f"catalog_identity_{reason}"):
                detail.fetch_detail("1", "REST", True, budget)

    def test_conflicting_method_and_new_required_parameter_preserve_canonical(self):
        base = row("1")
        base["operations"][0].update(http_method="GET", request_params=[])
        upstream = deepcopy(base)
        upstream["operations"][0]["http_method"] = "POST"
        live = {"kind": "rest", "operations": [{"method": "POST", "url": URL, "verified_url": URL}]}
        with self.assertRaisesRegex(detail.Unverified, "not_representable"):
            shadow.apply_detail(base, upstream, live)
        del base["operations"][0]["http_method"]
        with self.assertRaisesRegex(detail.Unverified, "not_representable"):
            shadow.apply_detail(None, upstream, live)
        live["operations"][0]["method"] = upstream["operations"][0]["http_method"] = "GET"
        upstream["operations"][0]["request_params"] = [{"name": "key", "required": True}]
        with self.assertRaisesRegex(detail.Unverified, "parameter_contract"):
            shadow.apply_detail(base, upstream, live)
        self.assertEqual(base["operations"][0]["request_params"], [])

    def test_document_pins_allow_additions_but_require_each_original_identity_once(self):
        baseline = row("1")
        operations = baseline["operations"] = [
            {"name": "getStuff", "endpoint": URL + key,
             "source": {"system": "data.go.kr", "raw": {"operation_seq": key}}}
            for key in ("10", "11")
        ]
        manifest = importlib.import_module("generate-data-go-kr-operation-manifest")
        pins = {"1": {op["operation_id"] for op in manifest.project_operations([baseline])[0]}}
        extra = dict(operations[0], endpoint=URL + "new", source={"raw": {"operation_seq": "12"}})
        shadow.check_documented_operations(dict(baseline, title="updated", operations=[extra, *reversed(operations)]), pins)
        for change in ({"endpoint": URL}, {"name": "renamed"}, {"source": {}}):
            with self.subTest(change=change), self.assertRaisesRegex(shadow.Unverified, "operation_document_requires_review"):
                shadow.check_documented_operations(dict(baseline, operations=[operations[0], dict(operations[1], **change)]), pins)
        for group in (operations[:1], operations + operations[:1]):
            with self.assertRaisesRegex(shadow.Unverified, "operation_document_requires_review"):
                shadow.check_documented_operations(dict(baseline, operations=group), pins)

    def test_pinned_route_replacement_holds_only_affected_dataset(self):
        baseline = row("1")
        op = baseline["operations"][0]
        op["source"] = {"system": "data.go.kr", "raw": {"operation_seq": "10"}}
        manifest = importlib.import_module("generate-data-go-kr-operation-manifest")
        pinned = manifest.project_operations([baseline])[0][0]["operation_id"]
        replacement = deepcopy(baseline)
        changed = replacement["operations"][0]
        changed["endpoint"] = URL + "V2"
        changed["source"]["raw"]["operation_seq"] = "11"
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        documents = Path(folder.name)
        evidence = shadow.encode({"identity": {"source_id": "data_go_kr", "dataset_id": "1", "operation_id": pinned}})
        path = documents / "1-10.json"
        path.write_bytes(evidence)

        def fetch(identity, *args, list_operations):
            url = changed["endpoint"] if identity == "1" else URL
            return {"kind": "rest", "operations": [{"method": "GET", "url": url, "verified_url": url}]}

        self.fetch = fetch
        with patch.object(shadow, "DOCUMENTS", documents):
            report = self.run_shadow([baseline, row("2")], [replacement, row("2", "new")], fresh=True)
        first, second = self.read("candidate.registry.json")
        self.assertEqual(first, baseline)
        self.assertEqual(report["per_id"]["1"]["disposition"], "needs_review")
        self.assertEqual(report["per_id"]["1"]["reason"], "operation_document_requires_review")
        self.assertEqual(report["per_id"]["2"]["disposition"], "verified_update")
        self.assertEqual(second["title"], "new")
        self.assertEqual(path.read_bytes(), evidence)
        with patch.object(shadow, "documented_operations", return_value={"3": {pinned}}):
            retry = self.run_shadow([baseline, row("2")], [replacement, row("2", "new")], fresh=True)
        self.assertEqual(retry["per_id"]["1"]["disposition"], "verified_update")

    def test_fresh_route_and_count_migration_uses_upstream_specs_and_audits(self):
        baseline = row("1")
        upstream = deepcopy(baseline)
        alternate = URL.replace("/service/", "/other/")
        upstream["operations"] = [
            {"endpoint": alternate, "name": "replacement", "request_params": [{"name": "new"}],
             "response_params": [{"name": "result"}]},
            {"endpoint": alternate + "List", "name": "second"},
        ]
        live = {"kind": "rest", "operations": [
            {"method": "GET", "url": op["endpoint"], "verified_url": op["endpoint"]}
            for op in upstream["operations"]]}

        def fetch(*_, list_operations):
            self.assertEqual(list_operations, shadow.operation_urls(upstream))
            return live

        self.fetch = fetch
        report = self.run_shadow([baseline], [upstream], fresh=True)
        candidate, = self.read("candidate.registry.json")
        self.assertEqual(candidate["operations"], upstream["operations"])
        self.assertEqual(report["per_id"]["1"]["disposition"], "verified_update")
        self.assertEqual(report["per_id"]["1"]["route_migration"], {
            "before": [("GET", URL)], "after": [("GET", alternate), ("GET", alternate + "List")],
        })
        shadow.promotion_report(self.root, report, {"1": baseline})
        self.assertIn("Verified route migrations (1)", (self.root / "holds.md").read_text())
        self.assertIn("1", self.read("promotion-diff.json"))

        # A matching alias is not the same as an actually probed new URL.
        live["operations"][0]["verified_url"] += "Unlisted"
        with self.assertRaisesRegex(detail.Unverified, "identity"):
            shadow.apply_detail(baseline, upstream, live)
        live["operations"][0]["verified_url"] = alternate
        live["operations"].pop()
        with self.assertRaisesRegex(detail.Unverified, "identity"):
            shadow.apply_detail(baseline, upstream, live)

    def test_scheme_upgrade_is_gateway_only_and_keeps_same_route_review(self):
        for host in ("apis.data.go.kr", "openapi.epost.go.kr"):
            with self.subTest(host=host):
                before, after = f"http://{host}/service/getStuff1", f"https://{host}/service/getStuff1"
                baseline, upstream = row("1"), row("1")
                baseline["operations"][0]["endpoint"] = before
                upstream["operations"][0]["endpoint"] = after
                live = {"kind": "rest", "operations": [{"method": "GET", "url": after, "verified_url": after}]}
                if host != "apis.data.go.kr":
                    with self.assertRaisesRegex(detail.Unverified, "identity"):
                        shadow.apply_detail(baseline, upstream, live)
                    continue
                self.fetch = lambda *_, **__: live
                report = self.run_shadow([baseline], [upstream], fresh=True)
                self.assertEqual(report["per_id"]["1"]["route_migration"], {
                    "before": [("GET", before)], "after": [("GET", after)],
                })
                self.assertEqual(self.read("candidate.registry.json")[0]["operations"][0]["endpoint"], after)
                upstream["operations"][0]["request_params"] = [{"name": "new", "required": True}]
                with self.assertRaisesRegex(detail.Unverified, "parameter_contract"):
                    shadow.apply_detail(baseline, upstream, live)

    def test_duplicate_gateway_routes_are_not_one_to_one(self):
        baseline, upstream = row("1"), row("1")
        migrated = URL + "New"
        upstream["operations"] = [{"endpoint": migrated}, {"endpoint": migrated.replace("https:", "http:")}]
        live = {"kind": "rest", "operations": [{"method": "GET", "url": migrated, "verified_url": migrated}]}
        with self.assertRaisesRegex(detail.Unverified, "identity"):
            shadow.apply_detail(baseline, upstream, live)

    def test_wadl_descriptor_is_not_an_operation_inventory(self):
        baseline, upstream = row("1"), row("1")
        upstream["operations"][0]["endpoint"] = URL.rsplit("/", 1)[0] + "?_wadl&type=xml"
        live = {"kind": "rest", "operations": [{"method": "GET", "url": URL, "verified_url": URL}]}
        with self.assertRaisesRegex(detail.Unverified, "identity"):
            shadow.apply_detail(baseline, upstream, live)

    def test_incomplete_list_leaves_candidate_unchanged(self):
        for flag, count, previous in ((False, 1, 0), (True, 12, 0)):
            result = self.run_shadow([row("1")], [row("2")], complete=flag, count=count, previous_count=previous)
            self.assertEqual(self.read("candidate.registry.json"), [row("1")])
            self.assertEqual((result["status"], result["pending"], result["requests_used"]), ("pending", 2, 0))

    def test_absence_with_direct_presence_is_checked_and_retained(self):
        result = self.run_shadow([row("1"), row("2")], [row("2", "changed")])
        self.assertEqual(result["per_id"]["1"]["disposition"], "checked_retained")
        self.assertEqual(result["status"], "pending")
        self.assertEqual(self.read("candidate.registry.json")[0], row("1"))
        self.assertEqual(self.read("candidate.registry.json")[1]["enrichment"], "keep")
        self.assertIn("discovery", result["consumer_impact"])

    def test_resume_budget_deterministic_candidate_and_reuses_verified_details(self):
        incoming = [row(str(i)) for i in range(3)]
        first = self.run_shadow([], incoming, budget=1)
        self.assertEqual((first["requests_used"], first["pending"]), (1, 2))
        second = self.run_shadow([], incoming, budget=2)
        self.assertEqual((second["requests_used"], second["requests_total"], second["status"]), (2, 3, "pending"))
        third = self.run_shadow([], list(reversed(incoming)), budget=0)
        self.assertEqual(third["candidate_sha256"], second["candidate_sha256"])
        self.assertEqual(second["per_id"], third["per_id"])
        self.assertEqual(third["requests_total"], 3)
        self.assertEqual(len(self.calls), 3)

    def test_different_resume_key_keeps_old_checkpoint_without_reusing_it(self):
        incoming = [row("1")]
        first = self.run_shadow([], incoming)
        second = self.run_shadow([], incoming, digest="new-base")
        self.assertEqual(first["key"], self.read("previous-checkpoint.json")["key"])
        self.assertEqual((second["requests_used"], second["requests_total"], second["cache_hits"]), (0, 0, 1))
        third = self.run_shadow([], incoming, observation="b", digest="new-base")
        self.assertEqual(second["key"], self.read("previous-checkpoint.json")["key"])
        self.assertEqual(third["requests_total"], 1)

    def test_stale_or_corrupt_cache_is_a_miss_not_quarantine(self):
        incoming = [row("1")]
        result = self.run_shadow([], incoming)
        address = result["per_id"]["1"]["detail_sha256"]
        path = self.root / "details" / f"{address}.json"
        record = json.loads(path.read_bytes())
        record["verified_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=15)).isoformat()
        stale = shadow.digest(shadow.encode(record))
        shadow.write(self.root / "details" / f"{stale}.json", record)
        path.write_bytes(b"corrupt")
        result = self.run_shadow([], incoming)
        self.assertEqual((result["pending"], result["requests_used"], result["cache_hits"]), (0, 1, 0))
        self.assertFalse(path.exists())
        self.assertFalse((self.root / "details" / f"{stale}.json").exists())

    def test_cross_observation_cache_resumes_verified_details_not_queue_state(self):
        incoming = [row("1"), row("2")]
        for item in incoming:
            shadow.raw(item)["updated_at"] = "2026-12-01"
        first = self.run_shadow([], incoming, budget=1)
        for item in incoming:
            shadow.raw(item)["request_cnt"] = 5
        second = self.run_shadow([], incoming, observation="next", budget=1)
        self.assertEqual((first["pending"], second["pending"], second["requests_total"], second["cache_hits"]),
                         (1, 0, 1, 1))
        self.assertEqual(first["key"], self.read("previous-checkpoint.json")["key"])
        shadow.raw(incoming[0])["updated_at"] = "2026-12-11"
        third = self.run_shadow([], incoming, observation="third", budget=1)
        self.assertEqual((third["requests_used"], third["cache_hits"]), (1, 1))

    def test_emitted_discovery_projection_replaces_source_terms_and_retains_curated_values(self):
        baseline = row("1", "before")
        baseline.update(source_keywords=["old", "same", "curated alias"], source_category="old category",
                        description="curated description")
        shadow.raw(baseline).update(keywords="old,same", category_nm="old category", desc="upstream old")
        observed = deepcopy(baseline)
        shadow.raw(observed).update(keywords='"new, phrase", same', new_category_nm="new category",
                                   list_title="new title", desc="upstream new", org_nm="new org")
        self.run_shadow([baseline], [observed])
        emitted, = self.read("candidate.registry.json")
        self.assertEqual(emitted["source_keywords"], ["new, phrase", "same", "curated alias"])
        self.assertEqual(emitted["source_category"], "new category")
        self.assertEqual(emitted["title"], "new title")
        self.assertEqual(emitted["organization"], "new org")
        self.assertEqual(emitted["description"], "curated description")
        self.assertEqual(shadow.raw(emitted)["desc"], "upstream new")

    def test_swagger_gateway_url_is_probed_over_https(self):
        requests = []

        def read(target, _limit):
            if target.endswith("openapi.json"):
                return 200, json.dumps({"@type": "Dataset", "identifier": "1"}), None
            if target.endswith("openapi.do"):
                return 200, "Swagger fixture", None
            requests.append(target)
            return 401, "", None

        http = URL.replace("https:", "http:")
        budget = detail.Budget(3, lambda: None, read, sleep=lambda _: None)
        with patch.object(detail.reconciler, "extract_candidate_operations",
                          return_value=(http.rsplit("/", 1)[0], [{"method": "GET", "url": http}])):
            observed = detail.fetch_detail("1", "REST", False, budget)
        self.assertEqual(requests, [URL])
        self.assertEqual(observed["operations"][0]["verified_url"], URL)

    def test_portal_request_address_fixtures_are_probed_not_service_urls(self):
        cases = {"15000445": "https://apis.data.go.kr/B552657/CodeMast/info",
                 "15000870": "https://apis.data.go.kr/6300000/hospitalDataService/hospitalDataListJson"}
        for identity, url in cases.items():
            with self.subTest(identity=identity):
                page = (Path(__file__).parent / "fixtures" / "catalogue-shadow" / f"{identity}.html").read_text()
                requests = []

                def read(target, _limit):
                    requests.append(target)
                    if target.endswith("openapi.json"):
                        return 200, json.dumps({"@type": "Dataset", "identifier": identity}), None
                    if target.endswith("openapi.do"):
                        return 200, page, None
                    return 401, "SERVICE_KEY_IS_NOT_REGISTERED_ERROR", None

                budget = detail.Budget(3, lambda: None, read, sleep=lambda _: None)
                result = detail.fetch_detail(identity, "REST", False, budget)
                operation, = result["operations"]
                self.assertEqual((operation["verified_url"], operation["evidence_type"]), (url, "portal_request_address"))
                self.assertEqual(requests[2:], [url])
                self.assertEqual(detail.displayed_operation(page.replace('id="apiDetailFunctionDiv"', 'id="other"')), [])
                with self.assertRaisesRegex(detail.Unverified, "unsupported_displayed"):
                    detail.displayed_operation(page.replace(url, "https://invalid.example/route"))

    def test_non_swagger_list_probes_each_same_service_route(self):
        identity = "15000445"
        page = (Path(__file__).parent / "fixtures" / "catalogue-shadow" / f"{identity}.html").read_text()
        displayed = "https://apis.data.go.kr/B552657/CodeMast/info"
        alternate = displayed.rsplit("/", 1)[0] + "/list"

        for endpoint, status, expected in (
            (alternate.replace("https:", "http:"), 401, [displayed, alternate]),
            (alternate, 404, [displayed, alternate]),
            (alternate, 405, [displayed, alternate]),
            (alternate.replace("/CodeMast/", "/CodeMast2/"), 401, [displayed]),
        ):
            with self.subTest(endpoint=endpoint, status=status):
                requests = []

                def read(target, _limit):
                    if target.endswith("openapi.json"):
                        return 200, json.dumps({"@type": "Dataset", "identifier": identity}), None
                    if target.endswith("openapi.do"):
                        return 200, page, None
                    requests.append(target)
                    return (status if target == alternate else 401), "", None

                budget = detail.Budget(4, lambda: None, read, sleep=lambda _: None)
                ops = [("GET", displayed), ("GET", endpoint)]
                if status in {404, 405}:
                    with self.assertRaisesRegex(detail.Unverified, "detail_operations_not_fully_verified"):
                        detail.fetch_detail(identity, "REST", False, budget, list_operations=ops)
                else:
                    result = detail.fetch_detail(identity, "REST", False, budget, list_operations=ops)
                    self.assertEqual([op["verified_url"] for op in result["operations"]], expected)
                self.assertEqual(requests, expected)

    def test_category_name_only_selects_and_preserves_curated_labels(self):
        original = row("1")
        original["source_category"] = "Curated"
        shadow.raw(original)["new_category_nm"] = "Old"
        updated = deepcopy(original)
        shadow.raw(updated)["new_category_nm"] = "New"
        self.assertEqual(self.run_shadow([original], [updated])["counts"], {"changed": 1})
        built, = self.read("candidate.registry.json")
        self.assertEqual(built["source_category"], "Curated")
        self.assertEqual(shadow.raw(built)["new_category_nm"], "New")

    def test_rights_change_cannot_modify_canonical_row(self):
        original = row("1")
        updated = deepcopy(original)
        shadow.raw(updated)["share_scope_nm"] = "restricted"
        report = self.run_shadow([original], [updated])
        self.assertEqual(report["per_id"]["1"]["reason"], "license_or_rights_change")
        self.assertEqual(self.read("candidate.registry.json"), [original])
        shadow.promotion_report(self.root, report, {"1": original})
        self.assertEqual(report["holds_by_class"], {"License / rights": 1})
        self.assertEqual(report["promotion_counts"], {"added": 0, "changed": 0, "verified": 0, "holds": 1, "pending": 0})
        self.assertEqual(self.read("promotion-diff.json"), {})
        self.assertIn("Retain last-good", (self.root / "holds.md").read_text())

    def test_link_verification_binds_page_resolver_and_canonical_operation(self):
        destination = "https://agency.example/dataset?view=public"
        current = '<button onclick="fn_goUrlLink(\'42\')">Open</button><input type="hidden" id="publicDataPk" value="42">'

        def fetch(echo, hosts):
            answers = iter(((200, '{"@type":"Dataset","identifier":"42"}', None),
                            (200, current, None),
                            (200, json.dumps({"status": True, "publicDataPk": echo, "linkUrl": destination}).encode(), None)))
            budget = detail.Budget(None, lambda: None, lambda *_: next(answers), sleep=lambda _: None)
            return detail.fetch_detail("42", "LINK", False, budget, link_hosts=hosts)

        evidence = fetch("42", {"agency.example"})
        self.assertEqual(evidence["urls"], [destination])
        original = row("42")
        shadow.raw(original)["api_type"] = "LINK"
        original["operations"][0]["endpoint"] = destination
        updated = deepcopy(original)
        shadow.raw(updated)["list_title"] = "New title"
        candidate = shadow.apply_detail(original, updated, evidence)
        self.assertEqual(candidate["title"], "New title")
        self.assertEqual(candidate["operations"], original["operations"])
        original["operations"].append({"name": "obsolete", "endpoint": "https://agency.example/old"})
        shadow.raw(updated)["list_id"] = "42"
        converged = shadow.apply_detail(original, updated, evidence)
        self.assertEqual(converged["operations"], original["operations"][:1])
        updated["operations"][0]["name"] = "other"
        with self.assertRaisesRegex(detail.Unverified, "contract"):
            shadow.apply_detail(original, updated, evidence)
        with self.assertRaisesRegex(detail.Unverified, "identity"):
            fetch("43", {"agency.example"})
        with self.assertRaisesRegex(detail.Unverified, "host"):
            fetch("42", {"other.example"})

    def test_invalid_link_diagnostics_are_fixed_and_do_not_retry(self):
        current = '<button onclick="fn_goUrlLink(\'42\')">Open</button><input type="hidden" id="publicDataPk" value="42">'
        resolver = {"status": True, "publicDataPk": "42", "linkUrl": "https://agency.example/path"}
        cases = (
            (current.replace("'42'", "'43'"), None, "invalid_template"),
            (current, "not-json-with-private-text", "invalid_resolver"),
            (current, json.dumps({**resolver, "publicDataPk": "private-text"}), "invalid_echo"),
            (current, json.dumps({**resolver, "publicDataDetailPk": "private-text"}), "invalid_echo"),
            (current, json.dumps({**resolver, "linkUrl": "https://agency.example/?api_key=private-text"}), "invalid_url"),
            ('<a onclick="fn_LinkApiRequest()" href="https://[private-text/path">Open</a>', None, "invalid_url"),
            (current, ValueError("private-text"), "other_invalid"),
        )
        for page, response, subreason in cases:
            with self.subTest(subreason=subreason):
                def read(*_):
                    if isinstance(response, Exception):
                        raise response
                    return 200, response.encode(), None

                budget = detail.Budget(1, lambda: None, read)
                with self.assertRaises(detail.LinkHold) as failure:
                    detail.fetch_link("42", page, budget, set())
                self.assertEqual(str(failure.exception), "link_identity_or_url_invalid")
                self.assertEqual(failure.exception.diagnostic, {"subreason": subreason})
                self.assertEqual(budget.used, int(response is not None))

    def test_link_resolver_validates_and_hashes_original_response_bytes(self):
        page = '<button onclick="fn_goUrlLink(\'42\')">Open</button><input type="hidden" id="publicDataPk" value="42">'
        body = b' {"status":true,"publicDataPk":"42","linkUrl":"https://unknown.example/caf\xc3\xa9"}\r\n'
        cases = (
            (body, "link_host_not_registered", {
                "subreason": "unregistered_host", "hostname_sha256": shadow.digest(b"unknown.example"),
                "resolver_sha256": shadow.digest(body),
            }),
            (body.replace(b"\xc3\xa9", b"\xff"), "link_identity_or_url_invalid", {"subreason": "invalid_resolver"}),
        )
        for raw, reason, diagnostic in cases:
            with self.subTest(reason=reason):
                response = BytesIO(raw)
                response.code = 200
                response.headers = Message()
                response.headers["Content-Type"] = "text/html"
                with patch.object(detail.OPENER, "open", return_value=response) as opener:
                    budget = detail.Budget(1, lambda: None)
                    with self.assertRaises(detail.LinkHold) as failure:
                        detail.fetch_link("42", page, budget, set())
                self.assertEqual(str(failure.exception), reason)
                self.assertEqual(failure.exception.diagnostic, diagnostic)
                self.assertEqual(budget.used, 1)
                opener.assert_called_once()

    def test_unregistered_link_evidence_keeps_only_sanitized_fingerprints(self):
        for host, fingerprint in (("UNKNOWN.Example.", shadow.digest(b"unknown.example")),
                                  ("private%20text.example", None)):
            with self.subTest(host=host):
                page = f'<a onclick="fn_LinkApiRequest()" href="https://{host}:443/private-path?v=private-text">Open</a>'
                budget = detail.Budget(0, lambda: self.fail("legacy link must not send a request"))
                with self.assertRaises(detail.LinkHold) as failure:
                    detail.fetch_link("42", page, budget, set())
                self.assertEqual(str(failure.exception), "link_host_not_registered")
                expected = {"subreason": "unregistered_host"}
                if fingerprint:
                    expected["hostname_sha256"] = fingerprint
                self.assertEqual(failure.exception.diagnostic, expected)

    def test_link_hold_diagnostics_replay_without_affecting_promotion(self):
        page = '<button onclick="fn_goUrlLink(\'42\')">Open</button><input type="hidden" id="publicDataPk" value="42">'
        body = json.dumps({"status": True, "publicDataPk": "42",
                           "linkUrl": "https://private-host.example/private-path?v=private-query"}).encode()
        responses = {f"{detail.PORTAL}/catalog/{identity}/openapi.json": json.dumps({"@type": "Dataset", "identifier": identity})
                     for identity in ("42", "43")}
        responses.update({f"{detail.PORTAL}/data/{identity}/openapi.do": page for identity in ("42", "43")})
        responses[f"{detail.PORTAL}/tcs/dss/selectApiLinkUrl.do?publicDataPk=42"] = body

        def setup_budget(maximum, debit):
            return detail.Budget(maximum, debit, lambda url, _: (200, responses.pop(url), None), sleep=lambda _: None)

        baseline = {identity: row(identity) for identity in ("42", "43")}
        incoming = [row(identity, "updated") for identity in baseline]
        for item in [*baseline.values(), *incoming]:
            shadow.raw(item)["api_type"] = "LINK"

        with patch.object(detail, "read_once", side_effect=AssertionError("unexpected transport")), \
                patch.object(shadow, "Budget", setup_budget):
            # Drive the real fetch flow via an explicit bounded fake transport.
            def run(base_digest):
                return shadow.reconcile(self.root, baseline, shadow.rows_by_id(incoming),
                                        {"snapshot": {"records": 2}, "collection": {"complete": True}},
                                        {"observation_id": "a", "observed_at": "2026-12-09T04:49:10Z"},
                                        base_digest, 5, detail.fetch_detail, fresh=True)

            first = run("base")
            self.assertEqual(first["requests_used"], 5)
            unknown = {"subreason": "unregistered_host", "hostname_sha256": shadow.digest(b"private-host.example"),
                       "resolver_sha256": shadow.digest(body)}
            self.assertEqual(first["per_id"]["42"]["link_hold_diagnostic"], unknown)
            self.assertEqual(first["per_id"]["43"]["link_hold_diagnostic"], {"subreason": "invalid_template"})
            saved = self.read("checkpoint.json")
            self.assertEqual(saved["review"], {"42": "link_host_not_registered", "43": "link_identity_or_url_invalid"})
            # Rotate directly from a contaminated checkpoint, without first
            # giving same-key replay a chance to sanitize it.
            saved["link_hold_diagnostics"]["42"]["url"] = "private-query"
            saved["link_hold_diagnostics"]["43"]["resolver_sha256"] = "private-path"
            saved["link_hold_diagnostics"]["99"] = {"subreason": "private-host"}
            shadow.write(self.root / "checkpoint.json", saved)
            for resumed in (run("new-base"), run("new-base")):
                self.assertEqual(resumed["requests_used"], 0)
                self.assertEqual(first["per_id"], resumed["per_id"])
            saved = self.read("checkpoint.json")
            self.assertEqual(self.read("previous-checkpoint.json")["link_hold_diagnostics"],
                             saved["link_hold_diagnostics"])
            saved.pop("link_hold_diagnostics")  # Legacy string-only checkpoint.
            shadow.write(self.root / "checkpoint.json", saved)
            legacy = run("new-base")

        for artifact in ("evidence.json", "checkpoint.json", "previous-checkpoint.json"):
            for secret in ("private-host", "private-path", "private-query"):
                self.assertNotIn(secret, (self.root / artifact).read_text())
        self.assertEqual(legacy["requests_used"], 0)
        self.assertNotIn("link_hold_diagnostic", legacy["per_id"]["42"])
        self.assertEqual(first["errors_by_class"], legacy["errors_by_class"])
        for result in (first, legacy):
            shadow.promotion_report(self.root, result, baseline)
            self.assertEqual(result["holds_by_class"], {"Unregistered LINK host": 1, "Invalid LINK identity / URL": 1})
            self.assertEqual(result["promotion_counts"], {"added": 0, "changed": 0, "verified": 0, "holds": 2, "pending": 0})
        self.assertEqual(self.read("candidate.registry.json"), list(baseline.values()))
        self.assertEqual(self.read("promotion-diff.json"), {})
        self.assertEqual(list((self.root / "details").iterdir()), [])

    def test_interrupted_link_retry_preserves_composable_generation(self):
        promotion = importlib.import_module("catalogue_verified_promotion")
        original = row("42")
        shadow.raw(original)["api_type"] = "LINK"
        baseline = shadow.encode([original])
        self.fetch = lambda *_args, **_kwargs: {"kind": "link", "urls": [URL]}

        def refresh(version):
            incoming = deepcopy(original)
            shadow.raw(incoming)["list_title"] = version
            # No cached LINK host is admitted on retry; a new detail must replace the old one.
            self.run_shadow([original], [incoming], fresh=True, observation=version * 64,
                            digest=shadow.digest(baseline))

        def verify(version):
            data = BytesIO()
            with zipfile.ZipFile(data, "w") as bundle:
                for path in self.root.rglob("*"):
                    if path.is_file():
                        bundle.write(path, path.relative_to(self.root))
            with zipfile.ZipFile(data) as bundle:
                identity, candidate, patch = promotion.compose(bundle, baseline, dt.datetime.now(dt.timezone.utc))
            self.assertEqual(identity, version * 64)
            self.assertEqual(set(patch), {"42"})
            self.assertEqual(json.loads(candidate)[0]["title"], version)
            address = self.read("promotion-diff.json")["42"]["detail"]
            path = self.root / "details" / f"{address}.json"
            self.assertEqual(shadow.digest(path.read_bytes()), address)
            return path

        def interrupt(point):
            activate = shadow.atomic_output.activate_directory
            publish = shadow.atomic_output.publish_catalogue

            def switch(stage, target):
                if point == "after":
                    activate(stage, target)
                os.kill(os.getpid(), signal.SIGKILL)

            def prepare(*args, **kwargs):
                if point == "before staging":
                    os.kill(os.getpid(), signal.SIGKILL)
                publish(*args, **kwargs)

            with (patch.object(shadow.atomic_output, "activate_directory", switch),
                  patch.object(shadow.atomic_output, "publish_catalogue", prepare)):
                refresh("b")

        for point in ("before staging", "before exchange", "after"):
            with self.subTest(point=point):
                refresh("a")
                old = verify("a")
                child = multiprocessing.get_context("fork").Process(target=interrupt, args=(point,))
                child.start()
                child.join(10)
                if child.is_alive():
                    child.kill()
                    child.join()
                    self.fail("retry timed out")
                self.assertEqual(child.exitcode, -signal.SIGKILL)
                current = verify("b" if point == "after" else "a")
                if point != "after":
                    self.assertEqual(current, old)
                refresh("b")
                self.assertEqual(list((self.root / "details").glob("*.json")), [verify("b")])
                self.assertFalse(old.exists())

    def test_link_empty_list_requires_matching_existing_contract(self):
        canonical = row("42")
        shadow.raw(canonical)["api_type"] = "LINK"
        observed = deepcopy(canonical)
        observed["operations"] = []
        shadow.raw(observed)["list_title"] = "changed"
        evidence = {"kind": "link", "urls": [URL]}
        self.assertEqual(shadow.apply_detail(canonical, observed, evidence)["operations"], canonical["operations"])
        for prior, urls in ((None, [URL]), (canonical, [URL + "Changed"])):
            with self.assertRaisesRegex(detail.Unverified, "link_operation_identity_unmatched"):
                shadow.apply_detail(prior, observed, {"kind": "link", "urls": urls})

    def link_convergence_rows(self):
        canonical = row("42")
        shadow.raw(canonical).update(api_type="LINK", list_id="42")
        canonical["operations"].insert(0, {"endpoint": "https://agency.example/obsolete", "name": "legacy"})
        canonical["operations"][1]["enrichment"] = "preserve the complete operation"
        observed = deepcopy(canonical)
        observed["operations"] = []
        shadow.raw(observed).update(list_title="changed", operation_url="", end_point_url=" ",
                                    guide_url="https://agency.example/reference-manual")
        evidence = {"kind": "link", "urls": [URL], "resolver_sha256": "a" * 64}
        return canonical, observed, evidence

    def test_only_pinned_declaration_is_active_and_tampering_is_rejected(self):
        self.assertEqual(shadow.declared_portal_dataset_ids(), frozenset({"15056854"}))
        active = self.root / shadow.seoul.DECLARATION_PATH.name
        superseded = self.root / shadow.seoul.SUPERSEDED_DECLARATION_PATH
        active_bytes = shadow.seoul.DECLARATION_PATH.read_bytes()
        original_bytes = (shadow.seoul.DECLARATION_PATH.parent / shadow.seoul.SUPERSEDED_DECLARATION_PATH).read_bytes()
        superseded.parent.mkdir()
        active.write_bytes(active_bytes)
        superseded.write_bytes(original_bytes)
        with patch.object(shadow.seoul, "DECLARATION_PATH", active):
            self.assertEqual(shadow.seoul._read_declaration(), shadow.seoul.DECLARATION)
            active.write_bytes(original_bytes)
            with self.assertRaisesRegex(ValueError, "pinned declaration digest mismatch"):
                shadow.seoul._read_declaration()
            active.write_bytes(active_bytes)
            superseded.write_bytes(original_bytes + b"\n")
            with self.assertRaisesRegex(ValueError, "superseded declaration digest mismatch"):
                shadow.seoul._read_declaration()

    def test_reviewed_seoul_links_have_one_owner_and_do_not_expand_pruning(self):
        historical = shadow.seoul.load_historical_subject_snapshot()["subject_row"]
        oa109, oa101, oa108 = historical["operations"]
        bindings = {"15056854": oa109, "15057982": oa101, "15058970": oa108}
        prior = {"15056854": historical}
        for identity in ("15057982", "15058970"):
            entry = deepcopy(historical)
            entry["id"] = identity
            shadow.raw(entry)["list_id"] = identity
            entry["operations"] = [deepcopy(bindings[identity])]
            source_url = f"https://www.data.go.kr/catalog/{identity}/openapi.json"
            entry["source"]["url"] = source_url
            entry["operations"][0]["source"]["url"] = source_url
            shadow.raw(entry["operations"][0])["list_id"] = identity
            prior[identity] = entry
        observed = {identity: deepcopy(entry) for identity, entry in prior.items()}
        for entry in observed.values():
            entry["operations"] = []
        resolver = {"kind": "link", **{key: "a" * 64 for key in (
            "catalog_sha256", "page_sha256", "resolver_sha256",
        )}}
        self.fetch = lambda identity, *_args, **_kwargs: {**resolver, "urls": [bindings[identity]["endpoint"]]}
        report = self.run_shadow(list(prior.values()), list(observed.values()), fresh=True)
        self.assertEqual(report["per_id"]["15056854"]["disposition"], "verified_update")
        candidate = shadow.rows_by_id(self.read("candidate.registry.json"))
        self.assertEqual({key: [op["endpoint"] for op in item["operations"]] for key, item in candidate.items()},
                         {key: [op["endpoint"]] for key, op in bindings.items()})
        self.assertEqual(historical["operations"], [oa109, oa101, oa108])
        for identity, original in prior.items():
            with self.subTest(identity=identity):
                for wrong_url in {op["endpoint"] for other, op in bindings.items() if other != identity}:
                    with self.assertRaisesRegex(detail.Unverified, "reviewed_seoul_link_identity_mismatch"):
                        shadow.apply_detail(original, observed[identity], {**resolver, "urls": [wrong_url]})
                extra = deepcopy(original)
                extra["operations"].append({"endpoint": "https://agency.example/unreviewed"})
                with self.assertRaisesRegex(detail.Unverified, "declared_operation_contract|reviewed_seoul_owner_set_mismatch"):
                    shadow.apply_detail(extra, observed[identity], self.fetch(identity))
        forged = deepcopy(historical)
        forged["operations"][1]["name"] += " unproven"
        with self.assertRaisesRegex(detail.Unverified, "declared_operation_contract"):
            shadow.apply_detail(forged, observed["15056854"], self.fetch("15056854"))
        for variant in ("missing", "duplicate", "foreign"):
            invalid = deepcopy(prior)
            if variant == "missing":
                del invalid["15057982"]
            elif variant == "duplicate":
                invalid["15057982"]["operations"].append(deepcopy(oa101))
            else:
                invalid["42"] = {"operations": [deepcopy(oa101)]}
            with self.subTest(variant=variant), self.assertRaisesRegex(detail.Unverified, "reviewed_seoul_owner_set_mismatch"):
                shadow.apply_detail(historical, observed["15056854"], self.fetch("15056854"), owner_rows=invalid)
        changed_uddi = deepcopy(observed["15056854"])
        shadow.raw(changed_uddi)["id"] = "uddi:wrong"
        with self.assertRaisesRegex(detail.Unverified, "reviewed_seoul_link_identity_mismatch"):
            shadow.apply_detail(historical, changed_uddi, self.fetch("15056854"), owner_rows=prior)
        list_drift = deepcopy(observed["15056854"])
        shadow.raw(list_drift)["list_title"] += " changed"
        active = candidate["15056854"]
        with self.assertRaisesRegex(detail.Unverified, "reviewed_seoul_list_metadata_requires_review"):
            shadow.apply_detail(active, list_drift, self.fetch("15056854"), owner_rows=candidate)
        legacy = deepcopy(historical)
        shadow.raw(legacy).pop("guide_url")
        operation = shadow.seoul.build_operation(historical, None)
        shadow.raw(operation)["operation_declaration_sha256"] = shadow.seoul.SUPERSEDED_DECLARATION_SHA256
        legacy["operations"].append(operation)
        legacy_owners = {**prior, "15056854": legacy}
        migrated = shadow.apply_detail(legacy, observed["15056854"], self.fetch("15056854"), owner_rows=legacy_owners)
        self.assertEqual(migrated["operations"], [oa109, shadow.seoul.build_operation(historical, None)])
        shadow.raw(operation)["operation_declaration_sha256"] = "0" * 64
        with self.assertRaisesRegex(detail.Unverified, "declared_operation_contract"):
            shadow.apply_detail(legacy, observed["15056854"], self.fetch("15056854"), owner_rows=legacy_owners)
        wrong_owner = deepcopy(observed["15057982"])
        wrong_owner["id"] = shadow.raw(wrong_owner)["list_id"] = "42"
        with self.assertRaisesRegex(detail.Unverified, "reviewed_seoul_link_identity_mismatch"):
            shadow.apply_detail(wrong_owner, wrong_owner, self.fetch("15057982"))

    def test_unrelated_declaration_discovery_keeps_fail_closed_hold(self):
        directory = self.root / "declarations"
        directory.mkdir()
        (directory / "unrelated.json").write_text(json.dumps({"subject": {"portal_dataset_id": "42"}}))
        (directory / "superseded").mkdir()
        (directory / "superseded" / "previous.json").write_text(json.dumps({"subject": {"portal_dataset_id": "99"}}))
        (directory / "snapshot.json").write_text(json.dumps({
            "schema_version": "datapan.provider-operation-historical-subject-snapshot.v1",
        }))
        declared_ids = shadow.declared_portal_dataset_ids(directory)
        self.assertEqual(declared_ids, frozenset({"42"}))
        canonical, observed, detail_record = self.link_convergence_rows()
        with self.assertRaisesRegex(detail.Unverified, "declared_operation_contract"):
            shadow.apply_detail(canonical, observed, detail_record, declared_ids=declared_ids)
        (directory / "malformed.json").write_text(json.dumps({"subject": {}}))
        with self.assertRaisesRegex(ValueError, "declaration_subject_invalid"):
            shadow.declared_portal_dataset_ids(directory)

    def test_declared_link_convergence_is_held_without_pruning(self):
        canonical, observed, evidence = self.link_convergence_rows()
        self.fetch = lambda *args, **kwargs: evidence
        with patch.object(shadow, "declared_portal_dataset_ids", return_value=frozenset({"42"})):
            report = self.run_shadow([canonical], [observed], fresh=True)
        self.assertEqual(self.read("candidate.registry.json"), [canonical])
        self.assertEqual(report["per_id"]["42"]["reason"], "declared_operation_contract")
        self.assertEqual(report["per_id"]["42"]["disposition"], "needs_review")
        shadow.promotion_report(self.root, report, {"42": canonical})
        self.assertIn("`declared_operation_contract`", (self.root / "holds.md").read_text())

    def test_link_convergence_reconciles_with_collector_url_absent(self):
        canonical, observed, evidence = self.link_convergence_rows()
        original = deepcopy(canonical)
        self.fetch = lambda *args, **kwargs: evidence
        report = self.run_shadow([canonical], [observed], fresh=True)
        candidate, = self.read("candidate.registry.json")
        self.assertEqual(candidate["operations"], original["operations"][1:])
        self.assertEqual(canonical, original)
        item = report["per_id"]["42"]
        self.assertEqual(item["disposition"], "verified_update")
        self.assertIn("operation_contract", item["consumer_impact"])
        self.assertEqual(self.read("evidence.json")["per_id"]["42"]["link_convergence"], {
            "before": [["GET", "https://agency.example/obsolete"], ["GET", URL]],
            "after": [["GET", URL]],
            "collector_url_absent": True,
        })
        shadow.promotion_report(self.root, report, {"42": canonical})
        holds = (self.root / "holds.md").read_text()
        self.assertIn("### Verified LINK convergences (1)", holds)
        self.assertIn("| 42 | 2 | 1 | absent |", holds)

    def test_link_convergence_accepts_an_explicit_matching_collector_operation(self):
        canonical, observed, evidence = self.link_convergence_rows()
        observed["operations"] = deepcopy(canonical["operations"][1:])
        shadow.raw(observed).update(operation_url=URL, end_point_url=URL)
        result = {}
        self.assertEqual(shadow.apply_detail(canonical, observed, evidence, result=result)["operations"],
                         canonical["operations"][1:])
        self.assertFalse(result["link_convergence"]["collector_url_absent"])
        observed["operations"][0]["name"] = "changed contract"
        with self.assertRaisesRegex(detail.Unverified, "link_operation_contract_requires_review"):
            shadow.apply_detail(canonical, observed, evidence)

    def test_link_convergence_holds_conflicts_and_non_authoritative_details(self):
        for change in ("empty", "many", "legacy", "nonmatch", "invalid_url", "duplicate", "collector_many",
                       "collector_conflict", "collector_raw_conflict", "collector_invalid",
                       "wrong_id", "missing_id", "wrong_type", "no_canonical_operations"):
            with self.subTest(change=change):
                canonical, observed, evidence = self.link_convergence_rows()
                if change == "empty":
                    evidence["urls"] = []
                elif change == "many":
                    evidence["urls"] *= 2
                elif change == "legacy":
                    evidence["resolver_sha256"] = None
                elif change == "nonmatch":
                    evidence["urls"] = [URL + "?other"]
                elif change == "invalid_url":
                    url = "https://agency.example/path?api_key=placeholder"
                    evidence["urls"] = [url]
                    canonical["operations"][1]["endpoint"] = url
                elif change == "duplicate":
                    canonical["operations"].append(deepcopy(canonical["operations"][1]))
                elif change == "collector_many":
                    observed["operations"] = deepcopy(canonical["operations"])
                elif change == "collector_conflict":
                    shadow.raw(observed)["end_point_url"] = URL + "?other"
                elif change == "collector_raw_conflict":
                    observed["operations"] = deepcopy(canonical["operations"][1:])
                    observed["operations"][0]["source"] = {"raw": {"operation_url": URL + "?other"}}
                elif change == "collector_invalid":
                    shadow.raw(observed)["operation_url"] = [URL]
                elif change == "wrong_id":
                    shadow.raw(observed)["list_id"] = "43"
                elif change == "missing_id":
                    shadow.raw(observed).pop("list_id")
                elif change == "wrong_type":
                    shadow.raw(observed)["api_type"] = "REST"
                elif change == "no_canonical_operations":
                    canonical["operations"] = []
                result = {}
                with self.assertRaises(detail.Unverified):
                    shadow.apply_detail(canonical, observed, evidence, result=result)
                self.assertNotIn("link_convergence", result)

    def test_provenance_fill_and_free_equivalence_do_not_authorize_rights_changes(self):
        canonical = row("42")
        shadow.raw(canonical).update(ownership_grounds="", is_charged="N", share_scope_nm="public/private")
        observed = deepcopy(canonical)
        shadow.raw(observed).update(ownership_grounds="statutory citation", is_charged="무료")
        evidence = {"kind": "rest", "operations": [{"url": URL, "verified_url": URL, "method": "GET"}]}
        candidate = shadow.apply_detail(canonical, observed, evidence)
        self.assertIn("provenance", shadow.impact(canonical, candidate))
        self.assertEqual(shadow.raw(candidate)["ownership_grounds"], "statutory citation")
        self.assertNotIn("license", candidate)
        shadow.raw(observed)["share_scope_nm"] = "public-only"
        with self.assertRaisesRegex(detail.Unverified, "rights_change"):
            shadow.apply_detail(canonical, observed, evidence)
        shadow.raw(observed)["share_scope_nm"] = "public/private"
        shadow.raw(canonical)["ownership_grounds"] = "another citation"
        with self.assertRaisesRegex(detail.Unverified, "rights_change"):
            shadow.apply_detail(canonical, observed, evidence)

    def test_operation_only_parameter_changes_are_selected_but_held(self):
        canonical = row("42")
        canonical["operations"][0]["request_params"] = [{"name": "period", "required": False}]
        observed = deepcopy(canonical)
        observed["operations"][0]["request_params"][0]["required"] = True
        self.assertEqual(shadow.list_view(canonical), shadow.list_view(observed))
        self.assertEqual(shadow.list_diff({"42": canonical}, {"42": observed}), {"42": "changed"})
        evidence = {"kind": "rest", "operations": [{"url": URL, "verified_url": URL, "method": "GET"}]}
        with self.assertRaisesRegex(detail.Unverified, "parameter_contract"):
            shadow.apply_detail(canonical, observed, evidence)
        evidence["operations"][0]["url"] = evidence["operations"][0]["verified_url"] = URL + "Other"
        with self.assertRaisesRegex(detail.Unverified, "incomplete_detail_verification"):
            shadow.apply_detail(canonical, observed, evidence)

    def test_deadline_refuses_request_before_accounting_or_send(self):
        calls = []
        budget = detail.Budget(None, lambda: calls.append("debit"),
                               lambda *_: calls.append("send"), clock=lambda: 10, deadline=10)
        with self.assertRaises(detail.OutOfBudget):
            budget.get(URL, 1024)
        self.assertEqual(calls, [])
        self.assertEqual(budget.stop_reason, "wall_time")

    def test_collector_lone_surrogate_is_repaired_before_utf8_generation(self):
        damaged = json.loads(r'{"title":"한국\udc00"}')
        self.assertEqual(shadow.repair_unicode(damaged), {"title": "한국�"})
        self.assertIn("한국�".encode(), shadow.encode(shadow.repair_unicode(damaged)))

    def test_failed_exchange_and_failed_refresh_preserve_prior_promotion(self):
        self.run_shadow([row("1")], [row("1")], fresh=True)
        names = ("candidate.registry.json", "evidence.json", "promotion-diff.json", "holds.md")
        prior = {name: (self.root / name).read_bytes() for name in names}
        with patch.object(shadow.atomic_output, "activate_directory", side_effect=OSError("unsupported")):
            with self.assertRaisesRegex(OSError, "unsupported"):
                self.run_shadow([row("1")], [row("1", "new")], observation="b", fresh=True)
        self.assertEqual(prior, {name: (self.root / name).read_bytes() for name in names})
        args = ["reconcile", "--repository", "StatPan/datapan-registry", "--default-branch", "main",
                "--output", str(self.root), "--dry-promotion"]
        with patch.object(sys, "argv", args), patch.object(shadow, "CANONICAL", Path("data/missing.json")):
            self.assertEqual(shadow.main(), 1)
        self.assertEqual(prior, {name: (self.root / name).read_bytes() for name in names})

    def test_failed_input_emits_numeric_counts_and_named_stage(self):
        from contextlib import redirect_stdout
        from io import StringIO

        args = ["reconcile", "--repository", "StatPan/datapan-registry", "--default-branch", "main",
                "--output", str(self.root), "--dry-promotion"]
        output = StringIO()
        with patch.object(sys, "argv", args), patch.object(shadow, "CANONICAL", Path("data/missing.json")), redirect_stdout(output):
            self.assertEqual(shadow.main(), 1)
        report = self.read("evidence.json")
        self.assertEqual((report["status"], report["requests_used"], report["http_429"]), ("failed", 0, 0))
        self.assertIn("materialize_inputs:ValueError", output.getvalue())
        self.assertNotIn("unknown", output.getvalue())

    def test_duplicate_identity_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            shadow.rows_by_id([row("1"), row("1")])

    def test_budget_debits_before_retry_and_never_sends_past_limit(self):
        history = []

        def send(*_):
            history.append("send")
            if history.count("send") == 1:
                raise TimeoutError
            return 200, "", None

        budget = detail.Budget(2, lambda: history.append("debit"), send, sleep=lambda _: None)
        self.assertEqual(budget.get(URL, 1024)[0], 200)
        with self.assertRaises(detail.OutOfBudget):
            budget.get(URL, 1024)
        self.assertEqual(history, ["debit", "send", "debit", "send"])

    def test_budget_stops_between_attempts(self):
        budget = detail.Budget(1, lambda: None, lambda *_: (503, "", None))
        with self.assertRaises(detail.OutOfBudget):
            budget.get(URL, 1024)
        self.assertEqual(budget.used, 1)

    def test_probe_targets_exclude_untrusted_hosts_credentials_and_queries(self):
        self.assertTrue(detail.probe_url_allowed(URL))
        for url in ("http://169.254.169.254/", URL + "?key=test", URL.replace("//", "//user:password@"),
                    URL.replace("apis.data.go.kr", "apis.data.go.kr.example.com"), URL + "\ufeff", URL + "\t"):
            self.assertFalse(detail.probe_url_allowed(url))

    def test_transport_error_classification_preserves_high_failure_rate_circuit_breaker(self):
        import http.client
        import socket
        import ssl
        import urllib.error

        cases = [
            (TimeoutError("timed out"), "detail_transport_timeout"),
            (urllib.error.URLError(TimeoutError("t")), "detail_transport_timeout"),
            (http.client.RemoteDisconnected("closed"), "detail_transport_remote_disconnected"),
            (ssl.SSLError("tls"), "detail_transport_tls_error"),
            (socket.gaierror(-2, "name"), "detail_transport_dns_error"),
            (ConnectionResetError("reset"), "detail_transport_connection_error"),
            (http.client.BadStatusLine("bad"), "detail_transport_http_protocol_error"),
        ]
        for exc, expected in cases:
            self.assertEqual(detail.classify_transport_error(exc), expected)

        # 20 failed probes across 10 pairs -> trips 15/20 high_failure_rate circuit breaker while recording error classes.
        exc_seq = [
            http.client.RemoteDisconnected("closed"),
            TimeoutError("timed out"),
        ] * 10
        idx = {"i": 0}

        def failing_send(*_):
            i = idx["i"]
            idx["i"] += 1
            raise exc_seq[i % len(exc_seq)]

        budget = detail.Budget(100, lambda: None, failing_send, clock=lambda: 100.0, sleep=lambda _: None)
        saw_transient = []
        with self.assertRaises(detail.Throttled):
            for _ in range(15):
                try:
                    budget.get(URL, 1024)
                except detail.Transient as exc:
                    saw_transient.append(str(exc))

        self.assertEqual(budget.stop_reason, "high_failure_rate")
        self.assertEqual(budget.used, 20)
        self.assertEqual(budget.transport_error_counts["detail_transport_remote_disconnected"], 10)
        self.assertEqual(budget.transport_error_counts["detail_transport_timeout"], 10)
        self.assertIn("detail_transport_timeout", saw_transient)

    def test_reconcile_separates_attempted_unattempted_and_preserves_first_pending_at_across_runs(self):
        import http.client

        now_utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        t0 = (now_utc - dt.timedelta(hours=35)).isoformat().replace("+00:00", "Z")
        t1 = now_utc.isoformat().replace("+00:00", "Z")

        # Run 1 (obs-1 at T0 = now - 35h): budget exhausts after attempting first few rows, leaving rest unattempted.
        incoming = [row(str(i), f"changed-{i}") for i in range(1, 26)]
        base = [row(str(i), f"orig-{i}") for i in range(1, 26)]

        def failing_fetch(identity, kind, absent, budget, **_):
            budget.get(URL, 1024)
            return {"kind": "rest", "operations": [{"url": URL, "verified_url": URL, "method": "GET"}]}

        def always_disconnect(*_):
            raise http.client.RemoteDisconnected("Remote end closed connection without response")

        # Simulate fail-fast transport on first 10 items (20 calls -> high_failure_rate), remaining 15 unattempted.
        with patch.object(self, "fetch", side_effect=failing_fetch):
            report1 = self.run_shadow(
                base,
                incoming,
                observation="obs-1",
                fresh=True,
                budget=100,
                observed_at=t0,
                transport=always_disconnect,
            )

        self.assertEqual(report1["stop_reason"], "high_failure_rate")
        self.assertEqual(report1["pending"], 25)
        self.assertGreater(report1["retry_pending_attempted"], 0)
        self.assertGreater(report1["retry_pending_unattempted"], 0)
        self.assertEqual(
            report1["retry_pending_attempted"] + report1["retry_pending_unattempted"],
            report1["pending"],
        )
        backlog1 = report1["retry_pending_backlog"]
        self.assertEqual(backlog1["schema_version"], "datapan.catalogue-retry-pending-backlog.v1")
        self.assertEqual(backlog1["total"], 25)
        self.assertEqual(backlog1["oldest_first_pending_at"], t0)
        self.assertGreaterEqual(backlog1["age_buckets"]["over_24h"], 25)
        self.assertEqual(backlog1["by_list_diff"], {"changed": 25})
        self.assertEqual(backlog1["transport_errors_by_class"].get("detail_transport_remote_disconnected"), 20)

        attempted_ids_r1 = {k for k, v in report1["per_id"].items() if v.get("attempted")}
        unattempted_ids_r1 = {k for k, v in report1["per_id"].items() if v.get("attempt_status") == "unattempted"}
        self.assertTrue(attempted_ids_r1 and unattempted_ids_r1)

        # Run 2 (obs-2 at T1 = now): unattempted rows from obs-1 get attempted first, preserved first_pending_at == T0,
        # and rows resolved in Run 2 leave checkpoint pending_since.
        attempted_in_r2 = []

        def partial_ok_fetch(identity, kind, absent, budget, **_):
            attempted_in_r2.append(identity)
            budget.get(URL, 1024)
            return {"kind": "rest", "operations": [{"url": URL, "verified_url": URL, "method": "GET"}]}

        self.fetch = partial_ok_fetch
        report2 = self.run_shadow(
            base,
            incoming,
            observation="obs-2",
            fresh=True,
            budget=5,
            observed_at=t1,
            transport=lambda *_: (200, "", None),
        )
        # First 5 targets attempted in Run 2 must all come from Run 1's unattempted set!
        self.assertEqual(len(attempted_in_r2), 5)
        self.assertTrue(set(attempted_in_r2).issubset(unattempted_ids_r1))
        self.assertEqual(report2["pending"], 20)
        self.assertEqual(report2["retry_pending_backlog"]["oldest_first_pending_at"], t0)
        self.assertGreaterEqual(report2["oldest_retry_pending_age_seconds"], 35 * 3600)
        cp2 = self.read("checkpoint.json")
        self.assertEqual(len(cp2["pending_since"]), 20)
        for resolved_id in attempted_in_r2:
            self.assertNotIn(resolved_id, cp2["pending_since"])
            self.assertEqual(report2["per_id"][resolved_id]["disposition"], "verified_update")


if __name__ == "__main__":
    unittest.main()
