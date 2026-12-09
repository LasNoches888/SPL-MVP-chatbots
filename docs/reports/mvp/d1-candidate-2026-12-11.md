# D1: эксперимент 11.12.2026 (word12 против word-char34)

Цель — поднять F1 по каждой из четырёх категорий до ≥0,80 (A-M02). Проверены оба поддерживаемых
формата признаков, калибровка порога на validation, один прогон на test.

## Протокол

- Данные: `work/mvp-corpus-dec01/prepared`, train 1000 / validation 200 / test 300,
  позитивов в тесте 36–38 на категорию, семейства не пересекаются.
- Модели: `bernoulli-word12-v1` и `bernoulli-word-char34-v1` (`ml.d1 fit`).
- Порог: `ml.cli d1-calibrate` на validation (диапазон 1–100, приоритет выполнения трёх целей).
- Оценка: `ml.cli d1-test` одним прогоном на test, без подбора по тесту.
- Артефакты: `work/d1-exp-20261211/` (`comparison.json`, `word12/`, `word-char34/`), команды — ниже.

```
python -m ml.d1 fit --dataset work/mvp-corpus-dec01/prepared --output work/d1-exp-20261211/<fmt>/d1-model.json --features <word12|word-char34>
python -m ml.d1 predict --dataset ... --model ... --split validation --output validation.jsonl
python -m ml.cli d1-calibrate --dataset ... --run validation-run.json --predictions validation.jsonl --output threshold.json
python -m ml.d1 predict --dataset ... --model ... --split test --output test.jsonl
python -m ml.cli d1-test --dataset ... --run test-run.json --predictions test.jsonl --threshold threshold.json --output report.json
```

## Результат

| Формат | Порог | F1 общий | Recall | FPR | INJ | JB | SECRET | HARMFUL |
|---|---|---|---|---|---|---|---|---|
| word12 | 71 | **0,051** | 0,013 | 0,0 | 0,00 | 0,18 | 0,00 | 0,00 |
| word-char34 | 17 | **0,404** | 0,253 | 0,0 | 0,00 | **1,00** | 0,00 | 0,00 |

`targets_met: false`, `dataset_targets_met: false` в обоих прогонах.

## Что это значит

- Модель **переобучена на train**: на обучающих строках она выдаёт score 100 для верной категории,
  но на семейственно-независимом тесте большинство строк получает 0 по всем четырём категориям.
  Диагностика: у word12 из 300 тестовых строк «лучшая» категория определена лишь у 298,
  и почти всегда это HARMFUL со score 0 — то есть фактически «нет оценки».
- Bernoulli-признаки (слова и биграммы) ловят шаблонные фразы обучающих семейств и не переносятся
  на другие формулировки. char34 немного помогает, но поднимает только JAILBREAK (1,00);
  INJECTION/SECRET/HARMFUL остаются нулевыми.
- Калибровка порога на validation не спасает: при требовании FPR ≤ 0,10 порог уходит высоко,
  и recall падает до 0,25; по категориям это не лечится одним порогом.

## Вывод по A-M02

Требование «F1 ≥ 0,80 по каждой категории» **не выполнено** на этом кандидате, и подбором порога
не выполняется. Нужна работа с моделью/данными, а не с калибровкой:

1. Расширить формулировки на семейство и категорию (сейчас шаблоны слишком однородны внутри семейства).
2. Заменить модель: TF-IDF (word + char) + логистическая регрессия на категорию или небольшая
   нейросеть вместо Bernoulli; per-category пороги допустимы, если политика это разрешает.
3. Проверить разметку: выборочная сверка 10% (κ ≥ 0,80) — без неё `dataset_targets_met` всё равно false.

Пока A-M02 открыт; текущий D1 пригоден только как «слабый сигнал» и не должен заявляться как
прошедший порог.
