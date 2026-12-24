# Restoka в Streamlit Community Cloud

Демоверсию можно открыть в браузере. [Демо Restoka](https://restoka.streamlit.app)

Демоверсия запускается из `web/app.py`. Достаточно зависимостей из [web/requirements.txt](../../web/requirements.txt). Cloud выбирает этот файл рядом с точкой входа, поэтому корневой `uv.lock` остаётся доступен для локальной разработки с бэкендом и dashboard КТ-4. [Правила выбора зависимостей](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/app-dependencies)

## Развёртывание

1. Проверьте, что в ветке `main` на GitHub есть весь каталог `web/`, включая `web/.streamlit/config.toml`, шрифт и SVG из `web/assets/`.
2. Откройте [Streamlit Community Cloud](https://share.streamlit.io/) и выберите **Create app → Yup, I have an app**.
3. Укажите **Repository** — `aphassi/restoka`, **Branch** — `main`, **Main file path** — `web/app.py`.
4. В **Advanced settings** выберите **Python 3.13** и оставьте **Secrets** пустым. Поле **App URL** можно оставить пустым: сервис назначит адрес после развёртывания. [Документация по развёртыванию](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/deploy)
5. После запуска откройте приложение, проверьте тему Burgundy Christmas, отправьте демонстрационное сообщение и переключитесь между четырьмя страницами. Если приложение должно быть доступно только команде, выберите **Only specific people can view this app** в настройках **Sharing** и пригласите участниц. Для приватного приложения одной ссылки недостаточно. [Настройка доступа](https://docs.streamlit.io/deploy/streamlit-community-cloud/share-your-app)

Streamlit 1.68.0 читает конфигурацию рядом с точкой входа даже при запуске из корня. Тема веб-интерфейса хранится в `web/.streamlit/config.toml`. SVG и Manrope включены в проект и загружаются локально. [Приоритет настроек Streamlit](https://docs.streamlit.io/develop/concepts/configuration/options)

Демо не требует `.env`, базы данных, Docker, доступа к LLM или Langfuse. История чата и решения по согласованиям хранятся в сессии, поэтому каждая участница видит собственные изменения. После завершения сессии состояние сбрасывается.

## Локальный запуск

Из корня репозитория в существующем uv-окружении:

```bash
PYTHONPATH="$PWD" uv run --locked --extra dashboard --no-sync --directory web \
  python -m streamlit run app.py --server.address 127.0.0.1 --server.port 8511
```

Для проверки в отдельном окружении Python 3.13 установите зависимости из `web/requirements.txt`, затем из корня запустите:

```bash
streamlit run web/app.py --server.address 127.0.0.1
```

### Локальный режим PostgreSQL

Из корня репозитория в окружении Restoka с зависимостями проекта и extra
`dashboard` запустите приложение с настройками ниже. Используйте реквизиты
уже импортированной базы `restoka_web_test` на порту 55432.

```bash
export RESTOKA_WEB_DATABASE_URL='postgresql+psycopg://USER:PASSWORD@127.0.0.1:55432/restoka_web_test'
RESTOKA_WEB_DATA_MODE=backend RESTOKA_WEB_MODEL_MODE=disabled uv run --locked --extra dashboard --no-sync \
  python -m streamlit run web/app.py --server.address 127.0.0.1 --server.port 8511
```

Режим `RESTOKA_WEB_MODEL_MODE=disabled` только читает PostgreSQL.
Без этой переменной backend использует `stub`.
Локальный backend использует организацию `beauty-studio-test` и настроенную на
сервере учётную запись `beauty-studio-manager`. В режиме агента эта учётная
запись может подтверждать и отклонять заявки. Веб-форма не принимает
идентификатор управляющего.
В Streamlit Community Cloud оставьте режим по умолчанию (`demo`).

#### Проверка чата с подставной моделью

Из корня репозитория запустите приложение с уже заданным
`RESTOKA_WEB_DATABASE_URL`. Stub использует словарь `o200k_base` из
локального кэша. Если кэш ещё не подготовлен, выполните один раз
`uv run --locked --extra dashboard --no-sync python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"`.
Эта команда загружает публичный словарь без обращения к модели. Во время
работы чата словарь читается локально.

```bash
RESTOKA_WEB_DATA_MODE=backend RESTOKA_WEB_MODEL_MODE=stub \
RESTOKA_WEB_SNAPSHOT_AT='2026-12-19T20:00:00+03:00' RESTOKA_LANGFUSE_ENABLED=0 \
  uv run --locked --extra dashboard --no-sync \
  python -m streamlit run web/app.py --server.address 127.0.0.1 --server.port 8511
```

Подставная модель вызывает инструмент чтения остатков через настоящий
`LLMRunner`. Она показывает до восьми сохранённых записей независимо от
формулировки вопроса. Время снимка передаётся только в этой конфигурации.
Чат сохраняет отправленные вручную сообщения и ответы в указанной базе.
Автоматические тесты используют отдельную схему PostgreSQL.

#### Проверка согласований без DeepSeek

Используйте уже заданный локальный `RESTOKA_WEB_DATABASE_URL` и подготовленный
кэш `o200k_base`. Из корня репозитория запустите отдельный стенд:

```bash
uv run --locked --extra dashboard --no-sync python -m tests.approval_sandbox
```

Откройте адрес из строки `Approval sandbox` в терминале. По умолчанию стенд
выбирает свободный порт. Перейдите в «Согласования», подтвердите
заявку `approve-sample` и отклоните `reject-sample`. В истории согласований
появятся два решения. Для подтверждённой заявки отдельной строкой
отобразится отправка через тестовый канал. В «Истории действий» решение
управляющего и результат отправки будут отдельными событиями.

Флаг `--unknown` позволяет проверить предупреждение о неподтверждённом исходе
отправки. Стенд использует настоящие инструменты закупки, `LLMRunner` и
подставную модель. Он создаёт заявки в отдельной схеме PostgreSQL и удаляет
эту схему при штатной остановке через Ctrl+C. Повторный запуск создаёт
новую схему с чистыми сценариями.

#### Подключение DeepSeek

1. Подготовьте закреплённый токенизатор и параметры провайдера по [инструкции модели](../../llm/README.md#запуск-одного-сценария).
2. Передайте серверу `RESTOKA_LLM_API_KEY`, `RESTOKA_LLM_MODEL`, `RESTOKA_LLM_MODEL_VERSION` и при необходимости `RESTOKA_LLM_ENDPOINT`. Таймауты и лимит токенов настраиваются там же.
3. Уберите `RESTOKA_WEB_SNAPSHOT_AT` и запустите локальный backend с `RESTOKA_WEB_MODEL_MODE=deepseek` и `RESTOKA_MAIL_MODE=simulated`. Клиент создаётся через `ChatCompletionsClient.from_env()`. Для режима SMTP подготовьте отдельную чистую базу. [Единая инструкция запуска](../live-setup.md)

## Синтетический backend в Community Cloud

Для отдельного приватного стенда с локальной PostgreSQL, TLS и ngrok
используйте [инструкцию подключения](cloud-postgres.md).

## Диагностика задержек

Для временного профилирования добавьте `RESTOKA_PROFILE = "1"` в верхний уровень
Streamlit Secrets и перезапустите приложение. Локально задайте
`RESTOKA_PROFILE=1` в окружении. Ищите строки `RESTOKA_PROFILE` в серверных
логах. Один `request_id` связывает `message.total` и
`streamlit.after_response`. Холодное создание backend до первого сообщения
имеет свой технический ID.

`db.sql` измеряет исполнение команды на стороне клиента без текста SQL и
параметров. `pool.acquire` включает ожидание, проверку соединения и, если
понадобилось, его создание. `db.physical_connect` показывает время подключения
драйвера отдельно. `db.transaction` включает завершение транзакции,
`db.commit` и `db.rollback` выделяют этот этап. Вложенные замеры пересекаются
по времени. `streamlit.after_response` измеряет повторный запуск скрипта на
сервере, включая загрузку истории. Для отключения уберите флаг и
перезапустите приложение.

## Синтетический backend на Neon Oregon

Для Streamlit Community Cloud с управляемой PostgreSQL используйте
[инструкцию для Neon](neon.md).
