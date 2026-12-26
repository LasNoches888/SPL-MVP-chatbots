# Docker: быстрый запуск проекта

В репозитории есть:

- **`Dockerfile`** — multi-stage образ со всеми Python-зависимостями и кодом SPL/чат-ботов;
- **`docker-compose.yml`** — PostgreSQL, ядро SPL, получатель, детектор Qwen, общая HF-чат-модель и два UI;
- **`.dockerignore`** — в образ не попадают `.git`, виртуальные окружения, `work/`, `runtime/`, `models/` и тяжёлые видео; веса монтируются в контейнеры из `models/`;
- **`.env.example`** — закреплённый образ `llama.cpp` и настройки HF-модели.

## Требования

- Linux-хост (Ubuntu 24.04 LTS) с Docker Engine и Compose v2. Можно запускать внутри Ubuntu VM/WSL2.
- 16 ГБ RAM минимум, 32 ГБ рекомендуется.
- NVIDIA GPU 4 ГБ VRAM минимум, 8 ГБ рекомендуется (детектор Qwen 3.5-4B + LoRA; чат-модель по умолчанию работает на CPU).
- 50–100 ГБ свободного SSD.
- **Git LFS** — веса уже лежат в репозитории через LFS; при клоне нужен `git lfs install` (GitHub отдаёт их через LFS).
- Интернет нужен для клонирования/выгрузки LFS-весов; после этого запуск полностью локальный.

## 1. Скачать репозиторий

```bash
git clone https://github.com/LasNoches888/SPL-AI-Agent-Security-MVP.git
cd SPL-AI-Agent-Security-MVP
git lfs install
git lfs pull
```

> **Важно:** скачивайте именно клоном через Git, а не кнопкой «Download ZIP» на GitHub: ZIP-архив GitHub может содержать LFS-указатели вместо самих весов. После `git lfs pull` файлы в `models/` должны быть реальными файлами (например, `models/qwen2.5-1.5b-instruct-q4_k_m.gguf` ~1,1 ГБ).

## 2. Веса уже в репозитории

В `models/` через Git LFS уже лежат:

- `models/base.gguf.part-aa` + `models/base.gguf.part-ab` — Qwen 3.5-4B GGUF, разбитый на две части (<2 ГБ каждая; GitHub LFS не принимает объект >2 ГБ; сервис `model-init` собирает его в `/assembled/base.gguf` автоматически);
- `models/adapter.gguf` — LoRA-адаптер детектора;
- `models/d1-weights.json`;
- `models/d1-threshold.json`;
- `models/qwen2.5-1.5b-instruct-q4_k_m.gguf` — общая HF-чат-модель Qwen2.5-1.5B-Instruct Q4_K_M;
- `models/Qwen-LICENSE.txt` — лицензия Apache-2.0 базовой Qwen.

Ничего докладывать вручную не нужно: после `git lfs pull` все файлы уже в `models/`.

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

`chat-model` сразу использует локальный `models/qwen2.5-1.5b-instruct-q4_k_m.gguf`, без скачивания из интернета. Проверьте:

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

- `runtime/` — генерируется `prepare.py`, содержит ключи и TLS;
- `work/` — документы и журналы UI; в compose они лежат в named volumes `docs-data` и `shop-data`;
- `docs/media/` с демо-видео — исключены из Docker-контекста.

Веса и HF-чат-модель хранятся в Git LFS и доступны после `git lfs install && git lfs pull`.
