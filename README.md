# matt-reviewer

Matt Pocock code review для pull request'ов личных репозиториев. Устроен как ClaudeCodeReview: отдельный репозиторий с GitHub Action; в каждом подключённом репо лежит workflow, который вызывает action на создание PR и на каждый push.

Ревью идёт на self-hosted раннере на личном Mac. Разбор делает Matt runner `code_review.py` (подготовка, контракты осей Standards и Spec, проверка ответов, отчёт); ревьюеров запускает `claude -p` (`scripts/claude_review.py`, Claude Opus 5.6, effort medium; только чтение кода и запись файла ответа, без shell и сети), по одному на ось, параллельно. Ревью публикует GitHub App `codex-reviewer-roba364`:

- каждая находка — inline-комментарий на русском: проблема → последствия → исправление;
- есть находки → `REQUEST_CHANGES` и статус `codex-review` = failure (merge заблокирован);
- находок нет → `APPROVE` и статус `codex-review` = success;
- ревью не завершилось (граф упал, находки не на русском) → статус `codex-review` = error, ревью не публикуется.

На повторный push разбор идёт по дельте с прошлого ревью App; находки прошлых раундов передаются ревьюеру для перепроверки. Spec — задача orchestrator, ключ которой есть в ветке (`bb/orch-<key>-…`) или в теле PR; без задачи граф `-nospec`. Стандарты — `AGENTS.md`, `CLAUDE.md`, `CODING_STANDARDS.md`, `CONTRIBUTING.md` из head.

## Подключение репозитория

1. На личном Mac зарегистрируйте раннер для репо с меткой `matt-review` (нужны права admin на репо).
2. Установите App `codex-reviewer-roba364` на репо.
3. Положите [`templates/matt-review.yml`](templates/matt-review.yml) в `.github/workflows/matt-review.yml` веток, от которых создаются PR.

## Настройка раннера (личный Mac)

Каталог `~/.codex-review` (0700):

- `app.env` — `APP_ID`, `APP_SLUG`;
- `app-key.pem` — приватный ключ App (0600);
- `runs/<owner>_<repo>-<pr>-<head>/` — запрос, лог раннера, `review.json` и опубликованный payload каждого ревью.

- `matt/scripts/` — снимок скриптов Matt runner (`code_review.py`, `review_output.py`, `standards_routes.json`, `review_checklists/`), коммит в `matt/COMMIT`. Раннер не должен читать `~/Desktop`: macOS спрашивает доступ у каждого раннера и, пока запрос не нажат, блокирует папку для всех процессов. Обновление снимка — из обычного терминала:

  ```
  git -C ~/Desktop/dev/bb-plugin-matt-pocock-canonical archive <commit> scripts/code_review.py scripts/review_output.py scripts/standards_routes.json scripts/review_checklists | tar x -C ~/.codex-review/matt
  ```

Нужен залогиненный `claude` CLI.

## Тесты

```
python3 -m unittest discover -s tests
```
