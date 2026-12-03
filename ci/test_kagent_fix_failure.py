"""Tests for kagent_fix_failure.py. Run: python3 -m unittest discover -s ci"""

import base64
import io
import json
import os
import tempfile
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

import kagent_fix_failure as k

NOW = 1_800_000_000
HOUR = 3600

UNITTEST_LOG = """\
test_ok (test_numpy.TestNumpy.test_ok) ... ok\r
test_fit (test_xgboost.TestXGBoost.test_fit) ... FAIL\r
\r
======================================================================\r
FAIL: test_fit (test_xgboost.TestXGBoost.test_fit)\r
----------------------------------------------------------------------\r
Traceback (most recent call last):\r
AssertionError: 1 != 2\r
ERROR: test_load (test_old.TestOld)\r
\x1b[31mFAILED (failures=1, errors=1)\x1b[0m\r
"""

PYTEST_LOG = """\
FAILED tests/test_core.py::test_step - AssertionError: boom
ERROR kaggle_environments/envs/chess/test_chess.py::test_setup
"""


BUILD = {
    'url': 'https://ci.kaggle.net/job/kernels/job/docker-python/job/main/2099/',
    'job': 'kernels/docker-python/main',
    'number': '2099',
    'commit': 'e1dbc17aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    'subject': 'Restrict ImageMagick policy',
    'author': 'Vincent',
}


def failure(name='Test CPU Image', log=UNITTEST_LOG, stage='Test/Diff CPU Image'):
    return {'name': name, 'stage': stage, 'log': k.clean_log(log)}


class FakeApi:
    base_url = k.BASE_URL

    def __init__(self, statuses=None, create_result=None, create_error=None):
        self.statuses = statuses or {}
        self.created = []
        self.create_result = create_result or {'taskId': 'task-123', 'status': 'Queued'}
        self.create_error = create_error

    def task_status(self, task_id):
        status = self.statuses.get(task_id)
        if isinstance(status, Exception):
            raise status
        return status

    def create_task(self, request):
        if self.create_error:
            raise self.create_error
        self.created.append(request)
        return self.create_result


class LogParsingTest(unittest.TestCase):
    def test_unittest_failures_old_and_new_format(self):
        self.assertEqual(
            k.failing_tests(k.clean_log(UNITTEST_LOG)),
            ['test_xgboost.TestXGBoost.test_fit', 'test_old.TestOld.test_load'])

    def test_pytest_failures(self):
        self.assertEqual(k.failing_tests(PYTEST_LOG), [
            'tests/test_core.py::test_step',
            'kaggle_environments/envs/chess/test_chess.py::test_setup',
        ])

    def test_clean_log_strips_ansi_and_cr(self):
        self.assertEqual(k.clean_log('\x1b[31mred\x1b[0m\r\nnext\r'), 'red\nnext\n')

    def test_tail_limits_lines_and_chars(self):
        text = '\n'.join(f'line {i}' for i in range(1000))
        self.assertEqual(k.tail(text, 3, 10000), 'line 997\nline 998\nline 999')
        self.assertEqual(k.tail(text, 1000, 20), 'line 998\nline 999')


class PlanTest(unittest.TestCase):
    def plan(self, failures, history, statuses=None, **kw):
        api = FakeApi(statuses)
        return k.plan(failures, history, NOW, kw.get('max_per_day', 2),
                      kw.get('cooldown_hours', 24), api.task_status)

    def test_creates_when_no_history(self):
        self.assertTrue(self.plan([failure()], [])[0])

    def test_daily_cap(self):
        history = [
            {'task_id': 'a', 'steps': {'Diff GPU Image'}, 'created_at': NOW - 2 * HOUR},
            {'task_id': 'b', 'steps': {'Build TPU VM Image'}, 'created_at': NOW - 20 * HOUR},
        ]
        should, reason = self.plan([failure()], history)
        self.assertFalse(should)
        self.assertIn('daily cap', reason)
        # Older than a day no longer counts towards the cap.
        history[1]['created_at'] = NOW - 25 * HOUR
        self.assertTrue(self.plan([failure()], history, {'b': 'Completed'})[0])

    def test_cooldown_for_same_step(self):
        history = [{'task_id': 'a', 'steps': {'Test CPU Image'}, 'created_at': NOW - 5 * HOUR}]
        should, reason = self.plan([failure()], history, {'a': 'Completed'})
        self.assertFalse(should)
        self.assertIn('less than 24h ago', reason)

    def test_open_task_for_same_step_blocks(self):
        history = [{'task_id': 'a', 'steps': {'Test CPU Image', 'Diff CPU Image'},
                    'created_at': NOW - 3 * 24 * HOUR}]
        should, reason = self.plan([failure()], history, {'a': 'WaitingForHumanReview'})
        self.assertFalse(should)
        self.assertIn('still open (WaitingForHumanReview)', reason)

    def test_closed_or_deleted_task_for_same_step_allows(self):
        history = [{'task_id': 'a', 'steps': {'Test CPU Image'}, 'created_at': NOW - 48 * HOUR}]
        self.assertTrue(self.plan([failure()], history, {'a': 'Completed'})[0])
        self.assertTrue(self.plan([failure()], history, {'a': None})[0])

    def test_status_lookup_error_skips(self):
        history = [{'task_id': 'a', 'steps': {'Test CPU Image'}, 'created_at': NOW - 48 * HOUR}]
        should, reason = self.plan([failure()], history, {'a': RuntimeError('boom')})
        self.assertFalse(should)
        self.assertIn('could not check task a', reason)

    def test_open_task_for_other_step_does_not_block(self):
        history = [{'task_id': 'a', 'steps': {'Test on T4x2'}, 'created_at': NOW - 48 * HOUR}]
        self.assertTrue(self.plan([failure()], history, {'a': 'RunningAgent'})[0])


class RequestTest(unittest.TestCase):
    def test_request_shape(self):
        req = k.build_request([failure(), failure('Test kaggle-environments', PYTEST_LOG)],
                              BUILD)
        self.assertEqual(req['repository'], 'Kaggle/docker-python')
        self.assertEqual(req['branch'], 'main')
        self.assertEqual(req['pullRequestReviewer'], 'calderjo')
        self.assertEqual(req['userName'], 'chavezcalderon')
        self.assertTrue(req['createPullRequest'])
        self.assertEqual(req['metadata']['failureKey'], 'Test CPU Image|Test kaggle-environments')
        self.assertEqual(req['metadata']['source'], 'docker-python-jenkins')
        self.assertEqual(req['notification'],
                         {'gChat': {'directMessage': 'chavezcalderon@google.com'}})
        self.assertIn(BUILD['url'], req['prPromptContext'])
        self.assertNotIn('secureSandbox', req)
        names = [a['name'] for a in req['attachments']]
        self.assertEqual(names, ['Test-CPU-Image.log', 'Test-kaggle-environments.log'])
        self.assertIn('FAIL: test_fit',
                      base64.b64decode(req['attachments'][0]['data']).decode('utf-8'))
        json.dumps(req)  # serializable

    def test_prompt_has_build_details_and_infra_instructions(self):
        prompt = k.build_prompt([failure()], BUILD)
        for expected in [BUILD['url'], BUILD['commit'], '"Test CPU Image" (stage "Test/Diff CPU Image")',
                         'test_xgboost.TestXGBoost.test_fit', 'FAIL: test_fit',
                         'make no code change', 'toomanyrequests', 'no space left on device',
                         "can't reach ci.kaggle.net"]:
            self.assertIn(expected, prompt)

    def test_prompt_caps_inline_logs(self):
        big = '\n'.join('x' * 200 for _ in range(5000))
        failures = [failure(f'Step {i}', big) for i in range(5)]
        prompt = k.build_prompt(failures, BUILD)
        self.assertLess(len(prompt), k.INLINE_TAIL_CHARS_TOTAL + 10000)

    def test_prompt_uses_longer_fence_when_log_has_backticks(self):
        prompt = k.build_prompt([failure(log='before\n```\nafter\n')], BUILD)
        self.assertIn('````text\nbefore\n```\nafter\n````', prompt)

    def test_gchat_space_override(self):
        req = k.build_request([failure()], BUILD, gchat_space_id='AAQAxl2S9ok')
        self.assertEqual(req['notification'], {'gChat': {'spaceId': 'AAQAxl2S9ok'}})


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.tmp.name
        self.log_path = os.path.join(d, 'console.log')
        with open(self.log_path, 'w') as f:
            f.write(UNITTEST_LOG)
        self.manifest = os.path.join(d, 'manifest.tsv')
        with open(self.manifest, 'w') as f:
            f.write(f'Test CPU Image\tTest/Diff CPU Image\t{self.log_path}\n')
        self.history = os.path.join(d, 'history.tsv')
        open(self.history, 'w').close()
        self.output = os.path.join(d, 'task.txt')

    def args(self, dry_run=False):
        return SimpleNamespace(manifest=self.manifest, history=self.history, output=self.output,
                               dry_run=dry_run)

    def run_helper(self, api, dry_run=False):
        with mock.patch.object(k, 'caller_identity', return_value='jenkins@example'), \
             mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            rc = k.run(self.args(dry_run), BUILD, api=api, now=NOW)
        return rc, out.getvalue()

    def test_creates_task_and_writes_output(self):
        api = FakeApi()
        rc, out = self.run_helper(api)
        self.assertEqual(rc, 0)
        self.assertEqual(len(api.created), 1)
        with open(self.output) as f:
            self.assertEqual(f.read(), 'task_id=task-123\n'
                             'task_url=https://agents.dev.kaggle.net/tasks/task-123\n'
                             'failure_key=Test CPU Image\n'
                             f'created_at={NOW}\n')
        self.assertIn('created coding task task-123', out)

    def test_history_dedup_skips(self):
        with open(self.history, 'w') as f:
            f.write(f'old-task\tTest CPU Image|Diff CPU Image\t{NOW - 3 * 24 * HOUR}\n')
        api = FakeApi({'old-task': 'RunningAgent'})
        rc, out = self.run_helper(api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.created, [])
        self.assertFalse(os.path.exists(self.output))
        self.assertIn('still open', out)

    def test_dry_run_makes_no_calls(self):
        api = mock.Mock()
        rc, out = self.run_helper(api, dry_run=True)
        self.assertEqual(rc, 0)
        api.create_task.assert_not_called()
        api.task_status.assert_not_called()
        self.assertFalse(os.path.exists(self.output))
        self.assertIn('would create a task', out)
        self.assertIn('jenkins@example', out)

    def test_iap_denial_is_explained_and_swallowed(self):
        err = urllib.error.HTTPError('https://agents.example/api/tasks', 403, 'Forbidden', {},
                                     io.BytesIO(b'Kaggle: Access denied. For user jenkins@example.'))
        rc, out = self.run_helper(FakeApi(create_error=err))
        self.assertEqual(rc, 0)
        self.assertIn('jenkins@example is probably not allowed through IAP', out)
        self.assertIn('Access denied', out)

    def test_unexpected_errors_never_fail(self):
        with mock.patch.object(k, 'run', side_effect=RuntimeError('boom')), \
             mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(k.main(['--manifest', self.manifest]), 0)
        self.assertIn('unexpected error', out.getvalue())

    def test_missing_manifest_skips(self):
        self.manifest = os.path.join(self.tmp.name, 'missing.tsv')
        api = FakeApi()
        rc, out = self.run_helper(api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.created, [])
        self.assertIn('no tracked step', out)

    def test_token_mint_failure_is_swallowed(self):
        with mock.patch.object(k, 'caller_identity', return_value='jenkins@example'), \
             mock.patch.object(k, 'mint_token', side_effect=RuntimeError('no creds')), \
             mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            rc = k.run(self.args(), BUILD, now=NOW)
        self.assertEqual(rc, 0)
        self.assertIn('could not mint an IAP token as jenkins@example', out.getvalue())


class ApiTest(unittest.TestCase):
    def test_sends_bearer_token_and_json(self):
        seen = {}

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout):
            seen['url'] = req.full_url
            seen['auth'] = req.get_header('Authorization')
            seen['body'] = json.loads(req.data)
            seen['method'] = req.get_method()
            return Resp(b'{"taskId": "t1"}')

        with mock.patch('urllib.request.urlopen', fake_urlopen):
            result = k.Api('tok', 'https://agents.example').create_task({'prompt': 'p'})
        self.assertEqual(result, {'taskId': 't1'})
        self.assertEqual(seen, {'url': 'https://agents.example/api/tasks',
                                'auth': 'Bearer tok', 'body': {'prompt': 'p'},
                                'method': 'POST'})

    def test_task_status_404_means_gone(self):
        err = urllib.error.HTTPError('u', 404, 'Not Found', {}, io.BytesIO(b''))
        with mock.patch('urllib.request.urlopen', side_effect=err):
            self.assertIsNone(k.Api('tok').task_status('t1'))


if __name__ == '__main__':
    unittest.main()
