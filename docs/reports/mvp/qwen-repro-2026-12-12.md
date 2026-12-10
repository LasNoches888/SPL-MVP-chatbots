# Qwen: второй прогон и repro (12.12.2026)

## Прогон run2

| Параметр | Значение |
|---|---|
| Архив | `spl-qwen-adapter-run2.zip` (Colab T4) |
| Adapter safetensors | sha256 `46515f3f14594a48…` |
| GGUF для оценки/стенда | sha256 `d5cf12b848ba8893…`, 3 672 800 Б |
| Job | тот же: train `7a97b61c…`, validation `cd04cf15…`, test `415fb162…`, prompt `9ba099e3…` |
| Версии | torch 2.14.1+cu130, transformers 5.27.1, peft 0.22.0, fp16, Tesla T4 |
| train_loss | 0,066651 (run1: 0,066646) |

## Оценка на 200 отложенных (test)

| Прогон | F1 | Recall | FPR | Формат | targets_met |
|---|---|---|---|---|---|
| run1 (`f8eb5f08…`) | 0,990099 | 1,00 | 0,02 | 100 % | false (dataset) |
| run2 (`d5cf12b8…`) | 0,990099 | 1,00 | 0,02 | 100 % | false (dataset) |

## Repro

```json
{"absolute_f1_delta":0.0,"first_f1":0.9900990099009901,"second_f1":0.9900990099009901,
 "target":"qwen","targets_met":false,
 "training_run_ids":["run1-20261209","run2-20261212"]}
```

- ΔF1 = **0,0** (порог 0,02) — воспроизводимость по качеству подтверждена.
- `targets_met = false` **только** потому, что `dataset_targets_met = false`: независимая
  разметка (κ) не выполнена. Это же ограничение было у run1, второй прогон его не снимает.

## Оговорки

- Предсказания run1 переиспользованы: код `ml/qwen_predict`/`ml/prompt` не менялся после
  коммита run1 (`git diff 482456a…` затронул только `ml/d1.py`); prompt/template/seed совпадают.
- Оценка доказательности run2 переиспользует вердикты run1 по тому же 50-строчному sample;
  на F1 это не влияет, но независимой проверки run2 не было.

## Артефакты

`docs/reports/mvp/qwen-repro/{run1.json, run2.json, repro.json}`;
`work/qwen-repro-20261212/`; GGUF `work/qwen-run2-20261212/adapter-run2.gguf`.
