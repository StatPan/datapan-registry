"""Create-only intent refs. A read (including 404) never authorizes a POST."""

import datetime as dt
import http.client
import json
import os
import re

REPOSITORY = 'StatPan/datapan-registry'


def request(path, payload):
    connection = http.client.HTTPSConnection('api.github.com', timeout=30)
    try:
        connection.request('POST', f'/repos/{REPOSITORY}/{path}', json.dumps(payload), {
            'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
            'User-Agent': 'catalogue-handoff', 'Content-Type': 'application/json',
            'X-GitHub-Api-Version': '2026-03-10'})
        response = connection.getresponse()
        return response.status, response.read(1 << 20)
    except http.client.HTTPException as exc:
        raise OSError('catalogue_post_unconfirmed') from exc
    finally:
        connection.close()


def claim(key, sha):
    if not re.fullmatch('[0-9a-f]{40}', sha) or not re.fullmatch('[a-z0-9/-]+', key):
        raise ValueError('invalid_catalogue_intent')
    ref = 'refs/heads/automation/catalogue-intent/' + key
    status, data = request('git/refs', {'ref': ref, 'sha': sha})
    if status == 422:
        return False  # occupied or rejected; neither authorizes dispatch
    result = json.loads(data)
    if status != 201 or result['ref'] != ref or result['object']['sha'] != sha:
        raise ValueError('unconfirmed_catalogue_intent')
    return True


def claim_continuation(collector, run, today, visible, remote_tip=None):
    sha = os.environ['GITHUB_SHA']
    if not claim(f'attempt/{today}/{collector}/{run}', sha):
        return False
    # Charge even invisible/lost dispatches. Distinct exact and recovery lanes
    # race on the same finite set of slots, never on two local counters.
    if not any(claim(f'budget/{today}/{slot}', sha) for slot in range(visible, 8)):
        return False  # tomorrow's first attempt can still claim this checkpoint
    if claim(f'continuation/{collector}/{run}', sha):
        return True
    # Only a confirmed no-send by yesterday's owner can authorize an alternate
    # create-only permit. Neither a timeout nor an empty run list qualifies.
    previous = today - dt.timedelta(days=1)
    prefix = 'refs/heads/automation/catalogue-intent/'
    if remote_tip is None:
        return False
    unsent = remote_tip(f'{prefix}unsent/{previous}/{collector}/{run}')
    if not unsent or unsent != remote_tip(f'{prefix}attempt/{previous}/{collector}/{run}'):
        return False
    return claim(f'rollover/{today}/{collector}/{run}', sha)
