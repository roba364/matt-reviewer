import copy
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


RUNNER = Path(__file__).resolve().parents[1] / 'scripts' / 'matt' / 'code_review.py'


def git(cwd, *args):
    return subprocess.run(
        ['git', '-C', str(cwd), *args], check=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, 'GIT_CONFIG_NOSYSTEM': '1'},
    ).stdout


class CodeReviewContract(unittest.TestCase):
    def setUp(self):
        self.assertTrue(RUNNER.is_file(), f'Missing review runner: {RUNNER}')
        spec = importlib.util.spec_from_file_location('code_review_contract_runner', RUNNER)
        self.assertIsNotNone(spec, 'Review runner cannot be imported')
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        for name in ('prepare_review', 'verify_identity'):
            self.assertTrue(callable(getattr(self.module, name, None)), f'Missing runner function: {name}')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.name', 'Contract Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        self.file = self.repo / 'tracked.txt'
        self.file.write_text('base\n')
        git(self.repo, 'add', 'tracked.txt')
        git(self.repo, 'commit', '-qm', 'base commit')
        self.base = git(self.repo, 'rev-parse', 'HEAD').strip()
        git(self.repo, 'branch', 'review-base')
        self.file.write_text('base\nfirst change\n')
        git(self.repo, 'commit', '-qam', 'first change')
        self.file.write_text('base\nfirst change\nsecond change\n')
        git(self.repo, 'commit', '-qam', 'second change')
        self.head = git(self.repo, 'rev-parse', 'HEAD').strip()
        self.request = {'cwd': str(self.repo), 'base_ref': 'review-base', 'spec': None, 'standards': []}

    def prepare(self, **changes):
        return self.module.prepare_review({**self.request, **changes})

    def test_c1_clean_snapshot_full_diff_commits_and_reviewer(self):
        before_status = git(self.repo, 'status', '--porcelain=v1')
        before_index = git(self.repo, 'ls-files', '--stage')
        before_file = self.file.read_bytes()
        prepared = self.prepare()
        self.assertEqual(prepared['identity'], {'base': self.base, 'merge_base': self.base, 'head': self.head})
        self.assertEqual(prepared['diff'], git(self.repo, 'diff', 'review-base...HEAD'))
        self.assertIn('+first change\n+second change', prepared['diff'])
        self.assertEqual(prepared['commits'], git(self.repo, 'log', 'review-base..HEAD', '--oneline'))
        self.assertIn('first change', prepared['commits'])
        self.assertIn('second change', prepared['commits'])
        self.assertEqual(prepared['reviewer'], {'runner': 'graph-studio', 'graph': 'matt-review-medium-nospec', 'read_only': True})
        self.assertEqual(git(self.repo, 'status', '--porcelain=v1'), before_status)
        self.assertEqual(git(self.repo, 'ls-files', '--stage'), before_index)
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD').strip(), self.head)
        self.assertEqual(self.file.read_bytes(), before_file)

    def test_c2_invalid_ref(self):
        with self.assertRaises(ValueError):
            self.prepare(base_ref='no-such-ref')

    def test_c3_empty_diff(self):
        with self.assertRaises(ValueError):
            self.prepare(base_ref='HEAD')

    def test_c4_dirty_tracked_rejected_untracked_allowed(self):
        (self.repo / 'review-output.md').write_text('untracked output')
        self.prepare()
        self.file.write_text('dirty\n')
        with self.assertRaises(ValueError):
            self.prepare()

    def test_c5_missing_required_inputs_and_non_repository(self):
        for key in ('cwd', 'base_ref', 'spec', 'standards'):
            with self.subTest(missing=key):
                request = {k: v for k, v in self.request.items() if k != key}
                with self.assertRaises(ValueError):
                    self.module.prepare_review(request)
        with self.assertRaises(ValueError):
            self.prepare(cwd=self.temp.name)

    def test_c6_model_choice_belongs_to_the_graph(self):
        for changes in ({'model': 'claude-opus-5-6'}, {'effort': 'low'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.prepare(**changes)
        self.assertFalse(hasattr(self.module, '_roles'))

    def test_c7_deep_copy_preserves_complete_request(self):
        tail = 'unique-end-marker-' + '0123456789abcdef' * 2048
        request = {**self.request, 'task': 'task ' + tail,
                   'spec': {'source': 'spec.md', 'content': 'spec ' + tail},
                   'standards': [{'source': 'standards.md', 'content': 'standards ' + tail}],
                   'extra': {'nested': ['preserve', tail]}}
        original = copy.deepcopy(request)
        prepared = self.module.prepare_review(request)
        self.assertEqual(prepared['request'], original)
        request['spec']['content'] = 'changed'
        request['standards'][0]['content'] = 'changed'
        request['extra']['nested'].append('changed')
        self.assertEqual(prepared['request'], original)

    def test_c8_spec_status(self):
        self.assertEqual(self.prepare(spec=None)['spec_status'], 'skipped')
        self.assertEqual(self.prepare(spec={'source': 'spec.md', 'content': 'requirements'})['spec_status'], 'provided')

    def test_c9_verify_identity_rejects_tracked_change(self):
        prepared = self.prepare()
        self.assertIsNone(self.module.verify_identity(prepared))
        self.file.write_text('dirty\n')
        with self.assertRaises(ValueError):
            self.module.verify_identity(prepared)

    def test_c9_verify_identity_rejects_new_head(self):
        prepared = self.prepare()
        self.file.write_text('new commit\n')
        git(self.repo, 'commit', '-qam', 'later commit')
        with self.assertRaises(ValueError):
            self.module.verify_identity(prepared)


if __name__ == '__main__':
    unittest.main()
