import importlib.util, importlib.machinery, json, os, pathlib, subprocess, tempfile, unittest
SOURCE = pathlib.Path(os.environ.get('REVIEW_SOURCE', str(pathlib.Path(__file__).resolve().parents[1] / 'scripts/matt/code_review.py')))
spec = importlib.util.spec_from_loader('review', importlib.machinery.SourceFileLoader('review', str(SOURCE)))
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)

class Freshness(unittest.TestCase):

    def test_diverged_accepted_base_refuses_and_preserves_tree(self):
        with tempfile.TemporaryDirectory() as d:

            def git(*a):
                return subprocess.check_output(['git', '-C', d, *a], text=True).strip()
            git('init', '-q')
            git('config', 'user.email', 'fixture@example.invalid')
            git('config', 'user.name', 'Fixture')
            p = pathlib.Path(d) / 'file'
            p.write_text('root')
            git('add', '.')
            git('commit', '-qm', 'root')
            root = git('rev-parse', 'HEAD')
            p.write_text('accepted base')
            git('commit', '-qam', 'base')
            base = git('rev-parse', 'HEAD')
            git('checkout', '--detach', root)
            p.write_text('topic')
            git('commit', '-qam', 'topic')
            head = git('rev-parse', 'HEAD')
            before = git('status', '--porcelain')
            with self.assertRaisesRegex(ValueError, 'accepted base.*head=.*base=.*merge_base='):
                r.prepare_review(dict(cwd=d, base_ref=base, spec=None, standards=[]))
            self.assertEqual(head, git('rev-parse', 'HEAD'))
            self.assertEqual(before, git('status', '--porcelain'))

class Standards(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(setattr, r, 'ROUTES', r.ROUTES)
        r.ROUTES = pathlib.Path(temp.name, 'standards_routes.json')
        r.ROUTES.write_text(json.dumps({'shop-app': [{'pattern': '^src/features/(?:[^/]+/)+components/',
                                                      'pages': ['page-a', 'page-b']}]}))

    def test_ui_diff_adds_full_head_pages_and_retains_explicit(self):
        with tempfile.TemporaryDirectory() as d:

            def git(*a):
                return subprocess.check_output(['git', '-C', d, *a], text=True).strip()
            git('init', '-q')
            git('config', 'user.email', 'fixture@example.invalid')
            git('config', 'user.name', 'Fixture')
            git('remote', 'add', 'origin', 'git@github.com:acme/shop-app.git')
            w = pathlib.Path(d) / 'wiki'
            w.mkdir()
            (w / 'Home.md').write_text('[UI](page-a.md) — read when component\n[Analytics](page-b.md) — read when B\n')
            (w / 'page-a.md').write_text('UI full rule')
            (w / 'page-b.md').write_text('Global control full rule')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            p = pathlib.Path(d) / 'src/features/home/nested/components/Tile.tsx'
            p.parent.mkdir(parents=True)
            p.write_text('export const Tile = 1')
            git('add', '.')
            git('commit', '-qm', 'UI')
            explicit = {'source': 'personal', 'content': 'Keep explicit'}
            result = r.prepare_review(dict(cwd=d, base_ref=base, spec=None, standards=[explicit]))
            self.assertEqual(result['request']['standards'], [explicit, {'source': 'wiki/page-a.md', 'content': 'UI full rule'}, {'source': 'wiki/page-b.md', 'content': 'Global control full rule'}])
            (w / 'page-b.md').write_text('uncommitted stale content')
            git('checkout', '--', 'wiki/page-b.md')
            packet = result['request']['standards']
            duplicate = r.prepare_review(dict(cwd=d, base_ref=base, spec=None, standards=packet))
            self.assertEqual(duplicate['request']['standards'], packet)
            git('rm', 'wiki/page-b.md')
            git('commit', '-qm', 'missing required page')
            with self.assertRaises(ValueError):
                r.prepare_review(dict(cwd=d, base_ref=base, spec=None, standards=[]))

class AcceptedBase(unittest.TestCase):

    def test_contains_and_missing_base(self):
        with tempfile.TemporaryDirectory() as d:

            def git(*a):
                return subprocess.check_output(['git', '-C', d, *a], text=True).strip()
            git('init', '-q')
            git('config', 'user.email', 'fixture@example.invalid')
            git('config', 'user.name', 'Fixture')
            p = pathlib.Path(d) / 'unrelated.txt'
            p.write_text('base')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            git('remote', 'add', 'origin', 'git@github.com:acme/shop-app.git')
            p.write_text('topic')
            git('commit', '-qam', 'topic')
            head = git('rev-parse', 'HEAD')
            result = r.prepare_review(dict(cwd=d, base_ref=base, spec=None, standards=[]))
            self.assertEqual(result['identity'], {'base': base, 'head': head, 'merge_base': base})
            self.assertEqual(result['request']['standards'], [])
            with self.assertRaises(ValueError):
                r.prepare_review(dict(cwd=d, base_ref='missing-base', spec=None, standards=[]))
            self.assertEqual(git('rev-parse', 'HEAD'), head)
            self.assertEqual(git('status', '--porcelain'), '')
if __name__ == '__main__':
    unittest.main()
