import json
import os
import pathlib
import subprocess
import tempfile
import unittest
RUNNER = pathlib.Path(__file__).resolve().parents[1] / 'scripts/matt/code_review.py'
FAKE = r'''#!/usr/bin/env python3
import os, sys, json, pathlib, re
args = sys.argv[1:]
log = pathlib.Path(os.environ['CALLS'])
calls = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
with log.open('a') as f:
    f.write(json.dumps(args) + '\n')
if args[1] == 'export':
    effort = {'matt-review-medium': 'medium', 'matt-review': 'high'}[args[2].removesuffix('-nospec')]
    ids = ['review', 'review_2', 'review_3'] + ([] if args[2].endswith('-nospec') else ['judge'])
    print(json.dumps({'graph': {'nodes': [{'id': n, 'providerId': 'claude-code', 'model': 'claude-opus-5-6', 'reasoningLevel': effort} for n in ids]}}))
    sys.exit()
if args[1] == 'run':
    count = sum((x[1] == 'run' for x in calls))
    mode = os.environ.get('MODE', 'ok')
    if mode == 'capacity' or (mode == 'once' and count == 0):
        print('Graph Studio allows at most 5 active runs. Stop a run or wait for it to finish, then retry.', file=sys.stderr)
        sys.exit(1)
    if mode == 'other':
        print('Graph is not runnable: x', file=sys.stderr)
        sys.exit(1)
    if mode == 'mixed':
        print('Run started: run_0123abcd-456')
        print('failure', file=sys.stderr)
        sys.exit(1)
    if mode == 'wrongexit':
        print('Graph Studio allows at most 5 active runs. Stop a run or wait for it to finish, then retry.')
        sys.exit()
    for axis, path in re.findall('- (\\w+) answers: `([^`]+)`', args[3]):
        pathlib.Path(path).write_text(json.dumps({'axis': axis, 'summary': 'OK', 'findings': [], 'coverage': {}}))
    print('Run started: run_0123abcd-456')
    sys.exit()
print('run_0123abcd-456 done')
'''


class CLI(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.storage = self.root / 'storage'
        self.storage.mkdir()
        self.repo = self.root / 'repo'
        self.repo.mkdir()

        def git(*a):
            subprocess.run(['git', '-C', str(self.repo), *a], check=True, capture_output=True)
        git('init', '-q')
        git('config', 'user.name', 'Test')
        git('config', 'user.email', 'test@example.invalid')
        (self.repo / 'a').write_text('a')
        git('add', '.')
        git('commit', '-qm', 'base')
        git('branch', 'base')
        (self.repo / 'a').write_text('b')
        git('commit', '-qam', 'change')
        self.request = {'cwd': str(self.repo), 'base_ref': 'base', 'spec': None, 'standards': [], 'task': 'tail preserved'}
        self.req = self.storage / 'req.json'
        self.req.write_text(json.dumps(self.request))
        self.out = self.storage / 'r1'
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        f = self.bin / 'bb'
        f.write_text(FAKE)
        f.chmod(0o755)
        self.log = self.root / 'calls'
        self.env = {**os.environ, 'BB_THREAD_STORAGE': str(self.storage), 'PATH': str(self.bin) + ':' + os.environ['PATH'], 'CALLS': str(self.log)}

    def run_cli(self, *extra):
        return subprocess.run(['python3', str(RUNNER), '--request-file', str(self.req), '--output-dir', str(self.out), *extra], env=self.env, cwd='/', capture_output=True, text=True, timeout=12)

    def calls(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_temp_rejected_before_tools(self):
        self.req = self.root / 'request.json'
        self.req.write_text(json.dumps(self.request))
        p = self.run_cli()
        self.assertEqual(p.returncode, 1)
        self.assertIn('is in an ephemeral temp directory', p.stderr)
        self.assertEqual(self.calls(), [])

    def test_durable_restart(self):
        p = self.run_cli()
        self.assertEqual(p.returncode, 0, p.stderr)
        saved = self.out / 'request.json'
        self.assertTrue(saved.exists(), 'durable request copy missing')
        self.assertEqual(json.loads(saved.read_text()), self.request)
        task = next((x[3] for x in self.calls() if x[1] == 'run'))
        self.assertIn(str(self.out.resolve() / 'graph-io'), task)
        self.req.unlink()
        self.req = saved
        self.out = self.storage / 'r2'
        p = self.run_cli()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads((self.out / 'request.json').read_text()), self.request)

    def test_request_already_in_output_directory(self):
        self.out.mkdir()
        self.req = self.out / 'request.json'
        original = json.dumps(self.request, indent=4) + '\n'
        self.req.write_text(original)
        p = self.run_cli()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.req.read_text(), original)
        self.assertTrue((self.out / 'review.json').exists())
        self.assertEqual(len([x for x in self.calls() if x[1] == 'run']), 1)

    def test_temp_outside_bb_allowed(self):
        self.env.pop('BB_THREAD_STORAGE')
        self.assertEqual(self.run_cli().returncode, 0)

    def test_capacity_then_launch_once(self):
        self.env['MODE'] = 'once'
        p = self.run_cli('--capacity-wait-seconds', '2')
        self.assertEqual(p.returncode, 0, p.stderr)
        calls = [x for x in self.calls() if x[1] == 'run']
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertIn('retrying', p.stderr)

    def test_capacity_timeout(self):
        self.env['MODE'] = 'capacity'
        p = self.run_cli('--capacity-wait-seconds', '1')
        self.assertEqual(p.returncode, 1)
        self.assertIn('stayed at capacity', (self.out / 'review.json').read_text())
        self.assertFalse(any((x[1] == 'status' for x in self.calls())))

    def test_no_retry_uncertain(self):
        for mode in ['other', 'mixed', 'wrongexit']:
            self.env['MODE'] = mode
            self.out = self.storage / mode
            self.log.unlink(missing_ok=True)
            p = self.run_cli('--capacity-wait-seconds', '2')
            self.assertEqual(p.returncode, 1)
            self.assertEqual(len([x for x in self.calls() if x[1] == 'run']), 1)

if __name__ == '__main__':
    unittest.main()
