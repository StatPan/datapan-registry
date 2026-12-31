import contextlib
from copy import deepcopy
import datetime as dt
import importlib
import io
import json
import multiprocessing
import os
import signal
from pathlib import Path
import subprocess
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


class DryPreparationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.output = self.root / "out"
        self.output.mkdir()
        self.registry = self.root / promotion.REGISTRY
        self.registry.parent.mkdir()
        self.registry.write_bytes(b"baseline")
        self.members = {"evidence.json": b'{"observation":{"observed_at":"now"}}',
                        "promotion-diff.json": b"[]", "holds.md": b"new holds"}
        self.expected = self.members | {
            "release-diff-stat.txt": b"--stat", "release-diff-numstat.txt": b"--numstat",
            "release-sha256.txt": (f"{promotion.digest(b'manifest')}  manifest.json\n"
                                   f"{promotion.digest(b'candidate')}  {promotion.REGISTRY}\n").encode(),
        }
        self.old = {name: b"old" for name in self.expected}
        for name, raw in self.old.items():
            (self.output / name).write_bytes(raw)
        with zipfile.ZipFile(self.root / "input.zip", "w") as bundle:
            for name, raw in self.members.items():
                bundle.writestr(name, raw)

    def prepare(self, stop=None, candidate=b"candidate"):
        import atomic_output
        activate = atomic_output.activate_directory
        write = atomic_output.atomic_write
        read = promotion.member
        if stop:  # Child-only scratch; the parent removes it even after SIGKILL.
            tempfile.tempdir = str(self.root)

        def stage_write(path, data):
            write(path, data)
            cut("staged:" + path.name)

        def cut(point):
            if stop == point:
                os.kill(os.getpid(), signal.SIGKILL)

        def member(archive, name, limit):
            cut(name)
            return read(archive, name, limit)

        def git(*args, **kwargs):
            if args[0] == "clone":
                (Path(args[-1]) / "data").mkdir(parents=True)
            if args[0] == "diff":
                cut(args[1])
                return args[1]
            return "base"

        def switch(stage, target):
            cut("before")
            activate(stage, target)
            cut("after")

        with (contextlib.chdir(self.root), zipfile.ZipFile("input.zip") as bundle,
              mock.patch.object(atomic_output, "activate_directory", switch),
              mock.patch.object(atomic_output, "atomic_write", stage_write),
              mock.patch.object(promotion, "member", member), mock.patch.object(promotion, "git", git),
              mock.patch.object(promotion, "compose", return_value=("id", candidate, {})),
              mock.patch.object(promotion, "prepare_release", return_value=("head", b"manifest"))):
            promotion.dry_prepare(bundle, self.output)

    def contents(self):
        return {path.name: path.read_bytes() for path in self.output.iterdir()}

    def test_killed_preparation_never_mixes_generations(self):
        for point in ("promotion-diff.json", "holds.md", "--numstat", "staged:evidence.json",
                      "staged:release-diff-stat.txt", "before", "after"):
            with self.subTest(point=point):
                for name, raw in self.old.items():
                    (self.output / name).write_bytes(raw)
                self.interrupt(point)
                self.assertEqual(self.contents(), self.expected if point == "after" else self.old)
                self.assertEqual(self.registry.read_bytes(), b"baseline")
                self.prepare()
                self.assertEqual(self.contents(), self.expected)
                self.assertEqual(list(self.root.glob(".out.*")), [])

    def interrupt(self, point):
        child = multiprocessing.get_context("fork").Process(target=self.prepare, args=(point,))
        child.start()
        child.join(10)
        if child.is_alive():
            child.kill()
            child.join()
            self.fail("preparation did not finish")
        self.assertEqual(child.exitcode, -signal.SIGKILL)

    def test_retry_after_checkpoint_advance_and_detail_pruning(self):
        checkpoint = self.output / "checkpoint.json"
        detail = self.output / "details" / ("a" * 64 + ".json")
        detail.parent.mkdir()
        for point in ("staged:evidence.json", "after"):
            checkpoint.write_bytes(b"old")
            detail.write_bytes(b"old")
            self.interrupt(point)
            shadow.write(checkpoint, {"progress": 1})
            detail.unlink()
            self.prepare()
            self.assertEqual(json.loads(checkpoint.read_bytes()), {"progress": 1})
            self.assertFalse(detail.exists())
            self.assertEqual(list(self.root.glob(".out.*")), [])

    def test_first_generation_and_unsafe_stage(self):
        self.output = self.root / "new"
        self.interrupt("staged:evidence.json")
        self.assertFalse(self.output.exists())
        self.prepare()
        self.assertEqual(self.contents(), self.expected)
        stage = self.root / ".new.datapan-stage"
        stage.mkdir()
        foreign = stage / "foreign"
        foreign.write_bytes(b"keep")
        with self.assertRaises(ValueError):
            self.prepare(candidate=None)
        self.assertEqual(foreign.read_bytes(), b"keep")
        self.assertEqual(self.contents(), self.expected)

    def test_real_checkout_isolated_on_regeneration_error(self):
        def fail(*args):
            self.assertNotEqual(Path.cwd(), self.root)
            self.assertEqual(Path(promotion.REGISTRY).read_bytes(), b"candidate")
            self.assertEqual(Path(".datapan/catalogue-release-baseline.json").read_bytes(), b"baseline")
            raise RuntimeError("regeneration failed")

        with (contextlib.chdir(self.root), zipfile.ZipFile("input.zip") as bundle,
              mock.patch.object(promotion, "compose", return_value=("id", b"candidate", {})),
              mock.patch.object(promotion, "prepare_release", fail)):
            promotion.git("init", "-q")
            promotion.git("add", promotion.REGISTRY)
            promotion.git("-c", "user.name=test", "-c", "user.email=test", "commit", "-qm", "fixture")
            with self.assertRaisesRegex(RuntimeError, "regeneration failed"):
                promotion.dry_prepare(bundle, self.output)
            self.assertEqual(promotion.git("diff", "HEAD"), "")
            self.assertEqual(self.contents(), self.old)

    def test_no_patch_replay_binds_candidate_to_evidence(self):
        name = "candidate.registry.json"
        (self.output / name).write_bytes(b"old")
        report = json.loads(self.members["evidence.json"])
        report["candidate_sha256"] = promotion.digest(b"new")
        for raw in (b"wrong", b"new"):
            members = self.members | {name: raw, "evidence.json": json.dumps(report).encode()}
            with zipfile.ZipFile(self.root / "input.zip", "w") as bundle:
                for key, data in members.items():
                    bundle.writestr(key, data)
            if raw == b"wrong":
                with self.assertRaisesRegex(promotion.GateError, "candidate_digest_mismatch"):
                    self.prepare(candidate=None)
                self.assertEqual(self.contents(), self.old | {name: b"old"})
            else:
                self.prepare(candidate=None)
                self.assertEqual(self.contents(), members)

    def test_no_candidate_retires_old_release_files(self):
        self.prepare(candidate=None)
        self.assertEqual(self.contents(), self.members)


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

    @contextlib.contextmanager
    def landing_repo(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            git("init", "--bare", "--initial-branch=main", "remote.git")
            git("init", "--initial-branch=main")
            git("config", "user.name", "test")
            git("config", "user.email", "test@example.test")
            git("remote", "add", "origin", "./remote.git")
            Path("catalogue").write_text("base")
            git("add", "catalogue")
            git("commit", "-m", "base")
            base = git("rev-parse", "HEAD").strip()
            git("push", "origin", f"{base}:refs/heads/main")
            Path("catalogue").write_text("verified")
            git("commit", "-am", "candidate")
            head = git("rev-parse", "HEAD").strip()
            yield base, head

    def test_lost_push_response_recovers_exact_head_even_after_main_advances(self):
        for advance in (False, True):
            with self.subTest(advance=advance), self.landing_repo() as (base, head):
                candidate_tree = git("rev-parse", f"{head}^{{tree}}").strip()
                tip = head
                push = ("push", "origin", f"{head}:refs/heads/main")

                def lose_response(*args, **kwargs):
                    nonlocal tip
                    if args[0] != "push":
                        return git(*args, **kwargs)
                    self.assertEqual(args[-1], push[-1])
                    git(*args, **kwargs)
                    if advance:
                        git("clone", "--no-local", "./remote.git", "writer")
                        git("-C", "writer", "config", "user.name", "writer")
                        git("-C", "writer", "config", "user.email", "writer@example.test")
                        Path("writer/other").write_text("unrelated update")
                        git("-C", "writer", "add", "other")
                        git("-C", "writer", "commit", "-m", "advance main")
                        tip = git("-C", "writer", "rev-parse", "HEAD").strip()
                        git("-C", "writer", "push", "origin", "HEAD:refs/heads/main")
                        with self.assertRaises(subprocess.CalledProcessError):
                            git("cat-file", "-e", tip)
                        raise subprocess.TimeoutExpired(args, 120)
                    raise subprocess.CalledProcessError(1, args)

                with mock.patch.object(promotion, "git", side_effect=lose_response) as called:
                    self.assertTrue(land(base, head))
                self.assertEqual(sum(call.args[0] == "push" for call in called.call_args_list), 1)
                self.assertEqual(promotion.remote_tip(), tip)
                self.assertEqual(git("show", "-s", "--format=%H %T %P", head).split(), [head, candidate_tree, base])
                if advance:
                    self.assertNotEqual(git("rev-parse", f"{tip}^{{tree}}").strip(), candidate_tree)
                    # A replay cannot push an ancestor back over the advanced tip.
                    self.assertTrue(land(base, head))
                    self.assertEqual(promotion.remote_tip(), tip)

    def test_interleaved_audit_fetch_cannot_substitute_for_main(self):
        for landed in (False, True):
            with self.subTest(landed=landed), self.landing_repo() as (base, head):
                tree = git("rev-parse", f"{head}^{{tree}}").strip()
                sibling = git("commit-tree", tree, "-p", base, "-m", "sibling").strip()
                main, audit = (head, sibling) if landed else (sibling, head)
                git("push", "origin", f"{audit}:refs/heads/audit")
                if not landed:
                    git("push", "origin", f"{main}:refs/heads/main")

                def interleave(*args, **kwargs):
                    result = git(*args, **kwargs)
                    if args[0] == "push":
                        self.assertTrue(landed)
                        raise subprocess.TimeoutExpired(args, 120)
                    if args[0] == "fetch":
                        git("fetch", "--no-tags", "origin", "refs/heads/audit")
                    return result

                with mock.patch.object(promotion, "git", side_effect=interleave):
                    self.assertIs(land(base, head), landed)
                self.assertEqual(git("rev-parse", "FETCH_HEAD").strip(), audit)
                self.assertEqual(promotion.remote_tip(), main)
                self.assertEqual(git("for-each-ref", "refs/catalogue-landing/"), "")

    def test_interrupted_observation_cleans_private_ref_and_preserves_fetch_head(self):
        with self.landing_repo() as (base, head):
            git("fetch", "--no-tags", "origin", "refs/heads/main")
            observed = []

            def interrupt(*args, **kwargs):
                result = git(*args, **kwargs)
                if args[0] == "push":
                    raise subprocess.TimeoutExpired(args, 120)
                if args[0] == "fetch":
                    observed.append(git("for-each-ref", "--format=%(refname)", "refs/catalogue-landing/").strip())
                    raise subprocess.TimeoutExpired(args, 120)
                return result

            with mock.patch.object(promotion, "git", side_effect=interrupt):
                for _ in range(2):
                    with self.assertRaisesRegex(GateError, "canonical_fast_forward_ambiguous"):
                        land(base, head)
                    self.assertEqual(git("for-each-ref", "refs/catalogue-landing/"), "")
                    self.assertEqual(git("rev-parse", "FETCH_HEAD").strip(), base)
            self.assertEqual(len(set(observed)), 2)
            for ref in observed:
                self.assertRegex(ref, r"^refs/catalogue-landing/[0-9a-f]{32}/observed-main$")

    def test_local_history_overrides_cannot_forge_a_landing(self):
        for override in ("replace", "graft"):
            with self.subTest(override=override), self.landing_repo() as (base, head):
                tree = git("rev-parse", f"{head}^{{tree}}").strip()
                sibling = git("commit-tree", tree, "-p", base, "-m", "sibling").strip()
                git("push", "origin", f"{sibling}:refs/heads/main")
                if override == "replace":
                    git("replace", "--graft", sibling, head)
                else:
                    Path(".git/info/grafts").write_text(f"{sibling} {head}\n")
                self.assertEqual(git("rev-parse", f"{sibling}^1").strip(), head)
                self.assertFalse(land(base, head))
                self.assertEqual(promotion.remote_tip(), sibling)

    def test_same_parent_and_tree_with_different_head_is_not_landing(self):
        with self.landing_repo() as (base, head):
            tree = git("rev-parse", f"{head}^{{tree}}").strip()
            sibling = git("commit-tree", tree, "-p", base, "-m", "not the verified head").strip()
            # A depth-1 fixture fetch during release preparation can coexist
            # with a complete, independent main history.
            fixture_root = git("commit-tree", tree, "-m", "fixture root").strip()
            fixture = git("commit-tree", tree, "-p", fixture_root, "-m", "fixture").strip()
            git("push", "origin", f"{fixture}:refs/heads/fixture")
            git("fetch", "--depth=1", "--no-tags", "origin", fixture)
            self.assertEqual(git("rev-parse", "--is-shallow-repository").strip(), "true")
            git("push", "origin", f"{sibling}:refs/heads/main")
            self.assertFalse(land(base, head))
            self.assertEqual(promotion.remote_tip(), sibling)

    def test_shallow_boundary_on_main_history_is_ambiguous(self):
        with self.landing_repo() as (base, head):
            tree = git("rev-parse", f"{base}^{{tree}}").strip()
            tip = git("commit-tree", tree, "-p", base, "-m", "advance main").strip()
            git("fetch", "--depth=1", "--no-tags", "origin", base)
            self.assertEqual(git("rev-parse", "--is-shallow-repository").strip(), "true")
            git("push", "origin", f"{tip}:refs/heads/main")
            with self.assertRaisesRegex(GateError, "canonical_fast_forward_ambiguous"):
                land(base, head)
            self.assertEqual(promotion.remote_tip(), tip)

    def test_candidate_reachable_only_through_merge_side_parent_is_ambiguous(self):
        with self.landing_repo() as (base, head):
            tree = git("rev-parse", f"{head}^{{tree}}").strip()
            other = git("commit-tree", tree, "-p", base, "-m", "first-parent successor").strip()
            tip = git("commit-tree", tree, "-p", other, "-p", head, "-m", "side-parent merge").strip()
            git("push", "origin", f"{tip}:refs/heads/main")
            with self.assertRaisesRegex(GateError, "canonical_fast_forward_ambiguous"):
                land(base, head)
            self.assertEqual(promotion.remote_tip(), tip)

    def test_missing_remote_main_after_failed_push_is_ambiguous(self):
        with self.landing_repo() as (base, head):
            def lose_remote(*args, **kwargs):
                if args[0] == "push":
                    git("--git-dir=remote.git", "update-ref", "-d", "refs/heads/main", base)
                    raise subprocess.CalledProcessError(1, args)
                return git(*args, **kwargs)

            with mock.patch.object(promotion, "git", side_effect=lose_remote) as called:
                with self.assertRaisesRegex(GateError, "canonical_fast_forward_ambiguous"):
                    land(base, head)
            self.assertEqual(sum(call.args[0] == "push" for call in called.call_args_list), 1)
            self.assertIsNone(promotion.remote_tip())

    def test_invalid_candidate_and_inconsistent_landed_identity_fail_closed(self):
        with self.landing_repo() as (base, head):
            with mock.patch.object(promotion, "git", wraps=git) as called:
                with self.assertRaisesRegex(GateError, "candidate_landing_identity_invalid"):
                    land(base, "HEAD")
                called.assert_not_called()
            push = ("push", "origin", f"{head}:refs/heads/main")
            show = ("show", "-s", "--format=%H %T %P", head)
            metadata = git(*show)
            alternate_tree = git("rev-parse", f"{base}^{{tree}}").strip()
            for drift in (f"{head} {alternate_tree} {base}", f"{head} {metadata.split()[1]} {base} {head}"):
                with self.subTest(drift=drift):
                    responses = iter((metadata, drift))

                    def inconsistent(*args, **kwargs):
                        if args[-len(show):] == show:
                            return next(responses)
                        if args[0] == "push":
                            self.assertEqual(args[-1], push[-1])
                            git(*args, **kwargs)
                            raise subprocess.CalledProcessError(1, args)
                        return git(*args, **kwargs)

                    with mock.patch.object(promotion, "git", side_effect=inconsistent):
                        with self.assertRaisesRegex(GateError, "canonical_fast_forward_ambiguous"):
                            land(base, head)
            self.assertEqual(promotion.remote_tip(), head)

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
                  "pending": 0, "dispositions": {"needs_review": 1},
                  "list_integrity": "count_matched", "list_completeness": "unknown", "promotion_rows": 1,
                  "candidate_sha256": digest(candidate), "per_id": {
                      "1": {"disposition": "verified_update", "detail_kind": "rest", "detail_sha256": address,
                            "verified_at": now.isoformat(), "list_diff": "changed"},
                      "2": {"disposition": "needs_review"}}}
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as output:
            for name, data in (("evidence.json", shadow.encode(report)), ("promotion-diff.json", shadow.encode(delta)),
                               ("candidate.registry.json", candidate), (f"details/{address}.json", detail),
                               ("holds.md", b"One row needs review")):
                output.writestr(name, data)
        self.addCleanup(payload.close)
        archive = zipfile.ZipFile(payload)
        self.addCleanup(archive.close)
        return archive, base, replacement, identity

    def test_dry_replay_restores_details_and_rejects_broken_held_evidence(self):
        now = dt.datetime.now(dt.timezone.utc)
        archive, base, replacement, identity = self.archive(now)
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp), mock.patch.object(promotion, "git", return_value="base"):
            registry = Path(promotion.REGISTRY)
            registry.parent.mkdir(parents=True)
            registry.write_bytes(shadow.encode([replacement, base[1]]))  # Already applied.
            output = Path("out")
            promotion.dry_prepare(archive, output)

            def snapshot():
                return {p.relative_to(output).as_posix(): p.read_bytes() for p in output.rglob("*") if p.is_file()}

            prior = snapshot()
            with zipfile.ZipFile("restored.zip", "w") as restored:
                for name, raw in prior.items():
                    restored.writestr(name, raw)
            with zipfile.ZipFile("restored.zip") as restored:
                observed, candidate, changes = promotion.compose(restored, shadow.encode(base), now)
                self.assertEqual((observed, set(changes)), (identity, {"1"}))
                self.assertEqual(json.loads(candidate)[0], replacement)

            report = json.loads(prior["evidence.json"])
            report["per_id"]["2"]["detail_sha256"] = "b" * 64
            for corrupt in (False, True):
                with zipfile.ZipFile("broken.zip", "w") as broken:
                    for name, raw in prior.items():
                        broken.writestr(name, shadow.encode(report) if name == "evidence.json" else raw)
                    if corrupt:
                        broken.writestr("details/" + "b" * 64 + ".json", b"invalid")
                with zipfile.ZipFile("broken.zip") as broken, self.assertRaises((promotion.GateError, ValueError)):
                    promotion.dry_prepare(broken, output)
                self.assertEqual(snapshot(), prior)
                self.assertFalse(Path(".out.datapan-stage").exists())

    def test_recompose_rechecks_document_pins_on_current_main(self):
        now = dt.datetime.now(dt.timezone.utc)
        archive, base, _, _ = self.archive(now)
        with mock.patch.object(shadow, "documented_operations", return_value={"1": {"a" * 64}}):
            with self.assertRaisesRegex(GateError, "operation_document_requires_review"):
                compose(archive, shadow.encode(base), now)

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
                             {"list_completeness": "incomplete"}, {"pending_unchanged": True}):
                promotion.continue_reconcile(report | override, 100)
            listing.assert_called_once()
            dispatch.assert_not_called()
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            recent = [{"display_title": f"Catalogue 42 / resume {r}", "created_at": now,
                       "status": "completed", "conclusion": "success"} for r in range(100, 108)]
            listing.return_value = {"total_count": 8, "workflow_runs": recent}
            promotion.continue_reconcile(report, 100)  # duplicate handoff
            promotion.continue_reconcile(report, 108)  # ninth continuation today
            dispatch.assert_not_called()

    def test_cancelled_continuation_can_retry_but_counts_toward_daily_limit(self):
        report = {"pending": 629, "list_completeness": "unknown", "http_429": 0, "stop_reason": "wall_time",
                  "observation": {"producer_run_id": "42"}}
        row = {"display_title": "Catalogue 42 / resume 100", "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
               "status": "completed", "conclusion": "cancelled"}
        with mock.patch.object(promotion, "api", return_value={"total_count": 1, "workflow_runs": [row]}) as listing, \
                mock.patch.object(promotion, "dispatch") as dispatch:
            promotion.continue_reconcile(report, 100)
            dispatch.assert_called_once()
            dispatch.reset_mock()
            for status, conclusion in (("queued", None), ("completed", "success")):
                row.update(status=status, conclusion=conclusion)
                promotion.continue_reconcile(report, 100)
            row.update(status="completed", conclusion="cancelled")
            listing.return_value = {"total_count": 8, "workflow_runs": [row] * 8}
            promotion.continue_reconcile(report, 100)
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
        self.assertEqual(self.promotion_handoff(), ["fast-forward", "landed rows", (promotion.PROMOTE, "main", {})])

    def test_ambiguous_landing_neither_retries_nor_dispatches_publication(self):
        self.assertEqual(self.promotion_handoff(ambiguous=True), ["fast-forward"])

    def test_landed_slice_replay_only_wakes_serialized_recovery(self):
        self.assertEqual(self.promotion_handoff(seen="b" * 40), [(promotion.PROMOTE, "main", {})])

    def test_competing_equal_rows_do_not_count_as_exact_landing(self):
        self.assertEqual(self.promotion_handoff(race="equal_rows"), ["fast-forward", "close losing audit PR"])

    def test_retry_does_not_cross_a_new_catalogue_source(self):
        self.assertEqual(self.promotion_handoff(race="new_source"), ["fast-forward", "close losing audit PR"])

    def test_restarted_slice_cannot_report_competing_equal_rows_as_landed(self):
        from contextlib import ExitStack

        self.assertEqual(self.promotion_handoff(race="equal_rows"), ["fast-forward", "close losing audit PR"])
        archive, base, replacement, _ = self.archive(dt.datetime.now(dt.timezone.utc))
        producer_manifest = json.dumps({"artifacts": [{"path": promotion.REGISTRY,
                                                     "sha256": digest(shadow.encode(base))}]})
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory), ExitStack() as stack:
            registry = Path(promotion.REGISTRY)
            registry.parent.mkdir()
            registry.write_bytes(shadow.encode([replacement, base[1]]))
            stack.enter_context(mock.patch.object(promotion, "read_shadow", return_value=(archive, "c" * 40)))
            stack.enter_context(mock.patch.object(promotion, "git", side_effect=lambda *args: {
                "show": producer_manifest, "rev-parse": "a" * 40,
            }.get(args[0], "")))
            stack.enter_context(mock.patch.object(promotion.subprocess, "run", return_value=mock.Mock(returncode=0)))
            stack.enter_context(mock.patch.object(promotion, "command"))
            forbidden = [stack.enter_context(mock.patch.object(promotion, name)) for name in
                         ("prepare_release", "land", "report_landed", "continue_reconcile", "dispatch")]
            with self.assertRaisesRegex(GateError, "canonical_landing_unproven_after_recompose"):
                promotion.promote(100, 1, Path.cwd())
            for effect in forbidden:
                effect.assert_not_called()

    def test_originally_empty_diff_still_continues_reconciliation(self):
        self.assertEqual(self.promotion_handoff(empty=True), ["landed rows", "continue"])

    def promotion_handoff(self, *, ambiguous=False, seen="", race=None, empty=False):
        from contextlib import ExitStack

        base, head, producer = "a" * 40, "b" * 40, "c" * 40
        identity = "d" * 64
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        candidate = b"new catalogue"
        manifest = json.dumps({"artifacts": [{"path": promotion.REGISTRY, "sha256": digest(candidate),
                                             "bytes": len(candidate)}]}).encode()
        report = {"key": {"observation_id": identity, "canonical_sha256": digest(candidate)},
                  "observation": {"observed_at": now}, "pending": 0, "dispositions": {},
                  "promotion_rows": 0 if empty else 1,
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
            def landing(*_):
                action_order.append("fast-forward")
                if ambiguous:
                    raise GateError("canonical_fast_forward_ambiguous")
                return race is None

            def api_stub(_path, *args):
                if args:
                    self.assertEqual(args, ("-X", "PATCH", "-f", "state=closed"))
                    action_order.append("close losing audit PR")
                return {"state": "open", "head": {"sha": head}, "base": {"ref": "main"}}

            source = ["", "", "e" * 40 if race == "new_source" else ""]
            composed = [(identity, None, {})]
            if not empty:
                composed.insert(0, (identity, candidate, {"1": {"verified_at": now}}))
            git_calls = []
            methods = {"read_shadow": {"return_value": (zipfile.ZipFile(payload), producer)},
                       "current_catalogue_source": {"side_effect": source},
                       "compose": {"side_effect": composed},
                       "upload_candidate_to_hf": {"return_value": "f" * 40},
                       "prepare_release": {"return_value": (head, manifest)}, "command": {},
                       "audit_pr": {"return_value": 1}, "exact_release_check": {},
                       "api": {"side_effect": api_stub},
                       "land": {"side_effect": landing},
                       "report_landed": {"side_effect": lambda *_: action_order.append("landed rows")},
                       "continue_reconcile": {"side_effect": lambda *_: action_order.append("continue")},
                       "dispatch": {"side_effect": lambda *args: action_order.append(args)}}
            for name, args in methods.items():
                stack.enter_context(mock.patch.object(promotion, name, **args))
            stack.enter_context(mock.patch.object(promotion.subprocess, "run", return_value=mock.Mock(returncode=0)))
            def git_stub(*args, **_):
                git_calls.append(args)
                if args[0] == "show" and args[-1].endswith(":manifest.json"):
                    return manifest
                if args[0] == "show" and args[-1].endswith(":" + promotion.REGISTRY):
                    return f"version https://git-lfs.github.com/spec/v1\noid sha256:{digest(candidate)}\nsize {len(candidate)}\n".encode()
                if args[0] == "log":
                    return seen
                return base if args[0] == "rev-parse" else ""
            stack.enter_context(mock.patch.object(promotion, "git", side_effect=git_stub))
            if ambiguous:
                expected_error = "canonical_fast_forward_ambiguous"
            elif race == "equal_rows":
                expected_error = "canonical_landing_unproven_after_recompose"
            elif race == "new_source":
                expected_error = "canonical_catalogue_source_changed"
            else:
                expected_error = None
            if expected_error:
                with self.assertRaisesRegex(GateError, expected_error):
                    promotion.promote(100, 1, Path.cwd())
            else:
                promotion.promote(100, 1, Path.cwd())
            self.assertFalse(any(args and args[0] == "lfs" for args in git_calls), git_calls)
        return action_order

    def test_upload_candidate_to_hf_uses_immutable_commit_and_anonymous_readback(self):
        payload = b"[" + b" " * 2048 + b"]\n"
        sha = digest(payload)
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            path = Path(promotion.REGISTRY)
            path.parent.mkdir(parents=True)
            path.write_bytes(payload)
            calls = {}
            class FakeInfo:
                siblings = []
                sha = "a" * 40
            class FakeCommit:
                oid = "c" * 40
            class FakeApi:
                def repo_info(self, **kwargs):
                    calls["repo_info"] = kwargs
                    return FakeInfo()
                def create_commit(self, **kwargs):
                    calls["create_commit"] = kwargs
                    return FakeCommit()
            def operation_factory(**kwargs):
                calls["operation"] = kwargs
                return kwargs
            materializer = mock.Mock()
            materializer.huggingface_url.return_value = "https://huggingface.example/blob?download=true"
            def fake_download(url, target):
                calls["download_url"] = url
                target.write_bytes(payload)
            materializer.download.side_effect = fake_download
            materializer.validate.side_effect = lambda target, size, expected: self.assertEqual((target.stat().st_size, expected), (size, sha))

            revision = promotion.upload_candidate_to_hf(
                path, repository="StatPan/datapan-registry", token="test-token", api=FakeApi(),
                operation_factory=operation_factory, materializer=materializer,
            )

        self.assertEqual(revision, "c" * 40)
        self.assertEqual(calls["operation"], {"path_in_repo": promotion.REGISTRY, "path_or_fileobj": str(path)})
        self.assertEqual(calls["create_commit"]["repo_id"], "StatPan/datapan-registry")
        self.assertEqual(calls["create_commit"]["repo_type"], "dataset")
        self.assertEqual(calls["create_commit"]["revision"], "main")
        self.assertIn(sha, calls["create_commit"]["commit_message"])
        self.assertEqual(calls["download_url"], "https://huggingface.example/blob?download=true")
        materializer.huggingface_url.assert_called_once_with("StatPan/datapan-registry", "c" * 40, promotion.REGISTRY)

    def test_upload_candidate_reuses_matching_main_revision_without_commit(self):
        payload = b"[" + b" " * 2048 + b"]\n"
        sha = digest(payload)
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            path = Path(promotion.REGISTRY)
            path.parent.mkdir(parents=True)
            path.write_bytes(payload)
            sibling = mock.Mock(rfilename=promotion.REGISTRY, size=len(payload), lfs={"sha256": sha})
            info = mock.Mock(siblings=[sibling], sha="d" * 40)
            api = mock.Mock()
            api.repo_info.return_value = info
            materializer = mock.Mock()
            materializer.huggingface_url.return_value = "https://huggingface.example/blob?download=true"
            materializer.download.side_effect = lambda _url, target: target.write_bytes(payload)
            revision = promotion.upload_candidate_to_hf(
                path, token="test-token", api=api, operation_factory=mock.Mock(), materializer=materializer,
            )
        self.assertEqual(revision, "d" * 40)
        api.create_commit.assert_not_called()

    def test_upload_candidate_requires_hf_token_before_remote_access(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            path = Path(promotion.REGISTRY)
            path.parent.mkdir(parents=True)
            path.write_bytes(b"[" + b" " * 2048 + b"]\n")
            api = mock.Mock()
            with self.assertRaisesRegex(GateError, "huggingface_token_missing"):
                promotion.upload_candidate_to_hf(path, token="", api=api, operation_factory=mock.Mock())
        api.repo_info.assert_not_called()
        api.create_commit.assert_not_called()

    def test_stage_generated_accepts_health_inventory_refresh(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            git("init", "--initial-branch=main")
            git("config", "user.name", "test")
            git("config", "user.email", "test@example.test")
            Path("data").mkdir()
            inventory = Path("data/health-coverage-inventory.json")
            inventory.write_text("{}\n")
            git("add", "data/health-coverage-inventory.json")
            git("commit", "-m", "base")
            inventory.write_text('{"registry_recorded_at":"2026-12-26T00:00:00Z"}\n')
            promotion.stage_generated()
            self.assertEqual(git("show", ":data/health-coverage-inventory.json"), inventory.read_text())

    def test_stage_generated_commits_small_pointer_never_materialized_payload(self):
        old_payload = b'[{"dataset":"old"}]\n'
        payload = b'[{"dataset":"new"}]' * 200 + b"\n"
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            git("init", "--initial-branch=main")
            git("config", "user.name", "test")
            git("config", "user.email", "test@example.test")
            Path("data").mkdir()
            registry = Path(promotion.REGISTRY)
            registry.write_bytes(promotion.registry_pointer_bytes(digest(old_payload), len(old_payload)))
            Path("manifest.json").write_text(json.dumps({"artifacts": [{
                "path": promotion.REGISTRY, "kind": "registry", "bytes": len(old_payload), "sha256": digest(old_payload),
            }]}, indent=2) + "\n")
            Path("policy").mkdir()
            Path("policy/registry-distribution.json").write_text("{}\n")
            git("add", ".")
            git("commit", "-m", "base")
            registry.write_bytes(payload)
            Path("manifest.json").write_text(json.dumps({"artifacts": [{
                "path": promotion.REGISTRY, "kind": "registry", "bytes": len(payload), "sha256": digest(payload),
            }]}, indent=2) + "\n")
            promotion.stage_generated()
            committed_pointer = git("show", f":{promotion.REGISTRY}")
            self.assertEqual(committed_pointer, promotion.registry_pointer_bytes(digest(payload), len(payload)).decode())
            staged = git("ls-files", "--stage", "--", promotion.REGISTRY).split()
            blob_size = int(git("cat-file", "-s", staged[1]).strip())
            self.assertLessEqual(blob_size, 1024)
            self.assertEqual(git("show", ":manifest.json"), Path("manifest.json").read_text())
            Path("manifest.json").write_text(json.dumps({"artifacts": [{
                "path": promotion.REGISTRY, "kind": "registry", "bytes": len(payload), "sha256": "0" * 64,
            }]}, indent=2) + "\n")
            with self.assertRaisesRegex(GateError, "candidate_registry_manifest_mismatch"):
                promotion.stage_registry_pointer()

    def test_update_policy_preparation_revision_binds_candidate_revision_and_digest(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            Path("policy").mkdir()
            path = Path("policy/registry-distribution.json")
            base = {
                "canonical_registry": {
                    "provider": "huggingface-dataset", "repository": promotion.REPOSITORY,
                    "revision": "1" * 40, "path": promotion.REGISTRY, "manifest_sha256": "a" * 64,
                },
                "preparation_backend": {
                    "provider": "huggingface-dataset", "repository": promotion.REPOSITORY,
                    "revision": "2" * 40, "path": promotion.REGISTRY,
                    "manifest_binding": "release-manifest-sha256",
                    "upload": "immutable-hf-commit", "readback": "anonymous-hf-resolve-sha256",
                },
            }
            path.write_text(json.dumps(base))
            promotion.update_policy_preparation_revision("3" * 40, "b" * 64)
            updated = json.loads(path.read_text())
            self.assertEqual(updated["preparation_backend"]["revision"], "3" * 40)
            self.assertEqual(updated["canonical_registry"]["revision"], "3" * 40)
            self.assertEqual(updated["canonical_registry"]["manifest_sha256"], "b" * 64)
            self.assertEqual(updated["preparation_backend"]["provider"], "huggingface-dataset")
            self.assertEqual(updated["canonical_registry"]["path"], promotion.REGISTRY)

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

    def test_publish_pending_skips_superseded_commit_after_newer_verified_publication(self):
        source = "a" * 40
        hotfix = "b" * 40
        marker = f"Catalogue publication {source}"
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
        runs = [
            {"id": 99, "event": "workflow_dispatch", "status": "completed",
             "head_sha": hotfix, "display_title": f"Catalogue publication {hotfix}"},
            {"id": 42, "event": "workflow_dispatch", "status": "completed",
             "head_sha": source, "display_title": marker},
        ]

        def fake_git(*args, **_):
            if args[:2] == ("rev-parse", "origin/main"):
                return hotfix
            if args[:3] == ("rev-list", "--first-parent", f"{source}..{hotfix}"):
                return f"{hotfix}\n"
            return ""

        def fake_exact(run_id, *_args, **_kwargs):
            if run_id == 99:
                return {"id": 99, "run_attempt": 1, "status": "completed", "conclusion": "success"}
            return {"id": 42, "run_attempt": 1, "status": "completed", "conclusion": "failure",
                    "updated_at": old.isoformat()}

        with mock.patch.object(promotion, "git", side_effect=fake_git), \
                mock.patch.object(promotion, "current_catalogue_source", return_value=source), \
                mock.patch.object(promotion, "commit_trailers", return_value={"Catalogue-manifest": "c" * 64}), \
                mock.patch.object(promotion, "remote_tip", return_value=None), \
                mock.patch.object(promotion, "api", return_value={"workflow_runs": runs}), \
                mock.patch.object(promotion, "exact_run", side_effect=fake_exact), \
                mock.patch.object(promotion, "readback_completed", side_effect=lambda run: run["id"] == 99), \
                mock.patch.object(promotion, "dispatch") as dispatch:
            self.assertFalse(publish_pending())
            dispatch.assert_not_called()

    def test_publish_pending_does_not_treat_validation_or_push_runs_as_superseding(self):
        source = "a" * 40
        hotfix = "b" * 40
        runs = [
            {"id": 98, "event": "push", "status": "completed",
             "head_sha": hotfix, "display_title": "Validate or publish Registry distribution"},
            {"id": 99, "event": "workflow_dispatch", "status": "completed",
             "head_sha": hotfix, "display_title": "Validate or publish Registry distribution"},
        ]

        def fake_git(*args, **_):
            if args[:2] == ("rev-parse", "origin/main"):
                return hotfix
            if args[:3] == ("rev-list", "--first-parent", f"{source}..{hotfix}"):
                return f"{hotfix}\n"
            return ""

        with mock.patch.object(promotion, "git", side_effect=fake_git), \
                mock.patch.object(promotion, "current_catalogue_source", return_value=source), \
                mock.patch.object(promotion, "commit_trailers", return_value={"Catalogue-manifest": "c" * 64}), \
                mock.patch.object(promotion, "remote_tip", return_value=None), \
                mock.patch.object(promotion, "api", return_value={"workflow_runs": runs}), \
                mock.patch.object(promotion, "exact_run",
                                  return_value={"id": 99, "run_attempt": 1, "status": "completed", "conclusion": "success"}) as exact, \
                mock.patch.object(promotion, "readback_completed", return_value=False), \
                mock.patch.object(promotion, "dispatch") as dispatch:
            self.assertTrue(publish_pending())
            exact.assert_called_once()
            dispatch.assert_called_once_with(
                promotion.PUBLISH, "main",
                {"workflow_sha": hotfix, "source_sha": source, "publish": "true", "catalogue_promotion": "true"},
            )

    def test_publish_pending_stays_superseded_after_followup_script_commit_on_hotfix(self):
        source = "a" * 40
        hotfix = "b" * 40
        controller = "d" * 40
        runs = [
            {"id": 99, "event": "workflow_dispatch", "status": "completed",
             "head_sha": hotfix, "display_title": f"Catalogue publication {hotfix}"},
        ]

        def fake_git(*args, **_):
            if args[:2] == ("rev-parse", "origin/main"):
                return controller
            if args[:3] == ("rev-list", "--first-parent", f"{source}..{controller}"):
                return f"{controller}\n{hotfix}\n"
            return ""

        with mock.patch.object(promotion, "git", side_effect=fake_git), \
                mock.patch.object(promotion, "current_catalogue_source", return_value=source), \
                mock.patch.object(promotion, "commit_trailers", return_value={"Catalogue-manifest": "c" * 64}), \
                mock.patch.object(promotion, "remote_tip", return_value=None), \
                mock.patch.object(promotion, "api", return_value={"workflow_runs": runs}), \
                mock.patch.object(promotion, "exact_run",
                                  return_value={"id": 99, "run_attempt": 1, "status": "completed", "conclusion": "success"}), \
                mock.patch.object(promotion, "readback_completed", return_value=True), \
                mock.patch.object(promotion, "dispatch") as dispatch:
            self.assertFalse(publish_pending())
            dispatch.assert_not_called()

    def test_superseded_prior_publication_does_not_wait_for_acknowledgement(self):
        source, hotfix = "a" * 40, "b" * 40
        runs = [{"id": 99, "event": "workflow_dispatch", "status": "completed",
                 "head_sha": hotfix, "display_title": f"Catalogue publication {hotfix}"}]
        with mock.patch.object(promotion, "remote_tip", return_value=None), \
                mock.patch.object(promotion, "api", return_value={"workflow_runs": runs}), \
                mock.patch.object(promotion, "git", return_value=f"{hotfix}\n"), \
                mock.patch.object(promotion, "exact_run",
                                  return_value={"id": 99, "run_attempt": 1, "status": "completed", "conclusion": "success"}), \
                mock.patch.object(promotion, "readback_completed", return_value=True), \
                mock.patch.object(promotion, "dispatch") as dispatch, \
                mock.patch.object(promotion, "await_publication_ack") as wait:
            promotion.wait_for_prior_publication(source, hotfix)
        dispatch.assert_not_called()
        wait.assert_not_called()

    def test_missing_prior_publication_still_waits_for_acknowledgement(self):
        source = "a" * 40
        with mock.patch.object(promotion, "remote_tip", return_value=None), \
                mock.patch.object(promotion, "api", return_value={"workflow_runs": []}), \
                mock.patch.object(promotion, "dispatch") as dispatch, \
                mock.patch.object(promotion, "await_publication_ack") as wait:
            promotion.wait_for_prior_publication(source, source)
        dispatch.assert_called_once_with(promotion.PROMOTE, "main", {})
        wait.assert_called_once_with(source)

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
