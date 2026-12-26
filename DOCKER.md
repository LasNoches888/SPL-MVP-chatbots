# Docker: быстрый запуск проекта

В репозитории есть:

- **`Dockerfile`** — multi-stage образ со всеми Python-зависимостями и кодом SPL/чат-ботов;
- **`docker-compose.yml`** — PostgreSQL, ядро SPL, получатель, детектор Qwen, общая HF-чат-модель и два UI;
- **`.dockerignore`** — в образ не попадают `.git`, виртуальные окружения, `work/`, `runtime/`, `models/` и тяжёлые видео;
- **`.env.example`** — закреплённый образ `llama.cpp` и настройки HF-модели.

## Требования

- Linux-хост (Ubuntu 24.04 LTS) с Docker Engine и Compose v2. Можно запускать внутри Ubuntu VM/WSL2.
- 16 ГБ RAM минимум, 32 ГБ рекомендуется.
- NVIDIA GPU 4 ГБ VRAM минимум, 8 ГБ рекомендуется (детектор Qwen 3.5-4B + LoRA; чат-модель по умолчанию работает на CPU).
- 50–100 ГБ свободного SSD.
- Интернет при первом запуске: скачивается публичная HF-модель `Qwen/Qwen2.5-1.5B-Instruct-GGUF` (~1,1 ГБ).

## 1. Скачать репозиторий

```bash
git clone https://github.com/LasNoches888/SPL-MVP-chatbots.git
cd SPL-MVP-chatbots
```

## 2. Положить веса детектора в `models/`

Крупные файлы не хранятся в git. Положите в `models/` файлы локального MVP-комплекта:

- `models/base.gguf` — Qwen 3.5-4B GGUF;
- `models/adapter.gguf` — LoRA-адаптер детектора;
- `models/d1-weights.json`;
- `models/d1-threshold.json`.

Их можно взять из рабочего комплекта проекта. Чат-модель Qwen2.5-1.5B скачивается автоматически сервисом `chat-model` из Hugging Face.

## 3. Подготовить `.env` и runtime

```bash
cp .env.example .env
python3 deploy/vm/prepare.py
```

`prepare.py` требует `openssl` на Linux-хосте. Он создаёт `runtime/`, ключи, TLS-сертификаты и `db.env`/`core.env`.

## 4. Собрать образ

```bash
docker compose build
```

## 5. Поднять БД, модели и получатель

```bash
docker compose up -d --wait db detector receiver chat-model
```

Первый запуск `chat-model` может занять несколько минут: `llama-server` скачивает Qwen2.5-1.5B-Instruct Q4_K_M в volume `hf-cache`. Проверьте:

```bash
docker compose ps
docker compose logs -f chat-model
```

## 6. Инициализировать БД, профили и ядро

```bash
docker compose run --rm --no-deps core alembic upgrade head
docker compose run --rm --no-deps -v "$PWD/runtime/core:/bootstrap:rw" core python deploy/vm/bootstrap.py
docker compose run --rm --no-deps -v "$PWD/runtime/core:/bootstrap:rw" core python deploy/vm/register-chat-profiles.py --runtime-dir /bootstrap
docker compose up -d core docs-ui shop-ui
```

## 7. Открыть сервисы

- **Помощник по документам:** http://localhost:8091
- **Помощник покупателя:** http://localhost:8092
- **SPL Control Desk:** https://localhost:58443/login (сертификат `runtime/core/tls.crt`; учётные данные — в `runtime/core/accounts.json`)

Проверка готовности SPL:

```bash
curl --cacert runtime/core/tls.crt -fsS https://127.0.0.1:58443/health/ready
```

## Полезные команды

```bash
docker compose logs -f core docs-ui shop-ui chat-model
docker compose ps
docker compose down            # остановить, данные в volumes сохраняются
docker compose down -v         # удалить volumes (БД, кэш HF, документы)
```

## Если Docker Engine отсутствует локально

На Windows удобнее запускать не через Docker Desktop напрямую, а внутри Ubuntu VM или WSL2 с Docker Engine: compose использует `network_mode: host`, чтобы сервисы видели loopback-порты ядра и моделей. Исходный VM-вариант без root-compose описан в [`deploy/vm/README.md`](deploy/vm/README.md).

## Что не входит в git

- Веса `models/base.gguf`, `models/adapter.gguf` и D1-артефакты — их нужно положить вручную;
- `runtime/` — генерируется `prepare.py`, содержит ключи и TLS;
- `work/` — документы и журналы UI; в compose они лежат в named volumes `docs-data` и `shop-data`;
- `docs/media/` с демо-видео — исключены из Docker-контекста.
