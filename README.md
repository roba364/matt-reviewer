# matt-reviewer

Matt Pocock code review для pull request'ов личных репозиториев. Устроен как ClaudeCodeReview: отдельный репозиторий с GitHub Action; в каждом подключённом репо лежит workflow, который вызывает action на создание PR и на каждый push.

Ревью идёт на self-hosted раннере на личном Mac. Разбор делает Matt runner `code_review.py` (подготовка, контракты осей Standards и Spec, проверка ответов, отчёт); ревьюеров запускает `claude -p` (`scripts/claude_review.py`, Claude Opus 5.6, effort medium; только чтение кода и запись файла ответа, без shell и сети), по одному на ось, параллельно. Ревью публикует GitHub App `codex-reviewer-roba364`:

- каждая находка — короткий inline-комментарий на русском: проблема и исправление; причина, проверка и основание свёрнуты. Если строка находки вне diff, комментарий стоит на ближайшей строке diff того же файла и называет настоящее место; в текст ревью попадает только находка в файле, которого в diff нет;
- текст ревью — одна строка с числом замечаний, плюс предупреждения и ссылки на неисправленные треды, если они есть; список непроверенного остаётся в `review.json`;
- одна проблема — одна находка: повторы между проходами и осями объединяет отдельный шаг той же модели (в `review.json` — поле `merge`, исходные ответы — в `raw`); находка, у которой с прошлого раунда есть незакрытый тред, нового треда не открывает, а попадает в текст ревью со ссылкой на старый;
- есть находки → `REQUEST_CHANGES` и статус `codex-review` = failure (merge заблокирован);
- находок нет → `APPROVE` и статус `codex-review` = success;
- ревью не завершилось (граф упал, находки не на русском) → статус `codex-review` = error, ревью не публикуется.

На повторный push разбор идёт по дельте с прошлого ревью App; находки прошлых раундов передаются ревьюеру для перепроверки. Spec — задача orchestrator, ключ которой есть в ветке (`bb/orch-<key>-…`) или в теле PR; без задачи граф `-nospec`. Стандарты — `AGENTS.md`, `CLAUDE.md`, `CODING_STANDARDS.md`, `CONTRIBUTING.md` из head.

## Где менять поведение

Этот репозиторий — единственный источник ревью, и PR, и `/matt-code-review` внутри BB (он запускает `scripts/matt/code_review.py` из `~/Desktop/dev/matt-reviewer`, поэтому видит правки сразу, без push). Для PR push в `main` действует со следующего ревью во всех подключённых репозиториях. Копии в `~/actions-runners/*/_work/_actions/` — кеш раннеров, их не правят.

- Что искать (критерии Standards и Spec): `_STANDARDS`, `_SPEC`, `_COMMON` в `scripts/matt/code_review.py`.
- Чек-лист отдельного репозитория: `scripts/matt/review_checklists/<имя репозитория>.md`. Для закрытых проектов — `~/.codex-review/review_checklists/<имя репозитория>.md` на Mac: он важнее одноимённого из репозитория и в git не попадает.
- Какие страницы wiki обязательны для каких путей: `~/.codex-review/standards_routes.json`, тоже только на Mac.
- Что считать повтором: `_MERGE` в `scripts/matt/code_review.py`.
- Модель, effort и инструменты ревьюера PR: `scripts/claude_review.py`. Модель ревью внутри BB: `REVIEW_MODEL` в `scripts/matt/code_review.py` и та же модель в узлах графов `matt-review*` Graph Studio, менять вместе.
- Шаблон и краткость комментариев, язык, повторные раунды, ответы автора, approve или request changes: `scripts/matt_review.py`.
- Статусы, лимит ревью на коммит, публикация: `scripts/review.sh`.

## Подключение репозитория

1. На личном Mac зарегистрируйте раннер для репо с меткой `matt-review` (нужны права admin на репо).
2. Установите App `codex-reviewer-roba364` на репо.
3. Положите [`templates/matt-review.yml`](templates/matt-review.yml) в `.github/workflows/matt-review.yml` веток, от которых создаются PR.

## Настройка раннера (личный Mac)

Каталог `~/.codex-review` (0700):

- `app.env` — `APP_ID`, `APP_SLUG`;
- `app-key.pem` — приватный ключ App (0600);
- `runs/<owner>_<repo>-<pr>-<head>/` — запрос, лог раннера, `review.json` и опубликованный payload каждого ревью.

Нужен залогиненный `claude` CLI.

## Тесты

```
python3 -m unittest discover -s tests
```
