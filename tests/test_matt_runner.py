import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
import claude_review as cr  # noqa: E402


class MattRunner(unittest.TestCase):
    def test_runner_comes_from_this_repository(self):
        root = Path(__file__).resolve().parent.parent
        self.assertEqual(cr.MATT_SCRIPTS, root / 'scripts' / 'matt')
        runner = cr._load('code_review', 'code_review.py')
        self.assertTrue(runner._STANDARDS and runner._SPEC)

    def test_a_checklist_named_after_the_repo_is_used(self):
        with tempfile.TemporaryDirectory() as d:
            scripts = Path(d, 'matt')
            shutil.copytree(cr.MATT_SCRIPTS, scripts)
            (scripts / 'review_checklists' / 'demo.md').write_text('- check X')
            (scripts / 'review_checklists' / 'd.mo.md').write_text('- another repo')
            repo = Path(d, 'repo')
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            subprocess.run(['git', '-C', str(repo), 'remote', 'add', 'origin', 'https://github.com/o/demo.git'], check=True)
            original, cr.MATT_SCRIPTS = cr.MATT_SCRIPTS, scripts
            try:
                runner = cr._load('code_review', 'code_review.py')
            finally:
                cr.MATT_SCRIPTS = original
            self.assertEqual(runner._repo_profile(str(repo)), 'demo')
            self.assertEqual(runner._checklist('demo')['content'], '- check X')


if __name__ == '__main__':
    unittest.main()
