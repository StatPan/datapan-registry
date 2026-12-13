"""Spend a successful immutable upload exactly once on its hosted Actions job."""

import http.client
import os
from pathlib import Path
import re
import sys

from catalogue_side_effect import REPOSITORY, request

COLLECT = 'upstream-catalog-refresh.yml'
SHADOW = 'catalogue-reconcile-shadow.yml'
PROMOTE = 'catalogue-verified-promotion.yml'


def post(workflow, inputs):
    # No redirect following, client retry, or poll-and-repeat on an empty list.
    return request(f'actions/workflows/{workflow}/dispatches', {'ref': 'main', 'inputs': inputs})[0]


def handoff(source):
    env = os.environ
    run = env['GITHUB_RUN_ID']
    if (source not in {COLLECT, SHADOW} or env['GITHUB_REPOSITORY'] != REPOSITORY
            or env['GITHUB_REF'] != 'refs/heads/main' or env['GITHUB_RUN_ATTEMPT'] != '1'
            or env['GITHUB_WORKFLOW_REF'] != f'{REPOSITORY}/.github/workflows/{source}@refs/heads/main'
            or not all(re.fullmatch('[1-9][0-9]*', x) for x in (run, env['UPLOAD_ID']))):
        raise ValueError('handoff_identity_invalid')
    # The preceding v7 upload (overwrite=false) admits one producer for the run.
    # Only its successful step has an artifact-id. GitHub re-execution increments
    # run_attempt; this exclusive spend also fences concurrent processes on it.
    spend = Path(env['RUNNER_TEMP']) / f'catalogue-spent-{run}'
    spend.mkdir()
    target, inputs = ((SHADOW, {'collector_run': run}) if source == COLLECT else
                      (PROMOTE, {'shadow_run': run, 'shadow_attempt': '1'}))
    try:
        status = post(target, inputs)
        if status in {200, 201, 204}:
            return
        if 400 <= status < 500:
            raise RuntimeError(f'Catalogue handoff rejected (HTTP {status}); do not redispatch.')
    except (OSError, http.client.HTTPException):
        pass
    # The child waits for producer success. Do not invalidate its real artifact
    # on ambiguous delivery, nor spend it again. Health reports the missing stage.
    print(f'::warning::Unconfirmed {target} handoff from {run}; do not redispatch.')


if __name__ == '__main__':
    handoff(sys.argv[1])
