"""Successor-stage evidence tests. All native-shaped inputs here are synthetic."""

from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha1, sha256
import importlib.util
import json
from pathlib import Path
import unittest

PATH = Path(__file__).resolve().parents[1] / "scripts/catalogue_stage_evidence.py"
SPEC = importlib.util.spec_from_file_location("catalogue_stage_evidence", PATH)
e = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(e)


def d(label, n=64):
    return sha256(label.encode()).hexdigest()[:n]


def release(label):
    return {key: d(f"{label}-{key}", 64 if key == "manifest_sha256" else 40)
            for key in ("source_sha", "manifest_sha256", "payload_revision", "pointer_revision")}


def durable(body, path, ref, parent=None):
    raw = (json.dumps(body, sort_keys=True) + "\n").encode()
    blob = sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
    tree = f"100644 {path}\0".encode() + bytes.fromhex(blob)
    tree = sha1(f"tree {len(tree)}\0".encode() + tree).hexdigest()
    parents = f"parent {parent}\n" if parent else ""
    commit_raw = (f"tree {tree}\n{parents}author Test <test@example.invalid> 0 +0000\n"
                  "committer Test <test@example.invalid> 0 +0000\n\nCapture receipt\n").encode()
    commit = sha1(f"commit {len(commit_raw)}\0".encode() + commit_raw).hexdigest()
    return {"body": body, "body_utf8": raw.decode(), "body_sha256": sha256(raw).hexdigest(),
            "path": path, "ref": ref, "commit": commit, "ref_target": commit,
            "tree": tree, "blob": blob, "commit_utf8": commit_raw.decode()}


class Cycle:
    def __init__(self, slot, identity, last_good):
        self.slot = slot
        self.seed = identity
        self.last_good = last_good
        self.stages = {}
        self.recovery = []
        self.input = e.seal([e.SCHEMA, e.SOURCE, e.POLICY, slot])

    def at(self, minutes):
        return (datetime.fromisoformat(self.slot) + timedelta(minutes=minutes)).isoformat()

    def add(self, stage, minute, **fields):
        index = list(e.WORKFLOWS).index(stage)
        identity = [self.seed + index, 1]
        archive = d(f"archive-{identity}")
        run = {"id": identity[0], "run_attempt": 1, "path": f".github/workflows/{e.WORKFLOWS[stage]}",
               "head_branch": "main", "head_sha": d("controller", 40), "repository": {"full_name": e.REPO},
               "head_repository": {"full_name": e.REPO},
               "event": "schedule" if stage in {"collector", "health"} else "workflow_dispatch",
               "created_at": self.at(minute), "run_started_at": self.at(minute + 1),
               "updated_at": self.at(minute + 5), "status": "completed", "conclusion": "success"}
        receipt = {"run": identity, "input_sha256": self.input, "output_at": self.at(minute + 4), **fields}
        entry = {"run": run, "receipt": receipt}
        if name := e.artifact_name(stage, identity):
            entry["artifact"] = {"id": identity[0] * 10, "size_in_bytes": 8192, "sha256": archive,
                                 "digest": "sha256:" + archive, "run": identity.copy(), "name": name, "archived": True}
            receipt["archive_sha256"] = archive
        self.stages[stage] = entry
        return receipt, run

    def save(self, receipt):
        self.input = e.seal(receipt)

    def collect(self, *, digest=None, minute=0):
        digest = digest or d(f"native-refresh-receipt-{self.seed}")
        self.id = e.observation_id((self.seed, 1), digest)
        receipt, _ = self.add("collector", minute, status="material_change", observed_at=self.at(minute + 2),
                              observation_id=self.id, refresh_evidence_sha256=digest, list_sha256=d("repeated-data"))
        self.save(receipt)
        return receipt

    def shadow(self, collector, *, holds, rows, minute=4):
        receipt, run = self.add("shadow", minute, observation={"producer_run_id": str(self.seed), "run_attempt": 1,
                                **{key: collector[key] for key in ("observation_id", "observed_at", "archive_sha256",
                                   "refresh_evidence_sha256", "list_sha256")}},
                                key={"observation_id": self.id, "policy": e.POLICY, "canonical_sha256": d("registry")},
                                list_integrity="count_matched", list_completeness="unknown", pending=0,
                                dispositions={"needs_review": holds}, promotion_rows=rows,
                                candidate_sha256=d("candidate" if rows else "registry"), promotion_diff_sha256=d("promotion-diff"))
        run["display_title"] = f"Catalogue {self.seed} / resume 0"
        self.save(receipt)
        return receipt

    def promote(self, shadow, *, published, minute=8):
        self.target = release(f"new-{self.seed}") if published else self.last_good
        receipt, run = self.add("promotion", minute, status="landed" if published else "no_change", landed=published,
                              observation_id=self.id, holds=shadow["dispositions"]["needs_review"], pending=0,
                              verified=int(published), shadow_run=[self.seed + 1, 1],
                              dispatch_inputs={"shadow_run": str(self.seed + 1), "shadow_attempt": "1"},
                              main_registry_sha256=d("candidate" if published else "registry"),
                              base_registry_sha256=d("registry"), promotion_diff_sha256=shadow["promotion_diff_sha256"],
                              shadow_candidate_sha256=shadow["candidate_sha256"],
                              base_sha=self.last_good["source_sha"], main_sha=self.target["source_sha"],
                              manifest_sha256=self.target["manifest_sha256"])
        run["display_title"] = f"Catalogue promote {self.seed + 1} / attempt 1"
        if published:
            receipt.update(main_parent_sha=receipt["base_sha"], exact_verify_head_sha=receipt["main_sha"],
                           exact_verify_status="success", commit_trailers={"Catalogue-observation": self.id,
                           "Catalogue-slice": f"{self.seed + 1}000001", "Catalogue-manifest": receipt["manifest_sha256"]})
        else:
            receipt["last_good"] = self.last_good
        self.save(receipt)
        return receipt

    def publish(self, minute=12, interrupted=False):
        receipt, run = self.add("publication", minute, schema_version="datapan.registry-publication-receipt.v1",
                                status="verified", publication_status="published", anonymous_readback_status="verified",
                                dataset=e.REPO, anonymous_revision=self.target["payload_revision"],
                                publication=self.target, succeeded_validate_steps=sorted(e.READBACK_STEPS),
                                receipt_sha256=d(f"native-hf-receipt-{self.seed}"), workflow_sha=d("controller", 40))
        run["display_title"] = f"Catalogue publication {self.target['source_sha']}"
        if interrupted:
            run["conclusion"] = "failure"
        self.save(receipt)
        return receipt

    def ack(self, publication, minute=16, scheduled=False):
        body = {"schema_version": "datapan.catalogue-publication-ack.v1", "status": "read-back-confirmed",
                "publication": self.target, "receipt_sha256": publication["receipt_sha256"],
                "publisher_run_id": self.seed + 3, "publisher_attempt": 1}
        parent = self.target["source_sha"]
        receipt, run = self.add("ack", minute, durable=durable(body, "publication-ack.json", e.ACK_REF + parent, parent))
        run["display_title"] = f"Catalogue ack {self.seed + 3} / attempt 1"
        if scheduled:
            run.update(event="schedule", display_title="Recover publication acknowledgements")
        self.save(receipt)
        return receipt

    def health(self, outcome, *, fault_keys=(), minute=21):
        body = {"schema_version": "datapan.catalogue-stage-health.v1", "run": [self.seed + 5, 1],
                "status": "degraded" if outcome in {"no_change_with_holds", "incomplete"}
                or self.stages.get("promotion", {}).get("receipt", {}).get("holds") else "healthy",
                "input_sha256": self.input, "scheduled_at": self.slot, "observation_id": getattr(self, "id", None),
                "fault_keys": list(fault_keys), "outcome": outcome,
                "last_good": self.target if outcome == "published" else self.last_good}
        self.add("health", minute, durable=durable(body, "catalogue-stage-health.json", e.HEALTH_REF),
                 persisted_at=self.at(minute + 3))

    def build(self):
        return {"scheduled_at": self.slot, "stages": self.stages, "recovery": self.recovery}


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.good = release("initial")
        self.slot = "2026-12-12T02:17:00+00:00"
        self.as_of = "2026-12-12T23:17:00Z"

    def evaluate(self, *cycles, **kwargs):
        capture = {"schema_version": e.SCHEMA, "namespace": "fixture", "policy": e.POLICY, "as_of": self.as_of,
                   "last_good": self.good, "cycles": [cycle.build() for cycle in cycles]} | kwargs
        raw = e.wire(capture)
        return e.evaluate(raw, expected_sha256=sha256(raw).hexdigest())

    def chain(self, *, published=True, holds=0, interrupted=False, slot=None, seed=100, last_good=None):
        cycle = Cycle(slot or self.slot, seed, last_good or self.good)
        shadow = cycle.shadow(cycle.collect(), holds=holds, rows=int(published))
        cycle.promote(shadow, published=published)
        if published:
            cycle.ack(cycle.publish(interrupted=interrupted), scheduled=interrupted)
        cycle.health("published" if published else "no_change_with_holds" if holds else "no_change")
        return cycle

    def test_two_distinct_scheduled_observations_can_share_list_bytes(self):
        unchanged = self.chain(published=False, holds=3)
        published = self.chain(slot="2026-12-12T08:37:00+00:00", seed=200)
        data = self.evaluate(unchanged, published)
        self.assertTrue(data["accepted"], data)
        self.assertEqual([row["outcome"] for row in data["cycles"]], ["no_change_with_holds", "published"])
        self.assertEqual(data["last_good"], published.target)
        self.assertEqual(data["completed_evidence_cycles"], 2)
        self.assertEqual(data["live_evidence_cycles"], 0)
        self.assertFalse(data["operational_completion"])

    def test_publication_changes_last_good_only_with_durable_health(self):
        cycle = self.chain()
        del cycle.stages["health"]["receipt"]
        result = self.evaluate(cycle)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["last_good"], self.good)
        self.assertEqual(result["cycles"][0]["faults"][0]["reason"], "missing_durable_health")
        self.assertEqual(result["cycles"][0]["verified_outcome"], "published")
        self.assertEqual(result["completed_evidence_cycles"], 0)

    def test_missing_schedule_missing_artifact_and_hung_are_distinct(self):
        for reason in ("missing_schedule", "missing_artifact", "hung", "workflow_failed"):
            with self.subTest(reason=reason):
                cycle = Cycle(self.slot, 100, self.good)
                if reason != "missing_schedule":
                    cycle.collect()
                    entry = cycle.stages["collector"]
                    entry.pop("artifact")
                    if reason == "hung":
                        entry["run"].update(status="in_progress", conclusion=None, updated_at=cycle.at(600))
                        entry["last_progress_at"] = cycle.at(2)
                    if reason == "workflow_failed":
                        entry["run"]["conclusion"] = "failure"
                if hasattr(cycle, "id"):
                    del cycle.id
                cycle.input = e.seal([e.SCHEMA, e.SOURCE, e.POLICY, self.slot])
                key = e.fault(self.slot, "collector", reason)["key"]
                cycle.health("incomplete", fault_keys=[key], minute=1000)
                result = self.evaluate(cycle)
                self.assertTrue(result["accepted"], result)
                self.assertTrue(result["cycles"][0]["health_verified"])
                self.assertEqual([f["reason"] for f in result["cycles"][0]["faults"]], [reason])
                self.assertEqual(result["last_good"], self.good)

    def test_schedule_not_due_is_not_missing(self):
        cycle = Cycle(self.slot, 100, self.good)
        result = self.evaluate(cycle, as_of=cycle.at(5))
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["cycles"][0]["faults"][0]["reason"], "awaiting_schedule")

    def test_replayed_observation_bytes_or_attempt_do_not_create_another_cycle(self):
        first = self.chain(published=False)
        for digest_replay in (True, False):
            second = Cycle("2026-12-12T08:37:00+00:00", 200 if digest_replay else 100, self.good)
            second.collect(digest=first.stages["collector"]["receipt"]["refresh_evidence_sha256"] if digest_replay else None)
            if not digest_replay:
                receipt = second.stages["collector"]["receipt"]
                second.stages["collector"]["run"]["run_attempt"] = receipt["run"][1] = 2
                second.stages["collector"]["artifact"]["run"][1] = 2
                receipt["observation_id"] = e.observation_id((100, 2), receipt["refresh_evidence_sha256"])
            result = self.evaluate(first, second)
            if digest_replay:
                self.assertEqual(result.get("reason"), "source_observation_replayed", result)
            else:
                self.assertTrue(result["accepted"], result)
                self.assertEqual(result["cycles"][1]["faults"][0]["reason"], "collector_rerun_not_unattended")
            self.assertEqual(result["completed_evidence_cycles"], 0 if digest_replay else 1)

    def test_expired_observation_blocks_shadow_without_mutating_last_good(self):
        cycle = Cycle(self.slot, 100, self.good)
        cycle.shadow(cycle.collect(), holds=0, rows=1, minute=1444)
        result = self.evaluate(cycle, as_of=cycle.at(1560))
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["cycles"][0]["faults"][0]["reason"], "observation_expired")
        self.assertEqual(result["last_good"], self.good)

    def test_promotion_holds_remain_visible_after_partial_publication(self):
        cycle = self.chain(holds=2)
        result = self.evaluate(cycle)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["cycles"][0]["outcome"], "published")
        self.assertEqual(result["cycles"][0]["health_status"], "degraded")

    def test_interrupted_publisher_with_native_readback_can_be_acknowledged(self):
        cycle = self.chain(interrupted=True)
        result = self.evaluate(cycle)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["cycles"][0]["outcome"], "published")
        cycle.stages["publication"]["receipt"]["succeeded_validate_steps"].pop()
        self.assertEqual(self.evaluate(cycle)["reason"], "publication_lineage_mismatch")

    def test_ack_recovery_is_budgeted_deduplicated_and_bound(self):
        cycle = self.chain()
        good = cycle.stages["ack"]
        key = e.fault(self.slot, "ack", "workflow_failed", subject=cycle.id)["key"]
        failed = deepcopy(good)
        failed.pop("receipt")
        failed["run"].update(id=801, conclusion="failure", created_at=cycle.at(16), run_started_at=cycle.at(16),
                             updated_at=cycle.at(17))
        failed_again = deepcopy(failed)
        failed_again["run"].update(id=802, created_at=cycle.at(17), run_started_at=cycle.at(17), updated_at=cycle.at(18))
        good["run"].update(created_at=cycle.at(18), run_started_at=cycle.at(19))
        cycle.stages["ack"] = failed
        cycle.recovery.extend([
            {"stage": "ack", "fault_key": key, "previous_run": [801, 1], "ordinal": 1, "attempt": failed_again},
            {"stage": "ack", "fault_key": key, "previous_run": [802, 1], "ordinal": 2, "attempt": good},
        ])
        cycle.health("published", fault_keys=[key])
        result = self.evaluate(cycle)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["cycles"][0]["verified_recoveries"], 2)
        self.assertEqual([f["key"] for f in result["cycles"][0]["faults"]], [key])
        cycle.recovery.append(cycle.recovery[-1])
        self.assertEqual(self.evaluate(cycle)["reason"], "recovery_budget_exhausted")
        cycle.recovery.pop()
        good["run"]["run_attempt"] = 8
        self.assertEqual(self.evaluate(cycle)["reason"], "invalid_recovery_attempt")
        good["run"]["run_attempt"] = 1
        cycle.recovery[1]["previous_run"] = [801, 1]
        self.assertEqual(self.evaluate(cycle)["reason"], "recovery_predecessor_mismatch")

    def test_failed_scheduled_ack_with_other_receipt_is_not_recovery(self):
        cycle = self.chain()
        good = cycle.stages["ack"]
        unrelated = deepcopy(self.chain(seed=900, interrupted=True).stages["ack"])
        unrelated["run"]["conclusion"] = "failure"
        cycle.stages["ack"] = unrelated
        self.assertEqual(self.evaluate(cycle)["reason"], "ack_selection_unproven")
        unrelated["selected_publisher_run"] = [103, 1]
        self.assertEqual(self.evaluate(cycle)["reason"], "receipt_predecessor_mismatch")
        cycle.stages["ack"] = good

    def test_ack_checks_conflicting_selection_and_receipt_for_all_events(self):
        cycle = self.chain(interrupted=True)
        cycle.stages["ack"]["selected_publisher_run"] = [999, 1]
        self.assertEqual(self.evaluate(cycle)["reason"], "ack_selection_unproven")
        cycle = self.chain()
        correct = cycle.stages["ack"]
        wrong = deepcopy(self.chain(seed=900).stages["ack"])
        wrong["run"].update(display_title=correct["run"]["display_title"], conclusion="failure")
        # Even when the envelope coordinates are rewritten, the member targets the wrong release.
        wrong["receipt"]["input_sha256"] = correct["receipt"]["input_sha256"]
        cycle.stages["ack"] = wrong
        self.assertEqual(self.evaluate(cycle)["reason"], "durable_ref_mismatch")
        wrong.pop("receipt")
        wrong["run"]["conclusion"] = "skipped"
        cycle.stages.pop("health")
        result = self.evaluate(cycle)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["cycles"][0]["faults"][0]["reason"], "workflow_skipped")

    def test_untied_health_rerun_cannot_make_cycle_complete(self):
        cycle = self.chain()
        cycle.stages["health"]["run"]["run_attempt"] = 2
        result = self.evaluate(cycle, namespace="live")
        self.assertEqual(result["cycles"][0]["faults"][-1]["reason"], "unlinked_stage_rerun")
        self.assertEqual(result["live_evidence_cycles"], 0)

    def test_artifact_id_cannot_be_reused_across_native_attempts(self):
        first = self.chain(published=False)
        second = self.chain(slot="2026-12-12T08:37:00+00:00", seed=200)
        second.stages["collector"]["artifact"]["id"] = first.stages["collector"]["artifact"]["id"]
        self.assertEqual(self.evaluate(first, second)["reason"], "artifact_identity_replayed")

    def test_exact_archive_bytes_cannot_encode_another_observation(self):
        first = self.chain(published=False)
        fresh = Cycle("2026-12-12T08:37:00+00:00", 200, self.good)
        receipt = fresh.collect()
        archive = first.stages["collector"]["artifact"]["sha256"]
        fresh.stages["collector"]["artifact"].update(sha256=archive, digest="sha256:" + archive)
        receipt["archive_sha256"] = archive
        self.assertEqual(self.evaluate(first, fresh)["reason"], "source_archive_replayed")

    def test_later_health_cannot_backdate_predecessor_last_good(self):
        first = self.chain()
        first.health("published", minute=500)
        second = self.chain(published=False, slot="2026-12-12T08:37:00+00:00", seed=200, last_good=first.target)
        self.assertEqual(self.evaluate(first, second)["reason"], "last_good_from_future_cycle")
        degraded = Cycle(second.slot, 300, first.target)
        key = e.fault(second.slot, "collector", "missing_schedule")["key"]
        degraded.health("incomplete", fault_keys=[key], minute=121)
        first.health("published", minute=600)
        self.assertEqual(self.evaluate(first, degraded)["reason"], "last_good_from_future_cycle")

    def test_same_run_ack_rerun_uses_attempt_start_not_original_creation(self):
        cycle = self.chain()
        good = cycle.stages["ack"]
        failed = deepcopy(good)
        failed.pop("receipt")
        failed["run"].update(conclusion="failure", updated_at=cycle.at(17))
        good["run"].update(run_attempt=2, run_started_at=cycle.at(18))
        good["receipt"]["run"][1] = 2
        cycle.save(good["receipt"])
        key = e.fault(self.slot, "ack", "workflow_failed", subject=cycle.id)["key"]
        cycle.stages["ack"] = failed
        cycle.recovery.append({"stage": "ack", "fault_key": key, "previous_run": [104, 1],
                               "ordinal": 1, "attempt": good})
        cycle.health("published", fault_keys=[key])
        result = self.evaluate(cycle)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["cycles"][0]["verified_recoveries"], 1)
        failed["run"]["display_title"] = "Catalogue ack 999 / attempt 1"
        self.assertEqual(self.evaluate(cycle)["reason"], "ack_dispatch_mismatch")

    def test_in_progress_same_run_rerun_without_heartbeat_uses_attempt_start(self):
        cycle = self.chain()
        ack = cycle.stages["ack"]
        replacement = deepcopy(ack)
        replacement.pop("receipt")
        replacement["run"].update(run_attempt=2, status="in_progress", conclusion=None,
                                  run_started_at=cycle.at(22), updated_at=cycle.at(23))
        ack.pop("receipt")
        ack["run"]["conclusion"] = "failure"
        cycle.stages.pop("health")
        key = e.fault(self.slot, "ack", "workflow_failed", subject=cycle.id)["key"]
        cycle.recovery.append({"stage": "ack", "fault_key": key, "previous_run": [104, 1],
                               "ordinal": 1, "attempt": replacement})
        result = self.evaluate(cycle, as_of=cycle.at(24))
        self.assertTrue(result["accepted"], result)
        self.assertIn("running", [row["reason"] for row in result["cycles"][0]["faults"]])
        replacement["run"].update(status="queued", run_started_at=None)
        queued = self.evaluate(cycle, as_of=cycle.at(24))
        self.assertTrue(queued["accepted"], queued)
        self.assertIn("running", [row["reason"] for row in queued["cycles"][0]["faults"]])
        replacement["run"].update(id=999, run_attempt=1, created_at=cycle.at(1500), updated_at=cycle.at(1501))
        self.assertEqual(self.evaluate(cycle, as_of=cycle.at(1502))["reason"], "recovery_input_expired")

    def test_missing_internal_slot_is_emitted(self):
        first = self.chain(published=False)
        third = self.chain(slot="2026-12-12T14:49:00+00:00", seed=300)
        result = self.evaluate(first, third)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(len(result["cycles"]), 3)
        self.assertEqual(result["cycles"][1]["scheduled_at"], "2026-12-12T08:37:00+00:00")
        self.assertEqual(result["cycles"][1]["faults"][0]["reason"], "missing_schedule")

    def test_exact_verify_and_no_change_are_bound_to_same_base_candidate(self):
        cycle = self.chain()
        cycle.stages["promotion"]["receipt"]["main_registry_sha256"] = d("unknown-registry")
        self.assertEqual(self.evaluate(cycle)["reason"], "promotion_output_mismatch")
        cycle = self.chain(published=False)
        shadow = cycle.stages["shadow"]["receipt"]
        shadow["promotion_rows"] = 1
        cycle.stages["promotion"]["receipt"]["input_sha256"] = e.seal(shadow)
        self.assertEqual(self.evaluate(cycle)["reason"], "promotion_output_mismatch")

    def test_no_change_with_holds_cannot_claim_publication(self):
        cycle = self.chain(published=False, holds=2)
        cycle.publish()
        self.assertEqual(self.evaluate(cycle)["reason"], "publication_claimed_for_no_change")

    def test_rehashed_mismatches_still_fail_closed(self):
        mutations = (
            ("collector", "run", "event", "workflow_dispatch", "workflow_identity_mismatch"),
            ("collector", "run", "run_attempt", True, "invalid_integer"),
            ("collector", "artifact", "digest", "sha256:" + d("forgery"), "artifact_identity_mismatch"),
            ("shadow", "run", "display_title", "Catalogue 999 / resume 0", "shadow_dispatch_mismatch"),
            ("promotion", "run", "path", ".github/workflows/canonical-update-promotion.yml", "workflow_identity_mismatch"),
            ("promotion", "receipt", "dispatch_inputs", {"shadow_run": "101", "shadow_attempt": "2"},
             "promotion_checkpoint_mismatch"),
            ("publication", "receipt", "input_sha256", d("replayed-receipt"), "receipt_predecessor_mismatch"),
        )
        for stage, field, key, bad, reason in mutations:
            with self.subTest(reason=reason):
                cycle = self.chain()
                cycle.stages[stage][field][key] = bad
                result = self.evaluate(cycle)
                self.assertEqual(result.get("reason"), reason, result)
                self.assertEqual(result["last_good"], self.good)

    def test_ref_and_byte_tampering_and_malformed_json(self):
        cycle = self.chain()
        cycle.stages["ack"]["receipt"]["durable"]["ref_target"] = d("unrelated", 40)
        self.assertEqual(self.evaluate(cycle)["reason"], "durable_ref_mismatch")
        cycle = self.chain()
        cycle.stages["health"]["receipt"]["durable"]["body_utf8"] += " "
        self.assertEqual(self.evaluate(cycle)["reason"], "durable_member_mismatch")
        raw = b'{"duplicate":1,"duplicate":2}'
        self.assertEqual(e.evaluate(raw, expected_sha256=d("untrusted"))["reason"], "capture_sha256_mismatch")
        self.assertEqual(e.evaluate(raw, expected_sha256=sha256(raw).hexdigest())["reason"], "duplicate_json_key")
        for raw in (b"{", b"[]", b"\xff", b'{"bad":NaN}'):
            with self.subTest(raw=raw):
                self.assertFalse(e.evaluate(raw, expected_sha256=sha256(raw).hexdigest())["accepted"])


if __name__ == "__main__":
    unittest.main()
