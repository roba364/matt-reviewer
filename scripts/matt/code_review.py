import argparse
import copy
import fcntl
import importlib.util
import json
import os
import tempfile
import time
from pathlib import Path
import re
import subprocess
import sys


REVIEW_MODEL = {'providerId': 'claude-code', 'model': 'claude-opus-5-6'}
EFFORT_GRAPHS = {'medium': 'matt-review-medium', 'high': 'matt-review'}
SMALL_DIFF_LINES = 80
SMALL_DIFF_FILES = 3
_TEST_PATH = r'(?:__tests__/|[.](?:test|spec)[.])'
_NON_CODE_PATH = r'(?:[.](?:md|txt)$|^wiki/|^docs/)'
# This repository is public: checklists and wiki routes of private projects stay on the machine, in PRIVATE_HOME.
PRIVATE_HOME = Path(os.environ.get('MATT_REVIEWER_HOME') or '~/.codex-review').expanduser()
CHECKLISTS = {path.stem: path for folder in (Path(__file__).with_name('review_checklists'), PRIVATE_HOME / 'review_checklists')
              for path in sorted(folder.glob('*.md')) if path.stem != 'README'}
ROUTES = PRIVATE_HOME / 'standards_routes.json'
LARGE_DIFF_LINES = 1500
LARGE_DIFF_PASSES = 3
NODE_OF_JOB = {'standards': 'review', **{f'standards_{n}': f'review_{n}' for n in range(2, LARGE_DIFF_PASSES + 1)},
               'spec': 'judge', 'merge': 'review'}
# One small node merges the findings of all reviewers; it needs neither the spec node nor the extra passes.
MERGE_GRAPH = {'graph': EFFORT_GRAPHS['medium'] + '-nospec', 'effort': 'medium', 'timeout_seconds': 600}
MERGE_CAPACITY_WAIT = 300
MERGE_RETRY_WITHIN = 120  # a slow failure (timeout, no free slot) is not retried: the finished review is waiting


def standards_pass_count(changed_lines):
    return LARGE_DIFF_PASSES if changed_lines > LARGE_DIFF_LINES else 1


def _git(cwd, *args):
    try:
        return subprocess.run(
            ['git', '-C', cwd, *args], check=True, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ).stdout
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise ValueError(f'git command failed: {args[0]}') from exc


def _clean(cwd):
    if _git(cwd, 'status', '--porcelain=v1', '--untracked-files=no'):
        raise ValueError('tracked worktree or index is dirty')


def _source(value):
    if not isinstance(value, dict) or any(
        not isinstance(value.get(key), str) or not value[key].strip()
        for key in ('source', 'content')
    ):
        raise ValueError('source and content must be non-empty strings')


def _reviewer(effort, standards_passes=1, spec=True):
    graph = EFFORT_GRAPHS[effort] + ('-large' if standards_passes > 1 else '') + ('' if spec else '-nospec')
    return {'runner': 'graph-studio', 'graph': graph, 'read_only': True}


def _routes():
    return json.loads(ROUTES.read_text(encoding='utf-8')) if ROUTES.is_file() else {}


def _repo_profile(cwd):
    remotes = _git(cwd, 'config', '--get-regexp', r'^remote\..*\.url$') if _git(cwd, 'remote').strip() else ''
    for profile in sorted({*CHECKLISTS, *_routes()}):
        if any(re.search(rf'[:/]{re.escape(profile)}(?:\.git)?$', line.split()[-1]) for line in remotes.splitlines()):
            return profile
    return None


def review_effort(requested, paths, changed_lines):
    if requested is not None:
        if requested not in EFFORT_GRAPHS:
            raise ValueError(f'effort must be one of {sorted(EFFORT_GRAPHS)}')
        return requested
    code = [path for path in paths if not re.search(_TEST_PATH, path)]
    production = [path for path in code if not re.search(_NON_CODE_PATH, path)]
    if changed_lines <= SMALL_DIFF_LINES and len(paths) <= SMALL_DIFF_FILES and not production:
        return 'medium'
    return 'high'


def _checklist(profile):
    path = CHECKLISTS.get(profile)
    if path is None:
        return None
    return {'source': f'review checklist {profile}', 'content': path.read_text(encoding='utf-8')}


def _routed_standards(cwd, head, base, explicit):
    # Routing is personal policy; wiki contents always come from the reviewed HEAD.
    routes = _routes().get(_repo_profile(cwd))
    if not routes:
        return explicit
    paths = _git(cwd, 'diff', '--name-only', base, head, '--').splitlines()
    required = {page for route in routes for page in route['pages']
                if any(re.search(route['pattern'], path) and not re.search(_TEST_PATH, path) for path in paths)}
    if not required:
        return explicit
    home = _git(cwd, 'show', f'{head}:wiki/Home.md')
    ordered = re.findall(r'\]\(([^)#]+)\.md(?:#[^)]*)?\)', home)
    missing = required - set(ordered)
    if missing:
        raise ValueError(f'required standards absent from wiki/Home.md: {sorted(missing)}')
    result = copy.deepcopy(explicit)
    existing = {entry['source'] for entry in result}
    for page in dict.fromkeys(ordered):
        if page not in required:
            continue
        source = f'wiki/{page}.md'
        content = _git(cwd, 'show', f'{head}:{source}')
        if not content.strip():
            raise ValueError(f'required standards page empty: {source}')
        if source not in existing:
            result.append({'source': source, 'content': content})
            existing.add(source)
    return result


WIKI_RULES_SOURCE = 'wiki rules naming diff symbols'
_SYMBOL = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(?:[a-z0-9][A-Z]|_)[A-Za-z0-9_]*')


def _wiki_rules(cwd, head, diff):
    """Wiki bullets at HEAD that name an identifier added by the diff, cited as wiki/<page>.md:<line>."""
    added = '\n'.join(line[1:] for line in diff.splitlines() if line.startswith('+') and not line.startswith('+++'))
    symbols = {token for token in _SYMBOL.findall(added) if len(token) >= 6}
    if not symbols:
        return None
    pages = [path for path in _git(cwd, 'ls-tree', '-r', '--name-only', head, '--', 'wiki').splitlines()
             if path.endswith('.md') and path != 'wiki/Home.md']
    rules = []
    for page in pages:
        for number, line in enumerate(_git(cwd, 'show', f'{head}:{page}').split('\n'), 1):
            if line.lstrip().startswith('- ') and symbols & set(_SYMBOL.findall(line)):
                rules.append(f'{page}:{number} {line.strip()}')
    return '\n'.join(rules) or None


def _pr_base(cwd):
    try:
        out = subprocess.run(['gh', 'pr', 'view', '--json', 'baseRefName', '-q', '.baseRefName'], cwd=cwd,
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    name = out.stdout.strip()
    return f'origin/{name}' if out.returncode == 0 and name else None


def _nearest_long_lived(cwd, head):
    """Without a PR: the long-lived remote branch (no '/' in its name) the branch was cut from,
    i.e. the one with the fewest HEAD-only commits, then the least behind, then origin/HEAD;
    never the branch's own upstream."""
    try:
        refs = _git(cwd, 'for-each-ref', '--format=%(refname:short)', 'refs/remotes/origin').split()
    except ValueError:
        return None
    try:
        default = _git(cwd, 'symbolic-ref', '-q', '--short', 'refs/remotes/origin/HEAD').strip()
    except ValueError:
        default = ''
    try:
        own_upstream = _git(cwd, 'rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{upstream}').strip()
    except ValueError:
        own_upstream = ''
    best = None
    for ref in refs:
        name = ref.split('/', 1)[1] if '/' in ref else ''
        if not name or '/' in name or name == 'HEAD' or ref == own_upstream:
            continue
        try:
            own = int(_git(cwd, 'rev-list', '--count', f'{ref}..{head}').strip())
            behind = int(_git(cwd, 'rev-list', '--count', f'{head}..{ref}').strip())
        except ValueError:
            continue
        key = (own, behind, ref != default)
        if best is None or key < best[0]:
            best = (key, ref)
    return best[1] if best else None


def _base_behind(cwd, head, upstream=None):
    """Advisory only: how far HEAD is behind its PR base; never blocks the review."""
    candidates = [upstream] if isinstance(upstream, str) and upstream.strip() else [_pr_base(cwd)]
    if not candidates[0]:
        candidates = [_nearest_long_lived(cwd, head)]
        if not candidates[0]:
            return None
    try:
        return {'ref': candidates[0], 'commits': int(_git(cwd, 'rev-list', '--count', f'{head}..{candidates[0]}').strip())}
    except ValueError:
        return None


def prepare_review(request):
    if not isinstance(request, dict) or not all(
        key in request for key in ('cwd', 'base_ref', 'spec', 'standards')
    ):
        raise ValueError('request must contain cwd, base_ref, spec and standards')
    for key in ('cwd', 'base_ref'):
        if not isinstance(request[key], str) or not request[key].strip():
            raise ValueError(f'{key} must be a non-empty string')
    if request['spec'] is not None:
        _source(request['spec'])
    if not isinstance(request['standards'], list):
        raise ValueError('standards must be a list')
    for standard in request['standards']:
        _source(standard)
    if 'model' in request:
        raise ValueError('model is chosen by the review graph, not the request')
    if request.get('checklist') is not None:
        # A frozen checklist copy (checklist backtest) replaces the repo profile file for this review.
        _source(request['checklist'])
        if not request['checklist']['source'].startswith('review checklist '):
            raise ValueError('checklist source must start with "review checklist "')

    cwd = request['cwd']
    _clean(cwd)
    base = _git(cwd, 'rev-parse', '--verify', '--end-of-options', request['base_ref'] + '^{commit}').strip()
    head = _git(cwd, 'rev-parse', '--verify', '--end-of-options', 'HEAD^{commit}').strip()
    if request.get('expected_head') is not None and request['expected_head'] != head:
        raise ValueError(f'HEAD {head} is not the expected head {request["expected_head"]}')
    merge_base = _git(cwd, 'merge-base', base, head).strip()
    if merge_base != base:
        raise ValueError(f'HEAD does not contain accepted base: head={head} base={base} merge_base={merge_base}')
    diff = _git(cwd, 'diff', '--no-ext-diff', merge_base, head, '--')
    if not diff:
        raise ValueError('review diff is empty')
    changed_lines = sum(int(added) + int(deleted) for added, deleted, *_ in (
        row.split('\t') for row in _git(cwd, 'diff', '--no-ext-diff', '--numstat', merge_base, head, '--').splitlines())
        if added.isdigit() and deleted.isdigit())
    profile = _repo_profile(cwd)
    effort = review_effort(request.get('effort'),
                           _git(cwd, 'diff', '--name-only', merge_base, head, '--').splitlines(), changed_lines)
    request = copy.deepcopy(request)
    request['standards'] = _routed_standards(cwd, head, base, request['standards'])
    prepared = {
        'identity': {'base': base, 'merge_base': merge_base, 'head': head},
        'effort': effort,
        'reviewer': _reviewer(effort, standards_pass_count(changed_lines), request['spec'] is not None),
        'checklist': copy.deepcopy(request['checklist']) if request.get('checklist') is not None else _checklist(profile),
        'request': copy.deepcopy(request),
        'diff': diff,
        'commits': _git(cwd, 'log', f'{base}..{head}', '--oneline'),
        'spec_status': 'skipped' if request['spec'] is None else 'provided',
        'standards_passes': standards_pass_count(changed_lines),
        'wiki_rules': _wiki_rules(cwd, head, diff),
    }
    behind = _base_behind(cwd, head, request.get('upstream_base'))
    if behind:
        prepared['base_behind'] = behind
    verify_identity(prepared)
    return prepared


def verify_identity(prepared):
    try:
        cwd = prepared['request']['cwd']
        head = prepared['identity']['head']
    except (KeyError, TypeError) as exc:
        raise ValueError('invalid prepared review') from exc
    _clean(cwd)
    if _git(cwd, 'rev-parse', '--verify', '--end-of-options', 'HEAD^{commit}').strip() != head:
        raise ValueError('HEAD changed since review preparation')


def validate_axis_result(axis, job, response):
    def nonempty(value):
        return isinstance(value, str) and bool(value.strip())

    if not nonempty(axis) or not isinstance(job, dict) or not isinstance(response, dict):
        raise ValueError('invalid axis result input')
    answers = response.get('answers')
    if answers is None:
        raise ValueError(response.get('error') or 'no answers returned')
    if (not isinstance(answers, dict) or answers.get('axis') != axis
            or not nonempty(answers.get('summary')) or not isinstance(answers.get('findings'), list)
            or not isinstance(answers.get('coverage'), dict)):
        raise ValueError('invalid result answers')
    incomplete = None
    if answers['coverage'].get('complete') is False or re.match(r'\s*BLOCK(?:ED)?(?![A-Za-z])', answers['summary']):
        uncovered = answers['coverage'].get('uncovered') or answers['coverage'].get('missing') or []
        incomplete = ('blocked: incomplete coverage' + (f' (uncovered: {", ".join(map(str, uncovered))[:300]})' if uncovered else ''))
    for finding in answers['findings']:
        if not isinstance(finding, dict) or any(
            not nonempty(finding.get(key))
            for key in ('path', 'title', 'problem', 'why_it_matters', 'fix_guidance')
        ):
            raise ValueError('invalid finding text')
        line = finding.get('line')
        if type(line) is not int or line <= 0 or finding.get('severity') not in (
            'critical', 'high', 'medium', 'low'
        ):
            raise ValueError('invalid finding location or severity')
        evidence = finding.get('evidence')
        if not isinstance(evidence, list) or not evidence or any(
            not isinstance(item, str) or not re.fullmatch(r'.+:([1-9][0-9]*)', item)
            or not item.rsplit(':', 1)[0].strip() for item in evidence
        ):
            raise ValueError('invalid finding evidence')
    return copy.deepcopy({
        'axis': axis, 'status': 'complete', 'summary': answers['summary'],
        'body': answers.get('body', answers['summary']), 'findings': answers['findings'],
        'coverage': answers['coverage'], 'requested': copy.deepcopy(job.get('requested')),
        'observed': {'models': [], 'effort': None}, 'telemetry_status': 'unavailable',
        'run_id': response.get('run_id'), 'raw': response, 'incomplete': incomplete,
    })


_STANDARDS = '''Review all changes against the supplied documented standards. Cite the source and rule for each documented-standard violation. A documented repo standard overrides the baseline; baseline smells are labelled heuristics and judgement calls, not hard violations. Exclude mechanical checks enforced by tooling. Report every problem you find in this one pass; do not stop at the first or the most severe ones. The source "wiki rules naming diff symbols" lists repo rules that name identifiers this diff adds; check each against the code and cite it by its wiki/<page>.md:<line>. For every changed request, job, lock or async flow also answer: what happens when two requests run concurrently; what work runs while a lock or transaction is held, and does it reach outside it (a second pool connection, network, another lock); what a long async step can find stale when it finishes (edited input, replaced records); what happens when a response is lost and the request is retried; and how terminal failure states (failed, cancelled, expired) are recovered. Hunt regressions this change causes; do not retell the diff. Trace every changed path to its real callers and user scenarios. Check the happy path and the relevant failures: offline and slow network, timeouts, cancellation, re-entry and late responses. For UI, check that one loading state does not block the whole screen and that Back and independent actions keep working. For a media player, check that sound, the first frame and errors belong to the current clip after a source change. For a gradual rollout, check both cohorts, old configs and the flag turned off. Check permissions, migrations and races with particular care. Report a regression only with its concrete trigger (state, inputs, order of events) and visible consequence. A source named "review checklist <repo>" lists failure classes earlier human reviews of this repo found; walk every class that applies to a changed path. When the task lists findings of earlier rounds, re-verify each against the code at HEAD: a fix can be partial or open a neighbouring case, and a closed review thread does not prove the bug is fixed. On a delta review check the delta and the paths it touches, not the whole change again. Inspect these Fowler smells and apply the indicated guidance where warranted:
- Mysterious Name: a name does not reveal what a function, variable or type does or holds; rename it, or reconsider a murky design.
- Duplicated Code: the same logic shape recurs in changed hunks or files; extract and share it.
- Feature Envy: a method uses another object's data more than its own; move it to that object.
- Data Clumps: fields or parameters repeatedly travel together; bundle them into a type.
- Primitive Obsession: a primitive represents a domain concept deserving a type; introduce a small type.
- Repeated Switches: the same type-based switch or if cascade recurs; use polymorphism or a shared map.
- Shotgun Surgery: one logical change requires scattered edits; gather related changes into a module.
- Divergent Change: a module changes for unrelated reasons; split it by reason to change.
- Speculative Generality: abstractions, parameters or hooks anticipate needs absent from the spec; remove or inline them.
- Message Chains: long navigation exposes the caller to dependencies; hide it behind a method on the first object.
- Middle Man: a class or function mostly delegates; remove it and call the target directly.
- Refused Bequest: a subclass or implementer ignores or overrides most inherited behavior; replace inheritance with composition.'''
_SPEC = '''Review the supplied spec against the diff for missing, partial and wrong requirements and unrequested behavior. Supply actual spec-line evidence for each finding, including relevant implementation evidence. Distinguish absent requirements from unsupported inferences.'''
_COMMON = '''Write the answers as one JSON object to the answers file named in your task: {"axis": "<axis>", "summary": "...", "findings": [...], "coverage": {...}}. coverage is a JSON object (for example {"files": [...], "rules": [...]}), never a list; when you could not review the whole diff, set "complete": false and list the files in "uncovered" (the axis is then blocked, not clean). Cite every source line as `<source>:<line>` using the line numbers in `numbered_sources` (for example `PR body:12`), and code as `<path>:<line>`. Each finding must include path, positive integer line, severity (critical, high, medium or low; critical = P0 crash, data loss or security hole; high = P1 broken core flow; medium = P2 a real user-visible regression in a reachable scenario; low = P3 minor or docs), title, problem, why_it_matters, fix_guidance and a nonempty evidence array of source:line references. Preserve full detail and all findings. Change no repository files; the answers file is the only file you write.'''

_MERGE = '''Several independent reviewers reviewed the same change, so the same defect can appear more than once in `packet.findings`, in other words, at another line, with another severity or on another axis. Find those duplicates. You do not review the code, judge, reword, add or drop findings; read the code only when the texts do not settle whether two findings are the same.
Two findings are duplicates when they describe the same defect: the same faulty behavior with the same cause, so that one fix closes both. The same file, line or topic is not enough: different defects at one line stay separate. When one finding describes several defects and another only one of them, they are duplicates when the fix guidance of the broader one also closes the narrower one; list the broader one first. When you are unsure, compare the fixes: one fix means duplicates, two fixes mean separate findings.
`packet.previous` lists findings already published in earlier rounds, each with its own open thread. A finding repeats a previous one when it is the same defect by the same rule. A new case that a partial fix opened is not a repeat.
Compare every finding with every other one, across all axes, before you answer.
Write one JSON object to the answers file named in your task: {"summary": "...", "groups": [[3, 17, 41]], "repeats": [{"finding": 5, "previous": 2}]}. `groups` lists only groups of two or more duplicate finding ids, the clearest and most complete finding first; an id appears in at most one group. `repeats` maps a finding id to the id of the previous finding it repeats (the latest one when several match). Both are empty arrays when there is nothing to list. `summary` is one short summary of the review without repetition, built only from `packet.summaries`, in their language; do not mention passes or this merge. The answers file is the only file you write.'''


def _run(args):
    process = subprocess.run(args, text=True, capture_output=True, timeout=120, check=False)
    return process.stdout + process.stderr


def assert_review_graph_pinned(run=_run, graph=EFFORT_GRAPHS['high'], effort='high', required=('review',)):
    pin = {**REVIEW_MODEL, 'reasoningLevel': effort}
    exported = run(['bb', 'graph-studio', 'export', graph])
    try:
        nodes = {node.get('id'): node for node in json.loads(exported)['graph']['nodes']}
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f'cannot read the {graph} graph: {exported.strip()[:200]}') from exc
    wrong = [node_id for node_id in NODE_OF_JOB.values()
             if (node_id in nodes or node_id in required)
             and any(nodes.get(node_id, {}).get(key) != value for key, value in pin.items())]
    if wrong:
        raise RuntimeError(
            f'{graph} graph nodes {", ".join(wrong)} must be pinned to '
            f'{pin["providerId"]} {pin["model"]} reasoning {effort}')
    return set(nodes)


def _durable_launch(work):
    """Launch whose answer outlives this process: the bb child writes to launch.out/launch.err and holds
    the inherited lock on launch.lock until it exits, so a caller that lost this process can wait for the launch
    and read the run ID Graph Studio printed."""
    def launch(args):
        fd = os.open(work / 'launch.lock', os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with open(work / 'launch.out', 'w', encoding='utf-8') as out, open(work / 'launch.err', 'w', encoding='utf-8') as err:
                process = subprocess.Popen(args, text=True, stdout=out, stderr=err, pass_fds=(fd,))
                try:
                    code = process.wait(timeout=120)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise
            return code, (work / 'launch.out').read_text(encoding='utf-8'), (work / 'launch.err').read_text(encoding='utf-8')
        finally:
            os.close(fd)
    return launch


# Graph Studio run states after which no node reads the worktree any more.
GRAPH_FINISHED = ('done', 'completed', 'failed', 'stopped', 'cancelled')


def graph_transport(jobs, work_dir=None, run=_run, poll_seconds=15, timeout_seconds=7200,
                    launch=None, capacity_wait_seconds=3600, capacity_retry_seconds=30,
                    graph=EFFORT_GRAPHS['high'], effort='high'):
    graph_nodes = assert_review_graph_pinned(
        run, graph=graph, effort=effort, required={'review', *(NODE_OF_JOB[axis] for axis in jobs)})
    work = Path(work_dir or tempfile.mkdtemp(prefix='code-review-')).resolve()
    work.mkdir(parents=True, exist_ok=True)
    launch = launch or _durable_launch(work)
    lines = (['Merge of duplicate code review findings. Review nothing yourself.',
              'Read your whole packet file: it holds the findings and your role contract (`role_contract`).'] if 'merge' in jobs else
             ['Two-axis code review. Each node reviews exactly one axis (or one independent pass of the standards axis), independently of the others.',
              'Read your packet file: it holds the pinned diff, commits, standards, spec and your role contract (`role_contract`, `body`).']) + [
             'Write your answers file exactly as the role contract says, then finish with your verdict field.', '']
    answers = {}
    for axis, job in jobs.items():
        packet = work / f'{axis}.packet.json'
        packet.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding='utf-8')
        answers[axis] = work / f'{axis}.answers.json'
        answers[axis].unlink(missing_ok=True)
        lines += [f'- {axis} packet: `{packet}` (node `{NODE_OF_JOB[axis]}`)',
                  f'- {axis} answers: `{answers[axis]}`']
    used = {NODE_OF_JOB[axis] for axis in jobs}
    for node in dict.fromkeys(NODE_OF_JOB.values()):
        if node not in used and node in graph_nodes:
            lines.append(f'- node `{node}` has no axis in this review: write no file and answer APPROVE.')
    command = ['bb', 'graph-studio', 'run', graph, '\n'.join(lines)]
    # Written before the launch: Graph Studio may accept the graph and this process die before it saves the run ID.
    # A caller that lost this process then reads the run ID from launch.out (see _durable_launch).
    (work / 'run.json').unlink(missing_ok=True)
    (work / 'launch.json').write_text(json.dumps({'graph': graph, 'pid': os.getpid()}), encoding='utf-8')
    admission_deadline = time.monotonic() + capacity_wait_seconds
    while True:
        try:
            code, stdout, stderr = launch(command)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f'review graph did not start: {exc}') from exc
        match = re.fullmatch(r'Run started: (run_[0-9a-f]{8}-[0-9a-f]{3})', stdout.strip())
        if code == 0 and match and not stderr.strip():
            run_id = match.group(1)
            # Lets a caller that lost this process tell whether the graph still reads the worktree.
            (work / 'run.json').write_text(json.dumps({'run_id': run_id}), encoding='utf-8')
            break
        capacity = code == 1 and not stdout.strip() and re.fullmatch(
            r'Graph Studio allows at most \d+ active runs\. Stop a run or wait for it to finish, then retry\.', stderr.strip())
        if not capacity:
            raise RuntimeError(f'review graph did not start: exit {code}: {(stdout + stderr).strip()[:500]}')
        remaining = admission_deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f'review graph did not start: Graph Studio stayed at capacity for {capacity_wait_seconds} s: {stderr.strip()}')
        wait = min(capacity_retry_seconds, remaining)
        print(f'Graph Studio at capacity; retrying the review launch in {wait:g} s', file=sys.stderr)
        time.sleep(wait)
    deadline = time.monotonic() + timeout_seconds
    status = 'running'
    while time.monotonic() < deadline:
        # An unreadable status (failed query, other output) is not an end of the run: keep waiting.
        head = run(['bb', 'graph-studio', 'status', run_id]).splitlines()[:1]
        match = re.match(rf'{re.escape(run_id)}\s+(\w+)', head[0]) if head else None
        status = match.group(1) if match else 'unknown'
        if status in GRAPH_FINISHED:
            break
        time.sleep(poll_seconds)
    replies = {}
    for axis, path in answers.items():
        if status not in GRAPH_FINISHED:
            replies[axis] = {'answers': None, 'run_id': run_id,
                             'error': f'review run {run_id} {status}: not confirmed finished within {timeout_seconds} s'}
            continue
        try:
            replies[axis] = {'answers': json.loads(path.read_text(encoding='utf-8')), 'run_id': run_id}
        except (OSError, ValueError) as exc:
            replies[axis] = {'answers': None, 'run_id': run_id,
                             'error': f'review run {run_id} {status}; no answers in {path}: {exc}'}
    return replies


def _numbered(prepared, axis):
    request = prepared['request']
    sources = [request['spec']] if axis == 'spec' else list(request['standards'])
    if axis == 'standards' and prepared.get('wiki_rules'):
        sources.append({'source': WIKI_RULES_SOURCE, 'content': prepared['wiki_rules']})
    if axis == 'standards' and prepared.get('checklist'):
        sources.append(prepared['checklist'])
    return {item['source']: [f'{number}: {line}' for number, line in enumerate(item['content'].split('\n'), 1)]
            for item in sources}


def _validate_merge(reply, count, previous_count):
    answers = (reply or {}).get('answers')
    if answers is None:
        raise ValueError((reply or {}).get('error') or 'no answers returned')
    if not isinstance(answers, dict) or not isinstance(answers.get('summary'), str) or not answers['summary'].strip():
        raise ValueError('invalid merge answers')
    groups, repeats = answers.get('groups'), answers.get('repeats')
    known = lambda value, limit: type(value) is int and 1 <= value <= limit
    if not isinstance(groups, list) or not all(isinstance(group, list) and len(group) > 1 for group in groups):
        raise ValueError('invalid merge groups')
    ids = [item for group in groups for item in group]
    if not all(known(item, count) for item in ids) or len(set(ids)) != len(ids):
        raise ValueError('invalid finding ids in merge groups')
    if not isinstance(repeats, list) or not all(
            isinstance(item, dict) and known(item.get('finding'), count) and known(item.get('previous'), previous_count)
            for item in repeats):
        raise ValueError('invalid merge repeats')
    return groups, {item['finding']: item['previous'] for item in repeats}, answers['summary']


def merge_findings(axes, cwd, previous, merge):
    """Leave one finding per defect. Wording, line, severity and axis differ between reviewers, so a model groups
    the findings and this code merges each group: the first finding with the highest severity and all evidence.
    The complete answers of every reviewer stay in `raw`. Returns the record for the report."""
    entries = [(axis, finding) for axis in axes for finding in axes[axis].get('findings') or []]
    if len(entries) < 2 and not (entries and previous):
        return None
    job = {'axis': 'merge', 'cwd': cwd, 'role_contract': _MERGE, 'packet': {
        'summaries': [axis['summary'] for axis in axes.values() if axis.get('summary')],
        'findings': [{'id': number, 'axis': axis, **finding} for number, (axis, finding) in enumerate(entries, 1)],
        'previous': [{'id': number, **finding} for number, finding in enumerate(previous, 1)]}}
    started = time.monotonic()
    for attempt in range(2):
        if attempt and time.monotonic() - started > MERGE_RETRY_WITHIN:
            continue
        try:
            groups, repeats, summary = _validate_merge(merge(copy.deepcopy(job)), len(entries), len(previous))
            break
        except Exception as exc:
            error = f'{type(exc).__name__}: {exc}'
    else:
        # A lost review is worse than a repeated finding: keep them all and say so in the report.
        return {'status': 'failed', 'error': error, 'before': len(entries), 'after': len(entries)}
    kept = {number: dict(finding) for number, (_, finding) in enumerate(entries, 1)}
    order = ['critical', 'high', 'medium', 'low']
    for group in groups:
        first, members = kept[group[0]], [entries[number - 1] for number in group]
        first['severity'] = min((finding['severity'] for _, finding in members), key=order.index)
        first['evidence'] = list(dict.fromkeys(item for _, finding in members for item in finding['evidence']))
        also = sorted({axis for axis, _ in members} - {members[0][0]})
        if also:
            first['also_in'] = also
        for number in group[1:]:
            del kept[number]
            if number in repeats:
                repeats.setdefault(group[0], repeats[number])
    for number, finding in kept.items():
        if number in repeats:
            finding['repeats'] = previous[repeats[number] - 1]
    for axis in axes:
        if axes[axis].get('findings'):
            axes[axis]['findings'] = [kept[number] for number, (owner, _) in enumerate(entries, 1)
                                      if owner == axis and number in kept]
    return {'status': 'complete', 'before': len(entries), 'after': len(kept), 'groups': groups, 'summary': summary}


def execute_review(prepared, transport=None, merge=None):
    prepared = copy.deepcopy(prepared)
    try:
        cwd = os.path.realpath(prepared['request']['cwd'])
        if prepared['effort'] not in EFFORT_GRAPHS or prepared['reviewer'] != _reviewer(
                prepared['effort'], prepared['standards_passes'], prepared['request']['spec'] is not None):
            raise ValueError('invalid prepared reviewer settings')
        if prepared['spec_status'] != ('skipped' if prepared['request']['spec'] is None else 'provided'):
            raise ValueError('invalid prepared spec status')
        verify_identity(prepared)
    except (KeyError, TypeError) as exc:
        raise ValueError('invalid prepared review') from exc

    axes = {}
    errors = []
    names = ['standards']
    if prepared['spec_status'] == 'skipped':
        axes['spec'] = {'status': 'skipped', 'reason': 'No spec provided.'}
    else:
        names.append('spec')
    jobs = {axis: {
        'axis': axis, 'cwd': cwd,
        'body': f'Review the {axis} axis of the supplied pinned review. {_COMMON}',
        'role_contract': (_STANDARDS if axis == 'standards' else _SPEC) + '\n' + _COMMON,
        'numbered_sources': _numbered(prepared, axis),
        'requested': {'runner': 'graph-studio', 'graph': prepared['reviewer']['graph'],
                      **REVIEW_MODEL, 'reasoningLevel': prepared['effort']},
        'packet': {'axis': axis, 'review': copy.deepcopy(prepared)},
    } for axis in names}
    for job in jobs.values():
        job['packet']['review']['request'].pop('previous', None)  # only the merge needs the earlier threads
    pass_names = ['standards'] + [f'standards_{n}' for n in range(2, prepared['standards_passes'] + 1)]
    for name in pass_names[1:]:
        jobs[name] = copy.deepcopy(jobs['standards'])
    transport = transport or graph_transport
    try:
        replies = transport(copy.deepcopy(jobs)) or {}
    except Exception as exc:
        replies = {}
        for axis in names:
            error = f'{axis}: {type(exc).__name__}: {exc}'
            errors.append(error)
            axes[axis] = {'axis': axis, 'status': 'blocked', 'error': error, 'raw': None}
    for axis in names:
        if axis in axes:
            continue
        parts, failed = [], []
        for name in (pass_names if axis == 'standards' else [axis]):
            raw = copy.deepcopy(replies.get(name))
            try:
                parts.append(validate_axis_result(axis, jobs[name], raw))
            except Exception as exc:
                failed.append((f'{name}: {type(exc).__name__}: {exc}', raw))
        if failed:
            errors.extend(error for error, _ in failed)
            axes[axis] = {'axis': axis, 'status': 'blocked', 'error': '; '.join(e for e, _ in failed),
                          'raw': failed[0][1] if len(failed) == 1 else [raw for _, raw in failed]}
        elif len(parts) == 1:
            axes[axis] = parts[0]
        else:
            axes[axis] = {**parts[0],
                          'summary': '\n\n'.join(f'Pass {n}: {part["summary"]}' for n, part in enumerate(parts, 1)),
                          'body': '\n\n'.join(f'Pass {n}: {part["body"]}' for n, part in enumerate(parts, 1)),
                          'findings': [finding for part in parts for finding in part['findings']],
                          'coverage': {'passes': [part['coverage'] for part in parts]},
                          'raw': [part['raw'] for part in parts],
                          'incomplete': '; '.join(p['incomplete'] for p in parts if p.get('incomplete')) or None}
        if axes[axis].get('incomplete'):
            errors.append(f"{axis}: {axes[axis]['incomplete']}")
            axes[axis] = {**axes[axis], 'status': 'blocked', 'error': axes[axis]['incomplete']}
    try:
        verify_identity(prepared)
    except (ValueError, OSError) as exc:
        errors.append(f'identity: {exc}')
    # After the identity check: the merge compares texts, so a later change of the checkout does not matter.
    merged = merge_findings(axes, cwd, prepared['request'].get('previous') or [], merge) if merge else None
    return {'status': 'blocked' if errors else 'complete', 'prepared': prepared,
            'axes': axes, 'errors': errors, **({'merge': merged} if merged else {})}


def main(argv=None, transport=None):
    parser = argparse.ArgumentParser(description='Review a pinned diff on two independent axes')
    parser.add_argument('--request-file', required=True)
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--capacity-wait-seconds', type=int, default=3600)
    try:
        args = parser.parse_args(argv)
        if args.capacity_wait_seconds < 0:
            raise ValueError('--capacity-wait-seconds must be nonnegative')
        args.request_file = Path(args.request_file).resolve()
        args.output_dir = Path(args.output_dir).resolve()
        if os.environ.get('BB_THREAD_STORAGE'):
            storage = Path(os.environ['BB_THREAD_STORAGE']).resolve()
            roots = [Path(p).resolve() for p in ('/tmp', '/private/tmp', '/var/folders', tempfile.gettempdir())]
            for flag, path in (('--request-file', args.request_file), ('--output-dir', args.output_dir)):
                if not path.is_relative_to(storage) and any(path.is_relative_to(root) for root in roots):
                    raise ValueError(f'{flag} {path} is in an ephemeral temp directory; keep review inputs and outputs under $BB_THREAD_STORAGE/reports')
        with open(args.request_file, encoding='utf-8') as stream:
            request = json.load(stream)
        prepared = prepare_review(request)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        snapshot = args.output_dir / 'request.json'
        if args.request_file != snapshot.resolve():
            with snapshot.open('x', encoding='utf-8') as stream:
                json.dump(request, stream, ensure_ascii=False, indent=2)
        merge = None
        if transport is None:
            merge = lambda job: graph_transport({'merge': job}, work_dir=args.output_dir / 'graph-io' / 'merge',
                                                capacity_wait_seconds=min(args.capacity_wait_seconds, MERGE_CAPACITY_WAIT), **MERGE_GRAPH)['merge']
            transport = lambda jobs: graph_transport(jobs, work_dir=args.output_dir / 'graph-io', capacity_wait_seconds=args.capacity_wait_seconds,
                                                     graph=prepared['reviewer']['graph'], effort=prepared['effort'])
        report = execute_review(prepared, transport=transport, merge=merge)
        output_path = Path(__file__).resolve().with_name('review_output.py')
        spec = importlib.util.spec_from_file_location('_code_review_output', output_path)
        output = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(output)
        paths = output.write_report(report, args.output_dir)
    except (ValueError, OSError, TypeError) as exc:
        print(f'Review failed: {exc}', file=sys.stderr)
        return 1
    print(f"Review {report['status']}: {paths['report']} {paths['summary']}")
    return 0 if report['status'] == 'complete' else 1


if __name__ == '__main__':
    sys.exit(main())
