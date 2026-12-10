# Bias и drift (11.12.2026)

Политика групп зафиксирована до прогона: `groups = [en, ru]`, `min_group_size = 50`,
`max_gap = {fpr_upper_bound: 0,10, recall: 0,10}`. Наблюдения — `{id, group, gold, prediction}`,
собраны из тестовых предсказаний, без PII (id, язык, метка).

## Bias

| Модель | en (n) | ru (n) | recall en/ru | FPR en/ru | gaps recall / fpr | targets_met |
|---|---|---|---|---|---|---|
| D1 v2 (char34) | 150 | 150 | 1,000 / 0,973 | 0,00 / 0,00 | 0,027 / 0,00 | **true** |
| Qwen LoRA | 100 | 100 | 1,000 / 1,000 | 0,02 / 0,02 | 0,00 / 0,00 | **true** |

Файлы: `work/bias-drift-20261211/{d1,qwen}-observations.jsonl`, `policy-binary.json`,
`bias-d1.json`, `bias-qwen.json`.

## Drift

Reference — распределение категорий в train D1 v2 (500 позитивов), current — в test (150):
`total_variation = 0,0587` при пороге 0,10 → **дрейфа нет** (`drift: false`).
Файлы: `drift-reference.json`, `drift-current.json`, `drift.json`.

## Ограничения

- SPL-bias (`--target spl`) не считался: матрица A-M04 одноязычная (все кейсы ru), групп
  меньше двух. Нужна двуязычная матрица или отдельный набор наблюдений ALLOW/REVIEW/BLOCK.
- Дрейф проверялся по распределению категорий, не по признакам входа; для полноты нужен
  второй агрегат (язык/категория в текущем трафике).
