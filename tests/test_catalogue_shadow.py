import importlib
import json
from pathlib import Path
from copy import deepcopy
import sys
from unittest.mock import patch
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
shadow = importlib.import_module("reconcile-catalogue-shadow")
detail = importlib.import_module("catalogue_shadow_detail")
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

    def fetch(self, identity, kind, absent, budget):
        budget.get(URL, 0)
        self.calls.append(identity)
        return {"kind": "upstream_present"} if absent else {"kind": "rest", "operations": [
            {"url": URL, "verified_url": URL, "method": "GET"}]}

    def run_shadow(self, base, incoming, *, observation="a", digest="base", complete=True, budget=20, count=None, previous_count=0):
        def setup_budget(maximum, debit):
            return detail.Budget(maximum, debit, lambda *_: (200, "", None), sleep=lambda _: None)

        with patch.object(shadow, "Budget", setup_budget):
            return shadow.reconcile(self.root, shadow.rows_by_id(base), shadow.rows_by_id(incoming),
                                    {"snapshot": {"records": len(incoming) if count is None else count},
                                     "collection": {"complete": complete}, "baseline": {"records": previous_count}},
                                    {"observation_id": observation, "observed_at": "2026-12-09T04:49:10Z"},
                                    digest, budget, self.fetch)

    def read(self, name):
        return json.loads((self.root / name).read_bytes())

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
        def marker(*_):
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

        def fetch(identity, kind, absent, budget):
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

    def test_known_link_moves_to_review_even_without_request_budget(self):
        incoming = row("1")
        shadow.raw(incoming)["api_type"] = "LINK"
        report = self.run_shadow([], [incoming], budget=0)
        self.assertEqual((report["pending"], report["requests_used"], report["dispositions"]),
                         (0, 0, {"needs_review": 1}))

    def test_retry_after_and_sustained_throttle_stop_global_budget(self):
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
        self.assertEqual(sent, [(URL, 0), (URL, 3)])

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
        with self.assertRaisesRegex(detail.Unverified, "identity"):
            shadow.apply_detail(base, upstream, live)
        del base["operations"][0]["http_method"]
        with self.assertRaisesRegex(detail.Unverified, "identity"):
            shadow.apply_detail(base, upstream, live)
        with self.assertRaisesRegex(detail.Unverified, "not_representable"):
            shadow.apply_detail(None, upstream, live)
        live["operations"][0]["method"] = upstream["operations"][0]["http_method"] = "GET"
        upstream["operations"][0]["request_params"] = [{"name": "key", "required": True}]
        with self.assertRaisesRegex(detail.Unverified, "parameter_contract"):
            shadow.apply_detail(base, upstream, live)
        self.assertEqual(base["operations"][0]["request_params"], [])

    def test_equal_route_leaf_on_different_services_is_not_equal(self):
        baseline = row("1")
        alternate = URL.replace("/service/", "/other/")
        upstream = deepcopy(baseline)
        upstream["operations"][0]["endpoint"] = alternate
        live = {"kind": "rest", "operations": [{"method": "GET", "url": alternate, "verified_url": alternate}]}
        with self.assertRaisesRegex(detail.Unverified, "identity"):
            shadow.apply_detail(baseline, upstream, live)
        live["operations"].append({"method": "GET", "url": URL, "verified_url": URL})
        upstream["operations"].append(deepcopy(baseline["operations"][0]))
        candidate = shadow.apply_detail(baseline, upstream, live)
        self.assertEqual({op["endpoint"] for op in candidate["operations"]}, {URL, alternate})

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
        self.assertEqual(second["requests_used"], 1)
        third = self.run_shadow([], incoming, observation="b", digest="new-base")
        self.assertEqual(second["key"], self.read("previous-checkpoint.json")["key"])
        self.assertEqual(third["requests_total"], 1)

    def test_stale_or_corrupt_cache_is_a_miss_not_quarantine(self):
        incoming = [row("1")]
        self.run_shadow([], incoming)
        state = self.read("checkpoint.json")
        address = state["details"]["1"]
        path = self.root / "details" / f"{address}.json"
        record = json.loads(path.read_bytes())
        record["fingerprint"] = "stale"
        stale = shadow.digest(shadow.encode(record))
        shadow.write(self.root / "details" / f"{stale}.json", record)
        state["details"]["1"] = stale
        shadow.write(self.root / "checkpoint.json", state)
        result = self.run_shadow([], incoming)
        self.assertEqual((result["pending"], result["requests_used"]), (0, 1))
        path.write_bytes(b"corrupt")
        self.assertEqual(self.run_shadow([], incoming)["requests_used"], 1)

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
                    URL.replace("apis.data.go.kr", "apis.data.go.kr.example.com")):
            self.assertFalse(detail.probe_url_allowed(url))


if __name__ == "__main__":
    unittest.main()
