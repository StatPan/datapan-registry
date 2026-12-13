import contextlib
from copy import deepcopy
import datetime as dt
import importlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from catalogue_verified_promotion import (  # noqa: E402
    ACK_PREFIX, GateError, compose, digest, git, land, publish_pending,
)

promotion = importlib.import_module("catalogue_verified_promotion")
shadow = importlib.import_module("reconcile-catalogue-shadow")


class CataloguePromotionTests(unittest.TestCase):
    def test_nonforce_push_rejects_stale_base_even_after_check_passes(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            git("init", "--bare", "remote.git")
            git("init", "--initial-branch=main")
            git("config", "user.name", "test")
            git("config", "user.email", "test@example.test")
            git("remote", "add", "origin", "./remote.git")
            git("commit", "--allow-empty", "-m", "base")
            base = git("rev-parse", "HEAD").strip()
            git("push", "origin", "HEAD:refs/heads/main")
            git("commit", "--allow-empty", "-m", "candidate")
            candidate = git("rev-parse", "HEAD").strip()
            git("checkout", "--detach", base)
            git("commit", "--allow-empty", "-m", "other workflow")
            moved = git("rev-parse", "HEAD").strip()
            git("push", "origin", "HEAD:refs/heads/main")
            self.assertFalse(land(base, candidate))
            self.assertEqual(promotion.remote_tip(), moved)
            with self.assertRaisesRegex(GateError, "parent_mismatch"):
                land(moved, candidate)
            git("commit", "--allow-empty", "-m", "recomposed candidate")
            rebuilt = git("rev-parse", "HEAD").strip()
            self.assertTrue(land(moved, rebuilt))
            self.assertTrue(land(moved, rebuilt))  # duplicate delivery is idempotent
            git("commit", "--allow-empty", "-m", "unexpected second parent")
            second_parent = git("rev-parse", "HEAD").strip()
            tree = git("rev-parse", "HEAD^{tree}").strip()
            final = git("commit-tree", tree, "-p", rebuilt, "-p", second_parent, "-m", "release").strip()
            with self.assertRaisesRegex(GateError, "parent_mismatch"):
                land(rebuilt, final)
            self.assertEqual(promotion.remote_tip(), rebuilt)
            stamp = "2026-12-12T00:00:00+00:00"
            exact = promotion.build_commit(rebuilt, "content-bound release", stamp)
            self.assertEqual(git("show", "-s", "--format=%P", exact).strip(), rebuilt)
            self.assertTrue(land(rebuilt, exact))
            self.assertEqual(promotion.remote_tip(), exact)

    def archive(self, now):
        base = [{"id": "1", "value": "old"}, {"id": "2", "value": "held"}]
        replacement = {"id": "1", "value": "new"}
        detail = shadow.encode({"identity": "1", "verified_at": now.isoformat(), "detail": {"kind": "rest"}})
        address = digest(detail)
        delta = {"1": {"before": digest(shadow.encode(base[0])), "after": digest(shadow.encode(replacement)),
                       "detail": address, "verified_at": now.isoformat()}}
        candidate = shadow.encode([replacement, base[1]])
        identity = "a" * 64
        report = {"key": {"observation_id": identity, "policy": shadow.POLICY, "canonical_sha256": digest(shadow.encode(base))},
                  "list_integrity": "count_matched", "list_completeness": "unknown", "promotion_rows": 1,
                  "candidate_sha256": digest(candidate), "per_id": {
                      "1": {"disposition": "verified_update", "detail_kind": "rest", "detail_sha256": address,
                            "verified_at": now.isoformat(), "list_diff": "changed"},
                      "2": {"disposition": "needs_review"}}}
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as output:
            for name, data in (("evidence.json", shadow.encode(report)), ("promotion-diff.json", shadow.encode(delta)),
                               ("candidate.registry.json", candidate), (f"details/{address}.json", detail)):
                output.writestr(name, data)
        self.addCleanup(payload.close)
        archive = zipfile.ZipFile(payload)
        self.addCleanup(archive.close)
        return archive, base, replacement, identity

    def test_recompose_preserves_held_row_and_rejects_conflict_and_expired_evidence(self):
        now = dt.datetime.now(dt.timezone.utc)
        archive, base, replacement, identity = self.archive(now)
        self.assertEqual(json.loads(compose(archive, shadow.encode(base), now)[1]), [replacement, base[1]])
        base[1]["value"] = "changed on main independently"
        self.assertEqual(compose(archive, shadow.encode(base), now)[0], identity)
        self.assertEqual(json.loads(compose(archive, shadow.encode(base), now)[1]), [replacement, base[1]])
        base[0] = replacement
        self.assertEqual(compose(archive, shadow.encode(base), now)[1:], (None, {}))
        base[0] = {"id": "1", "value": "conflicting"}
        with self.assertRaisesRegex(GateError, "stale_base_conflicting_row"):
            compose(archive, shadow.encode(base), now)
        with self.assertRaisesRegex(GateError, "expired"):
            compose(archive, shadow.encode(base), now + dt.timedelta(hours=25))

    def test_rebased_seoul_migration_requires_complete_unique_ownership(self):
        now = dt.datetime.now(dt.timezone.utc)
        original = shadow.seoul.load_historical_subject_snapshot()["subject_row"]
        oa109, oa101, oa108 = original["operations"]
        base = {original["id"]: original}
        for identity, operation in (("15057982", oa101), ("15058970", oa108)):
            entry = deepcopy(original)
            entry["id"] = identity
            entry["operations"] = [deepcopy(operation)]
            for item in (entry, entry["operations"][0]):
                item["source"]["url"] = f"https://www.data.go.kr/catalog/{identity}/openapi.json"
                shadow.raw(item)["list_id"] = identity
            base[identity] = entry
        updated = {**original, "operations": [oa109]}
        identity = original["id"]
        resolver = {"kind": "link", "urls": [oa109["endpoint"]], **{field: "b" * 64 for field in (
            "catalog_sha256", "page_sha256", "resolver_sha256",
        )}}
        detail = shadow.encode({"identity": identity, "verified_at": now.isoformat(), "detail": resolver})
        address = digest(detail)
        delta = {identity: {"before": digest(shadow.encode(original)), "after": digest(shadow.encode(updated)),
                            "detail": address, "verified_at": now.isoformat()}}
        candidate = shadow.encode(list({**base, identity: updated}.values()))
        baseline = shadow.encode(list(base.values()))
        report = {"key": {"observation_id": "a" * 64, "policy": shadow.POLICY, "canonical_sha256": digest(baseline)},
                  "list_integrity": "count_matched", "list_completeness": "unknown", "promotion_rows": 1,
                  "candidate_sha256": digest(candidate), "per_id": {identity: {"disposition": "verified_update",
                      "detail_kind": "link", "detail_sha256": address, "verified_at": now.isoformat(), "list_diff": "changed"}}}
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as output:
            for name, data in (("evidence.json", shadow.encode(report)), ("promotion-diff.json", shadow.encode(delta)),
                               ("candidate.registry.json", candidate), (f"details/{address}.json", detail)):
                output.writestr(name, data)
        with zipfile.ZipFile(payload) as archive:
            self.assertEqual(json.loads(compose(archive, baseline, now)[1]), json.loads(candidate))
            unrelated = {"id": "42", "operations": []}
            rebased = [*base.values(), unrelated]
            self.assertIsNotNone(compose(archive, shadow.encode(rebased), now)[1])
            invalid = ([original, base["15057982"]],
                       [*base.values(), {**unrelated, "operations": [oa101]}],
                       [original, base["15058970"], {**base["15057982"], "operations": [oa101, oa101]}])
            for rows in invalid:
                with self.assertRaisesRegex(GateError, "reviewed_seoul_owner_set_mismatch"):
                    compose(archive, shadow.encode(rows), now)

    def test_publication_does_not_dispatch_twice_or_ignore_failed_readback(self):
        sha = "a" * 40
        marker = f"Catalogue publication {sha}"
        listing = {"workflow_runs": [{"display_title": marker, "id": 42, "head_sha": sha}]}
        with mock.patch.object(promotion, "git", return_value=sha), \
                mock.patch.object(promotion, "commit_trailers", return_value={"Catalogue-manifest": "b" * 64}), \
                mock.patch.object(promotion, "remote_tip", return_value=None) as tip, \
                mock.patch.object(promotion, "api", return_value=listing), \
                mock.patch.object(promotion, "dispatch") as dispatch, \
                mock.patch.object(promotion, "readback_completed", return_value=False), \
                mock.patch.object(promotion, "exact_run", return_value={"status": "in_progress"}) as exact:
            self.assertTrue(publish_pending())
            dispatch.assert_not_called()
            exact.return_value = {"status": "completed", "conclusion": "failure", "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}
            with self.assertRaisesRegex(GateError, "publication_failed"):
                publish_pending()
            dispatch.assert_not_called()
            tip.return_value = "b" * 40
            self.assertFalse(publish_pending())
            tip.assert_called_with(ACK_PREFIX + sha)


    @mock.patch.object(promotion, "continuation_window_open", lambda *_: True)
    @mock.patch.object(promotion, "claim_continuation", lambda *_: True)
    @mock.patch.object(promotion, "git", lambda *_: "fenced")
    def test_continuation_uses_exact_checkpoint_and_honors_stop_signals(self):
        report = {"pending": 629, "list_completeness": "unknown", "http_429": 0,
                  "stop_reason": "wall_time", "observation": {"producer_run_id": "42"}}
        with mock.patch.object(promotion, "api", return_value={"total_count": 0, "workflow_runs": []}) as listing, \
                mock.patch.object(promotion, "dispatch") as dispatch:
            promotion.continue_reconcile(report, 100, "a" * 40)
            dispatch.assert_called_once_with(promotion.SHADOW, "main", {
                "collector_run": "42", "resume_dry_run": "100", "previous_shadow_run": "100",
            })
            dispatch.reset_mock()
            for override in ({"pending": 0}, {"http_429": 1}, {"stop_reason": "high_failure_rate"},
                             {"list_completeness": "incomplete"}, {"pending_unchanged": True}):
                promotion.continue_reconcile(report | override, 100, "a" * 40)
            listing.assert_called_once()
            dispatch.assert_not_called()
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            recent = [{"display_title": f"Catalogue 42 / resume {r}", "created_at": now,
                       "status": "completed", "conclusion": "success"} for r in range(100, 108)]
            listing.return_value = {"total_count": 8, "workflow_runs": recent}
            promotion.continue_reconcile(report, 100, "a" * 40)  # duplicate handoff
            promotion.continue_reconcile(report, 108, "a" * 40)  # ninth continuation today
            dispatch.assert_not_called()

    def test_cancelled_continuation_cannot_prove_no_provider_reads(self):
        report = {"pending": 629, "list_completeness": "unknown", "http_429": 0, "stop_reason": "wall_time",
                  "observation": {"producer_run_id": "42"}}
        row = {"display_title": "Catalogue 42 / resume 100", "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
               "status": "completed", "conclusion": "cancelled"}
        with mock.patch.object(promotion, "api", return_value={"total_count": 1, "workflow_runs": [row]}) as listing, \
                mock.patch.object(promotion, "dispatch") as dispatch:
            promotion.continue_reconcile(report, 100, "a" * 40)
            dispatch.assert_not_called()
            for status, conclusion in (("queued", None), ("completed", "success")):
                row.update(status=status, conclusion=conclusion)
                promotion.continue_reconcile(report, 100, "a" * 40)
            row.update(status="completed", conclusion="cancelled")
            listing.return_value = {"total_count": 8, "workflow_runs": [row] * 8}
            promotion.continue_reconcile(report, 100, "a" * 40)
            dispatch.assert_not_called()

    def test_ack_recovery_callback_cannot_displace_queued_exact_promotion(self):
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
        promotion_workflow = yaml.safe_load((workflows / "catalogue-verified-promotion.yml").read_text())
        ack = yaml.safe_load((workflows / "canonical-update-publication-ack.yml").read_text())
        self.assertIn("needs.reconcile.outputs.catalogue_confirmed == 'true'", ack["jobs"]["resume-catalogue"]["if"])
        self.assertEqual(ack["jobs"]["reconcile"]["outputs"]["catalogue_confirmed"],
                         "${{ steps.recover.outputs.catalogue_confirmed }}")
        group = promotion_workflow["concurrency"]["group"]
        self.assertEqual(group, "catalogue-verified-promotion-${{ inputs.shadow_run != '' && 'exact' || 'recovery' }}")
        self.assertFalse(promotion_workflow["concurrency"]["cancel-in-progress"])
        prefix = group.split("${{", 1)[0]
        running, pending = {prefix + "exact": "slice 1"}, {}
        for shadow_run, run in (("2", "slice 2"), ("", "ack recovery")):
            key = prefix + ("exact" if shadow_run else "recovery")
            (pending if key in running else running)[key] = run
        self.assertEqual(pending[prefix + "exact"], "slice 2")
        self.assertEqual(running[prefix + "recovery"], "ack recovery")

    def test_landing_immediately_dispatches_publication_lane(self):
        from contextlib import ExitStack

        base, head, producer = "a" * 40, "b" * 40, "c" * 40
        identity = "d" * 64
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        candidate = b"new catalogue"
        manifest = json.dumps({"artifacts": [{"path": promotion.REGISTRY, "sha256": digest(candidate),
                                             "bytes": len(candidate)}]}).encode()
        report = {"key": {"observation_id": identity, "canonical_sha256": digest(candidate)},
                  "observation": {"observed_at": now}, "pending": 0, "dispositions": {},
                  "per_id": {"1": {"list_diff": "added"}}}
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as bundle:
            bundle.writestr("evidence.json", shadow.encode(report))
            bundle.writestr("holds.md", "No holds")
        action_order = []
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory), ExitStack() as stack:
            registry = Path(promotion.REGISTRY)
            registry.parent.mkdir()
            registry.write_bytes(b"prior catalogue")
            methods = {"read_shadow": {"return_value": (zipfile.ZipFile(payload), producer)},
                       "current_catalogue_source": {"return_value": ""},
                       "compose": {"return_value": (identity, candidate, {"1": {"verified_at": now}})},
                       "prepare_release": {"return_value": (head, manifest)}, "command": {},
                       "audit_pr": {"return_value": 1}, "exact_release_check": {},
                       "api": {"return_value": {"state": "open", "head": {"sha": head}, "base": {"ref": "main"}}},
                       "land": {"side_effect": lambda *_: action_order.append("fast-forward") or True},
                       "dispatch": {"side_effect": lambda *args: action_order.append(args)}}
            for name, args in methods.items():
                stack.enter_context(mock.patch.object(promotion, name, **args))
            stack.enter_context(mock.patch.object(promotion.subprocess, "run", return_value=mock.Mock(returncode=0)))
            def git_stub(*args, **_):
                if args[0] == "show" and args[-1].endswith(":manifest.json"):
                    return manifest
                if args[0] == "show" and args[-1].endswith(":" + promotion.REGISTRY):
                    return f"version https://git-lfs.github.com/spec/v1\noid sha256:{digest(candidate)}\nsize {len(candidate)}\n".encode()
                return base if args[0] == "rev-parse" else ""
            stack.enter_context(mock.patch.object(promotion, "git", side_effect=git_stub))
            promotion.promote(100, 1, Path.cwd())
        self.assertEqual(action_order, ["fast-forward", (promotion.PROMOTE, "main", {})])

    def test_ack_dispatch_failure_never_republishes_completed_readback(self):
        sha = "a" * 40
        marker = f"Catalogue publication {sha}"
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
        attempts = [
            {"workflow_runs": []},  # launch exactly one publication
            {"workflow_runs": [{"display_title": marker, "id": 42, "head_sha": sha}]},
            {"jobs": [{"name": "validate", "steps": [{"name": name, "conclusion": "success"}
                                                      for name in promotion.PUBLISH_STEPS]}]},
            {"workflow_runs": []},  # ack dispatch of the failed publisher never appeared
        ]
        with mock.patch.object(promotion, "git", return_value=sha), \
                mock.patch.object(promotion, "commit_trailers", return_value={"Catalogue-manifest": "b" * 64}), \
                mock.patch.object(promotion, "remote_tip", return_value=None), \
                mock.patch.object(promotion, "api", side_effect=attempts), \
                mock.patch.object(promotion, "dispatch") as dispatch, \
                mock.patch.object(promotion, "exact_run", return_value={"id": 42, "run_attempt": 1,
                    "status": "completed", "conclusion": "failure", "updated_at": old.isoformat()}):
            self.assertTrue(publish_pending())
            self.assertTrue(publish_pending())
            self.assertEqual([call.args[0] for call in dispatch.call_args_list], [promotion.PUBLISH, promotion.ACK])
            dispatch.assert_called_with(promotion.ACK, "main", {"publisher_run": "42", "publisher_attempt": "1"})

    @mock.patch.object(promotion, "continuation_window_open", lambda *_: True)
    @mock.patch.object(promotion, "claim_continuation", lambda *_: True)
    def test_late_ack_recovers_exact_landed_slice_with_629_pending_once(self):
        sha = "a" * 40
        observed = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=41)
        identity = "b" * 64
        report = {"pending": 629, "list_completeness": "unknown", "http_429": 0, "stop_reason": "wall_time",
                  "key": {"observation_id": identity}, "observation": {"producer_run_id": "42"}}
        def archive(*_):
            payload = io.BytesIO()
            with zipfile.ZipFile(payload, "w") as bundle:
                bundle.writestr("evidence.json", shadow.encode(report))
            return zipfile.ZipFile(payload), sha
        dispatched = {"display_title": "Catalogue 42 / resume 100", "created_at": observed.isoformat(),
                      "status": "completed", "conclusion": "success"}
        with mock.patch.object(promotion, "current_catalogue_source", return_value=sha), \
                mock.patch.object(promotion, "remote_tip", side_effect=[None, "c" * 40, "c" * 40]), \
                mock.patch.object(promotion, "commit_trailers", return_value={promotion.TRAILER: identity,
                                                                            "Catalogue-slice": "100000001"}), \
                mock.patch.object(promotion, "git", return_value=observed.isoformat()), \
                mock.patch.object(promotion, "read_shadow", side_effect=archive) as read, \
                mock.patch.object(promotion, "api", side_effect=[{"total_count": 0, "workflow_runs": []},
                    {"total_count": 1, "workflow_runs": [dispatched]}]), \
                mock.patch.object(promotion, "dispatch") as dispatch:
            promotion.recover_landed()  # no ack yet
            read.assert_not_called()
            promotion.recover_landed()  # late ack
            promotion.recover_landed()  # scheduled recovery must not duplicate
            read.assert_called_with(100, 1)
            dispatch.assert_called_once_with(promotion.SHADOW, "main", {
                "collector_run": "42", "resume_dry_run": "100", "previous_shadow_run": "100",
            })

    def test_report_counts_only_rows_actually_landed(self):
        report = {"pending": 629, "dispositions": {"needs_review": 20}, "per_id": {
            "1": {"list_diff": "added"}, "2": {"list_diff": "changed"}, "3": {"list_diff": "added"},
        }}
        self.assertEqual(promotion.promotion_counts(report, {"1", "2"}),
                         {"added": 1, "changed": 1, "verified": 2, "holds": 20, "pending": 629})


if __name__ == "__main__":
    unittest.main()
