import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import matt_review as mr  # noqa: E402

RU = {'path': 'a.sh', 'line': 3, 'severity': 'high', 'title': 'Падает на пробеле',
      'problem': 'Путь с пробелом режется.', 'why_it_matters': 'Ссылка считается битой.',
      'fix_guidance': 'Взять путь в кавычки.', 'evidence': ['a.sh:3'],
      'cause': 'В `a.sh:3` переменная без кавычек.', 'verify': 'Запустить с путём `a b`.'}
COMMENT = '''**P1 · Стандарты: Падает на пробеле**

Путь с пробелом режется. Ссылка считается битой.

**Исправление:** Взять путь в кавычки.

<details><summary>Причина и проверка</summary>

**Причина:** В `a.sh:3` переменная без кавычек.

**Проверка:** Запустить с путём `a b`.

**Основание:** `a.sh:3`

</details>'''
NO_SPEC = '⚠️ Задача для PR не найдена: спецификация не проверялась.'


def report(status='complete', standards=None, spec=None):
    axes = {'standards': {'axis': 'standards', 'status': 'complete', 'summary': 'Проверено.',
                          'findings': standards or []}}
    axes['spec'] = spec if spec is not None else {'status': 'skipped', 'reason': 'No spec provided.'}
    return {'status': status, 'axes': axes, 'errors': [] if status == 'complete' else ['standards: boom']}


class TaskKey(unittest.TestCase):
    def test_from_orchestrator_branch(self):
        self.assertEqual(mr.task_key('bb/orch-joop-2-env_5n3b2m56cm', ''), 'JOOP-2')
        self.assertEqual(mr.task_key('bb/orch-or11-8-env_3pqfbzvm9s', ''), 'OR11-8')

    def test_from_body_when_branch_has_none(self):
        self.assertEqual(mr.task_key('feature/x', 'Задача: CAGE3-6\n'), 'CAGE3-6')

    def test_none(self):
        self.assertIsNone(mr.task_key('feature/x', 'без задачи'))


class Standards(unittest.TestCase):
    def test_reads_existing_nonempty_files_in_order(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'CLAUDE.md').write_text('claude rules')
            Path(d, 'AGENTS.md').write_text('agent rules')
            Path(d, 'CONTRIBUTING.md').write_text('  \n')
            self.assertEqual(mr.read_standards(d), [
                {'source': 'AGENTS.md', 'content': 'agent rules'},
                {'source': 'CLAUDE.md', 'content': 'claude rules'}])


class Request(unittest.TestCase):
    def test_spec_and_fields(self):
        req = mr.build_request('/wt', 'main', 'roba364/joop', 7, 'JOOP-2', 'Описание задачи',
                               [{'source': 'AGENTS.md', 'content': 'x'}], '', None)
        self.assertEqual(req['cwd'], '/wt')
        self.assertEqual(req['base_ref'], 'origin/main')
        self.assertEqual(req['upstream_base'], 'origin/main')
        self.assertEqual(req['spec'], {'source': 'orchestrator task JOOP-2', 'content': 'Описание задачи'})
        self.assertEqual(req['standards'], [{'source': 'AGENTS.md', 'content': 'x'}])
        self.assertIn('на русском', req['task'])
        self.assertNotIn('model', req)

    def test_base_ref_is_the_merge_base_when_given(self):
        req = mr.build_request('/wt', 'main', 'r/x', 1, None, '', [], '', None, base_ref='abc123')
        self.assertEqual(req['base_ref'], 'abc123')
        self.assertEqual(req['upstream_base'], 'origin/main')

    def test_no_spec_is_null(self):
        req = mr.build_request('/wt', 'main', 'r/x', 1, None, '', [], '', None)
        self.assertIsNone(req['spec'])

    def test_repeat_round_adds_previous_findings(self):
        req = mr.build_request('/wt', 'main', 'r/x', 1, None, '', [], '- `a.sh:3` — старое', 'abc123')
        self.assertIn('abc123', req['task'])
        self.assertIn('старое', req['task'])


    def test_repeat_round_request_carries_the_delta_diff(self):
        with tempfile.TemporaryDirectory() as d:
            git = lambda *a: subprocess.run(['git', '-C', d, '-c', 'user.name=t', '-c', 'user.email=t@t', *a],
                                            check=True, capture_output=True, text=True).stdout.strip()
            git('init', '-q')
            shas = []
            for text in ('one\n', 'two\n'):
                Path(d, 'a.txt').write_text(text)
                git('add', '.')
                git('commit', '-qm', text.strip())
                shas.append(git('rev-parse', 'HEAD'))
            base = ['request', '--cwd', d, '--base', 'main', '--repo', 'r/x', '--pr', '1', '--out', f'{d}/r.json']
            read = lambda: json.loads(Path(d, 'r.json').read_text())
            mr.main([*base, '--last', shas[0]])
            self.assertIn('+two', read()['delta_diff'])
            mr.main([*base, '--last', shas[1], '--same-head'])
            self.assertNotIn('delta_diff', read())
            mr.main(base)
            self.assertNotIn('delta_diff', read())


class Decide(unittest.TestCase):
    def test_no_findings_approves(self):
        d = mr.decide(report(), 'h1')
        self.assertEqual(d['outcome'], 'approve')
        self.assertEqual(d['payload']['event'], 'APPROVE')
        self.assertEqual(d['payload']['commit_id'], 'h1')

    def test_findings_request_changes_with_inline_comments(self):
        spec = {'axis': 'spec', 'status': 'complete', 'summary': 'Есть пробел.', 'findings': [dict(RU, line=9)]}
        d = mr.decide(report(standards=[RU], spec=spec), 'h1')
        self.assertEqual(d['outcome'], 'changes')
        self.assertEqual(d['count'], 2)
        p = d['payload']
        self.assertEqual(p['event'], 'REQUEST_CHANGES')
        self.assertEqual([(c['path'], c['line'], c['side']) for c in p['comments']], [('a.sh', 3, 'RIGHT'), ('a.sh', 9, 'RIGHT')])
        self.assertEqual(p['comments'][0]['body'], COMMENT)

    def test_body_fallback_lists_findings_without_comments(self):
        d = mr.decide(report(standards=[RU]), 'h1', inline=False)
        self.assertNotIn('comments', d['payload'])
        self.assertIn('a.sh:3', d['payload']['body'])
        self.assertIn(COMMENT, d['payload']['body'])

    def test_a_finding_without_cause_or_check_is_published_without_these_sections(self):
        bare = {k: v for k, v in RU.items() if k != 'cause'}
        body = mr.decide(report(standards=[dict(bare, verify=' ')]), 'h1')['payload']['comments'][0]['body']
        self.assertEqual(re.findall(r'\*\*(\w+):\*\*', body), ['Исправление', 'Основание'])
        plain = dict(bare, verify='', evidence=[])
        self.assertNotIn('<details>', mr.decide(report(standards=[plain]), 'h1')['payload']['comments'][0]['body'])

    def test_a_line_outside_the_diff_moves_to_the_nearest_diff_line_and_names_its_place(self):
        lines = {'a.sh': [range(10, 17), range(40, 47)]}
        far = [dict(RU, line=n) for n in (3, 12, 20, 38, 90)]
        payload = mr.decide(report(standards=far), 'h1', lines=lines)['payload']
        self.assertEqual([c['line'] for c in payload['comments']], [10, 12, 16, 40, 46])
        self.assertTrue(payload['comments'][0]['body'].endswith('Место: `a.sh:3`'))
        self.assertEqual(['Место:' in c['body'] for c in payload['comments']], [True, False, True, True, True])
        self.assertNotIn('Падает', payload['body'])

    def test_only_a_finding_in_a_file_outside_the_diff_goes_to_the_body(self):
        found = [RU, dict(RU, path='other.sh', title='Чужой файл')]
        payload = mr.decide(report(standards=found), 'h1', lines={'a.sh': [range(1, 9)]})['payload']
        self.assertEqual([c['path'] for c in payload['comments']], ['a.sh'])
        self.assertIn('Чужой файл', payload['body'])
        self.assertIn('Место: `other.sh:3`', payload['body'])
        self.assertNotIn('Падает на пробеле', payload['body'])

    def test_review_body_is_the_count_without_retelling_the_findings(self):
        data = report(standards=[dict(RU, title=f'Мелочь {n}', severity='low') for n in range(3)] + [RU])
        data['axes']['standards']['coverage'] = {'not_checked': ['Права не видны.']}
        self.assertEqual(mr.decide(data, 'h1')['payload']['body'], f'Замечаний: 4 (P1: 1, P3: 3).\n\n{NO_SPEC}')

    def test_approve_is_one_line(self):
        spec = {'axis': 'spec', 'status': 'complete', 'summary': 'Всё есть.', 'findings': []}
        self.assertEqual(mr.decide(report(spec=spec), 'h1')['payload']['body'], 'Замечаний нет.')
        self.assertEqual(mr.decide(report(), 'h1')['payload']['body'], f'Замечаний нет.\n\n{NO_SPEC}')

    def test_blocked_report_is_not_published(self):
        d = mr.decide(report(status='blocked'), 'h1')
        self.assertEqual(d['outcome'], 'blocked')
        self.assertIsNone(d['payload'])
        self.assertIn('boom', d['reason'])

    def test_incomplete_review_publishes_findings_but_never_approves(self):
        def incomplete(findings, errors=('standards: blocked: incomplete coverage',)):
            axis = {'axis': 'standards', 'status': 'blocked', 'incomplete': 'blocked: incomplete coverage', 'summary': 'Часть.', 'findings': findings}
            return {'status': 'blocked', 'errors': list(errors), 'axes': {'standards': axis, 'spec': {'status': 'skipped'}}}
        d = mr.decide(incomplete([RU]), 'h1')
        self.assertEqual((d['outcome'], d['count'], d['payload']['event']), ('changes', 1, 'REQUEST_CHANGES'))
        self.assertIn('не весь diff', d['payload']['body'])
        self.assertEqual(mr.decide(incomplete([]), 'h1')['outcome'], 'blocked')
        self.assertEqual(mr.decide(incomplete([RU], ('standards: x', 'HEAD moved')), 'h1')['outcome'], 'blocked')

    def test_english_finding_blocks(self):
        en = dict(RU, title='Breaks on space', problem='Path is cut.', why_it_matters='Link is broken.',
                  fix_guidance='Quote it.')
        d = mr.decide(report(standards=[en]), 'h1')
        self.assertEqual(d['outcome'], 'blocked')
        self.assertIn('русск', d['reason'])


class DiffLines(unittest.TestCase):
    def test_head_lines_of_each_hunk_with_context(self):
        with tempfile.TemporaryDirectory() as d:
            git = lambda *a: subprocess.run(['git', '-C', d, '-c', 'user.name=t', '-c', 'user.email=t@t', *a],
                                            check=True, capture_output=True, text=True).stdout.strip()
            git('init', '-q')
            old = [f'line {n}\n' for n in range(1, 41)]
            Path(d, 'файл с пробелом.txt').write_text(''.join(old))
            Path(d, 'gone.txt').write_text('x\n')
            git('add', '.')
            git('commit', '-qm', 'one')
            base = git('rev-parse', 'HEAD')
            old[9], old[29] = 'ten\n', 'thirty\n'
            Path(d, 'файл с пробелом.txt').write_text(''.join(old))
            Path(d, 'gone.txt').unlink()
            Path(d, 'new.txt').write_text('a\n')
            git('add', '-A')
            git('commit', '-qm', 'two')
            self.assertEqual(mr.diff_lines(d, base, git('rev-parse', 'HEAD')),
                             {'файл с пробелом.txt': [range(7, 14), range(27, 34)], 'new.txt': [range(1, 2)]})


class Cli(unittest.TestCase):
    def test_publish_cli_writes_payload_and_prints_outcome(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'review.json').write_text(json.dumps(report(standards=[RU])))
            out = Path(d, 'payload.json')
            res = subprocess.run([sys.executable, mr.__file__, 'publish', '--report', str(Path(d, 'review.json')),
                                  '--head', 'h1', '--out', str(out)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.split()[:2], ['changes', '1'])
            self.assertEqual(json.loads(out.read_text())['event'], 'REQUEST_CHANGES')

    def test_request_cli(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'AGENTS.md').write_text('rules')
            spec = Path(d, 'spec.txt')
            spec.write_text('Задача')
            out = Path(d, 'req.json')
            res = subprocess.run([sys.executable, mr.__file__, 'request', '--cwd', d, '--base', 'main',
                                  '--repo', 'r/x', '--pr', '3', '--key', 'JOOP-2', '--spec-file', str(spec),
                                  '--out', str(out)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            req = json.loads(out.read_text())
            self.assertEqual(req['spec']['content'], 'Задача')
            self.assertEqual(req['standards'][0]['source'], 'AGENTS.md')


APP = 'codex-reviewer-roba364[bot]'
COMMENTS = [
    {'id': 1, 'user': {'login': APP}, 'path': 'a.sh', 'line': 3, 'original_line': 3,
     'body': '**P2 · Стандарты: Падает на пробеле**\n\n**Проблема.** длинно', 'created_at': '2026-12-20T10:00:00Z'},
    {'id': 2, 'user': {'login': 'roba364'}, 'in_reply_to_id': 1,
     'body': 'Отклоняю: вне задачи, спека требует путь как есть.', 'created_at': '2026-12-20T10:05:00Z'},
    {'id': 3, 'user': {'login': APP}, 'path': 'b.sh', 'line': None, 'original_line': 7,
     'body': '**P3 · Стандарты: Дубль**', 'created_at': '2026-12-20T10:00:01Z'},
]
REVIEWS = [{'user': {'login': APP}, 'commit_id': 'h1', 'submitted_at': '2026-12-20T10:01:00Z'}]


class Previous(unittest.TestCase):
    def test_lists_app_findings_with_author_replies(self):
        text = mr.previous_findings(COMMENTS, APP)
        self.assertIn('`a.sh:3` — **P2 · Стандарты: Падает на пробеле**', text)
        self.assertNotIn('длинно', text)
        self.assertIn('Ответ roba364: Отклоняю: вне задачи', text)
        self.assertIn('`b.sh:7`', text)

    def test_reads_the_title_from_a_comment_in_the_new_format(self):
        text = mr.previous_findings([dict(COMMENTS[0], body=COMMENT)], APP)
        self.assertEqual(text, '- `a.sh:3` — **P1 · Стандарты: Падает на пробеле**')

    def test_names_the_real_place_of_a_comment_moved_to_a_diff_line(self):
        text = mr.previous_findings([dict(COMMENTS[0], body=COMMENT + '\n\nМесто: `a.sh:90`')], APP)
        self.assertEqual(text, '- `a.sh:90` — **P1 · Стандарты: Падает на пробеле**')

    def test_reply_pending_after_last_app_review(self):
        self.assertTrue(mr.reply_pending(COMMENTS, REVIEWS, APP, 'h1'))
        later = [dict(REVIEWS[0], submitted_at='2026-12-20T10:06:00Z')]
        self.assertFalse(mr.reply_pending(COMMENTS, later, APP, 'h1'))


class Brief(unittest.TestCase):
    def test_asks_for_the_fields_of_the_comment_template_and_short_text(self):
        text = mr.brief('r/x', 1, None, '', None)
        for word in ('cause', 'verify', 'coverage.not_checked', '1–2 предложения', 'не больше трёх'):
            self.assertIn(word, text)

    def test_previous_findings_ask_to_weigh_replies(self):
        text = mr.brief('r/x', 1, None, '- old', 'abc', same_head=False)
        self.assertIn('ответ', text.lower())
        self.assertIn('не поднимай', text)

    def test_same_head_round_reviews_only_previous_findings(self):
        text = mr.brief('r/x', 1, None, '- old', 'abc', same_head=True)
        self.assertIn('HEAD не изменился', text)
        self.assertIn('новых находок', text)


if __name__ == '__main__':
    unittest.main()
