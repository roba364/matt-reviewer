"""Request builder and deterministic publisher for the Matt code review of a pull request.

request: writes the code_review.py request JSON for a PR head.
publish: reads code_review.py's review.json and writes the GitHub review payload;
prints "<approve|changes|blocked> <findings> <reason>".
"""
import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

STANDARD_FILES = ('AGENTS.md', 'CLAUDE.md', 'CODING_STANDARDS.md', 'CONTRIBUTING.md')
AXES = (('standards', 'Стандарты'), ('spec', 'Спецификация'))
SEVERITY = {'critical': 'P0', 'high': 'P1', 'medium': 'P2', 'low': 'P3'}
_CYRILLIC = re.compile('[А-Яа-яЁё]')


def task_key(branch, body):
    match = re.search(r'(?:^|/)orch-([a-z][a-z0-9]*-\d+)-', branch or '')
    if match:
        return match.group(1).upper()
    match = re.search(r'\b([A-Z][A-Z0-9]+-\d+)\b', body or '')
    return match.group(1) if match else None


def read_standards(cwd):
    result = []
    for name in STANDARD_FILES:
        path = Path(cwd, name)
        if path.is_file():
            content = path.read_text(encoding='utf-8')
            if content.strip():
                result.append({'source': name, 'content': content})
    return result


def previous_findings(comments, app_login):
    """The app's earlier inline findings (title line only) with every reply under each of them."""
    replies = {}
    for c in comments:
        if c.get('in_reply_to_id') and c['user']['login'] != app_login:
            replies.setdefault(c['in_reply_to_id'], []).append(c)
    lines = []
    for c in comments:
        if c['user']['login'] != app_login or c.get('in_reply_to_id'):
            continue
        title = c['body'].strip().split('\n')[0]
        lines.append(f"- `{c['path']}:{c.get('line') or c.get('original_line')}` — {title}")
        for r in sorted(replies.get(c['id'], []), key=lambda r: r['created_at']):
            text = ' '.join(r['body'].split())[:800]
            lines.append(f"  - Ответ {r['user']['login']}: {text}")
    return '\n'.join(lines)


def previous_threads(comments, app_login, resolved=()):
    """The same findings for the merge step, which links a repeated finding to its thread instead of opening a new one.
    A resolved thread is left out: a problem that came back needs a new, visible thread."""
    answered = {c.get('in_reply_to_id') for c in comments if c['user']['login'] != app_login}
    return [{'path': c['path'], 'line': c.get('line') or c.get('original_line'), 'url': c.get('html_url'),
             'answered': c['id'] in answered, 'text': c['body'].strip()[:1500]}
            for c in comments if c['user']['login'] == app_login and not c.get('in_reply_to_id') and c['id'] not in resolved]


def reply_pending(comments, reviews, app_login, head):
    """True when someone other than the app replied in a review thread after the app's last review of head."""
    done = [r['submitted_at'] for r in reviews if r['user']['login'] == app_login and r.get('commit_id') == head]
    last = max(done) if done else ''
    return any(c.get('in_reply_to_id') and c['user']['login'] != app_login and c['created_at'] > last
               for c in comments)


def brief(repo, pr, key, previous, last, same_head=False):
    lines = [f'Ревью pull request {repo}#{pr}' + (f' по задаче {key}.' if key else '.'),
             'Пиши summary и все текстовые поля находок (title, problem, why_it_matters, cause, fix_guidance, verify) '
             'на русском языке; пути, идентификаторы и код оставляй как есть.',
             '', 'Каждая находка станет inline-комментарием в PR с секциями «Проблема», «Причина», «Исправление», '
             '«Проверка». К обязательным полям находки добавь cause и verify:',
             '- problem: одно предложение: при каком условии (состояние, ввод, порядок событий) что ломается; '
             'без разбора кода.',
             '- why_it_matters: одно предложение: что из-за этого увидит пользователь или вызывающий код. '
             'Печатается сразу после problem в той же секции, поэтому продолжает его.',
             '- cause: механизм ошибки и место в коде.',
             '- fix_guidance: что сделать.',
             '- verify: как убедиться, что исправлено: тест, команда или сценарий с ожидаемым результатом.',
             'Пиши кратко и простыми словами: 1–2 предложения на секцию, одна мысль на предложение, каждый факт '
             'в одном поле, ссылки на строки — в evidence. Перед записью ответа сократи каждое поле, которое '
             'длиннее. Полнота ревью — это все находки, их условия '
             'срабатывания и evidence, а не длина текста.',
             '', 'В coverage.not_checked запиши список: не больше трёх коротких строк на русском о самом важном для '
             'этого PR, что проверить не удалось. То, что код, сборка и тесты не запускались, публикуется и так.']
    if same_head:
        lines += ['', f'HEAD не изменился с прошлого ревью ({last}): автор ответил в тредах, не меняя код. '
                  'Это раунд по ответам: перепроверь только находки прошлых раундов с учётом ответов, '
                  'новых находок по коду не ищи.']
    elif last:
        lines += ['', f'Это повторный раунд: прошлое ревью было на коммите {last}. Проверь изменения '
                  f'{last}..HEAD и пути, которые они затрагивают, а не весь PR заново, и перепроверь '
                  'каждую находку прошлых раундов по коду на HEAD.']
    if previous.strip():
        lines += ['', 'Под находками прошлых раундов — ответы автора. Если автор отклонил находку с причиной, '
                  'которая верна (вне задачи, противоречит спеке, уже учтено), прими отказ и не поднимай '
                  'эту находку снова, даже другими словами. Поднимай её повторно, только если причина неверна, '
                  'и тогда в problem объясни, почему ответ автора не снимает проблему.',
                  '', 'Находки прошлых раундов:', previous.strip()]
    return '\n'.join(lines)


def build_request(cwd, base, repo, pr, key, spec_text, standards, previous, last, same_head=False, base_ref=None):
    spec = ({'source': f'orchestrator task {key}', 'content': spec_text}
            if key and spec_text and spec_text.strip() else None)
    # base_ref: the PR's merge base with its base branch, so a base that moved on does not block the review.
    return {'cwd': cwd, 'base_ref': base_ref or f'origin/{base}', 'upstream_base': f'origin/{base}',
            'spec': spec, 'standards': standards, 'task': brief(repo, pr, key, previous, last, same_head)}


def delta_diff(cwd, last):
    # The reviewer has no shell, so a repeat round gets the changes since the last review ready-made.
    return subprocess.run(['git', '-C', cwd, 'diff', '--no-ext-diff', f'{last}..HEAD'], check=True, text=True,
                          stdout=subprocess.PIPE).stdout


def _findings(report):
    result = []
    for axis, label in AXES:
        data = report.get('axes', {}).get(axis) or {}
        if data.get('status') == 'complete' or data.get('incomplete'):
            result += [(' и '.join([label] + [other for name, other in AXES if name in f.get('also_in', [])]), f)
                       for f in data.get('findings') or []]
    return result


def _severity(f):
    return SEVERITY.get(f['severity'], f['severity'])


def comment_body(label, f):
    # The first line is the finding's name in the next rounds, see previous_findings.
    evidence = ', '.join(f'`{e}`' for e in f.get('evidence') or [])
    sections = (('🐛 Проблема', f"{f['problem'].strip()} {f['why_it_matters'].strip()}"), ('🔍 Причина', f.get('cause')),
                ('🔧 Исправление', f['fix_guidance']), ('✅ Проверка', f.get('verify')))
    return '\n\n'.join([f"**{_severity(f)} · {label}: {f['title']}**"]
                       + [f'## {name}\n{text.strip()}' for name, text in sections if isinstance(text, str) and text.strip()]
                       + ([f'Основание: {evidence}'] if evidence else []))


def _repeat(label, f):
    """One line for a finding that already has a thread; the problem text only answers the author's reply there."""
    old = f['repeats']
    where = f"[тред]({old['url']})" if old.get('url') else 'тред прошлого раунда'
    return (f"- **{_severity(f)} · {label}: {f['title']}** — `{f['path']}:{f['line']}`, {where}"
            + (f"\n  {' '.join(f['problem'].split())}" if old.get('answered') else ''))


def _check(report, partial=False):
    """The "Проверка" section: which axes read the diff and what stays unchecked."""
    read, unchecked = [], ['Код, сборка и тесты не запускались.']
    for axis, label in AXES:
        data = report.get('axes', {}).get(axis) or {}
        if data.get('status') == 'skipped':
            unchecked.append(f'{label}: задача для PR не найдена.')
            continue
        read.append(label)
        coverage = data.get('coverage') or {}
        # Every pass names the same gaps in its own words, so one list per axis is published; review.json keeps all.
        lists = [part.get('not_checked') for part in coverage.get('passes') or [coverage]]
        unchecked += next(([' '.join(i.split()) for i in items if isinstance(i, str)]
                           for items in lists if isinstance(items, list) and items), [])
    return ('## ✅ Проверка\n' + ('⚠️ Проверен не весь diff: находок может быть больше.\n\n' if partial else '')
            + f"Diff прочитан по осям: {', '.join(read)}.\n\nНе проверено:\n"
            + '\n'.join(f'- {item}' for item in dict.fromkeys(unchecked) if item))


def _only_incomplete(report):
    """The report is blocked for one reason only: a reviewer did not cover the whole diff."""
    blocked = [a for a in report.get('axes', {}).values() if a.get('status') == 'blocked']
    return bool(blocked) and all(a.get('incomplete') for a in blocked) and len(report.get('errors') or []) == len(blocked)


def decide(report, head, inline=True):
    # Findings of an incomplete review are still published; without findings it never approves.
    partial = report.get('status') != 'complete' and _only_incomplete(report) and bool(_findings(report))
    if report.get('status') != 'complete' and not partial:
        reason = '; '.join(report.get('errors') or []) or f"статус ревью {report.get('status')}"
        return {'outcome': 'blocked', 'count': 0, 'payload': None, 'reason': reason}
    found = _findings(report)
    english = [f for _, f in found
               if not _CYRILLIC.search(' '.join(str(f.get(k, '')) for k in ('title', 'problem', 'fix_guidance')))]
    if english:
        return {'outcome': 'blocked', 'count': len(found), 'payload': None,
                'reason': f'находки не на русском: {len(english)} из {len(found)}'}
    if not found:
        return {'outcome': 'approve', 'count': 0, 'reason': '',
                'payload': {'commit_id': head, 'event': 'APPROVE',
                            'body': f'## 🧾 Что\nЗамечаний нет.\n\n{_check(report)}'}}
    repeated = [(label, f) for label, f in found if f.get('repeats')]
    new = [(label, f) for label, f in found if not f.get('repeats')]
    by_severity = Counter(_severity(f) for _, f in found)
    counts = ', '.join(f'{name}: {by_severity[name]}' for name in SEVERITY.values() if by_severity[name])
    top = sorted((f for _, f in new), key=lambda f: list(SEVERITY).index(f['severity']))[:3]
    reasons = ['Главное, что мешает merge:\n' + '\n'.join(f"- {_severity(f)} · {f['title']}" for f in top)] if top else []
    if repeated:
        reasons.append('Не исправлено с прошлых раундов:\n' + '\n'.join(_repeat(label, f) for label, f in repeated))
    body = '\n\n'.join(filter(None, [
        f'## 🧾 Что\nЗамечаний: {len(found)} ({counts}). Merge заблокирован до исправления.' + (
            f' Новых: {len(new)}, не исправлено с прошлых раундов: {len(repeated)}.' if repeated else ''),
        '⚠️ Повторы не объединены: одна проблема может встретиться несколько раз.'
        if (report.get('merge') or {}).get('status') == 'failed' else '',
        '## 🎯 Зачем\n' + '\n\n'.join(reasons), _check(report, partial)]))
    payload = {'commit_id': head, 'event': 'REQUEST_CHANGES', 'body': body}
    if inline:
        payload['comments'] = [{'path': f['path'], 'line': f['line'], 'side': 'RIGHT', 'body': comment_body(label, f)}
                               for label, f in new]
    elif new:
        payload['body'] += '\n\n---\n\n' + '\n\n---\n\n'.join(
            f"`{f['path']}:{f['line']}`\n\n{comment_body(label, f)}" for label, f in new)
    return {'outcome': 'changes', 'count': len(found), 'payload': payload, 'reason': ''}


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='cmd', required=True)
    req = sub.add_parser('request')
    for name in ('--cwd', '--base', '--repo', '--pr', '--out'):
        req.add_argument(name, required=True)
    req.add_argument('--key')
    req.add_argument('--spec-file')
    req.add_argument('--previous-file')
    req.add_argument('--threads-file')
    req.add_argument('--last')
    req.add_argument('--same-head', action='store_true')
    req.add_argument('--base-ref')
    prev = sub.add_parser('previous')
    for name in ('--comments', '--reviews', '--app', '--head', '--out', '--threads-out'):
        prev.add_argument(name, required=True)
    prev.add_argument('--resolved')
    pub = sub.add_parser('publish')
    for name in ('--report', '--head', '--out'):
        pub.add_argument(name, required=True)
    pub.add_argument('--body-only', action='store_true')
    args = parser.parse_args(argv)
    if args.cmd == 'request':
        read = lambda p: Path(p).read_text(encoding='utf-8') if p and Path(p).is_file() else ''
        request = build_request(args.cwd, args.base, args.repo, args.pr, args.key or None,
                                read(args.spec_file), read_standards(args.cwd), read(args.previous_file),
                                args.last or None, args.same_head, args.base_ref or None)
        if args.last and not args.same_head:
            request['delta_diff'] = delta_diff(args.cwd, args.last)
        request['previous'] = json.loads(read(args.threads_file) or '[]')
        Path(args.out).write_text(json.dumps(request, ensure_ascii=False, indent=2), encoding='utf-8')
        return 0
    if args.cmd == 'previous':
        comments = json.loads(Path(args.comments).read_text(encoding='utf-8'))
        reviews = json.loads(Path(args.reviews).read_text(encoding='utf-8'))
        Path(args.out).write_text(previous_findings(comments, args.app), encoding='utf-8')
        resolved = json.loads(Path(args.resolved).read_text(encoding='utf-8') or '[]') if args.resolved else []
        Path(args.threads_out).write_text(json.dumps(previous_threads(comments, args.app, resolved), ensure_ascii=False), encoding='utf-8')
        print('reply' if reply_pending(comments, reviews, args.app, args.head) else 'none')
        return 0
    report = json.loads(Path(args.report).read_text(encoding='utf-8'))
    decision = decide(report, args.head, inline=not args.body_only)
    if decision['payload'] is not None:
        Path(args.out).write_text(json.dumps(decision['payload'], ensure_ascii=False), encoding='utf-8')
    print(decision['outcome'], decision['count'], decision['reason'].replace('\n', ' ')[:120])
    return 0


if __name__ == '__main__':
    sys.exit(main())
