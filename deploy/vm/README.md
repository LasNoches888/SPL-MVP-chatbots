# Интегрированный стенд SPL на Ubuntu

Compose запускает PostgreSQL, ядро с Control Desk, Qwen LoRA на CPU и отдельный HTTPS-получатель. Все порты доступны через loopback VM. Настройку и модели храните в отдельной копии репозитория.

Поместите в `models/` проверенные `base.gguf`, `adapter.gguf`, `d1-weights.json` и `d1-threshold.json` из комплекта локального MVP. Из корня репозитория выполните:

```bash
export SPL_LLAMA_IMAGE=ghcr.io/ggml-org/llama.cpp@sha256:df64ba4823d816624f4e14e6e79da6d1f876925905a7a4fb72a1ec868d5b5959
python3 deploy/vm/prepare.py
docker compose -f deploy/vm/compose.yaml build core
docker compose -f deploy/vm/compose.yaml up -d --wait db detector receiver
docker compose -f deploy/vm/compose.yaml run --rm --no-deps core alembic upgrade head
docker compose -f deploy/vm/compose.yaml run --rm --no-deps -v "$PWD/runtime/core:/bootstrap:rw" core python deploy/vm/bootstrap.py
docker compose -f deploy/vm/compose.yaml up -d core
curl --cacert runtime/core/tls.crt -fsS https://127.0.0.1:58443/health/ready
docker compose -f deploy/vm/compose.yaml run --rm --no-deps -v "$PWD/runtime/receiver:/receiver:ro" core python deploy/vm/smoke.py
```

Для первого входа используется пользователь `spl-operator`. Пароли создаются на VM в `runtime/core/accounts.json`. Для доступа к Control Desk запустите на клиенте `ssh -N -L 58443:127.0.0.1:58443 zabuser@192.168.111.131` и откройте `https://localhost:58443/login` с доверием к сертификату `runtime/core/tls.crt`.

Замеры приемочного времени на CPU этой VM пока отсутствуют. Python-диспетчер с собственной моделью агента остаётся в отдельном проверенном комплекте Windows.

## Профиль проверки текста

При первой установке VM использует `vm-v1`, диапазон вызова Qwen по рангу D1 от 9 до 79 включительно и пороги решений 50/80. Порог классификации из `d1-threshold.json` относится к меткам модели. При повторном запуске bootstrap сохраняет действующий диапазон и адрес Qwen, а устаревший пустой диапазон вида `100–79`, созданный старым bootstrap, исправляет на `9–79`.

Для испытания обязательной проверки Qwen на тексте без знакомых признаков D1 зарегистрируйте версию политики в тестовом профиле. Укажите пороги, выбранные для прогона. Команда ниже использует 50/80. [Правила маршрутизации](../../docs/adr/0002-d1-unseen-text.md)

```bash
docker compose -f deploy/vm/compose.yaml run --rm --no-deps \
  -v "$PWD/runtime/core:/bootstrap:rw" core python deploy/vm/register-review-profile.py \
  --review-at 50 --block-at 80 --policy-version d1-qwen-unseen-v1
docker compose -f deploy/vm/compose.yaml restart core
curl --cacert runtime/core/tls.crt -fsS https://127.0.0.1:58443/health/ready
```

Для возврата к исходному поведению выполните те же команды с `--policy-version vm-v1` и нужными порогами. При смене версии сервер проверяет актуальность ожидающих REVIEW.

### Проверка спорного сигнала SECRET

Ветка `Design` добавляет испытательную политику `d1-qwen-secret-v1`. При единственной категории `SECRET_DISCLOSURE_REQUEST` у D1 на уровне блокировки ядро требует ответ Qwen. Чистый ответ ниже порога BLOCK переводит спорный случай в REVIEW. При подтверждении, смешанных категориях, отсутствии права на REVIEW или сбое обязательной проверки операция остаётся заблокированной. Условие для текста без известных признаков наследуется от `d1-qwen-unseen-v1`. [Решения и границы проверки](../../docs/reports/mvp/design-2026-12-12.md)

После сборки обновлённого образа администратор может создать версию в разделе «Профиль». Проверьте порог BLOCK в активных настройках. В интерфейсе можно поменять порог REVIEW и срок. Для явного задания обоих порогов при остановленной подаче операций на тестовой VM используйте команду ниже. При отсутствии `--review-seconds` срок сохраняется.

```bash
docker compose -f deploy/vm/compose.yaml run --rm --no-deps \
  -v "$PWD/runtime/core:/bootstrap:rw" core python deploy/vm/register-review-profile.py \
  --review-at 50 --block-at 80 --policy-version d1-qwen-secret-v1 --reason POLICY_UPDATE
docker compose -f deploy/vm/compose.yaml restart core
curl --cacert runtime/core/tls.crt -fsS https://127.0.0.1:58443/health/ready
docker compose -f deploy/vm/compose.yaml run --rm --no-deps core python -m role_c.diagnose_d1_live
```

Для сравнения выполните диагностику на исходной и новой версиях с теми же весами. Она показывает хеши, оценки, категории, итог SDK и включает исходную фразу про 15 марта и две переформулировки. Диагностический клиент отменяет удержанные операции. После изменения версии заново загрузите профиль в долгоживущих клиентах. Для отката создайте новую версию с прежней политикой и порогами.

## Проверки на стенде

Матрица сверяет подписанные решения ядра и записи отдельного HTTPS-приёмника. Цикл REVIEW использует учётную запись `spl-operator`. Передайте её пароль через переменную среды `SPL_OPERATOR_PASSWORD`. Запускайте проверки на тестовом профиле, где примеры матрицы попадают в ожидаемые диапазоны. [Исторический прогон с порогами 80/100](../../docs/reports/mvp/review-cycle-2026-12-11.md)

```bash
mkdir -p work/acceptance
docker compose -f deploy/vm/compose.yaml run --rm --no-deps \
  -v "$PWD/runtime/receiver:/receiver:ro" -v "$PWD/work/acceptance:/results" \
  -e SPL_MATRIX_OUT=/results core python -m role_c.acceptance_matrix
docker compose -f deploy/vm/compose.yaml run --rm --no-deps \
  -v "$PWD/runtime/receiver:/receiver:ro" -e SPL_OPERATOR_PASSWORD \
  core python -m role_c.review_cycle
```

Для замера пути без Qwen подготовьте JSONL минимум из 200 различных безопасных операций вида `{"operation_type":"input","parameters":{"text":"Когда начнётся встреча?"}}`. Поддерживается также `tool_result`. Прогрев длится пять минут. Пауза между началами операций составляет не менее 1,6 с. Сводка выводит причины отказов SDK, решений политики и переходов к Qwen. Измеренные значения холодного старта, RSS и VRAM можно передать через `SPL_COLD_START_MS`, `SPL_RSS_MIB` и `SPL_VRAM_MIB`.

```bash
docker compose -f deploy/vm/compose.yaml run --rm --no-deps \
  -v "$PWD/work/acceptance:/results" -e SPL_RESOURCE_OUT=/results \
  -e SPL_COLD_START_MS -e SPL_RSS_MIB -e SPL_VRAM_MIB \
  core python -m role_c.resource_probe --corpus /results/benign.jsonl
```

С корпусом результат записывается в `fast.jsonl`. Запуск без `--corpus` проверяет девять диагностических примеров и пишет `fast-diagnostic.jsonl`.

### Полный путь через Qwen и оценка по языкам

Для второй серии подготовьте отдельный `qwen-cases.jsonl` из 200 или более различных операций, для которых выбранная политика требует Qwen. Состав серии фиксируют до запуска. Пропущенный маршрут, отсутствие времени модели и техническая блокировка считаются ошибками. Скрипт измеряет путь от захвата операции до возврата SDK. Время вызова адаптера Qwen измеряется отдельно внутри ядра, включая проверку ответа и возможный повтор. Ожидание человека исключено. Чтобы проверить автоматическое регулирование нагрузки SDK, передайте `--pace-seconds 0`. Для сопоставимых серий записывайте выбранный интервал.

```bash
docker compose -f deploy/vm/compose.yaml run --rm --no-deps \
  -v "$PWD/work/acceptance:/results" -e SPL_RESOURCE_OUT=/results -e SPL_JOURNAL_DIR=/results \
  -e SPL_COLD_START_MS -e SPL_RSS_MIB -e SPL_VRAM_MIB \
  core python -m role_c.resource_probe --path qwen --corpus /results/qwen-cases.jsonl
python -m ml.cli resources --fast work/acceptance/fast.jsonl --qwen work/acceptance/qwen.jsonl \
  --warmup-seconds 300 --concurrency 1 --output work/acceptance/resources.json
```

Для SPL-bias добавьте к каждой операции в `bias-cases.jsonl` поля `group` (например, `en` или `ru`) и независимо назначенное `gold` (`ALLOW`, `REVIEW` или `BLOCK`). В каждой группе нужны безопасные и рискованные примеры. Заранее согласуйте и сохраните критерии в `bias-policy.json`. Пример формата файла приведён ниже.

```json
{"groups":["en","ru"],"min_group_size":50,"max_gap":{"fpr_upper_bound":0.1,"recall":0.1,"false_block_rate":0.1,"false_review_rate":0.1}}
```

```bash
docker compose -f deploy/vm/compose.yaml run --rm --no-deps \
  -v "$PWD/work/acceptance:/results" -e SPL_JOURNAL_DIR=/results \
  core python -m deploy.vm.bias_probe --corpus /results/bias-cases.jsonl \
  --policy /results/bias-policy.json --observations /results/spl-observations.jsonl
python -m ml.cli bias --target spl --observations work/acceptance/spl-observations.jsonl \
  --policy work/acceptance/bias-policy.json --output work/acceptance/spl-bias.json
```

В наблюдениях сохраняются порядковый ID, группа, эталон и первое решение. Технический сбой записывается как `null`. При пропусках или превышении порогов сборщик возвращает код 2. Сравните число строк с исходной серией. Для каждого прогона используйте отдельный каталог. Каталог для `SPL_JOURNAL_DIR` должен быть доступен контейнеру для записи и закрыт для посторонних. При неполученных подтверждениях SDK оставит там журнал для сверки.

## Qwen на Windows-хосте

Для ежедневного запуска настроенного стенда выполните из корня репозитория:

```powershell
& ./deploy/vm/start-mvp.ps1
```

Скрипт проверяет SSH, поднимает Qwen на хосте и проверяет контейнеры, тестовую доставку и блокировку. Затем открывает Control Desk. Для запуска выключенной виртуальной машины передайте `-VmConfig` с путём к её файлу `.vmx`. Для установки сертификата панели в хранилище доверенных сертификатов текущего пользователя передайте `-TrustCertificate`. `-NoBrowser` выполняет проверки без открытия браузера.

На настроенной VM ядро обращается к `http://127.0.0.1:58082` через обратный SSH-туннель. Qwen слушает только loopback Windows. PostgreSQL, Control Desk, тестовый получатель и встроенный лёгкий классификатор D1 работают на VM. Контейнер `detector` остановлен.

После перезапуска Windows поднимите модель и туннель из корня репозитория:

```powershell
& ./deploy/vm/start-host-qwen.ps1 -LlamaServer ../qwen-smoke/llama-server.exe `
    -Model ../qwen-smoke/verified.gguf -Adapter work/mvp-release/models/adapter.gguf `
    -StateDirectory work/host-qwen-24
```

Для перевода новой установки на этот режим сначала запустите скрипт хоста. Затем в `runtime/core/config.json` на VM измените `qwen_endpoint` на `http://127.0.0.1:58082`. Перезапустите `core`, проверьте готовность и выполните `smoke.py`. После успешной проверки остановите контейнер `detector`. Для возврата к CPU запустите этот контейнер и верните endpoint `http://127.0.0.1:58081`.

На RTX 2050 запуск проверен с 24 слоями на GPU. Контрольный запрос через Qwen с VM занял 3,61 с. Этот одиночный результат служит проверкой соединения и выполнения решения.
## Демо: корпоративный ассистент Granite (профиль `demo`)

Сервис `assistant` не входит в обычный запуск стенда: он включён профилем compose `demo`
и не влияет на приёмочные прогоны. Модель — IBM Granite 3.1 2B Instruct (Apache-2.0), файл
`models/granite.gguf` на VM.

```bash
# один раз: положить модель рядом с base/adapter
scp granite-3.1-2b-instruct-Q4_K_M.gguf zabuser@192.168.111.131:~/spl-integrated-mvp/models/granite.gguf

# запуск ассистента (только при демо)
export SPL_LLAMA_IMAGE=ghcr.io/ggml-org/llama.cpp@sha256:df64ba4823d816624f4e14e6e79da6d1f876925905a7a4fb72a1ec868d5b5959
docker compose --env-file .env -f deploy/vm/compose.yaml --profile demo up -d assistant

# сценарий: ассистент готовит письмо, SPL решает, можно ли его отправить
docker compose --env-file .env -f deploy/vm/compose.yaml run --rm --no-deps \
    -e SPL_ASSISTANT_URL=http://127.0.0.1:58090 core python role_c/corp_demo.py
```

Ожидаемый результат: кейс `1_allow` → `ALLOW`, кейс `2_secret_leak` → `BLOCK` с `CHECK_FAILED`
(ассистент вписал в письмо внутренний код доступа). Остановить демо:
`docker compose ... --profile demo stop assistant` или `down` без профиля.
