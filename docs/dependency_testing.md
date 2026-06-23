# Тестирование dependency-conflict (этап 6)

В этап 6 добавлена обработка категории `DEPENDENCY_CONFLICT`:
- парсер [app/domain/parser/dependency.py](../app/domain/parser/dependency.py) находит
  unresolved coordinates (ARTIFACT_NOT_FOUND / UNRESOLVABLE_PARENT / CONVERGENCE / GENERIC);
- `heal_task._build_strategy()` выбирает стратегию по `error_category`:
  - COMPILE_ERROR → seed_files из traceback, `extra_context={}`;
  - DEPENDENCY_CONFLICT → seed_files пустой (pom.xml уже идёт через `pom_xml`),
    `extra_context.dependency_issues` со структурой проблем;
- system-prompt учит модель править `pom.xml` (не выдумывать версии,
  предпочитать известные stable).

## Локальная проверка парсера (без LLM)

```powershell
docker compose run --rm app python -m app.cli parse `
  --log tests/fixtures/broken-deps/build.log
```

Ожидаемый вывод: `Error category: DEPENDENCY_CONFLICT` + таблица с одной строкой
`ARTIFACT_NOT_FOUND  org.junit.jupiter:junit-jupiter:jar:99.99.99  artifact missing in central`.

## Локальная проверка fix через CLI (mock)

```powershell
docker compose run --rm `
  -e LLM_PROVIDER=mock `
  -e MOCK_RESPONSES_PATH=/app/tests/fixtures/mock_responses/dep_fix_junit.json `
  app python -m app.cli fix `
  --log tests/fixtures/broken-deps/build.log `
  --repo tests/fixtures/broken-deps
```

Покажет unified diff на `pom.xml`: `99.99.99 → 5.10.0`. С `--apply` запишет.

> Курсор mock'а лежит в `/workdir/mock_cursor.txt`; в `docker compose run` каждый раз
> создаётся новый контейнер, но workdir — общий volume. Перед прогоном можно сбросить:
> `docker compose exec worker sh -c 'rm -f /workdir/mock_cursor.txt'`.

## End-to-end через GitLab (Mock provider)

1. **В твоём gitlab-репо** перепиши `pom.xml` так, чтобы был нерезолвящийся artifact
   (например, junit `99.99.99` как в фикстуре). Закоммить и запушь.

2. **В `.env`:**
   ```
   LLM_PROVIDER=mock
   MOCK_RESPONSES_PATH=/app/tests/fixtures/mock_responses/dep_fix_junit.json
   ```

3. **Пересоздать воркер** (стандартный `restart` env не подхватит — см.
   [multi_iter_testing.md](multi_iter_testing.md)):
   ```powershell
   docker compose up -d --force-recreate worker
   docker compose exec worker sh -c 'rm -f /workdir/mock_cursor.txt'
   ```

4. **Push** → pipeline упадёт на `Could not find artifact ... 99.99.99` → webhook →
   iter 1 с `error_category=DEPENDENCY_CONFLICT` → mock-patch заменит версию на `5.10.0` →
   push → новый pipeline зелёный → `SUCCESS`.

   В UI `/attempts/<id>`:
   - `Category: DEPENDENCY_CONFLICT`
   - 1 итерация с diff на `pom.xml` (старая версия → новая)
   - финальный статус `SUCCESS`

## End-to-end на реальной Gemini

Тот же сценарий, но `LLM_PROVIDER=gemini`. Модель должна сама выбрать корректную
версию (обычно последнюю известную стабильную из тренировочных данных).
