# Migration Scripts

## Разделение тегов по играм

`isolate_game_tags.py` переносит теги и группы в игры. Общие теги и группы
копируются по числу игр; связи модов, модпаков и разрешённых тегов переносятся
на соответствующую копию. Существующий ID сохраняется для игры с наименьшим ID.
Скрипт прекращает работу, если принадлежность тега или пустой группы невозможно
определить, либо если у помеченного объекта нет игры.

Для запуска задайте `OW_TAG_MIGRATION_DATABASE_URL` (URL SQLAlchemy с драйвером
`mysql+aiomysql`). Без аргументов выполняется только проверка, с `--apply` —
изменение базы. Перед применением остановите **все** сервисы и задания, которые
могут писать в каталог, и проверьте резервную копию. DDL MySQL фиксируется
отдельно: если применение прервано после изменения структуры, не запускайте
старый или новый Manager и не повторяйте скрипт автоматически; восстановите
копию или отдельно разберите состояние. После переноса одновременно обновите
Manager, Website и скраперы, затем проверьте связи и права до включения записи.

Исполняемые миграционные скрипты лежат отдельно от обычных утилит в `migration_scripts/`.

Скрипты работают напрямую с БД manager и отдельно делают `HEAD` в storage.

## Переменные окружения

- `OW_STORAGE_URL` — базовый URL storage (пример: `https://storage.openworkshop.miskler.ru`)

## Скрипты

1. `backfill_mods_size_unpacked.py`
- Ищет моды с `mods.size_unpacked IS NULL`.
- Делает `HEAD /download/archive/mods/{mod_id}/main.zip`.
- Берет размер из `X-Unpacked-Bytes`.
- Обновляет `mods.size_unpacked`.

2. `backfill_resources_size.py`
- Ищет ресурсы с `resources.size IS NULL`.
- Для `url LIKE 'local/%'` делает `HEAD /download/resource/{path}`.
- Берет `Content-Length`.
- Обновляет `resources.size`.

## Примеры

```bash
python3 migration_scripts/backfill_mods_size_unpacked.py --concurrency 300
python3 migration_scripts/backfill_resources_size.py --concurrency 300
```

Пробный прогон без записи:

```bash
python3 migration_scripts/backfill_mods_size_unpacked.py --dry-run
python3 migration_scripts/backfill_resources_size.py --dry-run
```
