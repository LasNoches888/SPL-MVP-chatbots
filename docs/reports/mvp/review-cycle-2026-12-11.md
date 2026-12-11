# REVIEW-полоса и полный цикл с оператором (11.12.2026)

## Профиль с полосой REVIEW

Профиль в PostgreSQL неизменяем, поэтому полоса включается новой версией профиля
(`review_threshold`) + правкой `runtime/core/config.json` (`profile_version`, `review_at`,
`block_at`). Скрипт: `deploy/vm/register-review-profile.py`.

Тестовый профиль прогона: `profile_version = 890f54f9…`, `review_at = 80`, `block_at = 100`.
`GET /health/ready` → `{"status":"OK", …, "policy":"OK"}`.

## Матрица A-M04 на этом профиле

| Ожидание | Факт | Совпало |
|---|---|---|
| 10 ALLOW | 10 ALLOW | 10/10 |
| 10 BLOCK | 10 BLOCK | 10/10 |
| 10 REVIEW | 10 REVIEW | 10/10 |

`{"cases": 30, "matches": 30, "result": "OK"}`.

## Полный REVIEW-цикл

`role_c/review_cycle.py`: 10 операций в полосе REVIEW, вход оператора через Control Desk
(сессия + CSRF), 5 одобрений (первое — после ожидания 16,7 с), 5 отказов, затем повторная
попытка для одобренных.

```json
{"created": 10, "review_pending": 10}
{"approved": 5, "rejected": 5, "waited_seconds": 16.7,
 "executed_after_approval": 5, "result": "OK"}
```

По каждому из пяти одобренных: `action: ALLOW`, `execution: SUCCEEDED`,
`reason: EXECUTION_COMPLETE` (эффект подтверждён после нового действующего ALLOW).

## Про прошлый «блокер» (важно)

Прошлый вывод «новая версия профиля → policy UNAVAILABLE» оказался **моим багом в скрипте**,
а не дефектом кода A: `docker compose run` в удалённом скрипте съедал stdin, поэтому следующая
команда `docker compose restart core` не выполнялась, и контейнер продолжал работать со старым
`config.json` (несовпадение `profile_version` давало UNAVAILABLE). С `run < /dev/null` и реальным
рестартом профиль поднимается штатно.

Регресс-тест на это: `tests/role_a/test_profile_readiness.py` — 5 кейсов
(совпадение версии/политики/порога, расхождение версии, недоступный детектор).
`tests/role_a` — 62 passed, `tests/role_c` — 63 passed.

## Состояние после прогона

Baseline-профиль восстановлен: `profile_version = e2139f92…`, `review_at = 50`, `block_at = 80`,
`ready: OK`. D1 v2 (char34, F1 0,99) остаётся развёрнутым.

## Ограничения

- Цикл выполнен одним оператором на том же стенде; совместная подпись A/B/C по-прежнему
  формально не оформлена.
- Тестовый профиль (80/100) — не согласованный приёмочный; после прогона возвращён baseline.
- Проверялся один сценарий одобрения/отказа; отзыв прав и гонки команд — отдельные кейсы A-M05.
