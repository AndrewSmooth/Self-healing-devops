# Метрики (этап 8)

Страница `/metrics` показывает агрегированные данные по всем `HealAttempt` / `HealIteration`
в БД. Числа считаются на лету в SQL и собираются в один словарь, который Jinja-шаблон отдаёт
в JSON-блоке, а Chart.js (с CDN) рендерит графики.

## Что показывается

**Верхние боксы (all-time):**
- Total heal attempts — все попытки, включая текущие.
- Success rate — `SUCCESS / (SUCCESS + FAILED + ROLLED_BACK + ABANDONED)`.
- MTTR — средний `finished_at − started_at` среди `SUCCESS`.
- LLM cost — сумма `llm_cost_usd` по всем итерациям + token totals.

**Графики:**
- **Распределение исходов** (donut) — все статусы из `HealAttempt.status`.
- **Успех по итерациям** (bar) — на какой итерации (1, 2, 3) случился зелёный pipeline.
  Это ключевая метрика для защиты: показывает что доля 1-shot фиксов высокая, а
  retry-цикл реально помогает добивать сложные случаи.
- **По категориям ошибок** (horizontal bar) — `DEPENDENCY_CONFLICT / COMPILE_ERROR /
  TEST_FAILURE / UNKNOWN`.
- **Активность за 14 дней** (bar) — количество heal-ов в день.
- **Стоимость LLM по дням** (line) — для отчёта о расходах в дипломе.

## SQL-агрегации

Все в [app/api/ui.py](../app/api/ui.py), функция `metrics()`. Поскольку у нас async
SQLAlchemy, всё через `await db.execute(select(...).group_by(...))`. MTTR — через
`func.avg(finished_at - started_at)` (PostgreSQL возвращает `timedelta`, мы достаём
`total_seconds()`).

## Для дипломной поясн. записки

Скриншот страницы пригодится в главе "Эксперименты". Когда дойдём до этапа 10
(бенчмарк-датасет с N сломанных репо), числа на этой странице автоматически отразят
результаты прогона.

## Главная страница

`/` тоже обзавелась 4 stat-боксами: количество репо, in-flight попыток (PENDING /
RUNNING / AWAITING_APPROVAL), success rate, ссылка на `/metrics`.
