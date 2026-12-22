"""Matt two-axis review with `claude -p` as the transport instead of Graph Studio.

Uses the Matt runner (code_review.py) for preparation, role contracts, validation and the report;
only the step that runs the reviewers is replaced: one `claude -p` per axis job, in parallel.
Usage: claude_review.py --request-file <json> --output-dir <dir>
"""
import argparse
import importlib.util
import json
import os
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# The Matt runner: review criteria, role contracts, validation, report and per-repo checklists.
MATT_SCRIPTS = Path(__file__).resolve().parent / 'matt'
JOB_TIMEOUT = 25 * 60
MERGE_TIMEOUT = 8 * 60
CLAUDE_CMD = os.environ.get('CLAUDE_CMD', 'claude')
REVIEW_MODEL = {'providerId': 'claude-code', 'model': 'claude-opus-5-6'}
REVIEW_EFFORT = 'medium'


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, MATT_SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _by_line(value):
    """Multi-line strings as lists of lines: the Read tool pages by line and cannot page one huge line."""
    if isinstance(value, dict):
        return {key: _by_line(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_by_line(item) for item in value]
    return value.split('\n') if isinstance(value, str) and '\n' in value else value


def claude_transport(jobs, work, model, effort, run=subprocess.run, timeout=JOB_TIMEOUT, command=None):
    work = Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)

    def one(name, job):
        packet = work / f'{name}.packet.json'
        answers = work / f'{name}.answers.json'
        packet.write_text(json.dumps(_by_line(job), ensure_ascii=False, indent=2), encoding='utf-8')
        answers.unlink(missing_ok=True)
        prompt = (f'You are a read-only code reviewer for one axis of a pinned review. Read the whole packet file `{packet}`, '
                  'page by page to its last line: it holds the pinned diff, commits, standards, spec, '
                  'the task brief (`packet.review.request.task`) and your role contract (`role_contract`, `body`). '
                  'Multi-line texts in it are arrays of lines. '
                  'On a repeat round `packet.review.request.delta_diff` is the diff since the last review. '
                  f'The repository checkout at the reviewed HEAD is `{job["cwd"]}`; read the code there and change nothing. '
                  f'Write your answers file `{answers}` exactly as the role contract says; it is the only file you write. '
                  'Follow the task brief, including its language requirement.')
        if name == 'merge':
            prompt = (f'You merge duplicate findings of a finished code review. Read the whole packet file `{packet}`, page by page '
                      'to its last line: it holds the findings and your role contract (`role_contract`). '
                      'Multi-line texts in it are arrays of lines. '
                      f'The repository checkout at the reviewed HEAD is `{job["cwd"]}`; change nothing in it. '
                      f'Write your answers file `{answers}` exactly as the role contract says; it is the only file you write.')
        # No shell, no network, no user settings, hooks or MCP: the diff under review is untrusted input.
        args = [*shlex.split(command or CLAUDE_CMD), '-p', '--model', model, '--effort', effort,
                '--restricted', '--safe-mode', '--strict-mcp-config', '--no-session-persistence',
                '--tools', 'Read,Grep,Glob,Write', '--allowedTools', f'Read,Grep,Glob,Edit(/{answers})',
                '--add-dir', job['cwd']]
        try:
            process = run(args, input=prompt, text=True, capture_output=True, timeout=timeout, cwd=work)
        except subprocess.TimeoutExpired:
            return name, {'answers': None, 'error': f'claude timed out after {timeout} s'}
        log = (process.stdout or '') + (process.stderr or '')
        (work / f'{name}.log').write_text(log, encoding='utf-8')
        try:
            return name, {'answers': json.loads(answers.read_text(encoding='utf-8')), 'run_id': None}
        except (OSError, ValueError) as exc:
            said = ' '.join(log.split())[-200:]
            return name, {'answers': None, 'error': f'claude exit {process.returncode}: {said}; no answers in {answers}: {exc}'}

    with ThreadPoolExecutor(max_workers=len(jobs) or 1) as pool:
        return dict(pool.map(lambda item: one(*item), jobs.items()))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--request-file', required=True)
    parser.add_argument('--output-dir', required=True)
    args = parser.parse_args(argv)
    runner = _load('code_review', 'code_review.py')
    output = _load('review_output', 'review_output.py')
    runner.REVIEW_MODEL = REVIEW_MODEL  # the report names the model that reviewed
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    try:
        request = json.loads(Path(args.request_file).read_text(encoding='utf-8'))
        prepared = runner.prepare_review({**request, 'effort': REVIEW_EFFORT})
    except (ValueError, OSError) as exc:
        print(f'Review failed: {exc}', file=sys.stderr)
        return 1
    report = runner.execute_review(prepared, transport=lambda jobs: claude_transport(
        jobs, out / 'claude-io', REVIEW_MODEL['model'], prepared['effort']), merge=lambda job: claude_transport(
        {'merge': job}, out / 'claude-io', REVIEW_MODEL['model'], prepared['effort'], timeout=MERGE_TIMEOUT)['merge'])
    paths = output.write_report(report, out)
    print(f"Review {report['status']}: {paths['report']}")
    return 0 if report['status'] == 'complete' else 1


if __name__ == '__main__':
    sys.exit(main())
