# Почта поставщиков · демонстрация MVP

Оператор работает с одной организацией и двумя разными тестовыми ящиками. Baseline формирует запрос и сравнивает предложения. Внешняя отправка доступна только в отдельной команде. Eval и replay сохраняют моки. Для демонстрации модель и ключ DeepSeek не нужны.

## 1. Подготовить PostgreSQL

Из корня restoka_draft в Bash или WSL запустите PostgreSQL по [SETUP.md](SETUP.md).
Для демонстрации в локальном Docker можно один раз создать отдельную БД.
Если restoka_mail уже существует, пропустите команду createdb.

```bash
docker compose up -d --wait
docker compose exec postgres sh -c 'createdb -U "$POSTGRES_USER" restoka_mail'
set -a
source .env
set +a
export RESTOKA_DATABASE_URL="${RESTOKA_DATABASE_URL%/*}/restoka_mail"
uv run --locked python -m database.create_tables
export MAIL_ORG=mail-demo
uv run --locked python -m supplier_mail init-demo
```

Команда смены URL рассчитана на формат из .env.example без параметров подключения. Для другой конфигурации укажите URL отдельной БД вручную. В новом терминале снова задайте URL и MAIL_ORG. Команда init-demo создаёт организацию mail-demo, материал «масло», поставщика sup и политику с запретом автоматических заказов. Если организация уже существует, команда откажется перезаписывать данные.

## 2. Проверить подключения

Замените примеры адресов и серверов своими. Нужны SMTP с TLS на порту 465 и IMAP с TLS на 993, поддержка пароля приложения. Пароль вводится в терминале без отображения.

```bash
export MAIL_ACCOUNT='buyer@example.org'
export MAIL_SUPPLIERS='{"sup":"supplier@example.org"}'
export SMTP_HOST='smtp.example.org'
export IMAP_HOST='imap.example.org'
export MAIL_SENT_FOLDER='Sent'
read -rs -p 'Пароль приложения: ' MAIL_PASSWORD
export MAIL_PASSWORD
uv run --locked python -m supplier_mail check
```

Ожидаемый результат — `PostgreSQL, SMTP, IMAP OK`. Команда проверяет организацию, политику и поставщиков, входит на оба сервера и открывает INBOX только для чтения. Писем не отправляет.

## 3. Подготовить и отправить запрос

```bash
deadline=$(date -d '+14 days' +%F)
operation="quote-$(date +%s)"
uv run --locked python -m supplier_mail request sup "$operation" масло 10 "$deadline"
```

Проверьте получателя и текст. Следующая команда отправляет настоящее письмо.

```bash
uv run --locked python -m supplier_mail request sup "$operation" масло 10 "$deadline" --send
```

Сохраните значение operation. Повтор той же команды с тем же ключом и текстом не отправляет дубль. Для ручного текста сохранена команда `python -m supplier_mail send sup КЛЮЧ 'Текст'`, она отправляет сразу.

## 4. Получить ответ и проверить предложение

В ящике поставщика нажмите «Ответить» на исходном письме. Пример текста отдельной строкой — «масло 10 шт по 250 руб». Укажите цену и дату доставки, если они известны. Отправьте ответ в текстовом формате.

```bash
uv run --locked python -m supplier_mail poll
uv run --locked python -m supplier_mail review
```

Скопируйте идентификатор mail-… из вывода. Проверьте подлинность отправителя, единицы, цену, сроки и извлечённые поля, включая цитаты. Заголовок From можно подделать. В журнале сохраняется исходный текст, доступ к нему должен быть только у оператора. Письмо не передаётся LLM.

```bash
read -r -p 'ID ответа: ' reply
uv run --locked python -m supplier_mail accept "$reply"
uv run --locked python -m supplier_mail compare масло 10 "$deadline"
unset MAIL_PASSWORD
```

Вместо accept можно выполнить `uv run --locked python -m supplier_mail reject "$reply"`. Неоднозначные и отрицательные ответы, а также ответы без материала или количества принять нельзя. Повторный accept не дублирует запись. В результате compare смотрите facts.comparison.offers и reasons. Принятое предложение сохраняется с confirmed=false. Если других подтверждённых предложений нет, рекомендованный ID остаётся пустым, агент передаёт решение человеку. Почтовый контур не может оформить заказ.

## Неопределённый результат и ограничения

- sent означает приём SMTP-сервером. При unknown не создавайте новый ключ. Выполните `uv run --locked python -m supplier_mail check-sent "$operation"` с тем же справочником и ящиком. Задайте MAIL_SENT_FOLDER по имени папки у провайдера. Команда ищет кандидатов по Message-ID. Она не меняет статус БД. Наличие копии не доказывает доставку, отсутствие копии не исключает отправку. При необходимости сверьтесь с провайдером. Ответы на операции unknown автоматически не принимаются.
- poll вручную перечитывает письма до 2 МиБ в INBOX без изменения флага прочтения. Нужны уникальный Message-ID, прямой In-Reply-To и адрес из справочника. Дубли исключаются по поставщику и Message-ID. HTML без text/plain и вложения не разбираются. Используйте отдельный ящик для небольшого потока.
- Для проверки без внешних писем запустите `uv run --locked python -m pytest -q tests/test_supplier_mail.py`. Для сквозного теста на PostgreSQL добавьте перед командой `RESTOKA_MAIL_TEST_DATABASE_URL="$RESTOKA_DATABASE_URL"`. Тест создаёт и удаляет собственную временную схему. SMTP и IMAP в обоих тестах имитируются.
