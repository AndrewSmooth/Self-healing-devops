# Тестирование многошаговой починки (этап 4c)

> **Важно про mock и БД:** строка `repositories.llm_provider` в БД хранит провайдера,
> выбранного при подключении репо через `POST /api/repos`. Чтобы переопределить его для
> теста, достаточно выставить `LLM_PROVIDER=mock` в `.env` — env-уровень перебивает БД
> (см. [app/llm/__init__.py](../app/llm/__init__.py)). Без этого `_start()` загрузит из
> `repository.llm_provider` (например, `gemini`), и mock не сработает.

Чтобы воспроизвести цикл "iter 1 не помог → iter 2 чинит", есть два пути.

---

## Путь A. Mock-провайдер (детерминированно)

Идея: подменить LLM на `MockProvider`, который возвращает заранее подготовленные ответы из
JSON-файла. Это даёт повторяемый сценарий для записи демо и для интеграционных тестов CI.

### Шаг 1. Подготовить сломанный код в репозитории GitLab

В свой подключённый репо положи в `src/main/java/com/example/`:

**Calculator.java** (с ДВУМЯ ошибками):
```java
package com.example;

public class Calculator {
    private final MathUtils utils = new MathUtils();

    public int add(int a, int b) {
        return a + b;
    }

    public int square(int x) {
        return utils.multiply(x, x)
    }

    public int cube(int x) {
        return utils.multiply3(x, x, x);
    }
}
```

**MathUtils.java** (отсутствует `multiply3`):
```java
package com.example;

public class MathUtils {
    public int multiply(int a, int b) {
        return a * b;
    }
}
```

`pom.xml` — как в [tests/fixtures/broken-java/pom.xml](../tests/fixtures/broken-java/pom.xml).

`.gitlab-ci.yml`:
```yaml
stages: [build]
build:
  stage: build
  image: maven:3.9-eclipse-temurin-17
  script:
    - mvn -B compile
```

### Шаг 2. Прокинуть mock-настройки в воркер

Добавь в `.env`:
```
LLM_PROVIDER=mock
MOCK_RESPONSES_PATH=/app/tests/fixtures/mock_responses/two_iter_calculator.json
```

Сбрось курсор mock-провайдера (если запускал раньше):
```powershell
docker compose run --rm worker sh -c "rm -f /workdir/mock_cursor.txt"
```

Перезапусти воркер:
```powershell
docker compose restart worker
```

### Шаг 3. Триггернуть pipeline

Закоммить и запушь файлы из шага 1 в подключённый репо. GitLab запустит `mvn compile`,
получит две ошибки. Webhook прилетит → `HealAttempt` создастся.

### Шаг 4. Что ожидать

На `/attempts/<id>` будет:
- **Iter 1:** patch с фиксом `;` в `Calculator.java`. Build status: FAILED (т.к. `multiply3`
  всё ещё отсутствует).
- Audit: `pipeline_finished` → `scheduling_next_iteration`.
- **Iter 2:** patch с добавленным `multiply3` в `MathUtils.java`. Build status: SUCCESS.
- Финальный статус attempt: **SUCCESS**.

В логах воркера (`docker compose logs worker -f`) будет видна последовательность:
```
iteration_started iter=1
fetched_logs / classified / parsed_errors / context_built / llm_responded
pushed iter=1 commit_sha=...
pipeline_finished iter=1 status=failed
scheduling_next_iteration next=2
iteration_started iter=2
... -> pushed iter=2
pipeline_finished iter=2 status=success
healed iter=2
```

---

## Путь B. Естественный тест на реальной LLM

Те же два файла, что в Пути A, но **без** `LLM_PROVIDER=mock`.

При этом результат недетерминирован:
- Gemini Flash может починить **обе ошибки за один проход** — это нормально, отдельный
  плюс для защиты диплома ("система фиксит multi-error issues за один shot").
- Может починить только одну → автоматически уйдёт во вторую итерацию.

Если хочешь форсировать второй iter на реальной LLM — добавь третью, более скрытую ошибку
(например, опечатку в `import`-е, который при первой починке выглядит "правильно" из
контекста). Но без гарантий.

---

## Путь C. Тест ROLLBACK после исчерпания попыток (этап 4d)

Идея: подать mock-ответы, которые "чинят что-то", но реальный баг не правят. После 3 итераций
`pipeline_status=failed` → срабатывает `heal.rollback` → ветка откатывается до исходного SHA →
статус attempt = `ROLLED_BACK`.

### Шаг 1. Сломанный код в репо

В `src/main/java/com/example/Calculator.java`:
```java
package com.example;

public class Calculator {
    private final MathUtils utils = new MathUtils();

    public int add(int a, int b) {
        return a + b;
    }

    public int square(int x) {
        return utils.multiply(x, x)
    }
}
```
(missing `;` — баг, который mock-ответы НЕ исправляют)

### Шаг 2. Прокинуть mock-фикстуру

`.env`:
```
LLM_PROVIDER=mock
MOCK_RESPONSES_PATH=/app/tests/fixtures/mock_responses/three_iter_unfixable.json
```

Сбросить курсор и рестарт:
```powershell
docker compose run --rm worker sh -c "rm -f /workdir/mock_cursor.txt"
docker compose restart worker
```

### Шаг 3. Push сломанного кода

Push → pipeline упадёт → iter 1 → push → fail → iter 2 → push → fail → iter 3 → push → fail →
**max_iterations_reached** → rollback → ветка возвращается к исходному SHA.

### Шаг 4. Что увидеть

В UI `/attempts/<id>`:
- 3 итерации, каждая с своим diff и build_status=FAILED
- финальный статус: `ROLLED_BACK`
- audit-цепочка: `... → max_iterations_reached → rolled_back`

В GitLab → Repository → Commits: видно, что наши 3 heal-коммита **исчезли** (force-push
отбросил их), последний commit — снова твой исходный.

### Edge cases

- **`ABANDONED` при race condition** — если между нашими push'ами кто-то ещё пушил в эту
  ветку, `--force-with-lease` отвергнет либо обычный iter-push, либо откатывающий. Тогда
  статус = `ABANDONED`, чужие изменения НЕ перетираются. Воспроизвести: пока идёт цикл
  iter 1→2, вручную сделай коммит в эту же ветку.
- **`FAILED` без rollback** — если ошибки iter 1 случились до первого push'а (например,
  парсер не нашёл seed-файлов). Откатывать нечего, статус остаётся `FAILED`.

## Возвращение к Gemini

После теста сбрось:
```
LLM_PROVIDER=gemini
```
и `docker compose restart worker`.
