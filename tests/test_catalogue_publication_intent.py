import concurrent.futures
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import catalogue_publication_intent as intent  # noqa: E402


class CataloguePublicationIntentTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.remote = Path(directory) / "origin.git"
        self.root = Path(directory) / "runner-a"
        self.peer = Path(directory) / "runner-b"
        self.git(Path(directory), "init", "--bare", "--initial-branch=main", str(self.remote))
        self.git(Path(directory), "clone", str(self.remote), str(self.root))
        self.git(self.root, "config", "user.name", "Test")
        self.git(self.root, "config", "user.email", "test@example.invalid")
        self.git(self.root, "commit", "--allow-empty", "-m", "base")
        self.base = self.git(self.root, "rev-parse", "HEAD")
        raw = b'{"fixture": true}\n'
        (self.root / "manifest.json").write_bytes(raw)
        self.manifest = hashlib.sha256(raw).hexdigest()
        self.git(self.root, "add", "manifest.json")
        self.git(self.root, "commit", "-m", "Catalogue fixture", "-m",
                 f"Catalogue-observation: {'a' * 64}\nCatalogue-manifest: {self.manifest}")
        self.source = self.git(self.root, "rev-parse", "HEAD")
        self.ref = intent.INTENT_PREFIX + self.source
        self.git(self.root, "push", "origin", "HEAD:refs/heads/main")
        self.git(Path(directory), "clone", str(self.remote), str(self.peer))

    @staticmethod
    def git(root, *args):
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                              timeout=30, check=True).stdout.strip()

    def remote_ref(self):
        return self.git(self.root, "ls-remote", "--refs", "origin", self.ref)

    def reserve(self, root=None, controller=None):
        return intent.reserve_catalogue_publication(root or self.root, self.source, self.manifest,
                                                    controller or self.source)

    def advance_main(self):
        self.git(self.root, "commit", "--allow-empty", "-m", "Later unrelated change")
        self.git(self.root, "push", "origin", "HEAD:refs/heads/main")
        return self.git(self.root, "rev-parse", "HEAD")

    def test_replay_requires_authenticated_remote_receipt_and_preserves_ref(self):
        self.assertTrue(self.reserve())
        before = self.remote_ref()
        self.assertFalse(self.reserve(self.peer))
        self.assertEqual(self.remote_ref(), before)
        self.assertEqual(self.git(self.peer, "for-each-ref", "--format=%(refname)", intent.INTENT_PREFIX), "")
        self.assertEqual(self.git(self.peer, "status", "--porcelain"), "")

    def test_two_real_pushes_race_with_one_creator(self):
        both_ready = threading.Barrier(2, timeout=15)
        git = intent._git

        def gate_push(root, *args, **kwargs):
            if args[0] == "push":
                both_ready.wait()
            return git(root, *args, **kwargs)

        with mock.patch.object(intent, "_git", side_effect=gate_push):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(self.reserve, (self.root, self.peer)))
        self.assertCountEqual(results, [True, False])
        self.assertTrue(self.remote_ref())

    def test_lost_response_after_real_push_is_never_creator_or_retried(self):
        git = intent._git

        def lose_reply(root, *args, **kwargs):
            result = git(root, *args, **kwargs)
            if args[0] == "push":
                self.assertEqual(result.returncode, 0)
                return subprocess.CompletedProcess(result.args, 128, b"", b"lost reply")
            return result

        with mock.patch.object(intent, "_git", side_effect=lose_reply):
            with self.assertRaisesRegex(intent.PublicationIntentError, "cas_uncertain"):
                self.reserve()
        self.assertFalse(self.reserve(self.peer))

    def test_clean_exit_without_bound_new_branch_status_is_uncertain(self):
        git = intent._git

        def incorrect_status(root, *args, **kwargs):
            result = git(root, *args, **kwargs)
            if args[0] == "push":
                self.assertEqual(result.returncode, 0)
                result.stdout = result.stdout.replace(b"[new branch]", b"[up to date]")
            return result

        with mock.patch.object(intent, "_git", side_effect=incorrect_status):
            with self.assertRaisesRegex(intent.PublicationIntentError, "cas_uncertain"):
                self.reserve()
        self.assertFalse(self.reserve(self.peer))

    def test_main_moved_before_cas_leaves_no_intent(self):
        self.advance_main()
        with self.assertRaisesRegex(intent.PublicationIntentError, "main_moved"):
            self.reserve()
        self.assertEqual(self.remote_ref(), "")

    def test_main_moves_during_cas_and_replay_logs_stale_without_reposting(self):
        git = intent._git
        newer = None

        def move_main(root, *args, **kwargs):
            nonlocal newer
            if args[0] == "push":
                newer = self.advance_main()
            return git(root, *args, **kwargs)

        with mock.patch.object(intent, "_git", side_effect=move_main):
            with self.assertRaisesRegex(intent.PublicationIntentError, "main_moved"):
                self.reserve()
        prior = self.remote_ref()
        self.assertTrue(prior)
        with (self.assertLogs(intent.LOG, level="WARNING") as logged,
              mock.patch.object(intent, "_git", wraps=git) as recorded):
            self.assertFalse(self.reserve(controller=newer))
        self.assertIn("catalogue_publication_intent_stale", logged.output[0])
        self.assertFalse(any(call.args[1] == "push" for call in recorded.call_args_list))
        self.assertEqual(self.remote_ref(), prior)

    def test_wrong_manifest_input_and_bare_ref_fail_closed(self):
        with self.assertRaisesRegex(intent.PublicationIntentError, "source_manifest_mismatch"):
            intent.reserve_catalogue_publication(self.root, self.source, "b" * 64, self.source)
        self.assertEqual(self.remote_ref(), "")
        self.git(self.root, "push", "origin", f"{self.source}:{self.ref}")
        with self.assertRaisesRegex(intent.PublicationIntentError, "invalid_commit_binding"):
            self.reserve(self.peer)

    def test_wrong_receipt_binding_is_never_authenticated(self):
        bogus = intent._create(self.root, self.source, "b" * 64, self.source)
        self.git(self.root, "push", "origin", f"{bogus}:{self.ref}")
        with self.assertRaisesRegex(intent.PublicationIntentError, "receipt_mismatch"):
            self.reserve(self.peer)

    def test_annotated_tag_is_not_an_intent_commit(self):
        prior = intent._create(self.root, self.source, self.manifest, self.source)
        self.git(self.root, "tag", "-a", "receipt-tag", prior, "-m", "This is not an intent ref")
        self.git(self.root, "push", "origin", "refs/tags/receipt-tag")
        tag = self.git(self.root, "rev-parse", "refs/tags/receipt-tag")
        # Normal receive-pack will not allow a tag object on a branch ref;
        # simulate a malformed authoritative advertisement on the offline remote.
        malformed = self.remote / self.ref
        malformed.parent.mkdir(parents=True)
        malformed.write_text(f"{tag}\n", encoding="ascii")
        with self.assertRaisesRegex(intent.PublicationIntentError, "invalid_commit_type"):
            self.reserve(self.peer)

    def test_reservation_parent_cannot_predate_source(self):
        wrong_parent = intent._create(self.root, self.source, self.manifest, self.base)
        self.git(self.root, "push", "origin", f"{wrong_parent}:{self.ref}")
        with self.assertRaisesRegex(intent.PublicationIntentError, "invalid_commit_binding"):
            self.reserve(self.peer)

    def test_source_on_second_parent_is_not_landed_even_with_local_grafts(self):
        tree = self.git(self.root, "rev-parse", "HEAD^{tree}")
        first = self.git(self.root, "commit-tree", tree, "-p", self.base, "-m", "Main lineage")
        controller = self.git(self.root, "commit-tree", tree, "-p", first, "-p", self.source, "-m", "Merge")
        self.git(self.root, "push", "origin", f"{controller}:refs/heads/main")
        with self.assertRaisesRegex(intent.PublicationIntentError, "source_not_first_parent"):
            self.reserve(controller=controller)
        grafts = self.root / ".git/info/grafts"
        grafts.write_text(f"{controller} {self.source}\n", encoding="ascii")
        with mock.patch.dict(os.environ, GIT_GRAFT_FILE=str(grafts)):
            apparent = self.git(self.root, "--no-replace-objects", "rev-list", "--first-parent", controller)
            self.assertIn(self.source, apparent.splitlines())
            with self.assertRaisesRegex(intent.PublicationIntentError, "source_not_first_parent"):
                self.reserve(controller=controller)
        self.assertEqual(self.remote_ref(), "")

    def test_remote_read_failure_is_not_absence(self):
        self.git(self.root, "remote", "set-url", "origin", str(self.remote.with_name("missing.git")))
        with self.assertRaisesRegex(intent.PublicationIntentError, "ls-remote_failed"):
            self.reserve()


if __name__ == "__main__":
    unittest.main()
