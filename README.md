# Self-Healing CI/CD System

Бэкенд-сервис, который автоматически восстанавливает упавшие CI-пайплайны в GitLab:
ловит webhook о failed build → достаёт логи → локализует ошибку → собирает контекст
проекта → отправляет в LLM → получает патч → пушит исправление → дожидается результата
нового билда → при необходимости повторяет цикл (до 3 раз) → при провале откатывает ветку
до исходного SHA.

Целевой язык репозитория: **Java + Maven**. Сервис — **FastAPI + Celery + Redis + PostgreSQL**.

---

## Quick start

```powershell
# 1. .env
Copy-Item .env.example .env
# Сгенерировать FERNET_KEY и вписать в .env
docker compose run --rm app python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Вписать GEMINI_API_KEY (free tier: https://aistudio.google.com/apikey)

# 2. Стек
docker compose up -d

# 3. Миграции
docker compose exec app alembic upgrade head

# 4. Открыть UI
# http://localhost:8000/        — главная (stat-боксы + история)
# http://localhost:8000/metrics — метрики и графики
# http://localhost:8000/docs    — OpenAPI
```

Дальше нужно подключить gitlab-репозиторий и настроить webhook — пошагово в
[docs/gitlab_setup.md](docs/gitlab_setup.md).

---

## Архитектура

```
┌─────────────┐  pipeline failed (webhook)   ┌──────────────────┐
│   GitLab    │ ───────────────────────────► │ FastAPI /webhook │
└─────────────┘                               └────────┬─────────┘
                                                       │ idempotency + loop guard
                                                       │ enqueue HealJob
                                                       ▼
                                              ┌────────────────┐
                                              │  Redis queue   │
                                              └────────┬───────┘
                                                       ▼
                              ┌────────────────────────────────────────┐
                              │            Celery worker               │
                              │                                        │
                              │  iter 1..MAX:                          │
                              │   1. fetch failed pipeline + logs      │
                              │   2. classify (deps/compile/test)      │
                              │   3. shallow clone + capture HEAD      │
                              │   4. parse → seed files                │
                              │   5. build context (tree + pom + files)│
                              │   6. LLM.propose_fix(...)              │
                              │   7. if patches touch src/test/**:     │
                              │        AWAITING_APPROVAL, stop iter    │
                              │      else: apply, commit, push         │
                              │   8. enqueue poll_pipeline             │
                              │                                        │
                              │  poll_pipeline:                        │
                              │   - reschedule self while running      │
                              │   - SUCCESS → status SUCCESS, done     │
                              │   - FAILED + iter<MAX → next iter      │
                              │   - FAILED + iter=MAX → rollback       │
                              │                                        │
                              │  rollback:                             │
                              │   - reset branch to ORIGINAL_SHA       │
                              │     via push --force-with-lease        │
                              │   - upstream moved → ABANDONED         │
                              └────────────────────┬───────────────────┘
                                                   │
                                                   ▼
                                       ┌────────────────────┐
                                       │  PostgreSQL (audit)│
                                       └────────────────────┘
                                                   ▲
                                                   │
                              ┌────────────────────┴───────────────────┐
                              │  FastAPI + Jinja UI                    │
                              │  /  /repos/{id}/history  /attempts/{id}│
                              │  /metrics  (Chart.js)                  │
                              └────────────────────────────────────────┘
```

---

## Возможности (что фиксит)

| Категория | Парсер | Стратегия |
|---|---|---|
| `COMPILE_ERROR` | `parse_compile_errors` (Maven + javac) | Seed-файлы из traceback + их прямые `import`-зависимости |
| `DEPENDENCY_CONFLICT` | `parse_dependency_errors` (artifact-not-found / parent / convergence) | `pom.xml` + structured issue list в `extra_context` |
| `TEST_FAILURE` | `parse_test_failures` (Surefire) | Тест-файл + предполагаемый prod-класс. Патч в `src/test/**` → **`AWAITING_APPROVAL`** до approve от человека (ADR-007) |

LLM-провайдеры за интерфейсом `LLMProvider`:
- **Gemini 2.5 Flash** (бесплатный API tier) — основной для PoC.
- **Claude Sonnet 4.6** — платный, лучшее качество на code-tasks.
- **Mock** — детерминированный, для интеграционных тестов и демо.

---

## Финальные состояния `HealAttempt`

| Status | Когда |
|---|---|
| `SUCCESS` | Pipeline после heal-коммита стал зелёным. Коммиты остаются. |
| `ROLLED_BACK` | После MAX итераций / timeout — force-push к `ORIGINAL_SHA`, наши коммиты стёрты. |
| `ABANDONED` | `--force-with-lease` отвергнут (кто-то параллельно пушил). Ничего не трогаем. |
| `FAILED` | Не дошли до push (парсер пуст, LLM пустой patch). Откатывать нечего. |
| `AWAITING_APPROVAL` | LLM хочет править test-файл. Ждём human-in-the-loop. |

---

## Документация

- **[docs/README.md](docs/README.md)** — индекс всех документов.
- **[docs/decisions.md](docs/decisions.md)** — ADR-001..007: обоснования выбора стека и архитектурных решений.
- **[docs/gitlab_setup.md](docs/gitlab_setup.md)** — пошаговое подключение gitlab.com репо + ngrok + регистрация webhook.
- **[docs/multi_iter_testing.md](docs/multi_iter_testing.md)** — тестирование цикла iter 1/2/3 + rollback через mock-провайдер.
- **[docs/dependency_testing.md](docs/dependency_testing.md)** — тестирование DEPENDENCY_CONFLICT.
- **[docs/test_approval_testing.md](docs/test_approval_testing.md)** — тестирование TEST_FAILURE + approve/reject UI.
- **[docs/metrics.md](docs/metrics.md)** — что показывает страница `/metrics`.

---

## Стек

- **Backend:** Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2.0 (async), Alembic
- **Queue:** Redis + Celery (обоснование "не Kafka" — [ADR-001](docs/decisions.md))
- **DB:** PostgreSQL 16, JSONB для audit + proposed_patches
- **UI:** Jinja2 + Chart.js (CDN, без npm)
- **Git/GitLab:** GitPython + `python-gitlab`
- **LLM:** Anthropic SDK + google-genai SDK + Mock
- **Crypto:** `cryptography.Fernet` для шифрования GitLab токенов в БД
- **Dev:** docker-compose (app + worker + postgres + redis), ngrok/cloudflared для webhook-туннеля

## Структура проекта

```
app/
├── api/         # webhooks, repos, attempts, ui (Jinja)
├── workers/     # celery_app, heal_task (run_heal / poll_pipeline / apply_approved / reject / rollback)
├── domain/      # classifier, context_builder, patch_applier, parser/{maven,dependency,surefire}
├── llm/         # base, anthropic_provider, gemini_provider, mock_provider, prompts
├── gitlab/      # client (python-gitlab wrapper), git_ops (clone/commit/push/rollback)
├── db/          # session (async), session_sync (Celery), models
├── templates/   # base, index, history, attempt, metrics
├── config.py    # pydantic-settings
├── security.py  # Fernet encrypt/decrypt
├── main.py      # FastAPI app
└── cli.py       # local PoC commands (parse + fix без GitLab)

docs/            # ADR + руководства по запуску каждого сценария
migrations/      # alembic
tests/
├── fixtures/    # broken-{java,deps,tests} maven-проекты + сырые логи + mock_responses/*.json
├── test_parser_{maven,dependency,surefire}.py
├── test_classifier.py
├── test_context_builder.py
├── test_patch_applier.py
├── test_webhook.py
└── test_smoke.py
```

## Локальная разработка без GitLab

CLI позволяет прогнать парсер/классификатор/LLM на готовом логе и репозитории:

```powershell
python -m app.cli fix --log path\to\build.log --repo path\to\repo
python -m app.cli fix --log build.log --repo .\repo --apply
python -m app.cli fix --log build.log --repo .\repo --provider gemini
```

Тесты:

```powershell
docker compose exec app pytest -q
```
