import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
import claude_review as cr  # noqa: E402

ANSWERS = {'axis': 'standards', 'summary': 'Проверено.', 'findings': [], 'coverage': {'files': ['a.sh']}}


def job(axis='standards'):
    return {'axis': axis, 'cwd': '/wt', 'body': 'b', 'role_contract': 'rc', 'numbered_sources': {}, 'packet': {}}


class Transport(unittest.TestCase):
    def test_runs_claude_per_job_and_reads_answers(self):
        calls = []

        def fake(args, input, **kw):
            calls.append((args, input))
            answers = Path(kw['cwd']) / input.split('answers file `')[1].split('`')[0].split('/')[-1]
            answers.write_text(json.dumps(ANSWERS))
            return subprocess.CompletedProcess(args, 0, 'ok', '')

        with tempfile.TemporaryDirectory() as d:
            replies = cr.claude_transport({'standards': job(), 'spec': job('spec')}, Path(d), 'claude-opus-5-6', 'medium', run=fake)
            self.assertEqual(set(replies), {'standards', 'spec'})
            self.assertEqual(replies['standards']['answers'], ANSWERS)
            self.assertTrue(Path(d, 'standards.packet.json').is_file())
        args, prompt = calls[0]
        self.assertEqual(args[:6], ['claude', '-p', '--model', 'claude-opus-5-6', '--effort', 'medium'])
        self.assertIn('--restricted', args)
        self.assertEqual(args[args.index('--tools') + 1], 'Read,Grep,Glob,Write')
        self.assertRegex(args[args.index('--allowedTools') + 1], r'^Read,Grep,Glob,Edit\(//.+/(standards|spec)\.answers\.json\)$')
        self.assertIn('packet.json', prompt)
        self.assertIn('/wt', prompt)

    def test_packet_has_no_multi_line_strings(self):
        fake = lambda args, input, **kw: subprocess.CompletedProcess(args, 1, '', '')
        with tempfile.TemporaryDirectory() as d:
            cr.claude_transport({'standards': {**job(), 'packet': {'diff': 'a\nb', 'n': [1, 'x']}}}, Path(d), 'm', 'medium', run=fake)
            packet = json.loads(Path(d, 'standards.packet.json').read_text())
        self.assertEqual(packet['packet'], {'diff': ['a', 'b'], 'n': [1, 'x']})

    def test_missing_answers_is_an_error(self):
        fake = lambda args, input, **kw: subprocess.CompletedProcess(args, 1, '', 'boom')
        with tempfile.TemporaryDirectory() as d:
            reply = cr.claude_transport({'standards': job()}, Path(d), 'm', 'high', run=fake)['standards']
        self.assertIsNone(reply['answers'])
        self.assertIn('exit 1: boom', reply['error'])

    def test_timeout_is_an_error(self):
        def fake(args, input, **kw):
            raise subprocess.TimeoutExpired(args, kw.get('timeout'))
        with tempfile.TemporaryDirectory() as d:
            reply = cr.claude_transport({'standards': job()}, Path(d), 'm', 'high', run=fake)['standards']
        self.assertIsNone(reply['answers'])
        self.assertIn('timed out', reply['error'])


if __name__ == '__main__':
    unittest.main()
