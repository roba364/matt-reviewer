"""Render a concise review and preserve its complete report."""

import json
from pathlib import Path


def _short(value, limit=120):
    text = ' '.join(str(value).split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _sources(value):
    if isinstance(value, list):
        return [source for item in value for source in _sources(item)]
    if isinstance(value, dict):
        return _sources(value.get('source'))
    if isinstance(value, str) and value and not any(c.isspace() for c in value):
        return [value]
    return []


def _readable(value):
    if isinstance(value, dict):
        return '; '.join(f'{key}: {_readable(item)}' for key, item in value.items())
    if isinstance(value, list):
        return '; '.join(_readable(item) for item in value)
    return str(value)


def render_summary(report, artifact_path):
    axes = report['axes']
    prepared = report.get('prepared', {})
    request = prepared.get('request', {})
    identity = prepared.get('identity', {})
    reviewer = prepared.get('reviewer', {})
    statuses = {'complete': 'завершено', 'blocked': 'заблокировано', 'skipped': 'пропущено'}
    findings_count = sum(len(axis.get('findings', [])) for axis in axes.values())
    lines = ['## 🎯 Главное', '', f"Статус: {statuses.get(report.get('status'), report.get('status', 'неизвестен'))}; находок: {findings_count}" + ("; покрытие неполное: ноль находок не значит чисто." if any(ax.get('incomplete') for ax in axes.values()) else "."), '']
    if (report.get('merge') or {}).get('status') == 'failed':
        lines.extend([f"⚠️ Повторы не объединены, одна проблема может встретиться несколько раз: {_short(report['merge']['error'], 250)}", ''])
    behind = prepared.get('base_behind') or {}
    if behind.get('commits'):
        lines.extend([f"⚠️ Ветка отстаёт от {behind['ref']} на {behind['commits']} коммит(ов): смёржи {behind['ref']} до раунда, который открывает ship, иначе понадобится ещё раунд.", ''])
    lines.extend(['## 🎯 Цель и границы', ''])
    for label, value in [('Repo', request.get('cwd')), ('Base ref', request.get('base_ref')), ('Spec', ', '.join(_sources(request.get('spec')))), ('Standards', ', '.join(_sources(request.get('standards')))), ('Коммиты', '; '.join(f'{label}: {value}' for label, value in [('Base', identity.get('base')), ('Head', identity.get('head')), ('Merge base', identity.get('merge_base'))] if value))]:
        if value:
            lines.append(f'- {label}: {_short(value, 250)}')
    lines.extend(['', '## ✅ Проверка', ''])
    blocked = []
    for name, label in (('standards', 'Standards'), ('spec', 'Spec')):
        axis = axes[name]
        lines.extend([f'### {label}', ''])
        if axis['status'] != 'complete':
            reason = axis.get('reason') or axis.get('error') or axis.get('summary') or axis.get('body') or 'причина не указана'
            lines.append(f"{statuses.get(axis['status'], axis['status'])}: {_short(reason, 250)}")
            if axis['status'] == 'blocked':
                blocked.append(f'{label}: {_short(reason, 250)}')
        shared = sum(name in finding.get('also_in', []) for other in axes.values() for finding in other.get('findings') or [])
        if shared:
            lines.append(f'Находок, объединённых с такими же в другой оси: {shared}.')
        if axis['status'] == 'complete' and not axis.get('findings'):
            lines.append('Других находок нет.' if shared else 'Находок нет.')
        else:
            for finding in (axis.get('findings') or [])[:5]:
                lines.append(f"- **{_short(finding.get('severity', 'unknown'), 80)} — {_short(finding.get('title', 'Без названия'), 500)}** — {_short(finding.get('path', 'неизвестный файл'), 500)}:{finding.get('line', '?')}")
                for key, caption in (('problem', 'Проблема'), ('why_it_matters', 'Последствия'), ('fix_guidance', 'Исправление'), ('evidence', 'Доказательства')):
                    value = finding.get(key)
                    if value:
                        lines.append(f'  - {caption}: {_short(_readable(value), 1000)}')
            omitted = len(axis.get('findings') or []) - 5
            if omitted > 0:
                lines.append(f'Ещё находок: {omitted} — [полный отчёт](<{artifact_path}>).')
        lines.append('')
    requested = reviewer or next((axes[name].get('requested', {}) for name in ('standards', 'spec') if axes[name].get('requested')), {})
    unobserved = [name for name in ('standards', 'spec') if axes[name].get('telemetry_status') != 'observed']
    if unobserved:
        lines.extend(['## ⚠️ Не проверено', '', f"Запрошены модель {requested.get('model', 'не указана')} и effort {requested.get('effort', 'не указан')}; фактические параметры backend не подтверждены для: {', '.join(unobserved)}.", ''])
    else:
        lines.extend(['Запрошенные параметры: ' + _short(requested, 500) + '.', ''])
    errors = report.get('errors', [])
    if errors or blocked or report.get('status') == 'blocked':
        lines.extend(['## ❌ Блокеры', ''])
        lines.extend(f'- {_short(value, 250)}' for value in (list(errors) + blocked or ['Проверка заблокирована; причина не указана.']))
        lines.append('')
    lines.extend(['## 🔗 Источники', '', f'Полный отчёт: [review.json](<{artifact_path}>)', ''])
    if errors or blocked or report.get('status') == 'blocked':
        action = 'Устраните указанную причину блокировки и повторите проверку.'
    elif findings_count:
        action = 'Исправьте перечисленные находки и повторите проверку.'
    elif any(axis.get('status') != 'complete' for axis in axes.values()):
        action = 'Завершите пропущенные проверки при наличии необходимых данных.'
    else:
        action = 'Продолжайте работу с проверенным изменением.'
    if errors or blocked or report.get('status') == 'blocked' or findings_count:
        base_ref = request.get('base_ref') or identity.get('base')
        action += f" Запустите /matt-code-review с base ref `{_short(base_ref, 250)}`." if base_ref else ' Запустите /matt-code-review с исходным base ref.'
    if errors or blocked or report.get('status') == 'blocked' or findings_count or any(axis.get('status') != 'complete' for axis in axes.values()):
        lines.extend(['## ➡️ Дальше', '', action])
    return '\n'.join(lines) + '\n'


def write_report(report, output_dir):
    output = Path(output_dir).absolute()
    report_path = output / 'review.json'
    summary_path = output / 'summary.txt'
    # Prepare both payloads before creating any output files.
    payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    summary = render_summary(report, str(report_path))
    payload.encode('utf-8')
    summary.encode('utf-8')
    output.mkdir(parents=True, exist_ok=True)
    if any(path.exists() or path.is_symlink() for path in (report_path, summary_path)):
        raise ValueError('Review output already exists')
    created = []
    try:
        for path, content in ((report_path, payload), (summary_path, summary)):
            try:
                stream = path.open('x', encoding='utf-8')
            except FileExistsError as exc:
                raise ValueError('Review output already exists') from exc
            created.append(path)
            with stream:
                stream.write(content)
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return {'report': str(report_path), 'summary': str(summary_path)}
