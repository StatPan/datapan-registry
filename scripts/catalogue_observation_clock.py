"""Read-only overdue sensor and serialized collector acquisition fence."""

import datetime as dt
import json
import os
from pathlib import Path
import sys

import upstream_catalogue_handoff as handoff
from catalogue_shadow_input import authenticated_archive

REPO = 'StatPan/datapan-registry'
ROOT = f'repos/{REPO}/actions'
RECOVERY = '23 * * * *'
ORDINARY = {'17 02 * * *', '37 08 * * *', '49 14 * * *', '17 20 * * *'}
ACQUIRE = 'Observe upstream catalogue without publishing'
# Activation is a reviewed pin change, never an environment toggle. The current
# importer does not pace successive pages or stop immediately on HTTP 429.
PACED_CLI_PINS = frozenset()


def recovery_enabled():
    policy = json.loads(Path('policy/external-checkout-refs.json').read_text())
    return policy['repository'] == 'StatPan/datapan-cli' and policy['ref'] in PACED_CLI_PINS


def require(condition):
    if not condition:
        raise handoff.HandoffError('collector_clock_uncertain')


def acquired(budget, row):
    """Missing upload is not a positive skip. Require the actual attempt's step."""
    jobs = handoff._page_collection(
        budget, f"{ROOT}/runs/{row['id']}/attempts/{row['run_attempt']}/jobs",
        collection_key='jobs', max_pages=1)
    if not jobs and row['conclusion'] == 'cancelled' and not row.get('run_started_at'):
        # A replaced pending slot never reached a runner. An absent job alone
        # (including temporarily invisible jobs) is not a negative receipt.
        exact = budget.get(f"{ROOT}/runs/{row['id']}")
        require(handoff._same_run_identity(row, exact) and 'run_started_at' in exact)
        return False
    require(len(jobs) == 1)
    job = jobs[0]
    require(job['name'] == 'observe' and job['status'] == 'completed'
            and job['run_id'] == row['id'] and job['run_attempt'] == row['run_attempt']
            and job['head_sha'] == row['head_sha'])
    steps = [s for s in job['steps'] if s['name'] == ACQUIRE]
    require(len(steps) == 1 and steps[0]['status'] == 'completed')
    return steps[0]['conclusion'] != 'skipped'


def other_active(budget, workflow_id, run_id):
    # An old queued run can be beyond the acquisition history page. A positive
    # match (or a truncated result) blocks overdue recovery regardless of age.
    for status in ('queued', 'pending', 'waiting', 'requested', 'in_progress'):
        result = budget.get(f'{ROOT}/workflows/{workflow_id}/runs?branch=main&status={status}&per_page=100')
        rows = result['workflow_runs']
        require(type(result['total_count']) is int and result['total_count'] == len(rows))
        if any(row['id'] != run_id for row in rows):
            return True
    return False


def decision(now, *, sensor, event, schedule, run_id, number, budget):
    recovery = sensor or event == 'schedule' and schedule == RECOVERY
    if not sensor:
        require(event == 'workflow_dispatch' or event == 'schedule' and schedule in ORDINARY | {RECOVERY})
    if recovery and not sensor and not recovery_enabled():
        return 'recovery_disabled'
    cutoff = (now - dt.timedelta(hours=12) if recovery else
              now.replace(hour=now.hour // 12 * 12, minute=0, second=0, microsecond=0))
    workflow = budget.get(f'{ROOT}/workflows/upstream-catalog-refresh.yml')
    require(workflow['path'] == handoff.PRODUCER_WORKFLOW_PATH and workflow['state'] == 'active'
            and workflow['name'] == handoff.PRODUCER_WORKFLOW_NAME and type(workflow['id']) is int)
    # No branch filter: run_number covers *all* runs of this workflow. A missing
    # predecessor (even with a consistent total_count) is not proof of a skip.
    data = budget.get(f"{ROOT}/workflows/{workflow['id']}/runs?per_page=100")
    rows = data['workflow_runs']
    require(len(rows) == min(data['total_count'], 100) and len({r['id'] for r in rows}) == len(rows))
    by_number = {r['run_number']: r for r in rows}
    require(by_number and len(by_number) == len(rows))
    horizon = cutoff - dt.timedelta(hours=36)
    require(min(by_number) == 1 or handoff.parse_time(by_number[min(by_number)]['created_at']) < horizon)
    if not sensor:
        current = by_number[number]
        require(current['head_branch'] == 'main' and current['id'] == run_id
                and current['run_attempt'] == 1 and current['event'] == event
                and current['status'] == 'in_progress' and current['head_sha'] == os.environ['GITHUB_SHA'])
    for row in rows:
        require(row['workflow_id'] == workflow['id'] and row['path'] == workflow['path']
                and row['repository']['full_name'] == row['head_repository']['full_name'] == REPO
                and row['repository']['id'] == row['head_repository']['id'])
        if row['head_branch'] != 'main' or row['id'] == run_id:
            continue
        if not sensor and row['status'] != 'completed' and (recovery or row['status'] == 'in_progress'):
            return 'active'
    if recovery and not sensor and other_active(budget, workflow['id'], run_id):
        return 'active'
    # Include delayed starts and completions regardless of creation time.
    # Reject truncation before the hosted queue + execution horizon.
    for n in range(max(by_number), min(by_number) - 1, -1):
        if n not in by_number:
            require(handoff.parse_time(by_number[n + 1]['created_at']) < horizon)
            break
        row = by_number[n]
        if row['head_branch'] != 'main' or row['id'] == run_id:
            continue
        if sensor and row['status'] != 'completed':
            continue  # active work is not a receipt; still warn on stale evidence
        if not recovery and row['status'] in {'queued', 'pending', 'waiting', 'requested'}:
            continue  # shared workflow lock: this successor cannot have acquired yet
        require(row['status'] == 'completed')
        if handoff.parse_time(row['updated_at']) < cutoff:
            continue
        require(row['run_attempt'] == 1)
        if not acquired(budget, row):
            continue
        if row['conclusion'] != 'success':
            # A failed post-upload handoff or throttle cannot authorize
            # another acquisition. Positive pre-acquisition skips are above.
            return 'uncertain'
        exact = handoff._exact_observation(budget, row, workflow_id=workflow['id'],
                                           repository=REPO, default_branch='main', now=now)
        _, _, proof = authenticated_archive(REPO, budget, row, exact, now)
        observed = handoff.parse_time(proof['observed_at'])
        require(observed <= now)
        if observed >= cutoff:
            return 'fresh'
    return 'due'


def main(mode):
    env = os.environ
    require(mode in {'window', 'watchdog'} and env['GITHUB_REPOSITORY'] == REPO
            and env['DEFAULT_BRANCH'] == 'main' and env['GITHUB_REF'] == 'refs/heads/main')
    sensor = mode == 'watchdog'
    result = decision(dt.datetime.now(dt.timezone.utc).replace(microsecond=0), sensor=sensor,
                      event=env['GITHUB_EVENT_NAME'], schedule=env.get('SCHEDULE', ''),
                      run_id=int(env['GITHUB_RUN_ID']), number=int(env['GITHUB_RUN_NUMBER']),
                      budget=handoff.GitHubReadBudget(handoff.gh_api_json))
    print(f'Catalogue observation clock: {result}')
    if sensor:
        if result in {'due', 'uncertain'}:
            print('::warning::Catalogue overdue; check native recovery and collection evidence.')
    else:
        with open(env['GITHUB_OUTPUT'], 'a') as output:
            print(f'fresh={str(result != "due").lower()}', file=output)


if __name__ == '__main__':
    main(sys.argv[1])
