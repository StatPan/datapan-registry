from __future__ import annotations

import json
import pathlib
import subprocess
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts/check-stale-base-policy.sh"
VALID_GATE = json.dumps(
    {
        "schema_version": "independent-review-gate/v1",
        "policy": "required_or_recorded_independent",
        "allowed_recorders": ["StatPan"],
        "allowed_base_branches": ["main"],
    },
    indent=2,
)


def _git(cwd: pathlib.Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


def _commit_files(repo: pathlib.Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _run_guard(repo: pathlib.Path, base_sha: str, live_base_sha: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "bash",
            str(SCRIPT),
            "--base-sha",
            base_sha,
            "--live-base-sha",
            live_base_sha,
            "--repo-dir",
            str(repo),
        ],
        capture_output=True,
        text=True,
    )


class CheckStaleBasePolicyTests(unittest.TestCase):
    def _init_repo(self, raw: str) -> pathlib.Path:
        repo = pathlib.Path(raw)
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test User")
        return repo

    def test_gate_file_drift_blocks_stale_base(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = self._init_repo(raw)
            pre_gate = _commit_files(
                repo,
                {".gira/config.yaml": "finish_review_policy: none\n"},
                "pre-gate",
            )
            post_gate = _commit_files(
                repo,
                {
                    ".gira/config.yaml": "finish_review_policy: required_or_recorded_independent\n",
                    "config/independent-review-gate.v1.json": VALID_GATE,
                },
                "post-gate",
            )
            proc = _run_guard(repo, pre_gate, post_gate)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("STALE_BASE_POLICY_DRIFT", proc.stdout)
            self.assertIn(".gira/config.yaml", proc.stdout)
            self.assertIn("config/independent-review-gate.v1.json", proc.stdout)

    def test_non_policy_commit_ahead_passes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = self._init_repo(raw)
            post_gate = _commit_files(
                repo,
                {
                    ".gira/config.yaml": "finish_review_policy: required_or_recorded_independent\n",
                    "config/independent-review-gate.v1.json": VALID_GATE,
                },
                "post-gate",
            )
            later = _commit_files(repo, {"README.md": "unrelated change\n"}, "non-policy")
            proc = _run_guard(repo, post_gate, later)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(proc.stdout.strip(), "BASE_POLICY_CURRENT")

    def test_identical_base_and_live_base_passes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = self._init_repo(raw)
            sha = _commit_files(repo, {"README.md": "init\n"}, "init")
            proc = _run_guard(repo, sha, sha)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(proc.stdout.strip(), "BASE_POLICY_CURRENT")

    def test_missing_commit_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = self._init_repo(raw)
            sha = _commit_files(repo, {"README.md": "init\n"}, "init")
            missing = "0" * 40
            proc = _run_guard(repo, missing, sha)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("base commit not found", proc.stderr)

    def test_invalid_sha_returns_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = self._init_repo(raw)
            sha = _commit_files(repo, {"README.md": "init\n"}, "init")
            proc = _run_guard(repo, "not-a-sha", sha)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
