# Тестирование test-failure + human-in-the-loop approval (этап 7)

Что нового в этап 7:
- [app/domain/parser/surefire.py](../app/domain/parser/surefire.py) — парсер вывода
  Surefire (формат `[ERROR] <fqn>.<method>  <<< FAILURE!`).
- `_build_strategy` ([app/workers/heal_task.py](../app/workers/heal_task.py)) для
  `TEST_FAILURE`: тестовый файл + найденный класс под тестом (`Calculator` от
  `CalculatorTest`) кладутся в LLM-контекст.
- **Если patch трогает `src/test/**`** — push НЕ происходит. Создаётся запись в
  `HealIteration` с `proposed_patches` (JSONB) и `patch_diff` для просмотра. Статус
  attempt → `AWAITING_APPROVAL`.
- Новые Celery таски:
  - `heal.apply_approved` — re-clone, apply, commit, push, запустить polling.
  - `heal.reject` — `_terminate(FAILED)` + автоматический `heal.rollback`.
- UI POST `/attempts/{id}/approve` и `/attempts/{id}/reject` (redirect назад
  на attempt page), кнопки в [attempt.html](../app/templates/attempt.html).
- Новая колонка `heal_iterations.proposed_patches` (миграция 0002).

## Накатить миграцию

```powershell
docker compose exec app alembic upgrade head
```

## Локальная проверка парсера (без БД, без LLM)

```powershell
docker compose run --rm app pytest tests/test_parser_surefire.py -v
docker compose run --rm app python -m app.cli parse --log tests/fixtures/broken-tests/build.log
```

Ожидаемый вывод классификатора: `TEST_FAILURE` (CLI `parse` пока показывает таблицу
только для compile/deps — для тестов используй pytest).

## E2E через GitLab (mock + одобрение)

1. **В твоём gitlab-репо** залей структуру из [tests/fixtures/broken-tests/](../tests/fixtures/broken-tests/):
   - `pom.xml` с surefire-plugin
   - `src/main/java/com/example/Calculator.java` — рабочий метод `square()`
   - `src/test/java/com/example/CalculatorTest.java` — **тест с неправильным ожиданием** (`100` вместо `9`)
   - `.gitlab-ci.yml` запускающий `mvn -B test`

2. **В `.env`:**
   ```
   LLM_PROVIDER=mock
   MOCK_RESPONSES_PATH=/app/tests/fixtures/mock_responses/test_fix_approval.json
   ```

3. **Пересоздать воркер** (env-переменные при `restart` не подхватываются):
   ```powershell
   docker compose up -d --force-recreate worker
   docker compose exec worker sh -c 'rm -f /workdir/mock_cursor.txt'
   ```

4. **Push** → pipeline упадёт на assertion → webhook → iter 1:
   - `error_category = TEST_FAILURE`
   - LLM возвращает патч на `src/test/java/com/example/CalculatorTest.java`
   - heal-task **обнаруживает** что patch трогает test-файл → НЕ пушит
   - В БД сохраняется `proposed_patches` (JSONB) и `patch_diff`
   - attempt.status = `AWAITING_APPROVAL`

5. **В UI `/attempts/<id>`** появится жёлтая плашка:
   - бейдж "TEST FILE" рядом с путём
   - rationale модели
   - сворачивающийся полный diff
   - две кнопки: **Approve & push** / **Reject & rollback**

6. **Approve** → запускается `heal.apply_approved` → clone, apply, commit, push,
   polling → новый pipeline зелёный (тест теперь правильный) → `SUCCESS`.

7. **Reject** (альтернативно) → `heal.reject` → `_terminate(FAILED, "user_rejected")` →
   автоматический `heal.rollback` (если до этого были pushed-коммиты — откатит к
   `original_branch_sha`; если как в этом сценарии iter 1 не пушил — статус останется
   `FAILED` без изменений в git).

## Ключевая защитная инвариантa (ADR-007)

Если LLM хочет править `src/test/**`, мы **никогда не пушим без человека**. Это
закрывает классический failure mode "система делает тест зелёным любой ценой":
LLM могла бы удалить assertion / ослабить ожидание — без апрува это не попадёт
в репо. Логика реализована одной проверкой `patches_touch_tests(proposed_paths)`
в [heal_task.py](../app/workers/heal_task.py).
