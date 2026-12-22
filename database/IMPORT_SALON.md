# Первый импорт Beauty Studio

Импорт создаёт организацию `beauty-studio-test` в отдельной PostgreSQL `restoka_web_test`.
Уже существующая организация пропускается. Исходные документы хранятся в
`data/beauty_studio/`. Приложение не вызывает импорт при запуске.

Для отдельной пустой базы `restoka_web_clean_<имя>` используйте
`python -m database.import_salon --init-clean`. Эта команда создаёт
таблицы и выполняет первый импорт, если база пуста.
[Единая инструкция запуска](../docs/live-setup.md)

## Подготовка

Из корня репозитория подготовьте Python-окружение проекта и установите Excel-ридер:

```sh
uv sync --locked
uv pip install --python .venv/bin/python -r database/requirements-import.txt
```

Запустите существующий Compose-сервис под отдельным именем проекта, с собственным
томом и портом. Команда инициализирует новую базу при первом запуске пустого тома.
Пароль ниже взят из `.env.example` и предназначен для локального стенда.

```sh
POSTGRES_DB=restoka_web_test POSTGRES_PORT=55432 \
  docker compose --env-file .env.example -p restoka-web-test up -d --wait --pull never postgres

export RESTOKA_WEB_DATABASE_URL='postgresql+psycopg://restoka:local_dev_password@127.0.0.1:55432/restoka_web_test'
RESTOKA_DATABASE_URL="$RESTOKA_WEB_DATABASE_URL" .venv/bin/python -m database.create_tables
.venv/bin/python -m database.import_salon --validate-only
.venv/bin/python -m database.import_salon
```

`--pull never` предполагает, что образ `postgres:17` уже доступен локально.
Обычная остановка сервиса сохраняет том и его данные. Команда импорта принимает
только явный `RESTOKA_WEB_DATABASE_URL` с именем базы `restoka_web_test`.

## Проверки и особенности входа

```sh
.venv/bin/python -m pytest -q tests/test_import_salon.py
```

Без `RESTOKA_WEB_DATABASE_URL` работают проверки нормализации, а тесты PostgreSQL
пропускаются. С переменной тесты создают и удаляют собственные временные схемы.
Контрольное время тестов — `2026-12-19T20:00:00+03:00`.

В поставляемом `salon.xlsx` ячейка `organization!D2` содержит Excel-сериал UTC
без часового пояса. Импорт применяет календарь самой книги, переводит результат
в объявленную зону организации и проверяет его по ISO-времени `exported_at`
в JSON. Даты исходного снимка сохраняются.

Каталог услуг, идентификаторы материалов и единицы нужны для проверки ссылок
между файлами. Текущая схема хранит названия услуг и материалов без этих
справочных колонок. Неизвестные цена, доставка и подтверждённое количество
сохраняются как `NULL`. Флаг подтверждения обязателен, поскольку поле
`supplier_offers.confirmed` в БД не допускает `NULL`.
