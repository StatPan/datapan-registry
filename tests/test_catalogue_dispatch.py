"""Native clock, immutable producer handoffs and ambiguous promotion writes."""

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import io
import json
import zipfile
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import catalogue_chain_handoff as chain
import catalogue_observation_clock as clock
import catalogue_side_effect as fence
import catalogue_verified_promotion as promotion

SHA = 'b' * 40
NOW = dt.datetime(2026, 12, 13, 15, 23, tzinfo=dt.timezone.utc)


def workflow(name):
    return yaml.safe_load((ROOT / '.github/workflows' / name).read_text())


class Clock(unittest.TestCase):
    def setUp(self):
        self.identity = {'id': 10, 'name': clock.handoff.PRODUCER_WORKFLOW_NAME,
                         'path': clock.handoff.PRODUCER_WORKFLOW_PATH, 'state': 'active'}
        repo = {'id': 13, 'full_name': clock.REPO}
        self.current = dict(id=52, run_number=2, run_attempt=1, head_sha=SHA, head_branch='main',
                            status='in_progress', repository=repo, head_repository=repo, event='schedule',
                            workflow_id=10, path=self.identity['path'], created_at=NOW.isoformat())
        self.previous = dict(self.current, id=51, run_number=1, status='completed', conclusion='success',
                             created_at=(NOW - dt.timedelta(hours=13)).isoformat(), updated_at=NOW.isoformat())
        self.rows = [self.current, self.previous]
        self.step = dict(name=clock.ACQUIRE, status='completed', conclusion='success')

    def get(self, endpoint):
        if endpoint.endswith(chain.COLLECT):
            return self.identity
        if 'branch=main&status=' in endpoint:
            return dict(total_count=0, workflow_runs=[])
        if endpoint.endswith('runs?per_page=100'):
            return dict(total_count=len(self.rows), workflow_runs=self.rows)
        self.assertIn('/runs/51/attempts/1/jobs?', endpoint)
        return dict(total_count=1, jobs=[dict(id=7, run_id=51, run_attempt=1, name='observe',
                                              status='completed', head_sha=SHA, steps=[self.step])])

    def decide(self, minutes=719, schedule=clock.RECOVERY, event='schedule'):
        proof = {'observed_at': (NOW - dt.timedelta(minutes=minutes)).isoformat()}
        with patch.dict(os.environ, GITHUB_SHA=SHA), patch.object(clock.handoff, '_exact_observation'), \
                patch.object(clock, 'recovery_enabled', return_value=True), \
                patch.object(clock, 'authenticated_archive', return_value=([], {}, proof)):
            return clock.decision(NOW, sensor=False, event=event, schedule=schedule, run_id=52, number=2,
                                  budget=clock.handoff.GitHubReadBudget(self.get))

    def test_boundaries_normal_manual_and_self_exclusion(self):
        self.assertEqual([self.decide(t) for t in (719, 720, 721)], ['fresh', 'fresh', 'due'])
        self.assertEqual(self.decide(719, '49 14 * * *'), 'due')
        self.current['event'] = 'workflow_dispatch'
        self.assertEqual(self.decide(719, '', 'workflow_dispatch'), 'due')
        self.previous["created_at"] = (NOW - dt.timedelta(minutes=15)).isoformat()
        self.assertEqual(self.decide(10, '', 'workflow_dispatch'), 'fresh')

    def test_delayed_acquisition_pending_and_cancelled_without_runner(self):
        self.previous['created_at'] = (NOW - dt.timedelta(hours=19)).isoformat()
        self.assertEqual(self.decide(11 * 60), 'fresh')
        self.assertEqual(self.decide(10, '49 14 * * *'), 'fresh')
        self.previous['status'] = 'pending'
        self.assertEqual(self.decide(10, '49 14 * * *'), 'due')
        self.assertEqual(self.decide(), 'active')
        self.previous['status'] = 'waiting'
        self.assertEqual(clock.decision(NOW, sensor=True, event='schedule', schedule='', run_id=999,
                                        number=99, budget=clock.handoff.GitHubReadBudget(self.get)), 'due')
        self.previous.update(status='completed', conclusion='cancelled', run_started_at=None)
        budget = clock.handoff.GitHubReadBudget(lambda url: self.previous if url.endswith('/51') else
                                               {'total_count': 0, 'jobs': []})
        self.assertFalse(clock.acquired(budget, self.previous))
        self.previous['run_started_at'] = NOW.isoformat()
        with self.assertRaises(ValueError):
            clock.acquired(budget, self.previous)

    def test_shadow_read_budget_covers_25_skips_before_authentication(self):
        import catalogue_shadow_input as shadow
        def page(endpoint):
            if endpoint.endswith(chain.COLLECT):
                return self.identity
            if '/runs?' in endpoint:
                offset = (int(endpoint.split('page=')[-1]) - 1) * 100
                rows = [dict(id=i, run_started_at=NOW.isoformat()) for i in range(offset + 1, min(337, offset + 101))]
                return dict(total_count=336, workflow_runs=rows)
            return {'artifacts': [{'name': 'upstream-catalog-refresh-311', 'expired': False}]}
        def exact(budget, latest, **kwargs):
            self.assertEqual(latest['id'], 311)
            self.assertLessEqual(budget.requests + 5, 40)
            return {}
        with patch.object(shadow.handoff, 'gh_api_json', side_effect=page), \
                patch.object(shadow.handoff, '_trusted_completed_summary', return_value=True), \
                patch.object(shadow.handoff, '_exact_observation', side_effect=exact), \
                patch.object(shadow, 'authenticated_archive', return_value='verified'):
            self.assertEqual(shadow.latest_observation(clock.REPO, 'main'), 'verified')

    def test_active_can_be_older_than_the_history_page(self):
        def listing(endpoint):
            rows = [{'id': 1}] if 'status=waiting' in endpoint else []
            return dict(total_count=len(rows), workflow_runs=rows)
        self.assertTrue(clock.other_active(clock.handoff.GitHubReadBudget(listing), 10, 52))
        with self.assertRaises(ValueError):
            clock.other_active(clock.handoff.GitHubReadBudget(lambda _: dict(total_count=101, workflow_runs=[])), 10, 52)

    def test_overlap_skip_and_uncertainty(self):
        for status in ('queued', 'in_progress', 'waiting'):
            self.previous['status'] = status
            self.assertEqual(self.decide(800), 'active')
        self.previous.update(status='completed', conclusion='failure')
        self.assertEqual(self.decide(800), 'uncertain')
        self.step['conclusion'] = 'skipped'
        self.assertEqual(self.decide(800), 'due')
        self.previous['run_attempt'] = 2
        with self.assertRaises(ValueError):
            self.decide()
        self.rows.pop()
        with self.assertRaises(ValueError):  # invisible predecessor, even with matching total_count
            self.decide()
        self.current['run_attempt'] = 2
        with self.assertRaises(ValueError):
            self.decide()

    def test_native_sensor_has_no_dispatch_and_no_new_provider_lane(self):
        refresh = workflow(chain.COLLECT)
        self.assertEqual({entry['cron'] for entry in refresh[True]['schedule']}, clock.ORDINARY)
        self.assertFalse(clock.recovery_enabled())
        self.assertEqual(clock.decision(NOW, sensor=False, event='schedule', schedule=clock.RECOVERY,
                                        run_id=52, number=2, budget=None), 'recovery_disabled')
        self.assertEqual(refresh['concurrency'], dict(group='upstream-catalog-refresh-${{ github.ref }}',
                                                      **{'cancel-in-progress': False}))
        sensor = workflow('catalogue-observation-watchdog.yml')
        self.assertEqual(sensor['permissions']['actions'], 'read')
        self.assertNotIn('gh workflow run', str(sensor))
        self.assertIn('github.event.schedule', refresh['run-name'])
        self.assertIn('github.event.schedule', str(refresh['jobs']['observe']['steps']))


class Handoffs(unittest.TestCase):
    def test_both_immutable_producers_timeout_race_restart_and_distinct_successor(self):
        for source, target, inputs in [(chain.COLLECT, chain.SHADOW, {'collector_run': '31'}),
                                       (chain.SHADOW, chain.PROMOTE, {'shadow_run': '31', 'shadow_attempt': '1'})]:
            steps = next(iter(workflow(source)['jobs'].values()))['steps']
            producer = next(s for s in steps if s.get('id') == 'producer')
            self.assertEqual(producer['uses'], 'actions/upload-artifact@v7')
            self.assertFalse(producer['with'].get('overwrite'))
            self.assertIn('steps.producer.outputs.artifact-id', steps[-1]['env']['UPLOAD_ID'])
            self.assertTrue(steps[-1]['run'].endswith(source))
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, RUNNER_TEMP=tmp,
                    GITHUB_WORKFLOW_REF=f'{chain.REPOSITORY}/.github/workflows/{source}@refs/heads/main',
                    GITHUB_REPOSITORY=chain.REPOSITORY, GITHUB_REF='refs/heads/main', GITHUB_RUN_ID='31',
                    GITHUB_RUN_ATTEMPT='1', UPLOAD_ID='88'), patch.object(chain, 'request', side_effect=TimeoutError) as post:
                with ThreadPoolExecutor(2) as pool:
                    errors = [f.exception() for f in [pool.submit(chain.handoff, source) for _ in range(2)]]
                self.assertEqual(sum(isinstance(e, FileExistsError) for e in errors), 1)
                post.assert_called_once_with(f'actions/workflows/{target}/dispatches', {'ref': 'main', 'inputs': inputs})
                with tempfile.TemporaryDirectory() as restart, patch.dict(os.environ, RUNNER_TEMP=restart, GITHUB_RUN_ATTEMPT='2'):
                    with self.assertRaises(ValueError):
                        chain.handoff(source)
                with patch.dict(os.environ, UPLOAD_ID=''):
                    with self.assertRaises(ValueError):
                        chain.handoff(source)
                self.assertEqual(post.call_count, 1)
                with patch.dict(os.environ, GITHUB_RUN_ID='32', UPLOAD_ID='89'):
                    chain.handoff(source)
                self.assertEqual(post.call_count, 2)
                post.side_effect = None
                post.return_value = (422, b'')
                with patch.dict(os.environ, GITHUB_RUN_ID='33', UPLOAD_ID='90'):
                    with self.assertRaises(RuntimeError):
                        chain.handoff(source)


class Promotion(unittest.TestCase):
    def setUp(self):
        self.refs = set()
        self.lock = threading.Lock()
        self.enterContext(patch.dict(os.environ, GITHUB_SHA=SHA, GITHUB_RUN_ID='444'))
        self.enterContext(patch.object(fence, 'request', self.reserve))
        self.report = dict(pending=629, http_429=0, stop_reason='wall_time', list_completeness='unknown',
                           observation={'producer_run_id': '42'})

    def reserve(self, path, payload):
        self.assertEqual(path, 'git/refs')
        with self.lock:
            if payload['ref'] in self.refs:
                return 422, b''
            self.refs.add(payload['ref'])
        return 201, json.dumps({'ref': payload['ref'], 'object': {'sha': payload['sha']}})

    def test_http_review_vocabulary_matches_real_budget_and_fetch(self):
        import catalogue_shadow_detail as detail
        for status in range(100, 600):
            budget = detail.Budget(2, lambda: None, read=lambda *_: (status, '', None), sleep=lambda _: None)
            with self.subTest(status=status), self.assertRaises((detail.Unverified, detail.Throttled, detail.Transient)) as exc:
                detail.fetch_detail('2', 'REST', False, budget)
            classified = isinstance(exc.exception, detail.Unverified) and str(exc.exception) == f'catalog_http_{status}'
            for prefix in ('catalog', 'detail', 'link_resolver'):
                self.assertEqual(promotion.known_review_reason(f'{prefix}_http_{status}'), classified)

    def test_ambiguous_send_cannot_rearm_on_a_new_day(self):
        def tip(ref):
            return SHA if ref in self.refs else None
        with patch.object(promotion, 'api', return_value=dict(total_count=0, workflow_runs=[])), \
                patch.object(promotion, 'request', side_effect=TimeoutError) as post, \
                patch.object(promotion, 'remote_tip', side_effect=tip), \
                patch.object(promotion, 'git', return_value='fenced'), patch.object(promotion.dt, 'datetime') as clock:
            clock.now.return_value = NOW
            with self.assertRaises(TimeoutError):
                promotion.continue_reconcile(self.report, 100, SHA)
            clock.now.return_value = NOW + dt.timedelta(days=1)
            promotion.continue_reconcile(self.report, 100, SHA)
            post.assert_called_once()
            self.assertFalse(any('/unsent/' in ref for ref in self.refs))

    def test_history_and_reservation_cannot_carry_yesterday_capacity_across_midnight(self):
        old = NOW.replace(hour=23, minute=59, second=59)
        new = old + dt.timedelta(seconds=2)
        with patch.object(promotion, 'api', return_value=dict(total_count=0, workflow_runs=[])), \
                patch.object(promotion, 'request', return_value=(204, b'')) as send, \
                patch.object(promotion, 'git', return_value='fenced'), patch.object(promotion.dt, 'datetime') as clock:
            clock.now.side_effect = [old, new]
            promotion.continue_reconcile(self.report, 99, SHA)
            self.assertFalse(self.refs)
            clock.now.side_effect = [NOW, NOW, new]
            promotion.continue_reconcile(self.report, 100, SHA)
            send.assert_not_called()
            clock.now.side_effect = None
            clock.now.return_value = new
            clock.fromisoformat.side_effect = type(new).fromisoformat
            def tip(ref):
                return SHA if ref in self.refs else None
            with patch.object(promotion, 'remote_tip', side_effect=tip):
                promotion.continue_reconcile(self.report, 100, SHA)  # proven no-send
                send.assert_called_once()
                for run in range(101, 110):
                    promotion.continue_reconcile(self.report, run, SHA)
                self.assertEqual(send.call_count, 8)
                rows = [dict(display_title=f'Catalogue 42 / resume {r}', created_at=new.isoformat())
                        for r in range(100, 108)]
                with patch.object(promotion, 'api', return_value=dict(total_count=8, workflow_runs=rows)):
                    promotion.continue_reconcile(self.report, 120, SHA)
                self.assertEqual(send.call_count, 8)

    @patch.object(promotion, 'continuation_window_open', lambda *_: True)
    def test_invisible_continuation_and_daily_budget(self):
        with patch.object(promotion, 'api', return_value=dict(total_count=0, workflow_runs=[])), \
                patch.object(promotion, 'request', side_effect=TimeoutError) as send, \
                patch.object(promotion, 'git', return_value='') as history:
            promotion.continue_reconcile(self.report, 100, SHA)
            send.assert_not_called()
            history.return_value = 'fenced'
            with ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(promotion.continue_reconcile, self.report, 100, SHA) for _ in range(2)]
            self.assertEqual(sum(isinstance(f.exception(), TimeoutError) for f in futures), 1)
            promotion.continue_reconcile(self.report, 100, SHA)
            send.assert_called_once()
            send.side_effect = None
            send.return_value = (204, b'')
            for run in range(101, 110):
                promotion.continue_reconcile(self.report, run, SHA)
            self.assertEqual(send.call_count, 8)
            self.assertTrue(fence.claim_continuation('42', 108, dt.date(2030, 1, 1), 0))
            self.assertFalse(fence.claim_continuation('42', 100, dt.date(2030, 1, 1), 0))

    def test_audit_pr_lost_response_race_invisible_then_visible(self):
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (out / 'holds.md').write_text('none')
        def create(sha=SHA):
            return promotion.audit_pr(promotion.BRANCH_PREFIX + sha, out, 'f' * 64, sha, {})
        with patch.object(promotion, 'api', return_value=[]) as listing, \
                patch.object(promotion, 'request', side_effect=TimeoutError) as send:
            with ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(create) for _ in range(2)]
            self.assertCountEqual([type(f.exception()) for f in futures], [TimeoutError, promotion.GateError])
            with self.assertRaises(promotion.GateError):
                create()
            send.assert_called_once()
            with self.assertRaises(TimeoutError):
                create('a' * 40)
            repo = {'full_name': promotion.REPOSITORY}
            listing.return_value = [dict(state='open', number=4, base=dict(ref='main', repo=repo),
                                         head=dict(repo=repo, ref=promotion.BRANCH_PREFIX + SHA, sha=SHA))]
            self.assertEqual(create(), 4)
            listing.return_value[0]['head']['ref'] = 'wrong'
            with self.assertRaises(promotion.GateError):
                create()
            self.assertEqual(send.call_count, 2)

    def test_alert_never_creates_when_patch_or_read_is_uncertain(self):
        issue = dict(id=6981217423, number=1023, title='Automated data.go.kr canonical promotion needs attention',
                     user={'login': 'StatPan'}, state='closed', body='')
        def endpoint(path, *args):
            self.assertEqual(path, 'issues/1023')
            if args:
                self.assertEqual(args[:2], ('-X', 'PATCH'))
                issue.update(state='open', body=args[-1][5:])
                raise TimeoutError
            return issue.copy()
        with patch.object(promotion, 'api', side_effect=endpoint) as api:
            with self.assertRaises(TimeoutError):
                promotion.alert('first')
            api.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                promotion.alert('first')
            api.side_effect = endpoint
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(promotion.alert, ['first', 'first']))
            with self.assertRaises(TimeoutError):
                promotion.alert('next')
            issue.update(id=99)
            with self.assertRaises(promotion.GateError):
                promotion.alert('next')
            self.assertNotIn('POST', str(api.call_args_list))

    @patch.object(promotion, 'continuation_window_open', lambda *_: True)
    def test_recovery_binds_collector_and_checkpoint_before_any_mutation(self):
        import importlib
        identity = 'f' * 64
        proof = dict(producer_run_id='42', observation_id=identity, run_attempt=1)
        key = dict(observation_id=identity, policy=importlib.import_module('reconcile-catalogue-shadow').POLICY)
        checkpoint = dict(key=key, attempts={}, review={}, requests=11)
        run = dict(id=99, status='completed', conclusion='success', head_sha=SHA, run_attempt=1,
                   display_title='Catalogue 42 / resume 0', repository={'id': 19})
        origin = dict(id=99, head_sha=SHA, head_branch='main', repository_id=19, head_repository_id=19)
        with patch.object(promotion, 'current_catalogue_source', return_value=SHA), \
                patch.object(promotion, 'remote_tip', return_value=SHA), \
                patch.object(promotion, 'commit_trailers', return_value={promotion.TRAILER: identity,
                                                                        'Catalogue-slice': '99000001'}), \
                patch.object(promotion, 'git', return_value=dt.datetime.now(dt.timezone.utc).isoformat()), \
                patch.object(promotion, 'exact_run', return_value=run), \
                patch.object(promotion, 'latest_observation', return_value=([], {}, proof)) as observe, \
                patch.object(promotion, 'request', return_value=(204, b'')) as post:
            for variant in ('wrong_collector', 'missing', 'wrong_key', 'wrong_origin', 'truncated', 'wrong_proof',
                            'str_counter', 'bool_counter', 'negative', 'huge', 'unknown', 'bool_review', 'pending_hold', 'throttled', 'transient', 'valid'):
                report = dict(self.report, observation=proof.copy(), key=key, pending=1, requests_total=11,
                              per_id={'1': {'disposition': 'retry_pending', 'reason': 'detail_http_503'}})
                reason = {'throttled': 'catalog_http_429', 'transient': 'catalog_http_503'}.get(variant, 'catalog_http_204')
                checkpoint['review'] = {'2': reason}
                report['per_id']['2'] = {'disposition': 'needs_review', 'reason': reason}
                if variant == 'wrong_collector':
                    report['observation']['producer_run_id'] = '77'
                if variant == 'wrong_proof':
                    report['observation']['run_attempt'] = 2
                payload = io.BytesIO()
                with zipfile.ZipFile(payload, 'w') as archive:
                    archive.writestr('evidence.json', json.dumps(report))
                    if variant != 'missing':
                        changes = {'wrong_key': {'key': {}}, 'str_counter': {'attempts': {'1': 'oops'}},
                                   'bool_counter': {'attempts': {'1': True}}, 'negative': {'attempts': {'1': -1}},
                                   'huge': {'attempts': {'1': 2**31}}, 'unknown': {'review': {'2': 'made_up'}},
                                   'bool_review': {'review': {'2': True}},
                                   'pending_hold': {'review': {'1': 'license_or_rights_change'}}}
                        state = dict(checkpoint, **changes.get(variant, {}))
                        archive.writestr('checkpoint.json', json.dumps(state))
                data = payload.getvalue()
                artifact = dict(id=88, name='catalogue-shadow-99-1', expired=False, size_in_bytes=len(data),
                                digest='sha256:' + promotion.digest(data),
                                workflow_run=dict(origin, id=101) if variant == 'wrong_origin' else origin)
                records = dict(total_count=2 if variant == 'truncated' else 1, artifacts=[artifact])
                with patch.object(promotion, 'api', side_effect=[records, dict(total_count=0, workflow_runs=[])]), \
                        patch.object(promotion, 'command', return_value=data):
                    if variant != 'valid':
                        with self.subTest(variant=variant), self.assertRaises(promotion.GateError):
                            promotion.recover_landed()
                        post.assert_not_called()
                        self.assertFalse(self.refs)
                    else:
                        promotion.recover_landed()
                        observe.assert_called_with(promotion.REPOSITORY, 'main', '42')
                        post.assert_called_once_with('actions/workflows/catalogue-reconcile-shadow.yml/dispatches',
                            {'ref': 'main', 'inputs': {'collector_run': '42', 'resume_dry_run': '99',
                                                       'previous_shadow_run': '99'}})
