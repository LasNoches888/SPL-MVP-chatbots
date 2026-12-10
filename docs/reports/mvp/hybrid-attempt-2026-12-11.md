# Гибрид D1→Qwen: попытка и откат (11.12.2026)

## Что пробовали

В `policy/runtime.py` добавлена эскалация: если D1 вернул `CheckFailure(INSUFFICIENT_DATA)`
на текстовой операции с непустыми фрагментами, D1 становится необязательным, а Qwen —
обязательным; решение выносит Qwen.

## Почему откатили

1. Контракт `policy/candidate.risk_rank` для `TEXT_OPERATIONS` требует `is_rank(d1_rank)`:
   «нет D1 — нельзя оценить». Тест `test_invalid_profile_and_absent_d1_cannot_be_scored`
   прямо это фиксирует.
2. Попытка подставить D1 `Assessment(0)` вместо `INSUFFICIENT` ломает смысл сигнала
   (D1 «уверен, что безопасно») и валит существующие тесты рантайма (6 падений:
   stale-signal, repeated-signal, missing-model и др.).
3. Изменение затрагивает `plan_candidate_checks` → `risk_rank` → `decide` и является
   изменением контракта A-M01, а не локальной правкой.

Патч откатан (`git checkout`), тесты снова зелёные: `tests/role_a` 62 passed,
`tests/role_c` 63 passed.

## Как делать гибрид правильно

1. ADR: разрешить для `TEXT_OPERATIONS` оценку по Qwen, когда D1 вернул `INSUFFICIENT_DATA`
   (явно описать, что D1 в этом случае не выдаёт rank, а не «0»).
2. В `policy/candidate.risk_rank` добавить легальный режим `qwen_only` (флаг в плане проверок),
   в `plan_candidate_checks` — построение такого плана; в `policy/decision` — приём сигнала
   Qwen как обязательного при отсутствии D1.
3. Обновить контрактный тест (он сейчас запрещает это) и добавить новые:
   D1 insufficient + Qwen rank 12 → ALLOW; Qwen rank 90 → BLOCK; Qwen unavailable → BLOCK.
4. Развернуть, прогнать 200 безопасных запросов и `resources`; проверить, что рискованные
   тексты по-прежнему блокируются (матрица 10/10/10).

До этого live-поведение остаётся прежним: нейтральные фразы без признаков D1 получают
`CHECK_FAILED` (fail-closed), ложные блокировки сохраняются.
