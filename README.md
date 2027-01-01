# open-workshop-manager

Backend сервиса OpenWorkshop.Manager.
Это ASGI-приложение для аккаунтов, игр, модов, ресурсов, тегов, ассоциаций и
служебных админских операций.

## Что важно знать

- Код лежит в `src/open_workshop_manager`, проект использует `src`-layout.
- Сервер запускается через Granian.
- SQL-слой переведён на async SQLAlchemy + `aiomysql`.
- Ответы и ошибки оформляются через Pydantic-модели и единый слой стандартов.
- Для локальной разработки есть отдельные `make`-цели, скрипты и совместимый
  legacy-конфиг.

## Структура проекта

- `src/open_workshop_manager` - основной пакет приложения
- `scripts` - админские утилиты
- `migration_scripts` - вспомогательные скрипты для данных
- `main.py` - compatibility shim для старого способа запуска
- `start.sh` / `start.bat` - готовые сценарии запуска

## Требования

- Python 3.13 или новее, для продовой сборки — 3.15.3
- MySQL / MariaDB
- Доступ к сервису хранения файлов
- При необходимости:
  - NATS Server с JetStream для событий модов
  - Google OAuth credentials
  - Yandex OAuth credentials
  - Uptrace для трассировки

## Установка

### Обычная установка

```bash
python3.15 -m venv venv
. venv/bin/activate
python -m pip install -r requirements.lock
python -m pip install --no-deps -e .
```

Файл `requirements.lock` фиксирует проверенные зависимости для Python 3.15.3.
Обновить его можно командой `uv pip compile requirements.txt --python-version 3.15.3 --output-file requirements.lock`, затем нужно запустить тесты.

### Установка для разработки

```bash
python -m pip install -e '.[dev]'
# или
python -m pip install -r requirements-dev.txt
```

## Запуск

### Через пакетный entrypoint

```bash
python -m open_workshop_manager
```

### Через установленную команду

```bash
open-workshop-manager
```

### Через helper-скрипты

```bash
./start.sh
start.bat
```

По умолчанию сервер слушает `127.0.0.1:7776`.

Можно переопределить:

- `OPEN_WORKSHOP_MANAGER_HOST`
- `OPEN_WORKSHOP_MANAGER_PORT`
- `OPEN_WORKSHOP_MANAGER_WORKERS`
- `OPEN_WORKSHOP_MANAGER_ACCESS_LOG`

## Конфигурация

Проект читает настройки из переменных окружения.
Если переменная не задана, поддерживается legacy-файл `ow_config.py`.
Для нового развёртывания лучше использовать именно env-переменные.

### Сервер

- `OPEN_WORKSHOP_MANAGER_HOST` - адрес Granian
- `OPEN_WORKSHOP_MANAGER_PORT` - порт Granian
- `OPEN_WORKSHOP_MANAGER_WORKERS` - число воркеров
- `OPEN_WORKSHOP_MANAGER_ACCESS_LOG` - включать ли access log

### База данных

- `MYSQL_HOST`
- `MYSQL_PORT`
- `MYSQL_USER`
- `MYSQL_PASSWORD`

Для старых конфигов также понимаются:

- `url_sql`
- `port_sql`
- `user_sql`
- `password_sql`

### Базовые URL и токены

- `STORAGE_URL` — обязательный публичный адрес Storage для браузера.
- `STORAGE_INTERNAL_URL` — обязательный адрес Loader, доступный Manager для межсервисных запросов.
- `API_BASE_URL` - внешний базовый URL приложения
- `ACCESS_SERVICE_URL` - адрес сервиса расчёта прав
- `ACCESS_CALLBACK_TOKEN` - доверенный токен access -> manager для fallback callback
- `ACCESS_TIMEOUT_SECONDS` - таймаут запросов к access-сервису
- `TRANSFER_JWT_SECRET` - секрет для transfer JWT
- `TRANSFER_JWT_TTL_SECONDS` - обязательный TTL для transfer JWT
- `STORAGE_TIMEOUT_SECONDS` - обязательный таймаут запросов к storage
- `STORAGE_DELETE_TIMEOUT_SECONDS` — обязательный таймаут ожидания удаления и отмены загрузки.
- `PROVIDER_AVATAR_MAX_BYTES` — обязательный предел размера аватара от OAuth-провайдера; должен быть не больше допустимого размера изображения и ёмкости входящей очереди Loader.
- `PROVIDER_AVATAR_RETRY_SECONDS` — обязательный интервал повтора импорта; должен быть меньше срока ожидания билета Loader.
- `GAME_DELETION_RETRY_SECONDS` — обязательный интервал повтора удаления ресурсов игры при недоступности Storage или незавершённых загрузках.
- `PROFILE_DELETION_RETRY_SECONDS` — обязательный интервал повтора очистки аватара при удалении профиля.
- `PROVIDER_AVATAR_TIMEOUT_SECONDS` — обязательный таймаут HTTP-запросов импорта; должен быть меньше срока ожидания билета Loader.
- `STORAGE_CALLBACK_RETRY_SECONDS` — интервал в секундах до повтора уведомления Loader, пока файл перемещается (202) или произошла временная ошибка (503).

### OAuth и куки

- `YANDEX_CLIENT_ID`
- `YANDEX_CLIENT_SECRET`
- `GOOGLE_OAUTH_CREDENTIALS_PATH` - путь к JSON с Google OAuth credentials
- `COOKIE_DOMAIN`
- `COOKIE_SAMESITE`
- `COOKIE_SECURE`

По умолчанию Google credentials читаются из `credentials.json` в корне
репозитория, если путь не переопределён.

### Авторизация операций Storage

Manager выдаёт краткоживущее разрешение для конкретной операции и объекта
через `Authorization: Bearer …`. Операции, запрошенные через API,
сначала проходят проверку прав аккаунта в Manager.

### Токены для access

- `ACCESS_CALLBACK_TOKEN`

`ACCESS_CALLBACK_TOKEN` используется доверенным callback-роутом между
access-сервисом и manager. Его можно хранить как обычный секрет или как
bcrypt-хэш.

### NATS JetStream events

Manager умеет публиковать события жизненного цикла модов в NATS JetStream,
чтобы зависимые сервисы, например `open-workshop-website`, могли вести свой
локальный индекс без обходного чтения таблиц manager.

Публикуемые subjects:

- `mods.added`
- `mods.changed`
- `mods.deleted`
- `mods.rated`
- `mods.downloaded`

Stream по умолчанию: `MOD_EVENTS`. Если stream отсутствует, manager создаёт
его при старте с перечисленными subjects.

Payload каждого события:

```json
{
  "event": "mod.changed",
  "id": 123,
  "title": "Mod title",
  "full_description": "Full mod description",
  "public": 0,
  "occurred_at": "2026-04-25T12:30:00+00:00"
}
```

Поля `id`, `title`, `full_description`, `public` передаются всегда. Значение
`public` совпадает с полем мода в catalog: `0` - публичный и индексируемый,
`1` - доступен по ссылке, `2` - непубличный. Для удаления используется тот же
payload, но `event` будет `mod.deleted`. При голосовании за мод публикуется
`mods.rated`, а в payload дополнительно приходят `vote_value`, `rating`,
`votes_count` и `voter_id`. При изменении метаданных мод получает событие
`mods.changed` с его текущим `condition`; выдача ссылки на скачивание создаёт
отдельное событие `mods.downloaded`.

Настройки:

- `NATS_URLS` - список адресов NATS, например `["nats://127.0.0.1:4222"]`
- `NATS_MOD_EVENTS_ENABLED` - включает публикацию событий; по умолчанию
  включается автоматически, если задан `NATS_URLS`
- События записываются вместе с изменением мода в таблицу `mod_event_outbox`.
  Отдельная задача отправляет их в JetStream и удаляет из очереди после
  подтверждения. При недоступном NATS операции с модами сохраняются, а
  отправка повторяется после восстановления подключения.
- `NATS_OUTBOX_RETRY_SECONDS` — обязательный интервал повтора в секундах,
  когда публикация включена. Очередь также проверяется через этот интервал,
  если события добавлены другим процессом Manager.
- Доставка выполняется как минимум один раз. При потере подтверждения или
  сбое после отправки возможен повтор; у повторов один `Nats-Msg-Id`, а
  JetStream устраняет их в пределах настроенного им окна дедупликации.
- `NATS_MOD_EVENTS_REQUIRED` больше не используется: временная недоступность
  брокера не отменяет сохранённое изменение. Таблица очереди создаётся при
  инициализации базы вместе с другими отсутствующими таблицами Manager. Её
  можно заранее проверить командой `python scripts/ensure_mod_event_outbox.py`
  и создать с `--apply` до запуска нескольких процессов Manager.

Интеграционный тест очереди использует пустую локальную MySQL, заданную через
`OW_OUTBOX_TEST_MYSQL_URL` с именем базы `ow_test_*`. Для проверки повторной
отправки через настоящий JetStream дополнительно задайте локальный
`OW_OUTBOX_TEST_NATS_URL`; без него тесты очереди запускаются с имитацией
брокера.
- `NATS_MOD_EVENTS_STREAM` - имя JetStream stream, по умолчанию `MOD_EVENTS`
- `NATS_MOD_EVENTS_SUBJECT_PREFIX` - prefix subjects, по умолчанию `mods`
- `NATS_CONNECT_TIMEOUT_SECONDS` - таймаут подключения, по умолчанию `2`
- `NATS_PUBLISH_TIMEOUT_SECONDS` - таймаут публикации, по умолчанию `2`

Минимальная конфигурация:

```bash
export NATS_URLS='["nats://127.0.0.1:4222"]'
export NATS_OUTBOX_RETRY_SECONDS=2
```

### CORS

- `CORS_ORIGINS`
- `ALLOW_LOCALHOST_CORS`
- `LOCALHOST_CORS_ORIGINS`

### Телеметрия

- `UPTRACE_DSN`
- `OTEL_SERVICE_NAME`
- `OTEL_SERVICE_VERSION`
- `OTEL_DEPLOYMENT_ENVIRONMENT`
- `UPTRACE_OTLP_PROTOCOL`
- `UPTRACE_OTLP_TRACES_URL`
- `UPTRACE_OTLP_GRPC_URL`
- `UPTRACE_FASTAPI_EXCLUDED_URLS`
- `UPTRACE_FASTAPI_EXCLUDE_SPANS`

## Документация API

После запуска доступны стандартные страницы FastAPI:

- `/docs`
- `/redoc`
- `/openapi.json`

## Философия API

Текущий HTTP API специально приведён к единому контракту и дальше развивается
как ломающийся интерфейс без версионирования и без legacy-совместимости.

- Ресурсы живут в обычном REST-контуре: `GET`, `POST`, `PATCH`, `DELETE` для
  сущностей вроде `games`, `genres`, `tags`, `mods`, `resources`,
  `profiles/{user_id}`.
- Действия и workflow живут в command/RPC-контуре: `uploads`, `sessions`,
  `oauth`, `internal`.
- `GET` не должен менять состояние системы. Любые счётчики, записи событий,
  токены, transfer-workflow и похожие эффекты выносятся в `POST`/`PATCH`/`DELETE`.
- Создание ресурса возвращает `201 Created` и JSON созданного объекта.
- Обновление ресурса возвращает `200 OK` и JSON обновлённого объекта.
- Удаление ресурса возвращает `204 No Content`.
- Списки возвращаются в формате `{ "items": [...], "pagination": {...} }`.
- Ошибки возвращаются в `application/problem+json` с полями
  `title`, `status`, `detail`, `instance`, `code`.
- Параметры фильтрации, сортировки и include-режимы задаются через query
  string; массивы передаются повторяющимися параметрами, а не JSON в path.

Ключевая идея: API не обязан быть "чистым REST", но он обязан быть честно
разделённым. Ресурсные endpoint'ы выглядят как ресурсные, command endpoint'ы
выглядят как команды, и оба слоя не маскируют друг друга.

## Версии и билды модов

[Контракт версий, билдов, зависимостей и состава модпака](docs/mod-builds.md) содержит примеры запросов и требования к Storage. Существующему каталогу перед запуском нужна [разовая миграция](migration_scripts/README.md).

## Права и авторство

- Права задаются строками вида `mod:create=1,game:create=0,game:edit:author=1`. Допустимые коды лежат в `permission_definitions`; неизвестные коды и повторения отклоняются. Отсутствующее правило означает запрет. Для конкретной области действует правило с более узкой областью, затем общее `:any` и затем правило без области. Индивидуальное правило заменяет одноимённое правило набора. Для мода учитывается сначала правило автора/владельца этого мода, затем правило модерации игры, затем общее право на любые моды.
- В `rights_sets` находятся наборы прав. `accounts.rights_set_id=NULL` означает набор с маркером `default`, а `accounts.permissions_override` хранит индивидуальные исключения. Отдельный `admin` остаётся признаком администратора. Набор `default` должен быть настроен в БД: при его отсутствии проверка не выдаёт права.
- Администратор управляет кодами через `/permission-definitions`. Для изменения прав используйте PATCH набора `/rights-sets/{id}` с полем `permissions`, профиля `/profiles/{id}/rights` или модератора игры `/games/{id}/mod-moderators/{user_id}` с полем `permissions_override`. Передавайте только изменения, например `{"permissions_override":{"add":{"mod:edit:game":true},"remove":["mod:admin:game"]}}`. Для изменения значения существующего кода используйте `update`. Изменения учитываются после истечения кеша Access.
- Создатель игры становится её владельцем; существующим играм владелец автоматически не назначается. `GET /games/{id}?include=authors` показывает авторов; `PUT` и `DELETE /games/{id}/authors/{user_id}` меняют их. Чтобы убрать владельца, сначала передайте владение. Создание игр в стандартном наборе запрещено.
- При создании игры её владельцу отдельно назначается набор с маркером `game_moderator` для управления модами этой игры. Администратор может просмотреть, назначить или отозвать это назначение через `/games/{id}/mod-moderators`; владение игрой само по себе право модерации модов не восстанавливает. В наборе используется `mod:admin:game`; точечные правила `mod:edit:game`, `mod:authors:game`, `mod:delete:game` могут его ограничить. Эти правила действуют только на моды назначенной игры.

## Теги игр

Каждый тег и каждая группа принадлежат одной игре (`game_id`). Их создание,
изменение, объединение и удаление требуют права `edit.tags` для этой игры.
Теги игры сразу доступны её модам и модпакам; отдельного списка разрешений нет.
`GET /tags?game_id=…&include=group` возвращает и сгруппированные, и отдельные
теги; `ungrouped=true` ограничивает ответ тегами без группы. `include=unused`
показывает, используется ли тег модами или модпаками. `GET /games/{id}/tags`
возвращает теги этой игры. Нельзя назначить чужой тег или сменить игру объекта,
пока у него остаются теги прежней игры. Составные внешние ключи проверяют
принадлежность на уровне базы. Переход существующих данных описан в
`migration_scripts/README.md`.
- При переходе сначала применяются ранее необходимые миграции, включая `20261214_game_authorship.sql`, затем `20261214_named_permissions.sql`. Она переносит отличия существующих флагов в персональные исключения и оставляет старые колонки для проверки. `20261214_drop_legacy_permission_flags.sql` запускается отдельно только после проверки результата и резервного копирования. Manager и Access обновляются согласованно; API прав профиля изменён.

## Рейтинги

- `PUT /mods/{mod_id}/rating` - поставить, изменить или снять голос за мод.
- `PUT /modpacks/{modpack_id}/rating` - поставить, изменить или снять голос за модпак.
- `PUT /profiles/{user_id}/rating` - поставить, изменить или снять голос за профиль.
- `GET /profiles/{user_id}/rating/history` - посмотреть историю голосов пользователя.
- `rating` у модов и модпаков хранится как процент одобрения, а `votes_count` показывает число активных голосов.
- `PUT /profiles/{user_id}/rating` возвращает `rating` как процент одобрения и `votes_count` с числом активных голосов для отдельной оценки профиля.
- `GET /profiles/{user_id}` в `general` возвращает `rating` и `votes_count`, рассчитанные по голосам за моды и модпаки автора.
- В каталоге моды можно сортировать по `rating` через `sort=rating` или `sort=-rating`.
- Голосование доступно только авторизованным пользователям с правом `reputation:vote` в Access.

## Скрипты

### Создание пользователя

```bash
python scripts/register_user.py <username>
python scripts/register_user.py <username> --password "secret123"
python scripts/register_user.py <username> --admin
```

### Смена пароля

```bash
python scripts/change_password.py <username>
python scripts/change_password.py <username> --password "new-secret"
```

`change_password.py` обновляет bcrypt-хэш пароля и инвалидирует активные
сессии пользователя.

## Команды для разработки

```bash
make format
make lint
make type-check
```

- `format` - `isort` + `black`
- `lint` - `flake8` + `isort --check-only`
- `type-check` - `mypy`

## База данных

При старте приложение создаёт отсутствующие таблицы через SQLAlchemy metadata.
Это удобно для пустого окружения, но не заменяет полноценные миграции.

### Индексы поиска модов

Для существующего каталога перед обновлением поиска примените
`db/migrations/20261218_add_mod_name_search_indexes.sql`. Миграция добавляет
покрывающие индексы для поиска по названию с сортировкой по скачиваниям, с
фильтром игры и без него, и заменяет более узкий индекс скачиваний. Поиск
сохраняет прежнее сравнение подстрок и порядок выдачи. Индексы увеличивают
размер базы и стоимость обновления счётчика скачиваний; для нового пустого
каталога они создаются из SQLAlchemy metadata.

### Удаление игр

До запуска на существующей базе выполните `python scripts/ensure_game_deletion_state.py`
для просмотра изменений и повторите с `--apply`, чтобы добавить состояние и индекс.
Удаление пустой игры возвращает 202 и устанавливает `condition=1`. Manager ждёт
завершения начатых загрузок изображений и повторяет очистку при сбоях Storage;
после её завершения игра удаляется. Игры с модами или модпаками не удаляются.
Интервал повтора задаётся обязательным `GAME_DELETION_RETRY_SECONDS`.

### Индекс для обновления сессий

Для существующей базы проверьте наличие индекса командой
`python scripts/ensure_refresh_lookup_index.py`. Она ничего не меняет;
`--apply` добавляет индекс для поиска по refresh-токену, если подходящего
ещё нет. Этот индекс нужен до включения обновления сессии по одному
refresh-токену: без него поиск потребует полного сканирования таблицы.

Из двух параллельных обновлений одним и тем же токеном успешно завершится
одно; второе получит 401 и не выдаст устаревшие токены. Проверка на пустой
локальной MySQL запускается с `OW_SESSION_TEST_MYSQL_URL` и тестом
`tests/integration/test_session_refresh_mysql.py`.

### Смена формата токенов сессий

Manager хранит SHA-256-хэши случайных access- и refresh-токенов. Клиенту
по-прежнему выдаются исходные токены в HTTP-only cookie; предъявленный токен
перед поиском в базе хэшируется. При запуске старые токены удаляются из строк
сессий, а ранее активные сессии получают `broken=newformat`: пользователям
потребуется войти заново. Причины уже закрытых сессий сохраняются. Повторный
запуск не затрагивает сессии нового формата. Отдельная миграция не нужна.

### Уникальность имён аккаунтов

Перед запуском версии с уникальными именами на существующей базе выполните
`python scripts/ensure_unique_usernames.py`: команда только проверяет дубли
с учётом сравнения строк MySQL, возможность хранить `NULL` и наличие индекса.
После проверки команда с `--apply` разрешает `NULL` в `accounts.username`
и создаёт уникальный индекс `uq_accounts_username`. `NULL` используется для
удалённых аккаунтов и не занимает имя; существующие записи не меняются.
Если есть дубли, несовместимый индекс или нестандартное определение столбца,
скрипт останавливается и не переименовывает аккаунты. Кодировка и колляция
столбца сохраняются. MySQL выполняет изменение столбца и создание индекса
отдельно: если второе действие не удалось, повторите проверку перед запуском
приложения. Индекс повторно проверяет имена при построении.

При регистрации через OAuth занятое имя получает случайный суффикс; при
одновременном изменении профилей на одно имя один запрос вернёт конфликт.
Удаление профиля возвращает 202: имя и публичные данные скрываются, сессии
отзываются, а задача в `profile_deletions` ждёт окончания начатых загрузок и
повторяет удаление аватара. Только после подтверждения Storage очищаются
учётные данные и начинается пятидневная блокировка повторной регистрации.
Для проверки на пустой изолированной локальной MySQL задайте
`OW_USERNAME_TEST_MYSQL_URL` с локальным адресом и именем базы `ow_test_*`,
затем запустите `python -m unittest discover -s tests/integration -p
test_unique_usernames_mysql.py`. Тест создаёт и удаляет свои таблицы.

### Проверка сохранённых рейтингов

`python scripts/recalculate_vote_ratings.py` сравнивает сохранённые рейтинги
с текущими голосами и только выводит различия. Чтобы сохранить пересчитанные
значения, запустите её с `--apply` после просмотра результата. Проверяются все
объекты, в том числе без голосов: по правилам расчёта их рейтинг равен нулю.
Конкретный объект можно выбрать через `--kind mod|modpack|profile --id <ID>`.
Параметры подключения используются те же, что у Manager.

Тест конкурентного голосования требует пустую изолированную локальную MySQL:
задайте `OW_REPUTATION_TEST_MYSQL_URL` в формате `mysql+aiomysql://...` с
локальным адресом и именем базы, начинающимся с `ow_test_`, и запустите
`python -m unittest discover -s tests/integration -p test_reputation_mysql.py`.
Тест создаёт и затем удаляет таблицы этой базы; он откажется работать, если
база не пуста. Без переменной тест пропускается.

## Телеметрия Uptrace

Если задать `UPTRACE_DSN`, приложение начнёт отправлять трейсы в Uptrace.

Пример запуска:

```bash
export UPTRACE_DSN="https://<token>@api.uptrace.dev/<project_id>"
export OTEL_SERVICE_NAME="open-workshop-manager"
export OTEL_SERVICE_VERSION="1.0.0"
export OTEL_DEPLOYMENT_ENVIRONMENT="production"
# export UPTRACE_OTLP_PROTOCOL="grpc"   # или "http"
# export UPTRACE_FASTAPI_EXCLUDED_URLS="^.*/docs$,^.*/openapi\\.json$,^/favicon\\.ico$,^/robots\\.txt$"
# export UPTRACE_FASTAPI_EXCLUDE_SPANS="receive,send"
python -m open_workshop_manager
```

Можно также переопределить OTLP endpoint:

```bash
export UPTRACE_OTLP_TRACES_URL="https://api.uptrace.dev/v1/traces"
# export UPTRACE_OTLP_GRPC_URL="https://api.uptrace.dev:4317"
```

## Примечание по совместимости

`ow_config.py` поддерживается для старых локальных установок, но новый формат
конфигурации лучше держать через переменные окружения.
