import copy
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'scripts' / 'matt')]
import code_review as runner  # noqa: E402
import matt_review as mr  # noqa: E402
import review_output  # noqa: E402

THREAD = {'path': 'a.sh', 'line': 3, 'url': 'https://example.invalid/t1', 'answered': False, 'text': 'старое'}


def finding(title, severity='medium', line=3):
    return {'path': 'a.sh', 'line': line, 'severity': severity, 'title': title, 'problem': f'Проблема {title}',
            'why_it_matters': 'Важно.', 'fix_guidance': 'Исправить.', 'evidence': [f'a.sh:{line}', 'AGENTS.md:1']}


def axes(standards, spec=()):
    return {name: {'axis': name, 'status': 'complete', 'summary': f'Итог {name}', 'findings': list(items), 'coverage': {}}
            for name, items in (('standards', standards), ('spec', spec))}


def answer(groups=(), repeats=()):
    return {'answers': {'summary': 'Общий итог.', 'groups': list(groups), 'repeats': list(repeats)}}


class Merge(unittest.TestCase):
    def test_one_finding_per_defect_across_passes_and_axes(self):
        data = axes([finding('А', 'low'), finding('Б'), finding('А иначе', 'high', 5)], [finding('А по спеке')])
        record = runner.merge_findings(data, '/wt', [], lambda job: answer([[1, 3, 4]]))
        self.assertEqual([f['title'] for f in data['standards']['findings']], ['А', 'Б'])
        self.assertEqual(data['spec']['findings'], [])
        kept = data['standards']['findings'][0]
        self.assertEqual((kept['severity'], kept['also_in']), ('high', ['spec']))
        self.assertEqual(kept['evidence'], ['a.sh:3', 'AGENTS.md:1', 'a.sh:5'])
        self.assertEqual((record['before'], record['after']), (4, 2))

    def test_a_repeat_of_any_group_member_links_the_kept_finding(self):
        data = axes([finding('А'), finding('А иначе')])
        runner.merge_findings(data, '/wt', [THREAD], lambda job: answer([[1, 2]], [{'finding': 2, 'previous': 1}]))
        self.assertEqual(data['standards']['findings'][0]['repeats'], THREAD)

    def test_nothing_to_compare_starts_no_model(self):
        def merge(job):
            raise AssertionError('called')
        self.assertIsNone(runner.merge_findings(axes([finding('А')]), '/wt', [], merge))
        self.assertIsNone(runner.merge_findings(axes([]), '/wt', [THREAD], merge))

    def test_an_invalid_answer_is_retried_and_then_keeps_every_finding(self):
        for bad in (answer([[1, 9]]), answer([[1, 2], [2, 3]]), answer([[1]]), answer([], [{'finding': 1, 'previous': 1}]),
                    {'answers': None, 'error': 'boom'}):
            calls = []
            data = axes([finding('А'), finding('Б'), finding('В')])
            before = copy.deepcopy(data)
            record = runner.merge_findings(data, '/wt', [], lambda job: calls.append(1) or bad)
            self.assertEqual((len(calls), record['status'], data), (2, 'failed', before))
        replies = [{'answers': None, 'error': 'boom'}, answer([[1, 2]])]
        record = runner.merge_findings(axes([finding('А'), finding('Б')]), '/wt', [], lambda job: replies.pop(0))
        self.assertEqual((record['status'], record['after']), ('complete', 1))


    def test_a_slow_failure_is_not_retried(self):
        calls = []
        with patch.object(runner.time, 'monotonic', side_effect=[0, 700]):
            record = runner.merge_findings(axes([finding('А'), finding('Б')]), '/wt', [],
                                           lambda job: calls.append(1) or {'answers': None, 'error': 'timed out'})
        self.assertEqual((len(calls), record['status'], record['error']), (1, 'failed', 'ValueError: timed out'))


class GraphMerge(unittest.TestCase):
    def test_the_merge_job_is_assigned_to_the_review_node(self):
        started = []

        def run(args):
            if args[2] == 'export':
                pin = {'providerId': 'claude-code', 'model': 'claude-opus-5-6', 'reasoningLevel': 'medium'}
                return json.dumps({'graph': {'nodes': [{'id': 'split'}, {'id': 'review', **pin}]}})
            return 'run_0123abcd-456  done\n'

        def launch(args):
            started.append(args)
            Path(re.search(r'merge answers: `(.+?)`', args[4]).group(1)).write_text(json.dumps(answer()['answers']))
            return 0, 'Run started: run_0123abcd-456', ''

        with tempfile.TemporaryDirectory() as d:
            reply = runner.graph_transport({'merge': {'axis': 'merge', 'cwd': '/wt'}}, work_dir=d, run=run, launch=launch,
                                           poll_seconds=0, **runner.MERGE_GRAPH)['merge']
        self.assertEqual(reply['answers']['summary'], 'Общий итог.')
        self.assertEqual(started[0][3], 'matt-review-medium-nospec')
        self.assertNotIn('has no axis', started[0][4])


class Publish(unittest.TestCase):
    def report(self, *standards, merge=None):
        return {'status': 'complete', 'errors': [], 'axes': axes(standards), 'merge': merge or {'status': 'complete', 'summary': 'Общий итог.'}}

    def test_a_repeated_finding_blocks_but_opens_no_second_thread(self):
        d = mr.decide(self.report(finding('Новая'), {**finding('Старая'), 'repeats': THREAD}), 'h1')
        self.assertEqual((d['outcome'], d['count'], len(d['payload']['comments'])), ('changes', 2, 1))
        self.assertIn('Новая', d['payload']['comments'][0]['body'])
        self.assertIn(THREAD['url'], d['payload']['body'])
        self.assertNotIn('Проблема Старая', d['payload']['body'])
        self.assertIn('Новых: 1, не исправлено с прошлых раундов: 1.', d['payload']['body'])
        self.assertEqual(d['payload']['body'].count('Старая'), 1)
        for retelling in ('Общий итог.', 'Итог standards'):
            self.assertNotIn(retelling, d['payload']['body'])

    def test_an_answered_thread_gets_the_reason_in_the_body(self):
        d = mr.decide(self.report({**finding('Старая'), 'repeats': {**THREAD, 'answered': True}}), 'h1', inline=False)
        self.assertEqual(d['payload']['event'], 'REQUEST_CHANGES')
        self.assertEqual(d['payload']['body'].count('Проблема Старая'), 1)

    def test_the_label_names_both_axes_and_a_failed_merge_is_visible(self):
        d = mr.decide(self.report({**finding('А'), 'also_in': ['spec']}, merge={'status': 'failed', 'error': 'x'}), 'h1')
        self.assertIn('Стандарты и Спецификация: А', d['payload']['comments'][0]['body'])
        self.assertIn('Повторы не объединены', d['payload']['body'])

    def test_the_bb_summary_counts_a_shared_finding_once(self):
        text = review_output.render_summary({**self.report({**finding('А'), 'also_in': ['spec']}), 'prepared': {}}, '/r.json')
        self.assertIn('находок: 1', text)
        self.assertIn('Находок, объединённых с такими же в другой оси: 1.', text)

    def test_previous_threads_carry_the_url_and_whether_the_author_answered(self):
        app = {'login': 'app[bot]'}
        comments = [{'id': 1, 'user': app, 'path': 'a.sh', 'line': None, 'original_line': 3, 'body': 'старое', 'html_url': 'u1'},
                    {'id': 2, 'user': {'login': 'me'}, 'in_reply_to_id': 1, 'body': 'нет'}]
        self.assertEqual(mr.previous_threads(comments, 'app[bot]'),
                         [{'path': 'a.sh', 'line': 3, 'url': 'u1', 'answered': True, 'text': 'старое'}])
        self.assertEqual(mr.previous_threads(comments, 'app[bot]', [1]), [])


class PublishOnce(unittest.TestCase):
    """publish_review of review.sh under the runner's bash with a fake gh."""

    def publish(self, error, stored):
        text = (ROOT / 'scripts' / 'review.sh').read_text()
        functions = '\n'.join(re.search(rf'^{name}\(\) \{{.*?^\}}$', text, re.M | re.S).group(0)
                              for name in ('reviews_of_head', 'publish_review'))
        fetch = re.search(r'^fetch_reviews\(\) .*$', text, re.M).group(0)
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'reviews.json').write_text('[]')
            Path(d, 'payload.json').write_text('{}')
            script = f'''set -euo pipefail
run={d}; meta={d}; repo=r/x; pr=1; head=h1; app_login=app; PUBLISH_CHECK_SECONDS=0
gh() {{
  if [ "$2" = -X ]; then
    echo post >>{d}/posts
    [ -n "{error}" ] || return 0
    echo "gh: {error}" >&2; return 1
  fi
  echo '{json.dumps([{'user': {'login': 'app'}, 'commit_id': 'h1'}] if stored else [])}'
}}
{fetch}
{functions}
rc=0; publish_review || rc=$?; echo "$rc"'''
            out = subprocess.run(['/bin/bash', '-c', script], capture_output=True, text=True)
            return out.stdout.strip(), Path(d, 'posts').read_text().count('post')

    def test_a_stored_review_is_not_posted_again_after_a_502(self):
        self.assertEqual(self.publish('Server Error (HTTP 502)', stored=True), ('0', 1))

    def test_a_lost_review_is_retried_once(self):
        self.assertEqual(self.publish('Server Error (HTTP 502)', stored=False), ('2', 2))

    def test_a_refused_review_goes_to_the_body_fallback(self):
        self.assertEqual(self.publish('Unprocessable Entity (HTTP 422)', stored=False), ('1', 1))

    def test_success_posts_once(self):
        self.assertEqual(self.publish('', stored=True), ('0', 1))


if __name__ == '__main__':
    unittest.main()
