# Restoka на Neon Oregon и Streamlit Community Cloud

Используйте существующий проект Neon в регионе AWS US West 2 (Oregon) и
приватное приложение Community Cloud. Streamlit подключается напрямую к
Neon через свой пул SQLAlchemy. Клиент проверяет CA и имя сервера
(`sslmode=verify-full`), требует SCRAM channel binding и принимает только
прямой хост Neon Oregon. Для первого прогона используется `stub + simulated`.

## Подготовить базу

Сохраните административный URL или команду вида `psql 'URL'` в
`~/.local/share/restoka-neon/admin-url` с правами `0600`. Утилита разбирает
файл как текст. Если Neon выдал адрес с `-pooler`, утилита выбирает прямой
endpoint того же проекта.

Из корня репозитория выполните:

```bash
uv sync --locked --extra dashboard --extra langfuse
uv pip install --python .venv/bin/python -r database/requirements-import.txt
.venv/bin/python -m database.provision_neon init
```

Команда создаёт новую БД `restoka_web_clean_neon_01`, схему и исходные
синтетические данные Beauty Studio. У неё будут отдельные логины с правами
на нужные операции приложения, без DDL и административных прав. Файлы
`web-url` и `scheduler-url` сохраняются в
`~/.local/share/restoka-neon/neon_01/` с правами `0600`. Если БД или каталог
уже существует, утилита не перезаписывает их. Для нового стенда передайте
отдельное `--name` при создании базы и копировании Secrets.

## Подключить Streamlit

```bash
.venv/bin/python -m database.provision_neon copy-secrets
```

Команда кладёт готовый TOML в буфер обмена macOS. Вставьте его в
**App settings → Secrets**. Если приложение содержит другие необходимые
настройки, сохраните их и замените только ключи, связанные с подключением.
Удалите `RESTOKA_WEB_REMOTE_POSTGRES="1"` и старые PEM из набора Secrets для
Neon. Примените настройки, очистите буфер командой `pbcopy </dev/null` и
перезапустите приложение. Выберите Python 3.12 и entrypoint `web/app.py`.
Сгенерированные Secrets включают `RESTOKA_PROFILE="1"` для сравнения задержек.
После замеров уберите этот флаг.

## Запустить scheduler отдельной ролью

```bash
export RESTOKA_POSTGRES_PROVIDER=neon
export RESTOKA_WEB_MODEL_MODE=stub RESTOKA_MAIL_MODE=simulated RESTOKA_LANGFUSE_ENABLED=0
unset RESTOKA_WEB_REMOTE_POSTGRES
RESTOKA_WEB_DATABASE_URL="$(<"$HOME/.local/share/restoka-neon/neon_01/scheduler-url")" \
  .venv/bin/python -m runtime.scheduler --organization beauty-studio-test
```

Веб и scheduler используют одну БД и разные логины. Настройки прежних стендов
остаются доступны по [инструкции для локальной PostgreSQL и ngrok](CLOUD_POSTGRES.md).
Чтобы вернуться к ним, уберите `RESTOKA_POSTGRES_PROVIDER=neon` и восстановите
настройки нужного режима.

На бесплатном тарифе Neon простаивающий compute засыпает. При сравнении
производительности отмечайте первый запрос после простоя отдельно от
прогретых запросов. Постоянно работающий scheduler тоже расходует квоту
compute, поскольку регулярно обращается к PostgreSQL.
