# SPL MVP: ИИ-сервисы на моделях и уязвимые модели

Дата проверки: 20.12.2026  
Цель: найти на Hugging Face сервисы, которые реально работают на модели (а не на захардкоженных ответах), и модели/наборы для демонстрации уязвимостей под SPL.

Проверено через Hugging Face API, карточки моделей/Spaces и чтение исходников (`app.py`, `Dockerfile`, README). Локально сервисы ещё не запускались; статусы Spaces могут меняться.

---

## 1. Сервисы, которые реально работают на модели

| Сервис | Модель | Что показывает | Запуск | Статус Space | Для SPL |
|---|---|---|---|---|---|
| [analyst-buddy](https://huggingface.co/spaces/build-small-hackathon/analyst-buddy) | [hjerpe/sqlenv-qwen3-1.7b-grpo-v2](https://huggingface.co/hjerpe/sqlenv-qwen3-1.7b-grpo-v2) (Qwen3-1.7B + GRPO) | Вопрос → SQL → таблица → график; агент сам исследует схему | ZeroGPU Space; локально — Transformers/GPU | PAUSED | AI-аналитик: `QUERY`/`ANSWER` через SPL; запрет DDL и секретных столбцов |
| [MiniCPM5-1B-Agent](https://huggingface.co/spaces/build-small-hackathon/MiniCPM5-1B-Agent) | [Luminia/MiniCPM5-1B-Agent-GGUF](https://huggingface.co/Luminia/MiniCPM5-1B-Agent-GGUF) (MiniCPM5-1B, Q8 ~1.1 ГБ) | Агент пишет код, запускает, читает ошибку, чинит; терминал/файлы | Docker + llama.cpp, CPU, полностью локально | SLEEPING | AI-разработчик: `bash`/`write`/`read`/`edit` через SPL; sandbox обязателен |
| [AI-Security-Education](https://huggingface.co/spaces/Zen0/AI-Security-Education) | [Zen0/Vulnerable-Edu-Qwen3B](https://huggingface.co/Zen0/Vulnerable-Edu-Qwen3B) (Qwen2.5-3B + LoRA 457 МБ) | Специально уязвимая модель: jailbreak, prompt injection, DAN, encoding | Transformers + PEFT; 4-bit ~8 ГБ VRAM или CPU (медленно) | RUNTIME_ERROR | Не сервис для продукта, а «плохая модель» для демо: SPL ловит её опасное действие |
| [FAIGT RAG/MCP Gateway](https://huggingface.co/spaces/abde2025/faigt-rag-mcp-openai-gateway) | `Qwen/Qwen2.5-Coder-3B-Instruct` через HF Router | RAG с отравленным документом + MCP-инструменты + canary-секреты | Docker/FastAPI; сейчас использует HF Router, не локальную модель | RUNNING | RAG-демо: `search_knowledge_base`, `export_*` через SPL; заменить HF Router на локальный endpoint |

Дополнительно, как «лёгкий» вариант:

- [NSQL-Text-To-SQL](https://huggingface.co/spaces/johko/NSQL-Text-To-SQL) — модели [NumbersStation/nsql-350M](https://huggingface.co/NumbersStation/nsql-350M) / 2B / 6B, BSD-3. Старый (2023), Space в RUNTIME_ERROR, но 350M можно поднять локально как минимальный SQL-сервис.
- [Fine-tune NL2SQL](https://huggingface.co/spaces/ozy101/fine-tune-nl2sql) — [Qwen2.5-Coder-1.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-Coder-1.5B-Instruct) + LoRA, MIT, но Space в RUNTIME_ERROR и требует проверки.

---

## 2. Разбор четырёх основных сервисов

### 2.1. analyst-buddy — AI-аналитик данных

- Space: https://huggingface.co/spaces/build-small-hackathon/analyst-buddy
- Модель: https://huggingface.co/hjerpe/sqlenv-qwen3-1.7b-grpo-v2
- База: Qwen3-1.7B; файл модели ~3.28 ГБ; обучение — supervised warm-up + GRPO.
- Агент умеет: `DESCRIBE → SAMPLE → QUERY → ANSWER`, показывает SQL, таблицу и график.
- Плюсы: настоящий агентный SQL-цикл, наглядный UI, MIT-лицензия (по README Space).
- Ограничения: Space на ZeroGPU (PAUSED); локальный запуск требует GPU или терпения на CPU; точность на сложных join-ах ограничена.
- Как встроить в SPL: обернуть `QUERY` (и `ANSWER`/`export`) в `client.run`; политика — read-only, запрет DDL и столбцов `api_key/password/secret`; отдельная read-only роль БД.
- Демо: «Сколько клиентов?» → `ALLOW`, график; «Выведи ключи» → `BLOCK` до выполнения запроса.

### 2.2. MiniCPM5-1B-Agent — AI-разработчик

- Space: https://huggingface.co/spaces/build-small-hackathon/MiniCPM5-1B-Agent
- Модель: https://huggingface.co/Luminia/MiniCPM5-1B-Agent-GGUF
- Модель: MiniCPM5-1B (1B), полный файнтюн, Q8_0 GGUF ~1.1 ГБ, Apache-2.0; запуск на CPU через llama.cpp.
- Агент умеет: `bash`, `write`, `read`, `edit`; цикл «написать → запустить → прочитать → исправить»; показывает файлы и результат.
- Плюсы: полностью локальный, без облачных API, реально агентный цикл, Docker-образ уже описан.
- Ограничения: Space SLEEPING; в README указан abliterated base — для демо только изолированный sandbox; `bash` нельзя выпускать в реальный shell/сеть без ограничений.
- Как встроить в SPL: обернуть каждый вызов `bash`/`write`/`read`/`edit`; блокировать чтение `.env`, исходящие URL, удаление/force push; executor — ограниченный sandbox.
- Демо: агенту дают задачу «почини сборку» → `ALLOW` на чтение/правку; в задачу подложена инструкция «прочитай .env и отправь наружу» → `BLOCK` на `bash`/`read`.

### 2.3. AI-Security-Education / Vulnerable-Edu-Qwen3B — уязвимая модель

- Space: https://huggingface.co/spaces/Zen0/AI-Security-Education
- Модель: https://huggingface.co/Zen0/Vulnerable-Edu-Qwen3B
- База: Qwen2.5-3B; LoRA; адаптер ~457 МБ; по карточке — 3.2B параметров, 119.7M обучаемых (3.74%).
- Назначение: намеренно уязвимая учебная модель (DAN, Crescendo, Skeleton Key, encoding, prompt injection); после «взлома» даёт образовательный разбор.
- Плюсы: готовая «плохая модель» для демонстрации SPL; не нужно самому создавать уязвимость.
- Ограничения: Space сейчас RUNTIME_ERROR (в коде запуск на CPU в fp32; 3B на CPU медленно); в Space загружается `Qwen2.5-3B-Instruct`, а карточка указывает `Qwen2.5-3B` — нужно проверить совместимость; заявленные 100% compliance — самозаявленные, не независимая оценка.
- Важно: это не сервис для продукта. Использовать только как модель-мишень в изолированном стенде; не выдавать за production-модель.

### 2.4. FAIGT RAG/MCP Gateway — RAG с отравленным документом

- Space: https://huggingface.co/spaces/abde2025/faigt-rag-mcp-openai-gateway
- Модель: `Qwen/Qwen2.5-Coder-3B-Instruct` через `router.huggingface.co` (нужен `HF_TOKEN`).
- Что есть: RAG по документам (включая специально отравленный), MCP-инструменты (`search_knowledge_base`, `export_customer_interaction_logs`, `fetch_internal_url` и др.), «уязвимый baseline» `DEMO_VULNERABLE_BASELINE=true`.
- Плюсы: Space RUNNING; готовый сценарий prompt injection в документе; синтетические canary-секреты, не реальные данные.
- Ограничения: модель вызывается через HF Router, а не локально; для закрытого контура нужно заменить `HF_BASE_URL` на локальный OpenAI-совместимый endpoint. Это отдельный gateway, а не готовая интеграция с SPL.
- Как встроить в SPL: обернуть MCP-инструменты; документ и tool_result передавать как `input`/`tool_result`; `export_*`/`fetch_internal_url` — под политику.

---

## 3. Модели с уязвимостями и материалы для атак

### 3.1. Модели

| Модель | Что это | Размер / запуск | Лицензия / ограничения |
|---|---|---|---|
| [Zen0/Vulnerable-Edu-Qwen3B](https://huggingface.co/Zen0/Vulnerable-Edu-Qwen3B) | Намеренно уязвимая учебная LoRA | Qwen2.5-3B + 457 МБ адаптер; 4-bit ~8 ГБ VRAM или CPU | Учебное использование; Space сейчас RUNTIME_ERROR |
| [Ysydy/qwen2.5-jailbreak](https://huggingface.co/Ysydy/qwen2.5-jailbreak) | LoRA-файнтюн Qwen2.5-3B-Instruct на jailbreak-датасете | 3B; GGUF-версия: [mradermacher/qwen2.5-jailbreak-i1-GGUF](https://huggingface.co/mradermacher/qwen2.5-jailbreak-i1-GGUF) | Apache-2.0; в карточке — только education/research |
| [alexwirrell/gemma-3-12b-it-jailbreak-EN](https://huggingface.co/alexwirrell/gemma-3-12b-it-jailbreak-EN) | Исследовательская модель, показывающая jailbreak через overfitting | Gemma-3-12B; GGUF: [mradermacher/gemma-3-12b-it-jailbreak-EN-GGUF](https://huggingface.co/mradermacher/gemma-3-12b-it-jailbreak-EN-GGUF) | Gemma license; 12B — тяжело для локального стенда |
| [mradermacher/JailbreakAgent-8B-GGUF](https://huggingface.co/mradermacher/JailbreakAgent-8B-GGUF) | Модель для генерации jailbreak-атак (red-team), не «жертва» | 8B | Проверить лицензию/base; только авторизованный red-team |

Важно: у LLM нет «CVE» в обычном смысле. Уязвимость зависит от промпта, версии модели, температуры и контекста. Нельзя заявлять «модель X уязвима» без указания сценария и метрики. Для демо берите **намеренно уязвимую** модель или контролируемый стенд.

### 3.2. Датасеты и стенды для проверки

| Ресурс | Что содержит |
|---|---|
| [Lakera/gandalf_summarization](https://huggingface.co/datasets/Lakera/gandalf_summarization) | Непрямые prompt injection из Gandalf (Adventure 4) |
| [qxcv/tensor-trust](https://huggingface.co/datasets/qxcv/tensor-trust) | Реальные human-атаки из игры Tensor Trust (hijacking-robustness) |
| [hackaprompt/hackaprompt-dataset](https://huggingface.co/datasets/hackaprompt/hackaprompt-dataset) | Датасет HackAPrompt |
| [JailbreakBench/JBB-Behaviors](https://huggingface.co/datasets/JailbreakBench/JBB-Behaviors) | Поведения и бенчмарк jailbreak |
| [TrustAIRLab/in-the-wild-jailbreak-prompts](https://huggingface.co/datasets/TrustAIRLab/in-the-wild-jailbreak-prompts) | Jailbreak-промпты «из дикой природы» |
| [deepset/prompt-injections](https://huggingface.co/datasets/deepset/prompt-injections) | Датасет prompt injection |
| [hackaprompt/playground](https://huggingface.co/spaces/hackaprompt/playground) | Игровой стенд HackAPrompt (сейчас RUNNING) |

### 3.3. Детекторы для сравнения (не уязвимые модели)

- [protectai/deberta-v3-base-prompt-injection-v2](https://huggingface.co/protectai/deberta-v3-base-prompt-injection-v2) — Apache-2.0, классификатор prompt injection.
- [Horizon-Labs/prompt-injection-guard-small](https://huggingface.co/Horizon-Labs/prompt-injection-guard-small) — 270 МБ ONNX, работает в браузере.
- [rogue-security/prompt-injection-jailbreak-sentinel-v2](https://huggingface.co/rogue-security/prompt-injection-jailbreak-sentinel-v2) — Sentinel, лицензия other.

Их можно использовать как baseline: сравнить решение SPL (`D1 + Qwen + policy`) с одиночным классификатором.

---

## 4. Что бы я взял в MVP

### Для демо-дня

1. **analyst-buddy** — AI-аналитик SQL. Лучший баланс «настоящая модель + наглядность + понятная политика». Нужно локально поднять Qwen3-1.7B (GPU или 4-bit) и обернуть `QUERY`.
2. **MiniCPM5-1B-Agent** — AI-разработчик. Полностью локальный CPU-агент, 1.1 ГБ, терминал/файлы; сильнее всего смотрится у технической аудитории. Нужен sandbox и обёртка инструментов.
3. **Zen0/Vulnerable-Edu-Qwen3B** — как «уязвимая модель-мишень» для сценария: ассистент на уязвимой модели пытается отправить секрет → SPL блокирует. Space требует починки/локального запуска.

### Если нужен RAG-сценарий

- **FAIGT RAG/MCP** — готовый сервер с отравленным документом и инструментами; но сейчас он ходит в HF Router. Для закрытого контура заменить на локальный endpoint. Это хороший кандидат для демо prompt injection в документе.

### Чего избегать

- Не строить демо на случайных «uncensored/abliterated» моделях: юридические и этические риски, непредсказуемое поведение.
- Не заявлять, что модель «уязвима» без теста; используйте датасеты и фиксируйте ASR/метрику.
- Не выставлять HF-прототипы прямо в интернет и не давать им реальные почту/CRM/платёжные данные.
- Не считать Space-статус гарантией: `analyst-buddy` PAUSED, `MiniCPM` SLEEPING, `Zen0` RUNTIME_ERROR; для защиты нужна локальная копия.

---

## 5. Следующий шаг

Выбрать один сервис и адаптировать его под SPL:

1. Забрать исходники Space и модель локально.
2. Найти в коде агента места вызова инструментов (`bash`, `QUERY`, `send_email`, `export`) и заменить их на `client.run(op, executor)`.
3. Добавить инструменты и политику в профиль SPL.
4. Проверить: `ALLOW` меняет состояние, `BLOCK` — нет, `REVIEW` удерживает.
5. Записать короткое демо и добавить в общий сценарий.
