import importlib
import json
from pathlib import Path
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
        budget.get("unused", 0)
        self.calls.append(identity)
        return {"kind": "upstream_missing"} if absent else {"kind": "rest", "operations": [
            {"url": URL, "verified_url": URL, "method": "GET"}]}

    def run_shadow(self, base, incoming, *, observation="a", digest="base", complete=True, budget=20, count=None, previous_count=0):
        def setup_budget(maximum, debit):
            return detail.Budget(maximum, debit, lambda *_: (200, ""))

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

    def test_incomplete_list_leaves_candidate_unchanged(self):
        for flag, count, previous in ((False, 1, 0), (True, 12, 0), (True, 1, 100)):
            result = self.run_shadow([row("1")], [row("2")], complete=flag, count=count, previous_count=previous)
            self.assertEqual(self.read("candidate.registry.json"), [row("1")])
            self.assertEqual((result["status"], result["pending"], result["requests_used"]), ("pending", 2, 0))

    def test_absence_is_never_deletion_even_with_tombstone_hint(self):
        result = self.run_shadow([row("1"), row("2")], [row("2", "changed")])
        self.assertEqual(result["per_id"]["1"]["reason"], "upstream_missing")
        self.assertEqual(result["status"], "pending")
        self.assertEqual(self.read("candidate.registry.json")[0], row("1"))
        self.assertEqual(self.read("candidate.registry.json")[1]["enrichment"], "keep")
        self.assertIn("discovery", result["consumer_impact"])

    def test_resume_budget_deterministic_candidate_and_reuses_verified_details(self):
        incoming = [row(str(i)) for i in range(3)]
        first = self.run_shadow([], incoming, budget=1)
        self.assertEqual((first["requests_used"], first["pending"]), (1, 2))
        second = self.run_shadow([], incoming, budget=2)
        self.assertEqual((second["requests_used"], second["requests_total"], second["status"]), (2, 3, "complete"))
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
        self.assertEqual((result["status"], result["requests_used"]), ("complete", 1))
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
            return 200, ""

        budget = detail.Budget(2, lambda: history.append("debit"), send)
        self.assertEqual(budget.get(URL, 1024)[0], 200)
        with self.assertRaises(detail.OutOfBudget):
            budget.get(URL, 1024)
        self.assertEqual(history, ["debit", "send", "debit", "send"])

    def test_budget_stops_between_attempts(self):
        budget = detail.Budget(1, lambda: None, lambda *_: (503, ""))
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
