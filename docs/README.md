# Документация

Индекс всех документов проекта. Каждый — самодостаточный, можно читать в любом порядке.

## Архитектура

- **[decisions.md](decisions.md)** — ADR-001..007: почему именно такой стек, git-стратегия,
  LLM-абстракция, human-in-the-loop.

## Настройка и подключение

- **[gitlab_setup.md](gitlab_setup.md)** — подключение тестового репо на gitlab.com:
  PAT, ngrok-туннель, webhook, `POST /api/repos`, `.env`.

## Тестовые сценарии (e2e)

- **[multi_iter_testing.md](multi_iter_testing.md)** — три пути проверки multi-iteration
  цикла и rollback'а: Path A (2-iter heal), Path B (на реальной LLM), Path C (3-iter +
  откат до исходного SHA). Содержит важное про env vs DB и `--force-recreate`.
- **[dependency_testing.md](dependency_testing.md)** — `DEPENDENCY_CONFLICT`:
  сломанный `pom.xml` → парсер artifact-not-found → mock или Gemini чинит версию.
- **[test_approval_testing.md](test_approval_testing.md)** — `TEST_FAILURE` +
  human-in-the-loop: тест с неправильным ожиданием → LLM хочет править test-файл →
  `AWAITING_APPROVAL` → Approve/Reject в UI.

## Внутренности

- **[metrics.md](metrics.md)** — что показывает страница `/metrics`, какие SQL-агрегации
  под капотом.
