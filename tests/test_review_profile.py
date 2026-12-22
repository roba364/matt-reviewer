import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


RUNNER = Path(__file__).resolve().parents[1] / 'scripts' / 'matt' / 'code_review.py'


def load(private_home='/nonexistent'):
    spec = importlib.util.spec_from_file_location('profile_runner', RUNNER)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {'MATT_REVIEWER_HOME': str(private_home)}):
        spec.loader.exec_module(module)
    return module


def private_home(test):
    """Runner-side checklists and wiki routes of two private repositories."""
    temp = tempfile.TemporaryDirectory()
    test.addCleanup(temp.cleanup)
    home = Path(temp.name)
    (home / 'review_checklists').mkdir()
    (home / 'review_checklists' / 'shop-app.md').write_text('- app checklist')
    (home / 'review_checklists' / 'shop-cms.md').write_text('- cms checklist')
    (home / 'standards_routes.json').write_text(json.dumps({'shop-cms': [
        {'pattern': '^(?!wiki/).*[.](?:ts|vue)$', 'pages': ['comments', 'testing', 'architecture']},
        {'pattern': '^app/', 'pages': ['ui', 'access']},
        {'pattern': '^server/api/', 'pages': ['api', 'access']}]}))
    return home


def graph(name, reasoning, model='claude-opus-5-6'):
    nodes = [{'id': n, 'providerId': 'claude-code', 'model': model, 'reasoningLevel': reasoning}
             for n in ('review', 'review_2', 'review_3', 'judge')]
    return json.dumps({'graph': {'id': name, 'nodes': nodes}})


class Repo:
    def __init__(self, remote=None):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.git('init', '-q')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'user.name', 'Fixture')
        if remote:
            self.git('remote', 'add', 'origin', remote)
        self.write('README.md', 'base\n')
        self.base = self.commit('base')

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.path), *args], text=True).strip()

    def write(self, path, text):
        target = self.path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message):
        self.git('add', '.')
        self.git('commit', '-qm', message)
        return self.git('rev-parse', 'HEAD')

    def prepare(self, module, **extra):
        return module.prepare_review({'cwd': str(self.path), 'base_ref': self.base,
                                      'spec': {'source': 'spec.md', 'content': 'spec'}, 'standards': [], **extra})


class Effort(unittest.TestCase):
    def setUp(self):
        self.r = load()

    def test_small_change_without_production_code_reviews_at_medium(self):
        repo = Repo()
        self.addCleanup(repo.temp.cleanup)
        repo.write('wiki/ui.md', '- rule\n')
        repo.write('src/__tests__/a.test.ts', 'it()\n')
        repo.commit('small docs and tests')
        prepared = repo.prepare(self.r)
        self.assertEqual(prepared['effort'], 'medium')
        self.assertEqual(prepared['reviewer']['graph'], 'matt-review-medium')

    def test_small_production_code_change_reviews_at_high(self):
        repo = Repo()
        self.addCleanup(repo.temp.cleanup)
        repo.write('app/components/Footer.vue', '<template><footer/></template>\n')
        repo.commit('small code')
        prepared = repo.prepare(self.r)
        self.assertEqual(prepared['effort'], 'high')
        self.assertEqual(prepared['reviewer']['graph'], 'matt-review')

    def test_regular_change_reviews_at_high(self):
        repo = Repo()
        self.addCleanup(repo.temp.cleanup)
        repo.write('src/a.ts', ''.join(f'export const a{n} = {n}\n' for n in range(120)))
        repo.commit('regular')
        prepared = repo.prepare(self.r)
        self.assertEqual(prepared['effort'], 'high')
        self.assertEqual(prepared['reviewer']['graph'], 'matt-review')

    def test_production_code_reviews_at_high_and_its_tests_alone_at_medium(self):
        repo = Repo('git@github.com:acme/shop-app.git')
        self.addCleanup(repo.temp.cleanup)
        repo.write('src/features/quiz/__tests__/a.test.ts', 'it()\n')
        repo.commit('tests only')
        self.assertEqual(repo.prepare(self.r)['effort'], 'medium')
        repo.write('src/features/quiz/a.ts', 'export const a = 1\n')
        repo.commit('code')
        prepared = repo.prepare(self.r)
        self.assertEqual(prepared['effort'], 'high')
        self.assertEqual(prepared['reviewer']['graph'], 'matt-review')

    def test_request_may_raise_effort_to_high_but_not_to_xhigh_or_choose_the_model(self):
        repo = Repo()
        self.addCleanup(repo.temp.cleanup)
        repo.write('src/a.ts', 'export const a = 1\n')
        repo.commit('small')
        self.assertEqual(repo.prepare(self.r, effort='high')['reviewer']['graph'], 'matt-review')
        for extra in ({'effort': 'xhigh'}, {'effort': 'ultra'}, {'model': 'claude-opus-5-6'}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                repo.prepare(self.r, **extra)


class CmsStandards(unittest.TestCase):
    def setUp(self):
        self.r = load(private_home(self))

    def repo(self):
        repo = Repo('https://github.com/acme/shop-cms.git')
        self.addCleanup(repo.temp.cleanup)
        pages = ('comments', 'testing', 'architecture', 'access', 'ui', 'api', 'extra')
        repo.write('wiki/Home.md', ''.join(f'- [{p}]({p}.md) — read when\n' for p in pages))
        for page in pages:
            repo.write(f'wiki/{page}.md', f'{page} rules\n')
        repo.base = repo.commit('wiki')
        return repo

    def test_page_diff_routes_access_and_ui_rules_from_head(self):
        repo = self.repo()
        repo.write('app/pages/x/y.vue', '<template/>\n')
        repo.commit('page')
        explicit = {'source': 'personal', 'content': 'keep'}
        sources = [entry['source'] for entry in repo.prepare(self.r, standards=[explicit])['request']['standards']]
        self.assertEqual(sources[0], 'personal')
        for page in ('comments', 'testing', 'architecture', 'access', 'ui'):
            self.assertIn(f'wiki/{page}.md', sources)
        self.assertNotIn('wiki/api.md', sources)

    def test_api_route_diff_routes_server_and_access_rules(self):
        repo = self.repo()
        repo.write('server/api/x.put.ts', 'export default 1\n')
        repo.commit('api')
        sources = [entry['source'] for entry in repo.prepare(self.r, standards=[])['request']['standards']]
        self.assertIn('wiki/api.md', sources)
        self.assertIn('wiki/access.md', sources)
        self.assertNotIn('wiki/ui.md', sources)

    def test_routed_page_missing_from_home_fails(self):
        repo = self.repo()
        repo.write('wiki/Home.md', '- [comments](comments.md)\n')
        repo.base = repo.commit('home without access')
        repo.write('app/pages/x.vue', '<template/>\n')
        repo.commit('page')
        with self.assertRaises(ValueError):
            repo.prepare(self.r, standards=[])


class Checklist(unittest.TestCase):
    def setUp(self):
        self.r = load(private_home(self))

    def test_app_review_carries_the_repo_checklist_into_the_standards_sources(self):
        repo = Repo('https://github.com/acme/shop-app.git')
        self.addCleanup(repo.temp.cleanup)
        repo.write('src/a.ts', 'export const a = 1\n')
        repo.commit('change')
        prepared = repo.prepare(self.r)
        expected = '- app checklist'
        self.assertEqual(prepared['checklist'], {'source': 'review checklist shop-app', 'content': expected})
        self.assertIn('review checklist shop-app', self.r._numbered(prepared, 'standards'))
        self.assertNotIn('review checklist shop-app', self.r._numbered({**prepared, 'request': {**prepared['request'], 'spec': {'source': 's', 'content': 'c'}}}, 'spec'))

    def test_cms_review_carries_the_cms_checklist(self):
        repo = Repo('git@github.com:acme/shop-cms.git')
        self.addCleanup(repo.temp.cleanup)
        repo.write('README.md', 'change\n')
        repo.commit('change')
        prepared = repo.prepare(self.r)
        expected = '- cms checklist'
        self.assertEqual(prepared['checklist'], {'source': 'review checklist shop-cms', 'content': expected})

    def test_other_repositories_get_no_checklist(self):
        repo = Repo('git@github.com:acme/other.git')
        self.addCleanup(repo.temp.cleanup)
        repo.write('src/a.ts', 'export const a = 1\n')
        repo.commit('change')
        self.assertIsNone(repo.prepare(self.r)['checklist'])

    def test_standards_contract_hunts_regressions_and_rechecks_prior_findings(self):
        for phrase in ('late responses', 'both cohorts', 'current clip', 'closed review thread', 'review checklist'):
            self.assertIn(phrase, self.r._STANDARDS)
        self.assertIn('P2', self.r._COMMON)


class Pin(unittest.TestCase):
    def setUp(self):
        self.r = load()

    def test_runs_the_graph_of_the_chosen_effort_only_when_pinned_to_the_review_model(self):
        exported = []
        def run(name, reasoning, model='claude-opus-5-6'):
            def inner(args):
                exported.append(args)
                return graph(name, reasoning, model)
            return inner
        self.r.assert_review_graph_pinned(run('matt-review', 'high'), graph='matt-review', effort='high')
        self.assertEqual(exported[-1], ['bb', 'graph-studio', 'export', 'matt-review'])
        for reasoning, model in (('medium', 'claude-opus-5-6'), ('high', 'gpt-6.1-sol')):
            with self.subTest(reasoning=reasoning, model=model), self.assertRaisesRegex(RuntimeError, 'claude-opus-5-6 reasoning high'):
                self.r.assert_review_graph_pinned(run('matt-review', reasoning, model), graph='matt-review', effort='high')


if __name__ == '__main__':
    unittest.main()
