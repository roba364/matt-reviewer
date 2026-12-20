import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
import codex_review as cr  # noqa: E402

ANSWERS = {'axis': 'standards', 'summary': 'Проверено.', 'findings': [], 'coverage': {'files': ['a.sh']}}


def job(axis='standards'):
    return {'axis': axis, 'cwd': '/wt', 'body': 'b', 'role_contract': 'rc', 'numbered_sources': {}, 'packet': {}}


class Transport(unittest.TestCase):
    def test_runs_codex_per_job_and_reads_answers(self):
        calls = []

        def fake(args, input, **kw):
            calls.append((args, input))
            answers = Path(args[args.index('-C') + 1]) / input.split('answers file `')[1].split('`')[0].split('/')[-1]
            answers.write_text(json.dumps(ANSWERS))
            return subprocess.CompletedProcess(args, 0, 'ok', '')

        with tempfile.TemporaryDirectory() as d:
            replies = cr.codex_transport({'standards': job(), 'spec': job('spec')}, Path(d), 'gpt-6.2-sol', 'high', run=fake)
            self.assertEqual(set(replies), {'standards', 'spec'})
            self.assertEqual(replies['standards']['answers'], ANSWERS)
            self.assertTrue(Path(d, 'standards.packet.json').is_file())
        args, prompt = calls[0]
        self.assertEqual(args[:2], ['codex', 'exec'])
        self.assertIn('gpt-6.2-sol', args)
        self.assertIn('model_reasoning_effort="high"', args)
        self.assertIn('workspace-write', args)
        self.assertIn('packet.json', prompt)
        self.assertIn('/wt', prompt)

    def test_codex_command_prefix(self):
        calls = []

        def fake(args, input, **kw):
            calls.append(args)
            return subprocess.CompletedProcess(args, 1, '', '')
        with tempfile.TemporaryDirectory() as d:
            cr.codex_transport({'standards': job()}, Path(d), 'm', 'high', run=fake,
                               command='/usr/bin/arch -arm64 codex')
        self.assertEqual(calls[0][:4], ['/usr/bin/arch', '-arm64', 'codex', 'exec'])

    def test_missing_answers_is_an_error(self):
        fake = lambda args, input, **kw: subprocess.CompletedProcess(args, 1, '', 'boom')
        with tempfile.TemporaryDirectory() as d:
            reply = cr.codex_transport({'standards': job()}, Path(d), 'm', 'high', run=fake)['standards']
        self.assertIsNone(reply['answers'])
        self.assertIn('exit 1', reply['error'])

    def test_timeout_is_an_error(self):
        def fake(args, input, **kw):
            raise subprocess.TimeoutExpired(args, kw.get('timeout'))
        with tempfile.TemporaryDirectory() as d:
            reply = cr.codex_transport({'standards': job()}, Path(d), 'm', 'high', run=fake)['standards']
        self.assertIsNone(reply['answers'])
        self.assertIn('timed out', reply['error'])


if __name__ == '__main__':
    unittest.main()
