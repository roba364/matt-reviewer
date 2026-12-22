import contextlib
import copy
import importlib.util
import io
import json
import os
from unittest.mock import patch
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


RUNNER = Path(__file__).resolve().parents[1] / 'scripts' / 'matt' / 'code_review.py'
TAIL = 'unique-full-tail-' + 'detail ' * 600


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout



def review_graph(node_ids=('review', 'review_2', 'review_3', 'judge'), **node_overrides):
    pin = {'providerId': 'claude-code', 'model': 'claude-opus-5-6', 'reasoningLevel': 'high'}
    nodes = [{'id': node_id, **pin, **node_overrides.get(node_id, {})}
             for node_id in node_ids]
    return json.dumps({'version': 1, 'graph': {'id': 'matt-review', 'nodes': nodes}})

def answers(axis, path='tracked.txt'):
    finding = {'path': path, 'line': 2, 'severity': 'high', 'title': axis + ' finding',
               'problem': 'problem ' + TAIL, 'why_it_matters': 'consequence ' + TAIL,
               'fix_guidance': 'fix ' + TAIL, 'evidence': ['tracked.txt:2', 'spec.md:3']}
    return {'axis': axis, 'summary': axis + ' summary', 'findings': [finding], 'coverage': {'tail': TAIL}}


def reply(jobs, **overrides):
    return {axis: {'answers': answers(axis), 'run_id': 'run_test', **overrides.get(axis, {})}
            for axis in jobs}


class CodeReviewExecution(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('execution_runner', RUNNER)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.env_patch = patch.dict(os.environ)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        os.environ.pop('BB_THREAD_STORAGE', None)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        self.file = self.repo / 'tracked.txt'
        self.file.write_text('base\n', encoding='utf-8')
        git(self.repo, 'add', 'tracked.txt')
        git(self.repo, 'commit', '-qm', 'base')
        git(self.repo, 'branch', 'review-base')
        self.file.write_text('base\nchange\n', encoding='utf-8')
        git(self.repo, 'commit', '-qam', 'change')
        self.request = {'cwd': str(self.repo.resolve()), 'base_ref': 'review-base',
                        'spec': {'source': 'spec.md', 'content': 'requirement ' + TAIL},
                        'standards': [{'source': 'standards.md', 'content': 'standard ' + TAIL}],
                        'task': 'review this ' + TAIL, 'extra': {'tail': TAIL}}

    def execute(self, prepared, transport):
        return self.module.execute_review(prepared, transport=transport)

    def main(self, args, transport):
        with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()):
            result = self.module.main(args, transport=transport)
        return result, stdout.getvalue()

    def prepare(self, **changes):
        return self.module.prepare_review({**self.request, **changes})

    def test_e1_one_graph_run_carries_both_isolated_axes(self):
        prepared = self.prepare()
        calls = []
        def transport(jobs):
            calls.append(copy.deepcopy(jobs))
            return reply(jobs)
        before = (self.file.read_bytes(), git(self.repo, 'ls-files', '--stage'), git(self.repo, 'rev-parse', 'HEAD'))
        result = self.execute(prepared, transport)
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(len(calls), 1)
        jobs = calls[0]
        self.assertEqual(set(jobs), {'standards', 'spec'})
        for axis, job in jobs.items():
            self.assertEqual(job['axis'], axis)
            self.assertEqual(job['cwd'], str(self.repo.resolve()))
            self.assertEqual(job['packet']['review'], prepared)
            self.assertTrue(job['body'])
            self.assertEqual(result['axes'][axis]['findings'], answers(axis)['findings'])
            self.assertEqual(result['axes'][axis]['requested'], {'runner': 'graph-studio', 'graph': prepared['reviewer']['graph'], 'providerId': 'claude-code', 'model': 'claude-opus-5-6', 'reasoningLevel': prepared['effort']})
        self.assertNotEqual(jobs['standards']['role_contract'], jobs['spec']['role_contract'])
        self.assertEqual(before, (self.file.read_bytes(), git(self.repo, 'ls-files', '--stage'), git(self.repo, 'rev-parse', 'HEAD')))

    def test_e1b_a_change_during_the_merge_does_not_block_a_finished_review(self):
        def merge(job):
            self.file.write_text('edited later\n', encoding='utf-8')
            return {'answers': {'summary': 's', 'groups': [[1, 2]], 'repeats': []}}
        result = self.module.execute_review(self.prepare(), transport=reply, merge=merge)
        self.assertEqual((result['status'], result['merge']['after']), ('complete', 1))

    def test_e2_missing_spec_is_skipped_with_reason(self):
        calls = []
        def transport(jobs):
            calls.append(list(jobs))
            return reply(jobs)
        result = self.execute(self.prepare(spec=None), transport)
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(calls, [['standards']])
        self.assertEqual(result['axes']['spec']['status'], 'skipped')
        self.assertTrue(result['axes']['spec']['reason'])

    def test_e11_a_branch_behind_its_upstream_base_is_flagged_in_the_summary(self):
        git(self.repo, 'branch', 'upstream', 'review-base')
        git(self.repo, 'checkout', '-q', 'upstream')
        (self.repo / 'other.txt').write_text('main moved\n', encoding='utf-8')
        git(self.repo, 'add', 'other.txt')
        git(self.repo, 'commit', '-qm', 'main moved')
        git(self.repo, 'checkout', '-q', '-')
        prepared = self.prepare(upstream_base='upstream')
        self.assertEqual(prepared['base_behind'], {'ref': 'upstream', 'commits': 1})
        sys.path.insert(0, str(RUNNER.parent))
        import review_output
        summary = review_output.render_summary({'status': 'complete', 'prepared': prepared, 'axes': {
            'standards': {'status': 'complete', 'findings': []}, 'spec': {'status': 'complete', 'findings': []}}}, 'r.json')
        self.assertIn('upstream', summary)
        self.assertIn('Ветка отстаёт от', summary)

    def test_e12_without_upstream_base_the_runner_uses_origin_head(self):
        git(self.repo, 'checkout', '-q', '-b', 'moved', 'review-base')
        (self.repo / 'other.txt').write_text('main moved\n', encoding='utf-8')
        git(self.repo, 'add', 'other.txt')
        git(self.repo, 'commit', '-qm', 'main moved')
        git(self.repo, 'update-ref', 'refs/remotes/origin/main', 'moved')
        git(self.repo, 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/main')
        git(self.repo, 'checkout', '-q', '-')
        self.assertEqual(self.prepare()['base_behind'], {'ref': 'origin/main', 'commits': 1})

    def test_e14_a_branch_of_an_integration_branch_is_not_told_to_merge_main(self):
        git(self.repo, 'checkout', '-q', '-b', 'vision', 'review-base')
        (self.repo / 'vision.txt').write_text('vision\n', encoding='utf-8')
        git(self.repo, 'add', 'vision.txt')
        git(self.repo, 'commit', '-qm', 'vision work')
        git(self.repo, 'update-ref', 'refs/remotes/origin/vision', 'vision')
        git(self.repo, 'checkout', '-q', '-b', 'feat', 'vision')
        self.file.write_text('base\nfeature\n', encoding='utf-8')
        git(self.repo, 'commit', '-qam', 'feature')
        git(self.repo, 'checkout', '-q', '-b', 'moved', 'review-base')
        (self.repo / 'other.txt').write_text('main moved\n', encoding='utf-8')
        git(self.repo, 'add', 'other.txt')
        git(self.repo, 'commit', '-qm', 'main moved')
        git(self.repo, 'update-ref', 'refs/remotes/origin/main', 'moved')
        git(self.repo, 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/main')
        git(self.repo, 'checkout', '-q', 'feat')
        self.assertEqual(self.prepare(base_ref='vision')['base_behind'], {'ref': 'origin/vision', 'commits': 0})

    def test_e13_an_unknown_upstream_base_never_blocks_the_review(self):
        prepared = self.prepare(upstream_base='origin/Gone')
        self.assertNotIn('base_behind', prepared)

    def test_e10_missing_spec_picks_the_graph_without_a_judge_node(self):
        effort = self.prepare()['effort']
        self.assertEqual(self.prepare()['reviewer']['graph'], self.module.EFFORT_GRAPHS[effort])
        self.assertEqual(self.prepare(spec=None)['reviewer']['graph'], self.module.EFFORT_GRAPHS[effort] + '-nospec')

    def test_e3_a_bad_axis_blocks_and_keeps_the_other(self):
        for failure in ('missing', 'list-coverage', 'bad-line'):
            with self.subTest(failure=failure):
                def transport(jobs):
                    replies = reply(jobs)
                    spec = replies['spec']['answers']
                    if failure == 'missing':
                        replies['spec'] = {'answers': None, 'run_id': 'run_test', 'error': 'no answers file'}
                    elif failure == 'list-coverage':
                        spec['coverage'] = ['everything']
                    else:
                        spec['findings'][0]['line'] = 0
                    return replies
                result = self.execute(self.prepare(), transport)
                self.assertEqual(result['status'], 'blocked')
                self.assertEqual(result['axes']['standards']['status'], 'complete')
                self.assertIn(TAIL, result['axes']['standards']['findings'][0]['fix_guidance'])
                self.assertEqual(result['axes']['spec']['status'], 'blocked')
                self.assertTrue(result['errors'])

    def test_e15_incomplete_coverage_blocks_the_axis_but_keeps_its_findings(self):
        sys.path.insert(0, str(RUNNER.parent))
        import review_output
        cases = [({'coverage': {'complete': False, 'uncovered': ['big.ts']}}, 1, 'blocked'),
                 ({'summary': 'BLOCK: diff too large', 'findings': []}, 0, 'blocked'),
                 ({'summary': 'BLOCKED: no access to the diff', 'findings': []}, 0, 'blocked'),
                 ({'summary': 'Blocking race in the loader'}, 1, 'complete')]
        for marker, kept, status in cases:
            with self.subTest(marker=marker):
                def transport(jobs):
                    replies = reply(jobs)
                    replies['standards']['answers'].update(**marker)
                    return replies
                result = self.execute(self.prepare(), transport)
                axis = result['axes']['standards']
                self.assertEqual(axis['status'], status)
                self.assertEqual(len(axis['findings']), kept)
                if status == 'blocked':
                    self.assertEqual(result['status'], 'blocked')
                    self.assertIn('incomplete coverage', axis['error'])
                    summary = review_output.render_summary(result, 'r.json')
                    self.assertIn('покрытие неполное', summary)
                    if kept:
                        self.assertIn('standards finding', summary)

    def test_e4_transport_failure_blocks_every_axis(self):
        def transport(jobs):
            raise RuntimeError('graph run unique failure')
        result = self.execute(self.prepare(), transport)
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('graph run unique failure', json.dumps(result))
        self.assertEqual({axis['status'] for axis in result['axes'].values()}, {'blocked'})

    def test_e5_identity_change_blocks_review(self):
        for change in ('tracked', 'head'):
            with self.subTest(change=change):
                prepared = self.prepare(spec=None)
                def transport(jobs):
                    self.file.write_text('changed during review\n', encoding='utf-8')
                    if change == 'head':
                        git(self.repo, 'commit', '-qam', 'concurrent commit')
                    return reply(jobs)
                result = self.execute(prepared, transport)
                self.assertEqual(result['status'], 'blocked')
                self.assertRegex(' '.join(result['errors']).lower(), r'head|dirty|identity|tracked')
                git(self.repo, 'reset', '--hard', prepared['identity']['head'])

    def test_e6_cli_complete_and_blocked_save_full_artifacts(self):
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                request_path = Path(self.temp.name) / ('request-%s.json' % blocked)
                request_path.write_text(json.dumps(self.request), encoding='utf-8')
                output = Path(self.temp.name) / ('out-%s' % blocked)
                def transport(jobs):
                    replies = reply(jobs)
                    if blocked:
                        replies['spec']['answers'] = None
                    return replies
                exit_code, stdout = self.main(['--request-file', str(request_path), '--output-dir', str(output)], transport)
                self.assertEqual(exit_code, 1 if blocked else 0)
                report = json.loads((output / 'review.json').read_text(encoding='utf-8'))
                summary = (output / 'summary.txt').read_text(encoding='utf-8')
                self.assertEqual(report['status'], 'blocked' if blocked else 'complete')
                self.assertEqual(report['prepared']['request'], self.request)
                self.assertIn(TAIL, report['axes']['standards']['findings'][0]['problem'])
                self.assertEqual(report['axes']['standards']['telemetry_status'], 'unavailable')
                self.assertIn('review.json', summary)
                if not blocked:
                    self.assertIn('summary.txt', stdout)

    def test_e7_invalid_input_stops_before_transport(self):
        for name, contents in [('malformed', '{'), ('invalid', '{}'),
                               ('badref', json.dumps({**self.request, 'base_ref': 'missing-ref'})),
                               ('emptydiff', json.dumps({**self.request, 'base_ref': 'HEAD'}))]:
            with self.subTest(name=name):
                path = Path(self.temp.name) / (name + '.json')
                path.write_text(contents, encoding='utf-8')
                calls = []
                code, stdout = self.main(['--request-file', str(path), '--output-dir', str(path) + '-out'],
                                         lambda jobs: calls.append(jobs))
                self.assertNotEqual(code, 0)
                self.assertEqual(calls, [])

    def test_e8_contracts_include_review_requirements(self):
        captured = {}
        def transport(jobs):
            captured.update(copy.deepcopy(jobs))
            return reply(jobs)
        self.execute(self.prepare(), transport)
        standards = captured['standards']['role_contract'].lower()
        spec = captured['spec']['role_contract'].lower()
        for name in ('Mysterious Name', 'Duplicated Code', 'Feature Envy', 'Data Clumps',
                     'Primitive Obsession', 'Repeated Switches', 'Shotgun Surgery', 'Divergent Change',
                     'Speculative Generality', 'Message Chains', 'Middle Man', 'Refused Bequest'):
            self.assertIn(name.lower(), standards)
        for word in ('heuristic', 'standard', 'override'):
            self.assertIn(word, standards)
        for word in ('missing', 'partial', 'wrong', 'unrequested', 'spec', 'evidence'):
            self.assertIn(word, spec)
        self.assertIn('every problem', standards)
        for word in ('concurrent', 'lock', 'stale', 'retried', 'terminal'):
            self.assertIn(word, standards)
        self.assertIn('do not stop', standards)
        for contract in (standards, spec):
            self.assertIn('coverage', contract)
            self.assertIn('object', contract)


    def test_e9_sources_are_line_numbered_for_citations(self):
        captured = {}
        def transport(jobs):
            captured.update(copy.deepcopy(jobs))
            return reply(jobs)
        request = {**self.request, 'spec': {'source': 'PR body', 'content': 'first\nsecond requirement'}}
        self.execute(self.module.prepare_review(request), transport)
        spec = captured['spec']
        self.assertEqual(spec['numbered_sources']['PR body'], ['1: first', '2: second requirement'])
        self.assertIn('standards.md', captured['standards']['numbered_sources'])
        self.assertIn('numbered_sources', spec['role_contract'])
        self.assertEqual(spec['packet']['review']['request']['spec']['content'], 'first\nsecond requirement')

    def test_w1_wiki_rules_that_name_diff_symbols_join_the_standards_axis(self):
        wiki = self.repo / 'wiki'
        wiki.mkdir()
        (wiki / 'database.md').write_text(
            '# Database\n\n## Concurrency\n\n'
            '- Run every call of a `tryWithNamedLock` work through the locked repository. Why: deadlock.\n'
            '- Map timestamps through row mappers. Why: helpers strip them.\n', encoding='utf-8')
        (wiki / 'Home.md').write_text('- [Database](database.md) - read when you touch tryWithNamedLock\n', encoding='utf-8')
        git(self.repo, 'add', 'wiki')
        git(self.repo, 'commit', '-qm', 'wiki')
        git(self.repo, 'branch', '-f', 'review-base')
        (self.repo / 'voice.ts').write_text('await repo.tryWithNamedLock(key, work)\n', encoding='utf-8')
        git(self.repo, 'add', 'voice.ts')
        git(self.repo, 'commit', '-qm', 'lock')
        captured = {}
        def transport(jobs):
            captured.update(copy.deepcopy(jobs))
            return reply(jobs)
        prepared = self.prepare()
        self.execute(prepared, transport)
        rules = captured['standards']['numbered_sources']['wiki rules naming diff symbols']
        text = '\n'.join(rules)
        self.assertIn('wiki/database.md:5', text)
        self.assertIn('tryWithNamedLock', text)
        self.assertNotIn('row mappers', text)
        self.assertNotIn('wiki/Home.md', text)
        self.assertNotIn('wiki rules naming diff symbols', captured.get('spec', {}).get('numbered_sources', {}))
        self.assertEqual(prepared['request'], {**self.request})

    def test_w2_no_wiki_or_no_match_adds_no_source(self):
        captured = {}
        def transport(jobs):
            captured.update(copy.deepcopy(jobs))
            return reply(jobs)
        self.execute(self.prepare(), transport)
        self.assertNotIn('wiki rules naming diff symbols', captured['standards']['numbered_sources'])

    def commit_large_diff(self):
        sizes = {'app/a.ts': 900, 'app/b.ts': 900, 'server/c.ts': 900, 'server/d.ts': 900, 'tests/e.ts': 400}
        for path, count in sizes.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(''.join(f'line {n}\n' for n in range(count)), encoding='utf-8')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'large change')
        return sizes

    def test_s1_large_diffs_get_three_standards_passes_and_small_ones_one(self):
        self.assertEqual(self.module.standards_pass_count(1500), 1)
        self.assertEqual(self.module.standards_pass_count(1501), 3)

    def test_s2_a_large_diff_reviews_standards_in_independent_passes_merged_into_one_axis(self):
        self.commit_large_diff()
        prepared = self.prepare()
        captured = {}
        def transport(jobs):
            captured.update(copy.deepcopy(jobs))
            return {name: {'answers': answers(job['axis'], f'{name}.ts'), 'run_id': 'run_test'}
                    for name, job in jobs.items()}
        result = self.execute(prepared, transport)
        self.assertEqual(result['status'], 'complete')
        passes = [name for name in captured if name != 'spec']
        self.assertEqual(passes, ['standards', 'standards_2', 'standards_3'])
        self.assertEqual(prepared['reviewer']['graph'], self.module.EFFORT_GRAPHS[prepared['effort']] + '-large')
        for name in passes:
            job = captured[name]
            self.assertEqual(job['axis'], 'standards')
            self.assertEqual(job['packet']['review'], prepared)
            self.assertNotIn('shard', job)
            self.assertEqual(job['role_contract'], captured['standards']['role_contract'])
        standards = result['axes']['standards']
        self.assertEqual(standards['status'], 'complete')
        self.assertEqual([f['path'] for f in standards['findings']], [f'{name}.ts' for name in passes])
        self.assertEqual(len(standards['coverage']['passes']), 3)
        self.assertEqual(len(result['axes']['spec']['findings']), 1)

    def test_s3_one_failed_pass_blocks_the_standards_axis(self):
        self.commit_large_diff()
        def transport(jobs):
            replies = reply(jobs)
            replies['standards_2'] = {'answers': None, 'run_id': 'run_test', 'error': 'pass two unique failure'}
            return replies
        result = self.execute(self.prepare(), transport)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['axes']['standards']['status'], 'blocked')
        self.assertIn('pass two unique failure', ' '.join(result['errors']))
        self.assertEqual(result['axes']['spec']['status'], 'complete')


class GraphTransport(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('transport_runner', RUNNER)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.env_patch = patch.dict(os.environ)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        os.environ.pop('BB_THREAD_STORAGE', None)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.jobs = {axis: {'axis': axis, 'cwd': '/repo', 'body': 'b', 'role_contract': 'c',
                            'packet': {'axis': axis, 'review': {'diff': 'x' * 20000}}}
                     for axis in ('standards', 'spec')}

    def test_t1_runs_the_review_graph_with_packet_files_and_reads_answers(self):
        calls = []
        def run(args):
            calls.append(args)
            if args[:3] == ['bb', 'graph-studio', 'export']:
                return review_graph()
            if args[:3] == ['bb', 'graph-studio', 'run']:
                task = args[4]
                for axis in ('standards', 'spec'):
                    path = next(line.split('`')[1] for line in task.splitlines()
                                if line.startswith(f'- {axis} answers:'))
                    Path(path).write_text(json.dumps(answers(axis)), encoding='utf-8')
                return 'Run started: run_0123abcd-456'
            return 'run_0123abcd-456  done\n'
        replies = self.module.graph_transport(self.jobs, work_dir=self.temp.name, run=run, launch=lambda args: (0, run(args), ''), poll_seconds=0)
        self.assertEqual(calls[0], ['bb', 'graph-studio', 'export', 'matt-review'])
        start = calls[1]
        self.assertEqual(start[:4], ['bb', 'graph-studio', 'run', 'matt-review'])
        self.assertLess(len(start[4]), 8000)
        for axis in ('standards', 'spec'):
            packet = Path(self.temp.name) / f'{axis}.packet.json'
            self.assertEqual(json.loads(packet.read_text(encoding='utf-8')), self.jobs[axis])
            self.assertIn(str(packet), start[4])
            self.assertEqual(replies[axis]['answers'], answers(axis))
            self.assertEqual(replies[axis]['run_id'], 'run_0123abcd-456')
        self.assertIn('node `review`', start[4])
        self.assertIn('node `judge`', start[4])

    def test_t2_a_failed_run_or_missing_answers_is_reported_per_axis(self):
        def run(args):
            if args[:3] == ['bb', 'graph-studio', 'export']:
                return review_graph()
            if args[:3] == ['bb', 'graph-studio', 'run']:
                return 'Run started: run_0123abcd-456'
            return 'run_0123abcd-456  failed\n'
        replies = self.module.graph_transport(self.jobs, work_dir=self.temp.name, run=run, launch=lambda args: (0, run(args), ''), poll_seconds=0)
        for axis in ('standards', 'spec'):
            self.assertIsNone(replies[axis]['answers'])
            self.assertIn('failed', replies[axis]['error'])

    def test_launch_timeout_is_not_retried(self):
        calls = []

        def launch(args):
            calls.append(args)
            raise subprocess.TimeoutExpired(args, 120)

        with self.assertRaisesRegex(RuntimeError, 'did not start'):
            self.module.graph_transport(
                self.jobs, work_dir=self.temp.name,
                run=lambda args: review_graph(), launch=launch)
        self.assertEqual(len(calls), 1)

    def test_t3_no_run_id_raises(self):
        with self.assertRaises(RuntimeError):
            self.module.graph_transport(
                self.jobs, work_dir=self.temp.name, poll_seconds=0,
                run=lambda args: review_graph(), launch=lambda args: (1, '', 'Unknown graph matt-review'))

    def test_t4_refuses_to_run_unless_both_review_nodes_are_pinned_to_the_review_model_high(self):
        for overrides in ({'review': {'model': 'claude-opus-5-5', 'providerId': 'claude-code'}},
                          {'judge': {'reasoningLevel': 'medium'}},
                          {'judge': {'providerId': None, 'model': None, 'reasoningLevel': None}}):
            calls = []
            def run(args, overrides=overrides):
                calls.append(args)
                if args[:3] == ['bb', 'graph-studio', 'export']:
                    return review_graph(**overrides)
                return 'Run run_should1-not started.'
            with self.assertRaisesRegex(RuntimeError, 'claude-opus-5-6'):
                self.module.graph_transport(self.jobs, work_dir=self.temp.name, run=run, launch=lambda args: (0, run(args), ''), poll_seconds=0)
            self.assertFalse(any(args[:3] == ['bb', 'graph-studio', 'run'] for args in calls))

    def test_t5_standards_passes_run_on_their_own_review_nodes(self):
        jobs = {**self.jobs, 'standards_2': {**self.jobs['standards']}}
        calls = []
        def run(args):
            calls.append(args)
            if args[:3] == ['bb', 'graph-studio', 'export']:
                return review_graph()
            if args[:3] == ['bb', 'graph-studio', 'run']:
                return 'Run started: run_0123abcd-456'
            return 'run_0123abcd-456  done\n'
        self.module.graph_transport(jobs, work_dir=self.temp.name, run=run, launch=lambda args: (0, run(args), ''), poll_seconds=0)
        task = calls[1][4]
        self.assertIn('standards_2.packet.json` (node `review_2`)', task)
        self.assertIn('standards.packet.json` (node `review`)', task)
        self.assertIn('node `review_3` has no axis in this review', task)

    def test_t6_refuses_to_run_unless_every_pass_node_is_pinned(self):
        run = lambda args: review_graph(review_3={'model': 'gpt-5'})
        with self.assertRaisesRegex(RuntimeError, 'review_3'):
            self.module.graph_transport(self.jobs, work_dir=self.temp.name, run=run, launch=lambda args: (0, '', ''), poll_seconds=0)

    def test_t7_a_one_pass_review_runs_on_a_graph_without_extra_pass_nodes(self):
        calls = []
        def run(args):
            calls.append(args)
            if args[:3] == ['bb', 'graph-studio', 'export']:
                return review_graph(node_ids=('review', 'judge'))
            if args[:3] == ['bb', 'graph-studio', 'run']:
                return 'Run started: run_0123abcd-456'
            return 'run_0123abcd-456  done\n'
        self.module.graph_transport(self.jobs, work_dir=self.temp.name, run=run, launch=lambda args: (0, run(args), ''), poll_seconds=0)
        task = calls[1][4]
        self.assertNotIn('review_2', task)
        self.assertNotIn('review_3', task)

    def test_t9_a_review_without_spec_runs_on_a_graph_without_judge(self):
        jobs = {'standards': self.jobs['standards']}
        calls = []
        def run(args):
            calls.append(args)
            if args[:3] == ['bb', 'graph-studio', 'export']:
                return review_graph(node_ids=('review',))
            if args[:3] == ['bb', 'graph-studio', 'run']:
                return 'Run started: run_0123abcd-456'
            return 'run_0123abcd-456  done\n'
        self.module.graph_transport(jobs, work_dir=self.temp.name, run=run, launch=lambda args: (0, run(args), ''),
                                    poll_seconds=0, graph='matt-review-nospec')
        task = calls[1][4]
        self.assertNotIn('judge', task)
        self.assertNotIn('has no axis', task)

    def test_t8_refuses_a_pass_whose_node_is_missing_from_the_graph(self):
        jobs = {**self.jobs, 'standards_2': {**self.jobs['standards']}}
        run = lambda args: review_graph(node_ids=('review', 'judge'))
        with self.assertRaisesRegex(RuntimeError, 'review_2'):
            self.module.graph_transport(jobs, work_dir=self.temp.name, run=run, launch=lambda args: (0, '', ''), poll_seconds=0)


if __name__ == '__main__':
    unittest.main()
