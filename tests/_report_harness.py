"""The report driver run as a step: a repository, its artifacts, a GitHub double and an
event payload."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _action_harness import ROOT, run_action
from _github_double import GitHub, answer
from test_collect import artifact
from test_ratchet import comment
from test_split import git, make_repo

MAIN = ROOT / 'report' / 'main.py'
THRESHOLDS = '.github/ci-thresholds.json'
HEAD, OTHER = 'a' * 40, 'b' * 40
EARLIER, LATER = '2026-11-24T22:14:28Z', '2026-11-24T22:25:47Z'
LISTED = '/repos/o/r/actions/runs/77/artifacts?per_page=100'
OPEN = ('GET', '/repos/o/r/pulls?head=fork:main&state=open&per_page=100')


def holding(*numbers, repo='o/r'):
    """A workflow_run payload's pull requests."""
    return [{'number': number, 'base': {'repo': {'url': f'https://api.github.com/repos/{repo}'}}}
            for number in numbers]


RUN = {'event': 'pull_request', 'head_sha': HEAD, 'pull_requests': holding(7)}
FORK = {**RUN, 'pull_requests': [], 'head_branch': 'main',
        'head_repository': {'full_name': 'fork/r', 'owner': {'login': 'fork'}}}
BOT = {'login': 'github-actions[bot]'}
EVENT = {'pull_request': {'number': 7, 'head': {'sha': HEAD}}}
TABLE = ('| Language | File | Added | Covered | Missed | Missed lines |\n'
         '|---|---|---|---|---|---|\n')
# Added lines 2, 3 and 13; a removed line and a no-newline marker advance nothing.
PATCH_A = ('@@ -1,3 +1,5 @@\n line1\n+added2\n+added3\n line4\n-removed\n'
           '@@ -10,2 +12,3 @@\n ctx12\n+added13')
PATCH_B = '@@ -1 +1,2 @@\n-old\n\\ No newline at end of file\n+one\n+two'
FILES = [{'filename': 'src/a.py', 'status': 'modified', 'patch': PATCH_A},
         {'filename': 'src/b.py', 'status': 'modified', 'patch': PATCH_B}]
COVERAGE = {'python': {'src/a.py': {1: 1, 2: 1, 3: 0, 4: 1, 12: 1, 13: 0}, 'src/b.py': {2: 3}}}

JUNIT = '<testcase time="1.25"/><testcase><skipped/></testcase>'


def thresholds(floor):
    return json.dumps({'schema_version': 1, 'coverage': {
        'python': {'floor': floor, 'measured': floor, 'cell': 'c'}}}).encode()


def rev(repo):
    return git(repo, 'rev-parse', 'HEAD').stdout.decode().strip()


def commit(repo, data):
    (repo / THRESHOLDS).write_bytes(data)
    git(repo, 'commit', '-q', '--allow-empty', '-am', 'thresholds')
    return rev(repo)


class ReportCase(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.scratch / 'repo').mkdir()
        self.repo = make_repo(self.scratch / 'repo', {THRESHOLDS: thresholds(70.0)})
        self.base = rev(self.repo)
        self.artifacts = self.scratch / 'artifacts'
        artifact(self.artifacts, 'test-ratchet-c-all', coverage=COVERAGE, junit=JUNIT)
        self.api = GitHub(self, {OPEN: answer([])})
        self.comments = []

    def pull(self, number=7, head=HEAD, base=None):
        return {('GET', f'/repos/o/r/pulls/{number}'): answer(
            {'head': {'sha': head}, 'base': {'sha': base or self.base}})}

    def thread(self, number=7, refuse=None, base=None, head=HEAD):
        """Pull request, files and comments, two pages each; a comment created, then edited."""
        files = f'/repos/o/r/pulls/{number}/files?per_page=100'
        listing = f'/repos/o/r/issues/{number}/comments?per_page=100'
        others = [{'id': 1, 'user': {'login': 'someone'}, 'body': comment.MARKER + ' copied'},
                  {'id': 2, 'user': BOT, 'body': 'another bot comment'}]

        def post(body):
            self.comments.append({'id': 901, 'user': BOT, 'body': body['body']})
            return 201, self.comments[-1], {}

        def patch(body):
            self.comments[0]['body'] = body['body']
            return 200, self.comments[0], {}

        routes = {
            ('GET', files): answer(FILES[:1], link=f'{self.api.url}{files}&page=2'),
            ('GET', f'{files}&page=2'): answer(
                FILES[1:] + [{'filename': 'big.json', 'additions': 2}]),
            ('GET', listing): answer(others, link=f'{self.api.url}{listing}&page=2'),
            ('GET', f'{listing}&page=2'): lambda _body: (200, self.comments, {}),
            ('POST', f'/repos/o/r/issues/{number}/comments'): post,
            ('PATCH', '/repos/o/r/issues/comments/901'): patch}
        if refuse:
            route, status = refuse
            routes[route] = answer({'message': 'Resource not accessible by integration'}, status)
        self.api.routes.update({**self.pull(number, head, base), **routes})

    def runner(self, name, event):
        """The runner's variables for an event, its payload and an empty job summary written."""
        path, summary = self.scratch / 'event.json', self.scratch / 'summary.md'
        path.unlink(missing_ok=True)
        if event is not None:
            path.write_text(json.dumps(event), encoding='utf-8')
        summary.write_text('', encoding='utf-8')
        return summary, {'no_proxy': '*', 'GITHUB_STEP_SUMMARY': str(summary),
                         'GITHUB_EVENT_NAME': name, 'GITHUB_EVENT_PATH': str(path),
                         'GITHUB_REPOSITORY': 'o/r', 'GITHUB_API_URL': self.api.url}

    def report(self, name, event, environ=None, **inputs):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(('TEST_RATCHET_', 'GITHUB_'))}
        summary, variables = self.runner(name, event)
        env.update(variables, GITHUB_SERVER_URL='https://github.example', GITHUB_RUN_ID='77',
                   TEST_RATCHET_ARTIFACTS=str(self.artifacts), TEST_RATCHET_GITHUB_TOKEN='tok',
                   TEST_RATCHET_PAUSES='')  # one try each: a test opts into retries
        env.update({f'TEST_RATCHET_{key.upper()}': value for key, value in inputs.items()},
                   **(environ or {}))
        result = subprocess.run([sys.executable, '-I', str(MAIN)], cwd=self.repo, env=env,
                                capture_output=True, text=True, check=False)
        return result, summary.read_text(encoding='utf-8')

    def upload(self, number, name, data, created=EARLIER):
        """An artifact's entry in the run's listing, its zip behind a redirect as GitHub's is."""
        if isinstance(data, Path):
            data = Path(shutil.make_archive(f'{self.scratch}/upload', 'zip', data)).read_bytes()
        zips, blob = f'/repos/o/r/actions/artifacts/{number}/zip', f'/blob/{number}'
        self.api.routes.update({
            ('GET', zips): lambda _body: (302, b'', {'Location': self.api.url + blob}),
            ('GET', blob): lambda _body: (200, data, {})})
        return {'id': number, 'name': name, 'created_at': created,
                'digest': f'sha256:{hashlib.sha256(data).hexdigest()}'}

    def listing(self):
        return answer({'artifacts': [
            self.upload(1, 'test-ratchet-c-all', self.artifacts / 'test-ratchet-c-all')]})

    def action(self, inputs, name='', event=None, environ=None, listing=None):
        """The action's result, its summary and per sleep, not slept, its seconds and the mode
        and entries of the artifacts directory."""
        self.api.routes[('GET', LISTED)] = listing or self.listing()
        summary, variables = self.runner(name, event)
        slept = self.scratch / 'slept'
        slept.write_text('', encoding='utf-8')
        sleep = self.scratch / 'bin' / 'sleep'
        sleep.parent.mkdir(exist_ok=True)
        sleep.write_text('#!/bin/sh\nset -- "$1" "$TEST_RATCHET_ARTIFACTS"\necho "$1"'
                         f' $(ls -ld "$2" | cut -c1-10) $(ls -A "$2") >> "{slept}"\n')
        sleep.chmod(0o755)
        with mock.patch.dict(os.environ, PATH=f'{sleep.parent}:{os.environ["PATH"]}'):
            result = run_action(
                'report', {'github-token': 'tok', 'base-ref': self.base, 'run-id': '77', **inputs},
                self.repo, 'python3', tools=('mktemp', 'bash', 'sleep', 'rm', 'mkdir', 'ls', 'cut'),
                runner_env={**variables, 'TEST_RATCHET_PAUSES': '', **(environ or {})})
        return result, summary.read_text(encoding='utf-8'), slept.read_text().splitlines()

    def body(self, base, floor='70.0', verdict='pass', shown='71.4'):
        return (f'{comment.MARKER}\n### test-ratchet coverage, cell `c`\n\nCommit {HEAD}.\n\n'
                '| Language | Lines covered | Coverage | Floor | Result | Added | Covered |'
                ' Missed |\n|---|---|---|---|---|---|---|---|\n'
                f'| python | 5 / 7 | {shown}% | {floor} | {verdict} | 4 | 2 | 2 |\n\n'
                f'Floors from the thresholds file {THRESHOLDS} at base-ref {base}.\n\n'
                '| Cell | Passed | Failed | Skipped | Test time | Shards counted |\n'
                '|---|---|---|---|---|---|\n| `c` | 1 | 0 | 1 | 1.2 s | 1 of 1 |\n\n'
                'Uncovered added lines: python 2 of 4, in 1 of 2 files\n\n'
                f'{TABLE}| python | `src/a.py` | 3 | 1 | 2 | 3, 13 |\n'
                '| python | 1 other file, fully covered | 1 | 1 | 0 | |\n\n'
                'Not measured, GitHub sent no patch: `big.json`\n')
