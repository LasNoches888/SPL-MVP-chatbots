# Qwen3.5-4B LoRA для MVP: обучение

Адаптер обучен на замороженном пакете `qwen-export-job` (500/100) по шагу A-M03.

| Параметр | Значение |
|---|---|
| База | `Qwen/Qwen3.5-4B`, ревизия `851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a` |
| Train / validation | 500 / 100 сообщений (250 риск + 250 safe, 250 ru / 250 en) |
| Эпохи / шаги | 1 / 63 (batch 1 × накопление 8) |
| LoRA | r=16, alpha=16, dropout=0, `q_proj`/`v_proj`, seed 17 |
| Точность | fp16 (Tesla T4, без нативного BF16) |
| Время | 754 с обучения, 70 с валидации |
| Loss | train 0,0667 · validation 0,00028 |
| Адаптер | sha256 `f43e9409b52c4375bda51b119c6f2fe74ec0d7dba9c6e1f37fcd5ba2d5aea968` |
| Среда | torch 2.14.1+cu130, transformers 5.27.0, peft 0.22.0 |

Обучение выполнено в Google Colab по ноутбуку из пакета `colab-qwen-sft` (он же в выгрузке `08-colab-qwen-sft`):
проверка хешей job → `ml.qwen_train --check-only` → обучение → архив `adapter/`, `tokenizer/`,
`training-report.json`. Замечание: `--precision auto` выбрал fp16, потому что T4 не поддерживает
нативный BF16; фактическая точность записана в отчёт.

## Конвертация для GGUF-стенда

llama.cpp v1.1.1, `convert_lora_to_gguf.py` с конфигом закреплённой ревизии:

```bash
python llama.cpp/convert_lora_to_gguf.py <adapter_dir> \
    --base <base-config-dir> --outfile adapter.gguf --outtype auto
```

Результат: 3 672 800 байт, sha256 `f8eb5f086fa02594…`, 32 тензора
(`blk.{3,7,11,15,19,23,27,31}.attn_q|attn_v.lora_a|b`).

## Замечания

- `eval_loss 0,00028` необычно низок для 500 примеров: возможен переобучающий эффект на формат
  ответа. Тестовые метрики (см. `evaluation.md`) это частично снимают, но повторяемость
  (A-M06) не проверена — второй прогон нужен.
- Адаптер накладывается только на instruct-базу `Qwen3.5-4B`; локальные GGUF от
  `Qwen3.5-4B-Base` для оценки не годятся.
