#!/usr/bin/env python3
"""Unit tests for scripts/request-astra-review.sh."""

from __future__ import annotations

import os
import pathlib
import stat
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/request-astra-review.sh"


class RequestAstraReviewScriptTests(unittest.TestCase):
    def _make_mock_herdr(self, tmp_dir: pathlib.Path, exit_code: int, log_path: pathlib.Path) -> pathlib.Path:
        herdr_path = tmp_dir / "herdr"
        herdr_path.write_text(
            f"""#!/usr/bin/env bash
printf '%s\\n' "$@" > "{log_path}"
exit {exit_code}
""",
            encoding="utf-8",
        )
        herdr_path.chmod(herdr_path.stat().st_mode | stat.S_IXUSR)
        return herdr_path

    def test_missing_required_args_exits_2(self) -> None:
        proc = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)

    def test_mock_herdr_success_sends_exact_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            log_path = tmp_dir / "args.log"
            self._make_mock_herdr(tmp_dir, 0, log_path)
            env = dict(os.environ, PATH=f"{tmp_dir}:{os.environ.get('PATH', '')}")
            proc = subprocess.run(
                [
                    "bash",
                    str(SCRIPT),
                    "--pr",
                    "1087",
                    "--scope",
                    "url ratchet and inventory gates",
                    "--tests",
                    "17 OK",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            args = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(args[0], "agent")
            self.assertEqual(args[1], "prompt")
            self.assertEqual(args[2], "product-main")
            self.assertEqual(
                args[3],
                "[ASTRA-REVIEW] repo=StatPan/datapan-registry pr=1087 범위=url ratchet and inventory gates 수용시험=17 OK 판정어휘=확인됨|확인 안 됨|관측 불가",
            )

    def test_mock_herdr_failure_never_reports_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            log_path = tmp_dir / "args.log"
            self._make_mock_herdr(tmp_dir, 1, log_path)
            env = dict(os.environ, PATH=f"{tmp_dir}:{os.environ.get('PATH', '')}")
            proc = subprocess.run(
                ["bash", str(SCRIPT), "1087", "scope", "tests"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("failed to deliver", proc.stderr)

    def test_missing_herdr_exits_127(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, PATH=tmp)
            proc = subprocess.run(
                ["/bin/bash", str(SCRIPT), "--pr", "1087", "--scope", "scope", "--tests", "tests"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 127)
            self.assertIn("herdr CLI not found", proc.stderr)


if __name__ == "__main__":
    unittest.main()
