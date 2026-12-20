"""Matt two-axis review with `codex exec` as the transport instead of Graph Studio.

Uses the Matt runner (code_review.py) for preparation, role contracts, validation and the report;
only the step that runs the reviewers is replaced: one `codex exec` per axis job, in parallel.
Usage: codex_review.py --request-file <json> --output-dir <dir>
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

# A snapshot of the Matt runner outside ~/Desktop: macOS asks every runner for Desktop access and blocks the folder until answered.
MATT_SCRIPTS = Path(os.environ.get('MATT_SCRIPTS', '~/.codex-review/matt/scripts')).expanduser()
JOB_TIMEOUT = 25 * 60
# Command that starts the Codex CLI; on Apple silicon with an Intel python use '/usr/bin/arch -arm64 codex'.
CODEX_CMD = os.environ.get('CODEX_CMD', 'codex')


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, MATT_SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def codex_transport(jobs, work, model, effort, run=subprocess.run, timeout=JOB_TIMEOUT, command=None):
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)

    def one(name, job):
        packet = work / f'{name}.packet.json'
        answers = work / f'{name}.answers.json'
        packet.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding='utf-8')
        answers.unlink(missing_ok=True)
        prompt = (f'You are a read-only code reviewer for one axis of a pinned review. Read the packet file `{packet}`: '
                  'it holds the pinned diff, commits, standards, spec, the task brief (`packet.review.request.task`) '
                  'and your role contract (`role_contract`, `body`). '
                  f'The repository checkout at the reviewed HEAD is `{job["cwd"]}`; read the code there and change nothing. '
                  f'Write your answers file `{answers}` exactly as the role contract says; it is the only file you write. '
                  'Follow the task brief, including its language requirement.')
        args = [*shlex.split(command or CODEX_CMD), 'exec', '--skip-git-repo-check', '--sandbox', 'workspace-write', '-C', str(work),
                '-m', model, '-c', f'model_reasoning_effort="{effort}"', '-']
        try:
            process = run(args, input=prompt, text=True, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return name, {'answers': None, 'error': f'codex exec timed out after {timeout} s'}
        (work / f'{name}.log').write_text((process.stdout or '') + (process.stderr or ''), encoding='utf-8')
        try:
            return name, {'answers': json.loads(answers.read_text(encoding='utf-8')), 'run_id': None}
        except (OSError, ValueError) as exc:
            return name, {'answers': None, 'error': f'codex exec exit {process.returncode}; no answers in {answers}: {exc}'}

    with ThreadPoolExecutor(max_workers=len(jobs) or 1) as pool:
        return dict(pool.map(lambda item: one(*item), jobs.items()))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--request-file', required=True)
    parser.add_argument('--output-dir', required=True)
    args = parser.parse_args(argv)
    runner = _load('code_review', 'code_review.py')
    output = _load('review_output', 'review_output.py')
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    try:
        prepared = runner.prepare_review(json.loads(Path(args.request_file).read_text(encoding='utf-8')))
    except (ValueError, OSError) as exc:
        print(f'Review failed: {exc}', file=sys.stderr)
        return 1
    report = runner.execute_review(prepared, transport=lambda jobs: codex_transport(
        jobs, out / 'codex-io', runner.REVIEW_MODEL['model'], prepared['effort']))
    paths = output.write_report(report, out)
    print(f"Review {report['status']}: {paths['report']}")
    return 0 if report['status'] == 'complete' else 1


if __name__ == '__main__':
    sys.exit(main())
