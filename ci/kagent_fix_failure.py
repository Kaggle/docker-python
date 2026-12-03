#!/usr/bin/env python3
"""Ask a KAgent coding agent to fix a failed docker-python build on `main`.

Called from the Jenkinsfile's `post { failure }` block. It reads the log tails of the steps that
failed, decides whether a new coding task is warranted (dedup + daily cap), and creates one
through the AgenticWorkflowService REST API (POST /api/tasks on agents.dev.kaggle.net, behind
IAP). The agent gets the build details and log tails in its prompt, because it can't reach
ci.kaggle.net.

This script is best-effort: it always exits 0, so it can never change the build result. Only
the standard library is used, since it runs on the bare Jenkins agent.

Inputs:
  --manifest  TSV, one failed step per line: <step name> TAB <stage name> TAB <log path>
  --history   TSV of tasks earlier builds created: <task id> TAB <failure key> TAB <epoch secs>
  --output    Where to write `key=value` lines about the created task, for the Jenkinsfile to
              record so later builds can dedupe against it.
  --dry-run   Build the request and print a summary, but don't mint a token or call the API.

Optional environment variables:
  KAGENT_IMPERSONATE_SA  Mint the token as this service account (via gcloud) instead of the agent
                         VM's own service account (via the GCE metadata server).
  KAGENT_GCHAT_SPACE_ID  Post task updates to this Google Chat space instead of DMing TASK_OWNER.
"""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = 'https://agents.dev.kaggle.net'
# The IAP OAuth client for agents.dev.kaggle.net (same one ask-marvin.sh in kaggleazure uses).
IAP_CLIENT_ID = '464139560241-i0jmm46o0nnkg07ho285ns0eoru31ec4.apps.googleusercontent.com'
REPOSITORY = 'Kaggle/docker-python'
REVIEWER = 'calderjo'  # GitHub login of a dockerops reviewer
TASK_OWNER = 'chavezcalderon'  # LDAP the task is filed under
MAX_TASKS_PER_DAY = 2
COOLDOWN_HOURS = 24  # No new task for a step that got one this recently.

SOURCE = 'docker-python-jenkins'
KEY_SEPARATOR = '|'
# AgenticWorkflowService AgentTaskStatus values after which nobody is working on the task.
TERMINAL_STATUSES = {'Completed', 'Failed', 'Cancelled'}

INLINE_TAIL_LINES = 150
INLINE_TAIL_CHARS_PER_STEP = 15000
INLINE_TAIL_CHARS_TOTAL = 40000

HTTP_TIMEOUT_SECS = 30
METADATA_URL = 'http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default'

ANSI_ESCAPE = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]')
# unittest (./test runs `python -m unittest -v`): "FAIL: test_x (test_mod.TestCls.test_x)"
UNITTEST_FAILURE = re.compile(r'^(?:FAIL|ERROR): (\S+) \(([^)]+)\)')
# pytest -rf summary (kaggle-environments): "FAILED tests/test_x.py::test_y - AssertionError"
PYTEST_FAILURE = re.compile(r'^(?:FAILED|ERROR) (\S+::\S+)')
def log(msg):
    print(f'[kagent] {msg}', flush=True)


# ---------------------------------------------------------------------------------------------
# Inputs


def read_tsv(path):
    if not path or not os.path.exists(path):
        return []
    with open(path, encoding='utf-8', errors='replace') as f:
        return [line.rstrip('\n').split('\t') for line in f if line.strip()]


def read_failures(manifest_path):
    """Returns [{name, stage, log}] for the failed steps (the Jenkinsfile keeps one per step)."""
    return [{'name': row[0], 'stage': row[1], 'log': read_log(row[2])}
            for row in read_tsv(manifest_path) if len(row) >= 3 and row[0]]


def read_history(history_path):
    """Returns [{task_id, steps, created_at}] for tasks earlier builds created."""
    history = []
    for row in read_tsv(history_path):
        if len(row) < 3 or not row[0]:
            continue
        try:
            created_at = int(row[2])
        except ValueError:
            continue
        steps = {s for s in row[1].split(KEY_SEPARATOR) if s}
        history.append({'task_id': row[0], 'steps': steps, 'created_at': created_at})
    return history


def read_log(path):
    """The Jenkinsfile already cut the log down to its last 1 MB."""
    try:
        with open(path, encoding='utf-8', errors='replace', newline='') as f:
            return clean_log(f.read())
    except OSError:
        return ''


def clean_log(text):
    # `docker run -t` emits CRLF line endings; strip them and color codes.
    return ANSI_ESCAPE.sub('', text).replace('\r\n', '\n').replace('\r', '\n')


# ---------------------------------------------------------------------------------------------
# Log analysis


def failing_tests(text):
    found = []
    for line in text.splitlines():
        line = line.strip()
        m = UNITTEST_FAILURE.match(line)
        if m:
            method, where = m.group(1), m.group(2)
            # Python 3.11+ prints the full test id in the parentheses; older versions the class.
            found.append(where if where.endswith('.' + method) else f'{where}.{method}')
            continue
        m = PYTEST_FAILURE.match(line)
        if m:
            found.append(m.group(1))
    return list(dict.fromkeys(found))


def tail(text, max_lines, max_chars):
    lines = text.rstrip('\n').splitlines()[-max_lines:]
    out = '\n'.join(lines)
    if len(out) > max_chars:
        out = out[-max_chars:]
        out = out[out.find('\n') + 1:] if '\n' in out else out
    return out


def failure_key(failures):
    return KEY_SEPARATOR.join(sorted(f['name'] for f in failures))


# ---------------------------------------------------------------------------------------------
# Dedup / rate limit


def plan(failures, history, now, max_per_day, cooldown_hours, get_status):
    """Returns (should_create, reason). `get_status(task_id)` returns a status string, None if
    the task no longer exists, or raises if it can't tell."""
    recent = [h for h in history if now - h['created_at'] < 24 * 3600]
    if len(recent) >= max_per_day:
        ids = ', '.join(h['task_id'] for h in recent)
        return False, f'daily cap reached ({len(recent)}/{max_per_day} tasks in 24h: {ids})'

    steps = {f['name'] for f in failures}
    for h in sorted(history, key=lambda h: -h['created_at']):
        overlap = steps & h['steps']
        if not overlap:
            continue
        overlap_desc = ', '.join(sorted(overlap))
        if now - h['created_at'] < cooldown_hours * 3600:
            return False, (f'task {h["task_id"]} was created for {overlap_desc} less than '
                           f'{cooldown_hours}h ago')
        try:
            status = get_status(h['task_id'])
        except Exception as e:  # noqa: BLE001 - unknown state: don't risk a duplicate
            return False, f'could not check task {h["task_id"]} for {overlap_desc}: {e}'
        if status is not None and status not in TERMINAL_STATUSES:
            return False, f'task {h["task_id"]} for {overlap_desc} is still open ({status})'
    return True, 'no open task for these steps'


# ---------------------------------------------------------------------------------------------
# Request


def build_prompt(failures, build):
    tests = [t for f in failures for t in failing_tests(f['log'])]
    steps = ', '.join(f'"{f["name"]}" (stage "{f["stage"]}")' for f in failures)

    lines = [
        'The Kaggle/docker-python Jenkins pipeline failed on `main`. Find out why and, if the '
        'cause is in this repository (code, pinned packages, tests), open a PR that fixes it. '
        'A dockerops engineer will review the PR; nothing merges automatically.',
        '',
        '## The failed build',
        '',
        f'- Build: {build["url"]} ({build["job"]} #{build["number"]})',
        f'- Commit: {build["commit"]} "{build["subject"]}" by {build["author"]}',
        f'- Failed step(s): {steps}',
    ]
    if tests:
        lines.append('- Failing tests found in the log: ' + ', '.join(tests[:30]))
    lines += [
        '',
        'You can\'t reach ci.kaggle.net. The end of each failed step\'s console output is below, '
        'and the last ~1 MB of each is attached as `<step>.log`. Test steps run inside `retry(2)`, '
        'so a test failure here failed twice in a row.',
    ]

    budget = INLINE_TAIL_CHARS_TOTAL
    for f in failures:
        per_step = min(INLINE_TAIL_CHARS_PER_STEP, budget)
        # tail() can't take 0: text[-0:] is the whole text.
        excerpt = tail(f['log'], INLINE_TAIL_LINES, per_step) if per_step > 0 else ''
        budget -= len(excerpt)
        lines += ['', f'### Console tail: {f["name"]}', '']
        if excerpt:
            fence = '````' if '```' in excerpt else '```'
            lines += [fence + 'text', excerpt, fence]
        else:
            lines.append('(no output captured; see the attachment if there is one)')

    lines += [
        '',
        '## Infrastructure failures: make no code change',
        '',
        'First decide whether this is an infrastructure failure or a failure caused by the code or '
        'tests. Infrastructure failures include Docker registry pull errors and rate limits '
        '(`toomanyrequests`), a full disk (`no space left on device`), network or DNS errors while '
        'fetching packages, images or git repos, the Jenkins agent going offline or losing its '
        'workspace, a CI host without a working GPU, and cloud quota errors. For those, leave the '
        'working tree unchanged so no PR is opened, and end with a short explanation of the '
        'evidence. Don\'t add retries, sleeps or skips to paper over them.',
        '',
        '## Code and test failures',
        '',
        'Fix the root cause, as recent fixes did: pinning or bumping a package in '
        '`kaggle_requirements.txt`/`Dockerfile.tmpl` after a base-image or upstream release '
        'broke it, or updating a test in `tests/` for a changed API. If you skip or relax a '
        'test, say why in the PR description. If the failure looks flaky rather than broken, '
        'say so and explain the evidence instead of guessing at a fix.',
        '',
        'You may not be able to build the full image in your sandbox (it takes hours and needs '
        'a GPU for the GPU variant). Explain in the PR how you validated the change and what CI '
        'needs to confirm.',
    ]
    return '\n'.join(lines)


def build_request(failures, build, gchat_space_id=''):
    key = failure_key(failures)
    step_names = ', '.join(f['name'] for f in failures)
    attachments = []
    for f in failures:
        if not f['log']:
            continue
        attachments.append({
            'name': re.sub(r'[^A-Za-z0-9._-]+', '-', f['name']).strip('-') + '.log',
            'mediaType': 'text/plain',
            'data': base64.b64encode(f['log'].encode('utf-8')).decode('ascii'),
        })

    gchat = ({'spaceId': gchat_space_id} if gchat_space_id
             else {'directMessage': f'{TASK_OWNER}@google.com'})

    request = {
        'prompt': build_prompt(failures, build),
        'prPromptContext': (f'Automated fix attempt for a failed docker-python `main` build: '
                            f'{build["url"]} (failed: {step_names}; commit '
                            f'{build["commit"][:12]}).'),
        'userName': TASK_OWNER,
        'repository': REPOSITORY,
        'branch': 'main',
        'createPullRequest': True,
        'pullRequestReviewer': REVIEWER,
        'provisionDatabase': False,
        'provisionElasticsearch': False,
        'metadata': {
            'source': SOURCE,
            'failureKey': key,
            'buildUrl': build['url'],
            'commit': build['commit'],
        },
        'notification': {'gChat': gchat},
    }
    if attachments:
        request['attachments'] = attachments
    return request


# ---------------------------------------------------------------------------------------------
# API


class Api:
    def __init__(self, token, base_url=BASE_URL):
        self.base_url = base_url
        self.token = token

    def call(self, method, path, body=None):
        data = json.dumps(body).encode('utf-8') if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header('Authorization', f'Bearer {self.token}')
        if data is not None:
            req.add_header('Content-Type', 'application/json')
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECS) as resp:
            return json.loads(resp.read().decode('utf-8') or 'null')

    def task_status(self, task_id):
        try:
            task = self.call('GET', '/api/tasks/' + urllib.parse.quote(task_id, safe=''))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise
        return (task or {}).get('status')

    def create_task(self, request):
        return self.call('POST', '/api/tasks', request)


def metadata_get(path):
    req = urllib.request.Request(METADATA_URL + path, headers={'Metadata-Flavor': 'Google'})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read().decode('utf-8').strip()


def caller_identity(impersonate_sa):
    if impersonate_sa:
        return impersonate_sa
    try:
        return metadata_get('/email')
    except Exception:  # noqa: BLE001
        try:
            return subprocess.run(['gcloud', 'config', 'get-value', 'account'], check=True,
                                  capture_output=True, text=True, timeout=30).stdout.strip()
        except Exception:  # noqa: BLE001
            return 'unknown'


def mint_token(audience, impersonate_sa):
    """An OIDC ID token IAP accepts for `audience`, as the agent VM's service account or as
    `impersonate_sa`."""
    if not impersonate_sa:
        try:
            return metadata_get('/identity?' + urllib.parse.urlencode(
                {'audience': audience, 'format': 'full'}))
        except Exception as e:  # noqa: BLE001 - not on GCE; fall back to gcloud's own account
            log(f'metadata server identity token unavailable ({e}); trying gcloud')
    cmd = ['gcloud', 'auth', 'print-identity-token', f'--audiences={audience}']
    if impersonate_sa:
        cmd += [f'--impersonate-service-account={impersonate_sa}', '--include-email']
    return subprocess.run(cmd, check=True, capture_output=True, text=True,
                          timeout=60).stdout.strip()


# ---------------------------------------------------------------------------------------------
# Main


def load_build():
    return {
        'url': os.environ.get('BUILD_URL', ''),
        'job': os.environ.get('JOB_NAME', ''),
        'number': os.environ.get('BUILD_NUMBER', ''),
        'commit': os.environ.get('GIT_COMMIT', ''),
        'subject': os.environ.get('GIT_COMMIT_SUBJECT', ''),
        'author': os.environ.get('GIT_COMMIT_AUTHOR', ''),
    }


def describe_http_error(e, identity):
    body = ''
    try:
        body = e.read().decode('utf-8', errors='replace')[:500]
    except Exception:  # noqa: BLE001
        pass
    if e.code in (401, 403):
        return (f'HTTP {e.code}: {identity} is probably not allowed through IAP for '
                f'agents.dev.kaggle.net (needs roles/iap.httpsResourceAccessor on the '
                f'agentic-workflow-service backend; see configs/cicd/networking/iap.tf in '
                f'kaggleazure). Response: {body}')
    return f'HTTP {e.code}: {body}'


def run(args, build, api=None, now=None):
    now = int(now if now is not None else time.time())
    impersonate_sa = os.environ.get('KAGENT_IMPERSONATE_SA', '')
    failures = read_failures(args.manifest)
    if not failures:
        log('skipping: no tracked step recorded a failure (e.g. checkout, agent provisioning or '
            'the post block failed), so there is no log to hand to an agent')
        return 0
    history = read_history(args.history)
    log(f'failed steps: {", ".join(f["name"] for f in failures)}; '
        f'{len(history)} earlier task(s) in history')

    if args.dry_run:
        should, reason = plan(failures, history, now, MAX_TASKS_PER_DAY, COOLDOWN_HOURS,
                              get_status=lambda _id: 'Unknown')
        log(f'dry run (not on main): would {"create" if should else "skip"} a task: {reason}')
        log(f'dry run: the API call would authenticate to IAP as {caller_identity(impersonate_sa)}')
        if should:
            log(f'dry run: prompt is {len(build_prompt(failures, build))} chars; failure key '
                f'"{failure_key(failures)}"')
        return 0

    if api is None:
        try:
            api = Api(mint_token(IAP_CLIENT_ID, impersonate_sa))
        except Exception as e:  # noqa: BLE001
            err = getattr(e, 'stderr', '') or e
            log(f'could not mint an IAP token as {caller_identity(impersonate_sa)}: {err}')
            return 0

    try:
        should, reason = plan(failures, history, now, MAX_TASKS_PER_DAY, COOLDOWN_HOURS,
                              api.task_status)
        if not should:
            log(f'skipping: {reason}')
            return 0
        request = build_request(failures, build, os.environ.get('KAGENT_GCHAT_SPACE_ID', ''))
        task = api.create_task(request) or {}
    except urllib.error.HTTPError as e:
        log('API call failed: ' + describe_http_error(e, caller_identity(impersonate_sa)))
        return 0

    task_id = task.get('taskId')
    if not task_id:
        log(f'API returned no task id: {json.dumps(task)[:500]}')
        return 0
    task_url = f'{api.base_url}/tasks/{task_id}'
    log(f'created coding task {task_id}: {task_url}')
    if args.output:
        with open(args.output, 'w', encoding='utf-8') as f:
            f.write(f'task_id={task_id}\n')
            f.write(f'task_url={task_url}\n')
            f.write(f'failure_key={request["metadata"]["failureKey"]}\n')
            f.write(f'created_at={now}\n')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--history')
    parser.add_argument('--output')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    try:
        return run(args, load_build())
    except Exception as e:  # noqa: BLE001 - never fail the build
        log(f'unexpected error (ignored): {e!r}')
        return 0


if __name__ == '__main__':
    sys.exit(main())
