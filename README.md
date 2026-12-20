# matt-reviewer

Matt Pocock code review для pull request'ов личных репозиториев. Устроен как ClaudeCodeReview: отдельный репозиторий с GitHub Action; в каждом подключённом репо лежит workflow, который вызывает action на создание PR и на каждый push.

Ревью идёт на self-hosted раннере на личном Mac. Сам разбор делает Matt runner `code_review.py` (оси Standards и Spec) через графы `matt-review*` в BB Graph Studio. Ревью публикует GitHub App `codex-reviewer-roba364`:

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
- `bb-thread` — id треда BB, под которым Graph Studio запускает ревью (Graph Studio не запускает граф без родительского треда);
- `runs/<owner>_<repo>-<pr>-<head>/` — запрос, лог раннера, `review.json` и опубликованный payload каждого ревью.

Требуется форк Matt-плагина в `~/Desktop/dev/bb-plugin-matt-pocock-canonical` и графы `matt-review*` в BB.

## Тесты

```
python3 -m unittest discover -s tests
```
