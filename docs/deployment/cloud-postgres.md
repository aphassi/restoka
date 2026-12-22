# Beauty Studio на Streamlit Community Cloud с PostgreSQL на Mac

Используйте приватное приложение Community Cloud. Все приглашённые участники
работают с одним синтетическим стендом и одной ролью управляющего Restoka.
PostgreSQL остаётся на Mac. Docker публикует порт только на `127.0.0.1`.
ngrok передаёт PostgreSQL TLS без терминации. Streamlit проверяет CA и имя сервера
(`verify-full`), PostgreSQL проверяет клиентский сертификат, его CN и пароль
SCRAM с channel binding. У базы нет удалённого входа администратора.

## 1. Чистый стенд

В корне репозитория в терминале macOS:

```bash
uv sync --locked --extra dashboard --extra langfuse
uv pip install --python .venv/bin/python -r database/requirements-import.txt
mkdir -p "$HOME/.local/share"
export RESTOKA_CLOUD_PG_STATE="$HOME/.local/share/restoka-cloud-pg"
export RESTOKA_CLOUD_PG_PORT=55434
scripts/cloud-postgres.sh init
```

Команда создаёт отдельные контейнер и том `restoka-beauty-cloud-pg` /
`restoka-beauty-cloud-data`, импортирует Beauty Studio через `--init-clean`
в `restoka_web_clean_cloud_01` и генерирует раздельные клиентские сертификаты и
случайные пароли для облака и планировщика. Каталог секретов должен быть новым
и находиться вне репозитория. Существующий тестовый контейнер не используется.
Храните закрытые ключи CA и PostgreSQL на Mac. В облачные Secrets передаются
только `ca.crt`, `cloud.crt`, `cloud.key` и пароль роли из `cloud-password`.
Сертификаты действуют 90 дней, CA — год.

## 2. Ngrok TCP с ограничением источников

Установите агент ngrok и настройте authtoken в его локальной конфигурации.
На Free для TCP требуется верификация платёжной карты, а TCP адрес выдаётся
динамически. Streamlit публикует исходящие адреса всего Community Cloud, они
могут измениться без предупреждения. Уникальность для вашего приложения
обеспечивают пароль и клиентский сертификат PostgreSQL.

Перед запуском сохраните в `$RESTOKA_CLOUD_PG_STATE/ngrok-policy.yml` политику
TCP. Замените условный адрес списком **всех текущих** адресов из [документации
Streamlit](https://docs.streamlit.io/deploy/streamlit-community-cloud/status#ip-addresses).
Действие `close-connection` работает до передачи в PostgreSQL и по прайсу
ngrok имеет нулевую стоимость TPU.

```yaml
on_tcp_connect:
  - expressions:
      - "!(conn.client_ip in ['192.0.2.10'])"
    actions:
      - type: close-connection
```

Запустите endpoint с политикой:

```bash
ngrok tcp "127.0.0.1:${RESTOKA_CLOUD_PG_PORT:-55434}" \
  --traffic-policy-file "$RESTOKA_CLOUD_PG_STATE/ngrok-policy.yml"
```

Если ngrok отвергает политику, остановитесь. Проверяйте на реальном аккаунте,
что соединение из адреса вне списка закрывается на edge и не доходит до
PostgreSQL. По адресу, выделенному агентом, обновите сертификат сервера
в другом терминале. Передайте только имя хоста, без `tcp://` и порта.

```bash
export RESTOKA_CLOUD_PG_STATE="$HOME/.local/share/restoka-cloud-pg"
scripts/cloud-postgres.sh certificate NGROK_HOST
```

Сертификат сохраняет SAN для локального `127.0.0.1`. При смене адреса ngrok
снова выпустите сертификат, укажите новые хост и порт в Secrets и перезапустите
приложение. Остановка ngrok закрывает внешний маршрут.

## 3. Streamlit

Выберите Python 3.12 и entrypoint `web/app.py`. В приватном приложении
заполните App settings → Secrets по [шаблону](../../web/secrets.example.toml). Вставьте
реальные PEM целиком, включая строки BEGIN/END, и замените хост, порт и пароль
в URL. Настройки первого запуска — `backend + stub + simulated`, Langfuse
отключён. `RESTOKA_WEB_FETCH_TOKENIZER=1` разрешает скачать публичный словарь
tiktoken или закреплённый токенизатор DeepSeek. Скачивание словаря не вызывает
LLM API. В Cloud не требуется устанавливать Docker, Excel зависимости или
запускать импорт.

После изменения Secrets перезапустите приложение, чтобы обновить подключение,
клиент модели и почтовые адаптеры. Дополнительный push для изменения настроек
не нужен после публикации текущих изменений кода. `deepseek + simulated`
включается переменными модели и ключом. Для `smtp` требуется другой чистый
стенд, отдельные реквизиты и предварительная проверка провайдера по
[MAIL.md](../mail.md). Уже начатый симулированный стенд режим не меняет.
Установите одинаковый режим внешнего канала в облаке и локальном процессе.
Для отдельного стенда задайте `RESTOKA_CLOUD_PG_NAME=smtp_01`, новый
`RESTOKA_CLOUD_PG_STATE` и свободный `RESTOKA_CLOUD_PG_PORT` перед `init`.
Используйте те же переменные при выпуске серверного сертификата. Имя его БД
будет `restoka_web_clean_smtp_01`.

## 4. Локальный запуск и планировщик

В каждом локальном терминале загрузите реквизиты:

```bash
source "$HOME/.local/share/restoka-cloud-pg/local.env"
export RESTOKA_WEB_DATA_MODE=backend RESTOKA_WEB_MODEL_MODE=stub RESTOKA_MAIL_MODE=simulated RESTOKA_LANGFUSE_ENABLED=0
unset RESTOKA_WEB_REMOTE_POSTGRES RESTOKA_WEB_SNAPSHOT_AT
```

Для локального веба подготовьте словарь командой
`.venv/bin/python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"`
и запустите `.venv/bin/python -m streamlit run web/app.py --server.address 127.0.0.1`.
Планировщик запускается в отдельном терминале с тем же окружением:

```bash
.venv/bin/python -m runtime.scheduler --organization beauty-studio-test --mail-poll-seconds 60
```

Планировщик ходит в ту же БД по loopback, поэтому ему не нужен ngrok.
Пока Mac спит или контейнер остановлен, удалённое приложение теряет доступ к БД.
