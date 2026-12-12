import contextlib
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

    def test_publication_does_not_dispatch_twice_or_ignore_failed_readback(self):
        sha = "a" * 40
        marker = f"Catalogue publication {sha}"
        listing = {"workflow_runs": [{"display_title": marker, "id": 42, "head_sha": sha}]}
        with mock.patch.object(promotion, "git", return_value=sha), \
                mock.patch.object(promotion, "commit_trailers", return_value={"Catalogue-manifest": "b" * 64}), \
                mock.patch.object(promotion, "remote_tip", return_value=None) as tip, \
                mock.patch.object(promotion, "api", return_value=listing), \
                mock.patch.object(promotion, "dispatch") as dispatch, \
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


    def test_continuation_uses_exact_checkpoint_and_honors_stop_signals(self):
        report = {"pending": 629, "list_completeness": "unknown", "http_429": 0,
                  "stop_reason": "wall_time", "observation": {"producer_run_id": "42"}}
        with mock.patch.object(promotion, "api", return_value={"total_count": 0, "workflow_runs": []}) as listing, \
                mock.patch.object(promotion, "dispatch") as dispatch:
            promotion.continue_reconcile(report, 100)
            dispatch.assert_called_once_with(promotion.SHADOW, "main", {
                "collector_run": "42", "resume_dry_run": "100", "previous_shadow_run": "100",
            })
            dispatch.reset_mock()
            for override in ({"pending": 0}, {"http_429": 1}, {"stop_reason": "high_failure_rate"},
                             {"list_completeness": "incomplete"}):
                promotion.continue_reconcile(report | override, 100)
            listing.assert_called_once()
            dispatch.assert_not_called()
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            recent = [{"display_title": f"Catalogue 42 / resume {r}", "created_at": now} for r in range(100, 108)]
            listing.return_value = {"total_count": 8, "workflow_runs": recent}
            promotion.continue_reconcile(report, 100)  # duplicate handoff
            promotion.continue_reconcile(report, 108)  # ninth continuation today
            dispatch.assert_not_called()

    def test_report_counts_only_rows_actually_landed(self):
        report = {"pending": 629, "dispositions": {"needs_review": 20}, "per_id": {
            "1": {"list_diff": "added"}, "2": {"list_diff": "changed"}, "3": {"list_diff": "added"},
        }}
        self.assertEqual(promotion.promotion_counts(report, {"1", "2"}),
                         {"added": 1, "changed": 1, "verified": 2, "holds": 20, "pending": 629})


if __name__ == "__main__":
    unittest.main()
