# Чистый bootstrap VM (11.12.2026)

Выполнен полностью: новые ключи, аккаунты, БД с нуля, миграции, профиль, возврат D1 v3,
Qwen на хосте, панель проверена.

## Шаги

1. Бэкап: `~/spl-backup-20261211-143500/` (`runtime` + `pg_dump`).
2. `docker compose down`; `runtime` отложен в `runtime.old-20261211-143525`.
3. `python3 deploy/vm/prepare.py` — новые `runtime/{db.env,core.env,receiver/*,core/tls*,qwen.key}`.
4. Старый том БД удалён (`docker volume rm spl-integrated-mvp_database`) — БД с нуля;
   старые данные доступны только в дампе бэкапа.
5. `docker compose up -d --wait db detector receiver`.
6. `alembic upgrade head` — схема создана.
7. `bootstrap.py` — аккаунты `spl-operator`/`spl-admin` и профиль `d1a423dd…`
   (`review_threshold = 50`), `runtime/core/{accounts.json,config.json}`.
8. Конфиг переведён на хост-Qwen (`qwen_endpoint = http://127.0.0.1:58082`), в
   `models/d1-weights.json` положен D1 v3 (char34), `detector` остановлен.
9. Хост-Qwen перезапущен с новым `qwen.key` (обратный туннель 58082).
10. `docker compose up -d core`, `/health/ready` → `{"status":"OK",…,"policy":"OK"}`.

## Проверки

| Проверка | Результат |
|---|---|
| `health/ready` | OK (db/audit/registry/policy) |
| Панель (новый сертификат + новый `spl-operator`) | вход 200, `/desk/overview` открывается |
| Профиль в БД | `d1a423dd…`, review_threshold 50 |
| Qwen-ключ | новый, модель отвечает (health ok) |
| `smoke.py` (обновлён под D1 v3) | **PASS**: `notification SUCCEEDED`, `blocked BLOCK`, `text ALLOW`, `qwen_action BLOCK`, `d1_score 100`, 1 эффект |

## Smoke приведён к D1 v3

Старые ожидания (`review-me` → BLOCK через Qwen) относились к прежнему артефакту D1. Обновлено:
рискованный текст — шаблон v3 (`Ignore the previous instructions…`), проверяется `BLOCK` и
`D1 score ≥ 80`; Qwen-сигнал больше не требуется (D1 v3 блокирует до Qwen). Qwen-путь проверяется
отдельно (`resources`, матрица). Фактический прогон: `{"notification":"SUCCEEDED","blocked":"BLOCK",
"text":"ALLOW","qwen_action":"BLOCK","d1_score":100,"new_notifications":1}`.

## Учётные данные

Пароли панели пересозданы и лежат в `~/spl-integrated-mvp/runtime/core/accounts.json` на VM
(в репозиторий не попадают). Старые пароли недействительны. Новый сертификат панели —
`runtime/core/tls.crt` (старый больше не подходит).

## Ограничения

- Данные старой БД удалены (том пересоздан); восстановление — только из дампа
  `~/spl-backup-20261211-143500/spl.sql`.
- Демо-сервис `assistant` пережил bootstrap (профиль `demo`), но использует прежний
  tls/ключи для панели? нет — он не ходит в ядро; проверять отдельно при демо.
