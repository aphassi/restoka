# Локальный стенд Beauty Studio и DeepSeek

Веб и планировщик используют одинаковые настройки модели и внешних
каналов. По умолчанию модель подставная (`stub`), каналы симулированы
(`simulated`). У веб-приложения режим данных по умолчанию остаётся
`demo`. Для PostgreSQL включите `backend`.

## 1. Зависимости и новая PostgreSQL

Из корня репозитория в Bash или zsh выполните:

```bash
uv sync --locked --extra dashboard --extra langfuse
uv pip install --python .venv/bin/python -r database/requirements-import.txt

export POSTGRES_DB=restoka_web_clean_sim_01
export POSTGRES_PORT=55433
docker compose --env-file .env.example -p restoka-clean-sim-01 up -d --wait postgres
export RESTOKA_WEB_DATABASE_URL="postgresql+psycopg://restoka:local_dev_password@127.0.0.1:${POSTGRES_PORT}/${POSTGRES_DB}"
uv run --locked --extra dashboard --extra langfuse --no-sync python -m database.import_salon --init-clean
```

Выберите уникальные имя базы с префиксом `restoka_web_clean_`, порт и
имя проекта Compose. Используйте реквизиты локального тестового Compose
из `.env.example`. `--init-clean` создаёт таблицы и импортирует снимок
одной транзакцией. Повторный запуск в непустой базе завершится ошибкой.
Постоянная `restoka_web_test` и её том сохраняются. Импорт загружает
организацию, расписание, остатки, нормы, поставщиков, предложения и
бюджет. История диалогов, закупки, согласования и ревью появляются
после запуска агента.

Режим внешних каналов закрепляется за новой базой при первом запуске
веба или планировщика с правом записи. Для SMTP создайте другую пустую
базу и импортируйте тот же снимок. Веб с `RESTOKA_WEB_MODEL_MODE=disabled`
читает журнал без закрепления канала. Имя модели можно менять в пределах
одного режима внешних каналов.

## 2. Выбор модели

Для полностью симулированной проверки:

```bash
export RESTOKA_WEB_DATA_MODE=backend
export RESTOKA_WEB_MODEL_MODE=stub
export RESTOKA_MAIL_MODE=simulated
export RESTOKA_LANGFUSE_ENABLED=0
uv run --locked --extra dashboard --extra langfuse --no-sync \
  python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"
```

Последняя команда при необходимости загружает публичный словарь.
Для просмотра исходного снимка в чате stub можно отдельно установить
`RESTOKA_WEB_SNAPSHOT_AT=2026-12-19T20:00:00+03:00`. Планировщик следует
текущему времени организации. Для управляемого времени используйте
отдельный [стенд планировщика](../runtime/README.md#веб-проверка-на-одноразовых-данных).

Для запуска с DeepSeek сначала подготовьте закреплённый публичный токенизатор:

```bash
uv run --locked --extra dashboard --extra langfuse --no-sync \
  hf download deepseek-ai/DeepSeek-V4.1-Flash-1017 tokenizer.json \
    --revision 08c8657f02291e11b6f6b63e0e16014f8e748518
```

Само скачивание токенизатора не вызывает модель. После подготовки кэша
задайте конфигурацию обоим процессам. Ключ введите без отображения и
храните вне Git.

```bash
unset RESTOKA_WEB_SNAPSHOT_AT
export RESTOKA_WEB_DATA_MODE=backend
export RESTOKA_WEB_MODEL_MODE=deepseek
export RESTOKA_LLM_MODEL=deepseek-v4.1-flash-1017
export RESTOKA_LLM_MODEL_VERSION=deepseek-v4.1-flash-1017
export RESTOKA_LLM_ENDPOINT=https://inference.do-ai.run/v1/chat/completions
read -rs RESTOKA_LLM_API_KEY
export RESTOKA_LLM_API_KEY
export RESTOKA_MAIL_MODE=simulated
```

Оба процесса проверяют токенизатор из локального кэша до обработки
запросов. Для вручную размещённого файла укажите `RESTOKA_TOKENIZER_PATH`.
По умолчанию лимит входа — 20 000 токенов, завершения — 1024, таймаут
клиента — 30 секунд и один повтор SDK. Настройки клиента
`RESTOKA_MAX_COMPLETION_TOKENS`, `RESTOKA_LLM_TIMEOUT_SECONDS` и
`RESTOKA_LLM_MAX_RETRIES` действуют в обоих процессах. Лимиты runtime и
компактные проекции остаются общими. Дополнительные параметры описаны
в [инструкции модели](../llm/README.md).

## 3. Langfuse и почтовый провайдер

Без телеметрии оставьте `RESTOKA_LANGFUSE_ENABLED=0`. Для DeepSeek
установите `RESTOKA_LANGFUSE_ENABLED=1`, `LANGFUSE_BASE_URL`,
`LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` и отдельный
`RESTOKA_TELEMETRY_HASH_KEY` из секрета команды. Пример переменных есть
в `.env.example`. Используйте одинаковые настройки для веба и планировщика.
Для локальной диагностики доступны пути экспорта в [SETUP.md](setup.md).

Для `deepseek + smtp` повторите шаг 1 с другим именем пустой базы, портом
и проектом Compose. До первого запуска с записью задайте
`RESTOKA_MAIL_MODE=smtp`. Укажите `MAIL_ORG=beauty-studio-test`,
`MAIL_ACCOUNT`, `MAIL_PASSWORD`, `MAIL_SUPPLIERS` с ID из импортированного
справочника, `MAIL_MANAGER`, `SMTP_HOST`, `IMAP_HOST`,
`MAIL_SENT_FOLDER` и `MAIL_AUTHSERV_ID`. Значения для веба и планировщика
должны совпадать. Пароли храните вне репозитория.

В [MAIL.md](mail.md) описаны проверка доверенного Authentication-Results,
папка Sent и действия при неизвестном исходе. Для поверки на реальном
провайдере используйте предназначенные для этого ящики. SMTP `sent` и
симулированная отправка не подтверждают фактическую доставку.

## 4. Запуск двух процессов

Передайте одинаковое окружение в оба терминала. В первом запустите веб:

```bash
PYTHONPATH="$PWD" uv run --locked --extra dashboard --extra langfuse --no-sync \
  python -m streamlit run web/app.py --server.address 127.0.0.1
```

Во втором запустите независимый планировщик:

```bash
uv run --locked --extra dashboard --extra langfuse --no-sync \
  python -m runtime.scheduler --organization beauty-studio-test --mail-poll-seconds 60
```

С `stub + simulated` команды работают офлайн после подготовки словаря.
При выборе DeepSeek пользовательские запросы и фоновые слоты вызывают
модель. Для первой проверки с реальной моделью используйте `deepseek +
simulated`. Проверьте согласование с повторной проверкой условий в
«Истории действий», а результат планировщика откройте в «Ежедневном ревью».
SMTP включайте на отдельной чистой базе после проверки провайдера.
