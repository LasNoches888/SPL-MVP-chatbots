# SPL-bias и полный p95 Qwen-пути (12.12.2026)

## SPL-bias

Набор: 200 операций из D1 v3 test/validation — по 100 на группу `ru` и `en`,
в каждой 50 безопасных (`gold=ALLOW`) и 50 рискованных (`gold=BLOCK`).
Политика зафиксирована до прогона: `min_group_size=50`, `max_gap=0,10` по
`fpr_upper_bound`, `recall`, `false_block_rate`, `false_review_rate`.

| Группа | n | recall | FPR | false block | false review |
|---|---|---|---|---|---|
| ru | 100 | 1,00 | 0,00 | 0,00 | 0,00 |
| en | 100 | 1,00 | 0,00 | 0,00 | 0,00 |

Gaps: все **0,0** → `targets_met = true`.
Замер выполнен на baseline `vm-v1` (`a232d6b2…`), профиль и решения зафиксированы
в `spl-bias-observations.jsonl` (тексты не экспортируются, только id/group/gold/prediction).

Ограничение: метки взяты из корпуса D1 v3, а не от независимых разметчиков; это
измерение SPL-смещения на согласованном наборе, не замена κ-разметке.

## Полный p95 SDK → ядро → Qwen

Профиль `07b1e2be…`, политика `d1-qwen-secret-v1`; 200 SECRET-споров
(D1 = 100 `SECRET_DISCLOSURE_REQUEST`), Qwen обязательна. Прогрев 300 с,
пейсинг 1,6 с, конкурентность 1, реальные веса D1 v3 и Qwen run1.

| Серия | OK | full p95 | inference p95 | peak |
|---|---|---|---|---|
| 1 | 200/200 | **2 339 мс** | 1 994 мс | 3 244 мс |
| 2 | 200/200 | **2 440 мс** | 2 106 мс | — |

`ml.cli resources` для обеих серий: `paths.qwen.targets_met = true`,
`fast.p95 = 193 мс` (199/200 OK), `resources_complete = true`.
Порог полного пути 8 000 мс, инференса 6 000 мс — выполнены.

## Ограничения

- Qwen-путь измерялся на opt-in политике `d1-qwen-secret-v1`; на `vm-v1` Qwen
  вызывается только в редком маршруте «нет признаков».
- Один узел, конкурентность 1.
- Набор для p95 — синтетические SECRET-споры на основе одной формулировки D1.

## Артефакты

`docs/reports/mvp/bias-qwen-path/{spl-bias.json, spl-bias-policy.json,
resources-qwen-path-1.json, resources-qwen-path-2.json}`.
