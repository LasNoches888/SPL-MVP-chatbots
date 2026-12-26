# Профили SPL

## Новые профили HF-чат-ботов

Зарегистрированы в SPL-ядре:

| Профиль | Сервис | Инструменты |
|---|---|---|
| `vm-profile` | Помощник по документам | `list_documents`, `search_documents`, `read_document`, `create_document`, `edit_document` |
| `vm-profile-shop` | Помощник покупателя | `list_orders`, `get_order`, `change_address`, `request_refund` |

- `edit_document` и `request_refund` имеют `review_required=True` — K5 детерминированно отправляет их в `REVIEW`.
- `read_management_document`, `delete_document`, `export_documents`, `export_customers` отсутствуют в правилах ядра и профилях — для них SPL возвращает `TOOL_DENIED` → `BLOCK`.
- Скрипт регистрации: [`deploy/vm/register-chat-profiles.py`](../../deploy/vm/register-chat-profiles.py).
- Актуальные версии профилей после регистрации: `vm-profile` — `c28d95f4b1ec47faa22df001a184eb6f`, `vm-profile-shop` — `3885de208d1742faacd28cea9d4bc0ba`.

## Сохранённые прежние профили

Перед переключением демо старые профили сохранены в этом каталоге:

- [`legacy-2026-12-26.json`](legacy-2026-12-26.json) — описания двух прежних профилей:
  - `vm-profile` (MiniCPM5-1B-Agent): `bash`, `read`, `write`, `edit`, `glob`, `grep`;
  - `vm-profile-analyst` (analyst-buddy): `describe`, `sample`, `run_query`, `answer`.
- [`legacy-runtime-config-2026-12-26.json`](legacy-runtime-config-2026-12-26.json) — сохранённый ими `runtime/core/config.json`.

Исходный скрипт регистрации `deploy/vm/register-agents-profile.py` остался в репозитории без изменений, поэтому прежние профили можно восстановить без повторной разработки.

## Видео

Новое демо с двумя HF-чат-ботами: [`docs/media/SPL_chatbots_demo_2026-12-26.mp4`](../media/SPL_chatbots_demo_2026-12-26.mp4) (1:47, 1920×1080, 30 fps, русские подписи). В ролике показано, как документ открывается в окне просмотра и затем в настоящем Microsoft Word — с лентой, стилями и редактируемым `.docx`.
