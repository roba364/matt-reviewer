import copy
import importlib.util
import json
import re
import tempfile
import unittest
from pathlib import Path


MODULE = Path(__file__).resolve().parents[1] / 'scripts' / 'matt' / 'review_output.py'


def finding(axis, number):
    return {'path': f'{axis}/file{number}.py', 'line': number + 10,
            'severity': 'high', 'title': f'{axis} issue {number}',
            'problem': 'problem ' * 600 + f'PROBLEM_TAIL_{axis}_{number}',
            'why_it_matters': 'matters', 'fix_guidance': 'fix ' * 600 + f'FIX_TAIL_{axis}_{number}',
            'evidence': {'detail': f'EVIDENCE_TAIL_{axis}_{number}'}, 'extra': [number]}


def report():
    def axis(name):
        return {'axis': name, 'status': 'complete', 'summary': 'done', 'body': 'done',
                'findings': [finding(name, i) for i in range(4)],
                'requested': {'model': 'requested-model', 'effort': 'high'},
                'observed': {'models': [], 'effort': None}, 'telemetry_status': 'unavailable',
                'receipt': None, 'raw': None, 'coverage': {}}
    return {'status': 'complete', 'prepared': {'request': {'task': 'task', 'spec': 'spec',
            'standards': 'standards', 'extra': {'x': 1}},
            'identity': {'base': 'base', 'head': 'head', 'merge_base': 'merge'},
            'reviewer': {'provider': 'provider', 'model': 'requested-model', 'effort': 'high', 'read_only': True}},
            'axes': {'standards': axis('standards'), 'spec': axis('spec')},
            'errors': [], 'other_context': {'nested': ['keep', {'tail': 'LAST_CONTEXT'}]}}


class ReviewOutputTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(MODULE.is_file(), f'Public module missing: {MODULE}')
        spec = importlib.util.spec_from_file_location('review_output', MODULE)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        for name in ('render_summary', 'write_report'):
            self.assertTrue(callable(getattr(self.module, name, None)), f'Public function missing: {name}')

    def test_o1_structured_ordered_findings_and_unmodified_input(self):
        value = report()
        for axis in ('standards', 'spec'):
            value['axes'][axis]['findings'] = [finding(axis, i) for i in range(7)]
            for item in value['axes'][axis]['findings']:
                item.update(problem='The cache retains stale entries after updates.',
                            why_it_matters='Readers can see outdated account balances.',
                            fix_guidance='Invalidate the cache after a successful update.',
                            evidence={'detail': 'The update handler never calls invalidate.'})
        original = copy.deepcopy(value)
        text = self.module.render_summary(value, '/tmp/review.json')
        self.assertEqual(value, original)
        for heading in ('## 🎯 Главное', '## 🎯 Цель и границы', '## ✅ Проверка',
                        '## ⚠️ Не проверено', '## 🔗 Источники', '## ➡️ Дальше'):
            self.assertIn(heading, text)
        self.assertIn('base', text)
        self.assertIn('head', text)
        self.assertRegex(text, r'(?m)^### .*Standards')
        self.assertRegex(text, r'(?m)^### .*Spec')
        for axis in ('standards', 'spec'):
            for i in range(5):
                self.assertIn(f'{axis}/file{i}.py:{i + 10}', text)
                self.assertIn(f'{axis} issue {i}', text)
                if i:
                    self.assertLess(text.index(f'{axis} issue {i-1}'), text.index(f'{axis} issue {i}'))
            self.assertNotIn(f'{axis} issue 5', text)
            self.assertNotIn(f'{axis} issue 6', text)
        self.assertGreaterEqual(len(re.findall(r'\b2\b', text)), 2)
        self.assertIn('/tmp/review.json', text)
        for detail in ('high', 'The cache retains stale entries after updates.',
                       'Readers can see outdated account balances.',
                       'Invalidate the cache after a successful update.',
                       'The update handler never calls invalidate.'):
            self.assertIn(detail, text)
        self.assertNotRegex(text, r'(?m)^[^\n]+\n## ')

    def test_normal_finding_preserves_actionable_details(self):
        value = report()
        for axis in ('standards', 'spec'):
            value['axes'][axis]['findings'] = [{
                'path': 'src/cache.py', 'line': 42, 'severity': 'high',
                'title': 'Stale balances', 'problem': 'Updates leave the cache stale.',
                'why_it_matters': 'Customers see an outdated balance.',
                'fix_guidance': 'Invalidate the cache after updates.',
                'evidence': {'detail': 'The handler never calls invalidate.'}}]
        text = self.module.render_summary(value, '/tmp/review.json')
        for detail in ('high', 'src/cache.py:42', 'Stale balances',
                       'Updates leave the cache stale.', 'Customers see an outdated balance.',
                       'Invalidate the cache after updates.', 'The handler never calls invalidate.'):
            self.assertIn(detail, text)

    def test_scope_lists_sources_and_report_retains_full_request(self):
        value = report()
        request = value['prepared']['request']
        request.update(task='TASK_INSTRUCTION ' * 100,
                       spec={'source': 'requirements.md', 'content': 'SECRET_SPEC_CONTENT ' * 100},
                       standards=[{'source': 'standards.md', 'content': 'SECRET_STANDARD_CONTENT ' * 100}])
        with tempfile.TemporaryDirectory() as root:
            paths = self.module.write_report(value, root)
            self.assertEqual(json.loads(Path(paths['report']).read_text()), value)
            scope = Path(paths['summary']).read_text().split('## 🎯 Цель и границы', 1)[1].split('## ✅ Проверка', 1)[0]
            self.assertIn('requirements.md', scope)
            self.assertIn('standards.md', scope)
            for raw in ("'source':", "'content':", 'SECRET_SPEC_CONTENT', 'SECRET_STANDARD_CONTENT', 'TASK_INSTRUCTION ' * 10):
                self.assertNotIn(raw, scope)

    def test_normal_length_actionable_paragraphs_are_complete(self):
        value = report()
        paragraph = ('The update handler writes a new balance without invalidating the shared cache. '
                     'Concurrent readers continue to receive the previous value until the entry expires, '
                     'so customers can make decisions based on stale information. Invalidate the cache '
                     'after the database transaction commits and cover the concurrent read in a regression test. '
                     'This also prevents the stale entry from being restored by a delayed request.')
        self.assertGreater(len(paragraph), 350)
        item = finding('standards', 0)
        item.update(problem=paragraph, why_it_matters=paragraph, fix_guidance=paragraph)
        value['axes']['standards']['findings'] = [item]
        text = self.module.render_summary(value, '/tmp/review.json')
        self.assertEqual(text.count(paragraph), 3)

    def test_errors_are_visible(self):
        value = report()
        value['status'] = 'blocked'
        value['errors'] = ['RUNNER_ERROR_UNIQUE']
        self.assertIn('RUNNER_ERROR_UNIQUE', self.module.render_summary(value, '/tmp/review.json'))

    def test_empty_axes_are_explicit(self):
        value = report()
        for axis in ('standards', 'spec'):
            value['axes'][axis]['findings'] = []
        text = self.module.render_summary(value, '/tmp/review.json')
        for section in re.split(r'(?m)^### ', text)[1:]:
            if re.match(r'(?:.*\b)?(?:Standards|Spec)\b', section, re.I):
                self.assertRegex(section.lower(), r'находок нет|нет находок|no findings')
        self.assertRegex(text, r'(?im)^### .*standards')
        self.assertRegex(text, r'(?im)^### .*spec')

    def test_o2_and_o6_roundtrip_and_link_with_spaces(self):
        value = report()
        original = copy.deepcopy(value)
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / 'directory with spaces'
            paths = self.module.write_report(value, str(output))
            expected_report = str(output / 'review.json')
            expected_summary = str(output / 'summary.txt')
            self.assertEqual(paths, {'report': expected_report, 'summary': expected_summary})
            self.assertEqual(json.loads(Path(expected_report).read_text(encoding='utf-8')), original)
            text = Path(expected_summary).read_text(encoding='utf-8')
            self.assertEqual(text, self.module.render_summary(value, expected_report))
            self.assertTrue(f'(<{expected_report}>)' in text or f'({expected_report.replace(" ", "%20")})' in text,
                            'Markdown link must support spaces')
            self.assertEqual(value, original)
            self.assertEqual(sorted(p.name for p in output.iterdir()), ['review.json', 'summary.txt'])

    def test_o3_blocked_axis_is_not_clean_when_overall_complete(self):
        value = report()
        value['axes']['standards'] = {'axis': 'standards', 'status': 'blocked', 'reason': 'BLOCK_REASON'}
        text = self.module.render_summary(value, '/tmp/review.json')
        self.assertRegex(text.lower(), r'blocked|заблок|блокир|недоступ')
        self.assertIn('BLOCK_REASON', text)

    def test_o4_skipped_spec_is_explicit_and_count_unknown(self):
        value = report()
        value['axes']['spec'] = {'axis': 'spec', 'status': 'skipped', 'reason': 'NO_SPEC'}
        text = self.module.render_summary(value, '/tmp/review.json')
        self.assertRegex(text.lower(), r'skipped|пропущ|не провер')
        self.assertIn('NO_SPEC', text)

    def test_o5_requested_settings_and_unknown_telemetry(self):
        text = self.module.render_summary(report(), '/tmp/review.json')
        self.assertIn('requested-model', text)
        self.assertIn('high', text)
        self.assertRegex(text.lower(), r'запрош|задан|requested')
        self.assertRegex(text.lower(), r'неизвест|недоступ|не подтверж|нет данных|unavailable|unknown|unverified')
        self.assertNotRegex(text.lower(), r'(?:подтвержден[аоы]?|verified|confirmed)\s*[:—-]?\s*requested-model')

    def test_o7_existing_file_never_overwritten_or_partially_replaced(self):
        for existing in ('review.json', 'summary.txt'):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as root:
                output = Path(root)
                (output / existing).write_text('USER DATA', encoding='utf-8')
                with self.assertRaises(ValueError):
                    self.module.write_report(report(), str(output))
                self.assertEqual((output / existing).read_text(encoding='utf-8'), 'USER DATA')
                self.assertEqual([p.name for p in output.iterdir()], [existing])

    def test_invalid_report_does_not_create_success_artifacts(self):
        with tempfile.TemporaryDirectory() as root:
            value = report()
            value['other_context'] = object()
            with self.assertRaises((TypeError, ValueError)):
                self.module.write_report(value, root)
            self.assertFalse((Path(root) / 'review.json').exists())
            self.assertFalse((Path(root) / 'summary.txt').exists())


if __name__ == '__main__':
    unittest.main()
