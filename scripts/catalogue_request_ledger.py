"""Reserve small accounting blocks using a fast-forward-only automation ref."""

import datetime as dt
import os
import re
import subprocess
import time

from catalogue_shadow_detail import OutOfBudget


class RequestLedger:
    BLOCK = 16

    def __init__(self, ref, run_id, attempt, deadline):
        if not re.fullmatch(r"refs/heads/automation/catalogue-requests(?:-dry)?", ref):
            raise ValueError("invalid_request_ledger_ref")
        if not all(re.fullmatch(r"[1-9][0-9]*", value) for value in (run_id, attempt)):
            raise ValueError("invalid_request_run_identity")
        self.ref, self.run_id, self.attempt, self.deadline = ref, run_id, attempt, deadline
        self.remaining = self.sequence = 0

    def git(self, *args):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise OutOfBudget
        return subprocess.check_output(["git", *args], text=True, timeout=min(remaining, 30),
                                       env={**os.environ, "GIT_AUTHOR_NAME": "Catalogue automation",
                                            "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
                                            "GIT_COMMITTER_NAME": "Catalogue automation",
                                            "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com"}).strip()

    def debit(self):
        if not self.remaining:
            # Each reservation has an immutable parent. The ordinary push is
            # atomic; a racing write rejects this reservation before any read.
            tip = self.git("ls-remote", "--refs", "origin", self.ref).split()
            parent = []
            if tip:
                self.git("fetch", "--no-tags", "origin", tip[0])
                parent = ["-p", tip[0]]
            tree = self.git("hash-object", "-w", "-t", "tree", "/dev/null")
            stamp = dt.datetime.now(dt.timezone.utc).isoformat()
            record = f"catalogue requests: {stamp} {self.run_id}/{self.attempt}/{self.sequence} +{self.BLOCK}"
            commit = self.git("commit-tree", tree, *parent, "-m", record)
            self.git("push", "origin", f"{commit}:{self.ref}")
            self.sequence += 1
            self.remaining = self.BLOCK
        self.remaining -= 1
