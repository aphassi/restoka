# Локальный запуск Restoka

Передаваемая папка `kt3` является корнем проекта. Все команды ниже выполняются
из неё. Виртуальное окружение `.venv`, локальный `.env`, рабочие модули,
`pyproject.toml`, `uv.lock` и `docker-compose.yml` находятся или создаются в этой папке.
Python запускается на компьютере, а Docker Compose запускает только PostgreSQL 17.

Для чистой базы Beauty Studio, Streamlit и планировщика с общей
конфигурацией DeepSeek и почты используйте [инструкцию запуска](live-setup.md).

## Что установить

- `uv` и Python 3.12–3.14
- Docker Desktop с командой `docker compose`

Docker Desktop управляет контейнерами. Docker Compose читает `docker-compose.yml`
и создаёт одинаково настроенный локальный PostgreSQL у каждого участника.
В WSL 2 включите интеграцию своей Ubuntu в Docker Desktop → Settings → Resources → WSL integration.

## Первоначальная настройка

Распакуйте переданную папку и откройте терминал в её корне — там, где находятся
`README.md`, `pyproject.toml` и `docker-compose.yml`.

### macOS / Linux / WSL (Bash или Zsh)

Установите зависимости и активируйте окружение.

```bash
uv sync --locked
source .venv/bin/activate
```

Создайте локальный файл настроек, если его ещё нет:

```bash
[ -e .env ] || cp .env.example .env
```

### Windows, PowerShell

Установите зависимости и активируйте окружение.

```powershell
uv sync --locked
.\.venv\Scripts\Activate.ps1
```

Создайте локальный файл настроек, если его ещё нет:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Если PowerShell запрещает активацию скрипта, разрешите её только для текущего
процесса командой `Set-ExecutionPolicy -Scope Process Bypass`, затем повторите
активацию.

Файл `.env` предназначен только для локальных настроек и не передаётся другим
участникам. Проверьте в нём `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`,
`POSTGRES_PORT` и `RESTOKA_DATABASE_URL`. URL должен содержать те же базу,
пользователя, пароль и порт. Значения из примера подходят только для разработки.
Если порт `5432` занят, укажите другой порт одновременно в `POSTGRES_PORT` и URL.
База, пользователь и пароль создаются только при первой инициализации пустого volume.
Последующее изменение этих значений в `.env` не перенастраивает уже сохранённую базу.

## Запуск PostgreSQL

Запустите Docker Desktop и дождитесь его готовности. Следующие команды для обеих
систем выполняются из корня переданной папки:

```text
docker compose up -d
docker compose ps
```

При первом запуске Compose скачает образ `postgres:17`, создаст контейнер и
именованный volume с данными. В выводе `docker compose ps` сервис `postgres`
должен перейти в состояние `healthy`. Дополнительная проверка готовности:

```text
docker compose exec postgres sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

В Docker Desktop откройте раздел **Containers**, найдите проект `kt3`, раскройте
его и проверьте, что контейнер сервиса `postgres` запущен и отмечен как healthy.
При ошибке используйте `docker compose logs postgres` из корня переданной папки.

## Переменные для Python

Compose сам читает локальный `.env`. Обычный Python этого не делает, поэтому
переменные нужно загрузить в текущий терминал. `PYTHONPATH` указывает Python, где
находятся пакеты `database`, `tools`, `harness` и `baseline`.

На macOS / Linux / WSL выполните из корня переданной папки:

```bash
set -a
source .env
set +a
export PYTHONPATH="$PWD"
```

В PowerShell выполните из корня переданной папки:

```powershell
Get-Content .env | ForEach-Object {
    if ($_ -match '^\s*([^#][^=]*)=(.*)$') {
        $name = $matches[1].Trim()
        $value = $matches[2].Trim().Trim('"')
        [Environment]::SetEnvironmentVariable($name, $value, 'Process')
    }
}
$env:RESTOKA_DATABASE_URL = "postgresql+psycopg://$($env:POSTGRES_USER):$($env:POSTGRES_PASSWORD)@localhost:$($env:POSTGRES_PORT)/$($env:POSTGRES_DB)"
$env:PYTHONPATH = (Get-Location).Path
```

Повторяйте этот шаг в новом терминале и после изменения `.env`.

## Создание таблиц

После запуска PostgreSQL, активации `.venv` и загрузки переменных выполните из
корня переданной папки:

```text
python -m database.create_tables
```

Команда добавляет отсутствующие таблицы и не удаляет данные. Если существующая
схема несовместима с моделями, команда остановится и потребует отдельной миграции.

## Проверка КТ3

Здесь описан только порядок воспроизведения. Результаты и разбор ошибок находятся в §8 design doc, поэтому сами метрики в этой инструкции не дублируем. Все команды ниже выполняются **из корня проекта**, после настройки БД и переменных окружения по разделам выше.

### Набор сценариев

В `eval_visible.json` 130 видимых сценариев версии `restoka-eval-v1.4`. MS‑V‑009 и MS‑V‑010 добавили после полного прогона DeepSeek. `eval_hidden.json` содержит 38 сценариев для независимой оценки. Вместе с результатом сохраняйте версию набора, его контрольную сумму и версию исходников.

Для сравнения на текущем наборе используйте `evaluation/datasets/eval_visible.json` в обоих запусках. Сохранённые результаты и входные данные доступны в [отчёте baseline на 130 сценариях](../reports/kt3/baseline_130_final/kt3_final_metrics.json) и в [архиве полного прогона DeepSeek на 128 сценариях](../reports/kt3/llm_visible_128/eval_visible.json).

```bash
sha256sum evaluation/datasets/eval_visible.json
git rev-parse HEAD
```

Если проект передан без Git, вместо коммита укажите версию переданного архива.

### Интеграционные тесты

Три набора тестов проверяют бюджеты и согласования, идемпотентность и жизненный цикл заказа. Они работают с временными схемами PostgreSQL и локальными моками, без реальной отправки поставщикам:

```bash
python -m tests.test_purchase_policy
python -m tests.test_idempotency_events
python -m tests.test_order_lifecycle
```

В ранее проверенной версии все 15 тестов прошли. После изменения кода тесты нужно запустить заново: прошлый результат не подтверждает новую версию автоматически.

### Прогон baseline

Пробный запуск одного многошагового сценария:

```bash
python -m evaluation.run_baseline_visible --eval evaluation/datasets/eval_visible.json --only MS-V-001
```

Прогон всего visible-набора:

```bash
python -m evaluation.run_baseline_visible --eval evaluation/datasets/eval_visible.json
```

Оба запуска используют общий `ScenarioRunner`, который загружает fixture в отдельную схему БД и сохраняет состояние между событиями. Пробный запуск перезаписывает общую сводку, поэтому после него нужно выполнить полный прогон. Основной результат — `harness_runs/baseline_visible_summary.json`; подробные трассировки, ошибки и снимки состояния хранятся в подпапках `harness_runs/`.

### Оценивание

После **полного** прогона выполняются evaluator и дополнительные аудиты:

```bash
python -m evaluation.evaluate_baseline_visible --eval evaluation/datasets/eval_visible.json
python -m evaluation.audit_budget_approvals --eval evaluation/datasets/eval_visible.json
python -m evaluation.audit_daily_reviews --eval evaluation/datasets/eval_visible.json
python -m evaluation.build_metrics_report
```

Evaluator сравнивает ответы, обязательные факты, вызовы инструментов и изменения состояния с `ground_truth` и `checks`. Аудит согласований учитывается отдельно, а результаты аудита ежедневных отчётов заменяют соответствующие непроверенные условия, не создавая дополнительных проверок в общей сводке.

Файлы с результатами:

| Файл в `harness_runs/` | Назначение |
|---|---|
| `baseline_visible_summary.json` | Статусы и длительность запусков, события и вызовы инструментов |
| `baseline_evaluation.json` | Проверки по `ground_truth` и `checks` |
| `budget_approvals_audit.json` | Политики закупок и наличие согласований |
| `daily_review_audit.json` | Доставка и содержание ежедневных отчётов |
| `kt3_final_metrics.json` | Объединённая сводка без двойного подсчёта |

В итоговой сводке нужно проверить, что `scenarios_total` совпадает с размером выбранного файла, все сценарии оценены и нет ошибок оценивания. `PASS`, `FAIL` и `UNVERIFIED` относятся к условиям проверки, а не к отдельным сценариям. Совпадение действия и обязательных фактов — приближённый показатель, а не полная Input Processing Accuracy из §7.2. Полную Contract Compliance Rate нельзя выводить только из отсутствия запрещённых операций: нужно учитывать покрытие разрешённых закупок и согласований.

Baseline не обращается к LLM API, поэтому стоимость токенов не измеряется. Инфраструктурные затраты в эту цифру не входят. Полную методику, критерий перехода к LLM и результаты см. в §7–8 design doc.

### Прогон DeepSeek

Для сравнительного запуска оба варианта получают один файл сценариев, одинаковые фикстуры и один оценщик. Отчёт `comparison.json` сохраняет метрики по вариантам и повторам, SHA-256 набора и исходников, параметры модели и версии инструкций. [Настройка DeepSeek и загрузка токенизатора](../llm/README.md#запуск-одного-сценария).

```bash
RESTOKA_LLM_STREAM=1 RESTOKA_MAX_COMPLETION_TOKENS=4096 RESTOKA_LLM_TIMEOUT_SECONDS=80 \
  RESTOKA_LLM_MAX_RETRIES=0 python -m evaluation.compare --runner both \
    --dataset evaluation/datasets/eval_visible.json --split visible --output-dir harness_runs/comparison-visible \
    --model deepseek-v4.1-flash-1017 --temperature 0 --input-price-per-million 0.30 --output-price-per-million 1.20
```

Режим `both` обращается к платному API. Для проверки команд и БД без модели задайте `--runner baseline`, для небольшой выборки добавьте один или несколько `--only ID`. Для независимой оценки на КТ4 используйте `--dataset evaluation/datasets/eval_hidden.json --split held-out` и отдельную папку отчёта. Число повторов задаёт `--repeats`.

Отчёт показывает число зачтённых сценариев из всей выборки, ошибки оценивания и зачтённые сценарии с неподтверждённым статусом контракта или действий по шагам. Строка `by_executor` выделяет сценарии с вызовами модели и отдельно показывает проверку бюджета MS‑V‑010. Отчёт также показывает разброс по полным повторам и число вызовов с неизвестной стоимостью. При заданном `--cached-input-price-per-million` кэшированные токены считаются по отдельному тарифу, если провайдер вернул их число. Без этих данных вход оценивается по обычной цене. [История экспериментов](../reports/kt3/prompt_experiments.md).

Для итогового замера сначала выполните видимый прогон с `--repeats 3`. При запуске LLM на отложенном наборе укажите `--freeze-from путь/к/visible/comparison.json` и оставьте те же параметры. Подходит завершённый отчёт без ошибок оценщика. Команда сверяет разметку split, исходники, модель, хэш адреса провайдера, промпт и настройки прогона. Аргумент `--model-version` служит меткой для отчёта, а в API уходит `--model`. У каждого набора сохраняется собственный SHA-256. Для каждого запуска используйте отдельное имя файла `RESTOKA_OTEL_OUTPUT`.

Для воспроизведения полного прогона КТ3 используйте архивный набор из 128 сценариев, снимок исходников и параметры из сводки. В том прогоне работали пять параллельных исполнителей, в расчёте стоимости учтены кэшированные токены. [Сводка прогона](../reports/kt3/llm_visible_128/summary.json), [снимок исходников](../reports/kt3/llm_visible_128/source.tar.gz).

### Локальный экспорт трейсов

После запуска PostgreSQL и загрузки `.env` можно сохранить спаны OpenTelemetry в локальный JSONL. Для примера используется baseline без обращений к модели.

```bash
trace_run="harness_runs/trace-$(date +%Y%m%d-%H%M%S)"
RESTOKA_OTEL_OUTPUT="$trace_run/otel.jsonl" uv run --locked python -m evaluation.compare \
  --runner baseline --only R-001 --only MS-V-010 --output-dir "$trace_run"
```

В `otel.jsonl` есть корневой `runner.run` и дочерние спаны для каждого входного события. Сопоставьте `context.trace_id` из этого файла с `trace_id` в `result.json` и в локальной трассировке события. `restoka.input` и `restoka.output` содержат только диагностические поля. Для повторного запуска используйте новый путь.

Для коррелированных структурированных JSON-логов задайте отдельный файл в той же
папке запуска:

```bash
RESTOKA_OTEL_OUTPUT="$trace_run/otel.jsonl" RESTOKA_LOG_OUTPUT="$trace_run/events.jsonl" \
  uv run --locked python -m evaluation.compare \
  --runner baseline --only R-001 --output-dir "$trace_run"
```

Каждая строка `events.jsonl` содержит timestamp, severity, event, активные
OpenTelemetry trace/span ID и только allowlisted диагностические поля. Файл
создаётся с правами `0600`; exception messages, stack traces и бизнес-данные в
него не записываются. Если `RESTOKA_LOG_OUTPUT` не задан, отдельный handler не
регистрируется, и структурированные события не изменяют CLI-вывод.

Сводка SLI строится напрямую из экспорта. Она содержит число наблюдений, P50/P95, стоимость на событие, доли отказов и эскалаций, ошибки инструментов, объём контекста и вытеснение истории.

```bash
uv run --locked python -m evaluation.telemetry_summary "$trace_run/otel.jsonl" > "$trace_run/sli.json"
```

### Опциональный экспорт в Langfuse

Langfuse подключается дополнительным асинхронным backend к тому же OpenTelemetry
provider. Локальный JSONL от него не зависит. Установите закреплённый optional extra:

```bash
uv sync --locked --extra langfuse
source .venv/bin/activate
```

По умолчанию внешний экспорт выключен. Для локального JSONL без Langfuse оставьте
`RESTOKA_LANGFUSE_ENABLED=0` и используйте команду из предыдущего раздела.
После получения доступа к общему проекту заполните локальный `.env`:

```dotenv
RESTOKA_LANGFUSE_ENABLED=1
RESTOKA_TELEMETRY_HASH_KEY=<отдельный случайный секрет для HMAC-псевдонимов>
LANGFUSE_PUBLIC_KEY=<public key общего проекта>
LANGFUSE_SECRET_KEY=<secret key общего проекта>
LANGFUSE_BASE_URL=https://cloud.langfuse.com
LANGFUSE_TRACING_ENVIRONMENT=development
LANGFUSE_TIMEOUT=2
```

`RESTOKA_TELEMETRY_HASH_KEY` должен быть одинаковым у экземпляров, между которыми
нужна корреляция, и не должен попадать в Git. `LANGFUSE_BASE_URL` замените на URL
общего self-hosted сервиса, если команда использует его. Для resource attributes
можно также задать `RESTOKA_ENVIRONMENT`, `RESTOKA_SERVICE_VERSION` и
`RESTOKA_GIT_COMMIT`. Чтобы отключить внешний экспорт, верните
`RESTOKA_LANGFUSE_ENABLED=0`; ключи prompt management при этом не удаляются.

Во внешний backend допускаются только allowlisted диагностические attributes:
имена операций, статусы и коды ошибок, безопасные структурированные параметры,
счётчики, модель, версия промпта, токены, стоимость и длительности. Идентификаторы
организации, пользователя и диалога передаются только как HMAC-псевдонимы.
Сообщения, строки таблиц, prompts, ответы модели, credentials и содержимое
исключений не экспортируются. `trace_free_text=True` дополнительно требует
`RESTOKA_ENVIRONMENT=synthetic` (или `test`) и
`RESTOKA_SYNTHETIC_TRACE_FREE_TEXT=1`; этот режим предназначен только для
синтетических тестов.

После получения ключей проверьте доставку на baseline-сценарии без вызова LLM API:

```bash
set -a
source .env
set +a
export PYTHONPATH="$PWD"
trace_run="harness_runs/langfuse-check-$(date +%Y%m%d-%H%M%S)"
RESTOKA_OTEL_OUTPUT="$trace_run/otel.jsonl" uv run --locked --extra langfuse python -m evaluation.compare \
  --runner baseline --only R-001 --output-dir "$trace_run"
```

В Langfuse должен появиться один trace с корневым `runner.run`; его trace ID и
дочернюю иерархию сопоставьте с локальным `otel.jsonl` и `result.json`. До
получения ключей эта внешняя доставка не проверена. Ошибка или задержка Langfuse
не должна прерывать baseline; локальный JSONL при этом остаётся источником проверки.

### Где что лежит

- `baseline/`, `harness/`, `tools/`, `database/` — реализация;
- `evaluation/` — скрипты прогона и оценки;
- `tests/` — интеграционные тесты;
- `harness_runs/` и `harness_runs_llm/` — локальные результаты и трассировки, которые создаются при запуске;
- `reports/kt3/` — итоговый снимок и архивные отчёты.

### Исходные файлы прежних прогонов

Опубликованные сводки и снимки наборов находятся в [reports/](../reports/).
Для проверки деталей прежних прогонов откройте
[архивный коммит](https://github.com/aphassi/restoka/tree/e8a5ee33393d4fd41f77b660a477b87a6849ae4c),
где есть каталоги `harness_runs/` и `harness_runs_llm/`. Если понадобится
локальная копия вместе с кодом той версии, из полного клона выполните:

```bash
git worktree add --detach ../restoka-archived-runs e8a5ee33393d4fd41f77b660a477b87a6849ae4c
```

## Execution replay сохранённого LLM eval-прогона

Replay повторно запускает текущий `LLMRunner`, `ScenarioRunner` и внутренние
инструменты на новой временной PostgreSQL-схеме. Ответы модели берутся только из
локального `replay.json`; live LLM client и prompt registry в replay startup не
создаются. Внешние операции по-прежнему выполняются только существующими
`MockOrderSender`, `MockMessageChannel` и `MockSupplierInbox`.

Запись разрешена явным opt-in только для сценариев с `split="visible"`:

```bash
uv run --locked python -m evaluation.run_llm_visible_one \
  --id R-001 --dataset evaluation/datasets/eval_visible.json --record-replay
```

Для сравнительного прогона добавьте `--record-replay` к команде
`evaluation.compare` с `--runner llm` или `--runner both`. Для каждого сценария и
каждого repeat создаётся отдельный `replay.json` рядом с `result.json` в каталоге
конкретного run. Без флага поведение eval не меняется. Bundle содержит embedded
fixture, события, фактические prompts/model requests/responses, tool arguments и
business state; он имеет права `0600`, но всё равно считается чувствительным
локальным артефактом. Не публикуйте и не прикладывайте его к Git, отчётам или
Langfuse. `.gitignore` исключает локальные результаты в
`harness_runs/` и `harness_runs_llm/`. Сводки прошлых оценок доступны
в [reports/](../reports/).

Replay не использует обычный `RESTOKA_DATABASE_URL`. Добавьте в локальный `.env`
отдельные `RESTOKA_REPLAY_DATABASE_URL` и случайный
`RESTOKA_REPLAY_DATABASE_TOKEN` длиной не менее 32 символов. URL должен вести на
loopback PostgreSQL, запущенный штатным `docker compose`. Один раз после создания
или смены token явно установите database-side marker:

```bash
set -a
source .env
set +a
export PYTHONPATH="$PWD"
uv run --locked python -m evaluation.replay --authorize-database
```

Marker и loopback-проверка дополняют отдельный URL: при отсутствии любого из этих
условий replay завершается до создания временной схемы. Marker не заменяет пароль
PostgreSQL и не должен использоваться вне локальной test DB.

Для воспроизведения выберите новый output directory:

```bash
uv run --locked python -m evaluation.replay \
  --bundle harness_runs_llm/<source-run-id>/replay.json \
  --mode execution \
  --output-dir harness_runs/replay-<name>
```

Код возврата `0` означает эквивалентное воспроизведение, включая корректное
воспроизведение исходного провала агента; `2` — обнаруженный divergence; `1` —
повреждённый/incomplete bundle либо инфраструктурная ошибка. Итог находится в
`<output-dir>/replay_report.json`. В нём есть source/replay trace IDs, использованные
model records, сравнение tool sequence, RunResult и business state, а также первый
divergent field path без вывода содержимого bundle.

При включённом Langfuse replay создаёт отдельный trace на каждое событие. Связь
видна по `restoka.replay.source_trace_id`. Для исключения replay из обычной
аналитики используйте фильтр `restoka.replay.is_replay != true` (или отсутствие
этого атрибута). Дополнительные атрибуты: `restoka.replay.mode=execution`,
`restoka.replay.bundle_sha256`, `restoka.replay.status`,
`restoka.replay.divergence_kind`, `restoka.replay.llm_source=recorded`.
Записанные вызовы отображаются как `llm.replay`, не как generation: фактические
tokens/cost равны нулю, а исходные значения доступны только в custom attributes
`restoka.replay.source_input_tokens`, `restoka.replay.source_output_tokens` и
`restoka.replay.source_cost_usd`. Полный bundle в Langfuse не экспортируется.

Для полностью локального replay оставьте `RESTOKA_LANGFUSE_ENABLED=0`. Наличие
Langfuse и его ключей не требуется.

Не включайте локальный `.env`, `.venv` и пароли в публичный репозиторий или архив для передачи. Hidden eval-набор передаётся только участникам, которым разрешён доступ к нему.

## КТ4. Полные прогоны

Выполняйте команды из корня проекта с активным окружением и настроенным
`RESTOKA_DATABASE_URL`. Для обоих наборов нужен локальный `eval_hidden.json`.
Перед независимой оценкой зафиксируйте конфигурацию агента.

```bash
python -m evaluation.validate_dataset --include-hidden
python -m evaluation.run_kt4 --runner baseline --repeats 3 --output-dir harness_runs/kt4_baseline
```

По умолчанию запускаются все visible, затем все hidden, по три повтора.
Для одного набора добавьте `--split visible` или `--split hidden`.
Скрипт передаёт в `evaluation.compare` для hidden метку `held-out`.
При последовательном запуске обоих наборов с LLM он автоматически передаёт
`--freeze-from` с отчётом из visible. Для отдельного `--split hidden` с
`--runner llm`, `--runner both` или `--runner all` укажите `--freeze-from путь/к/visible/comparison.json`
и те же параметры запуска. Подходит завершённый отчёт нового формата с
`frozen_configuration`. Для кешированных токенов можно указать
`--cached-input-price-per-million`.
Каждый новый эксперимент требует новой папки. Для платного сравнения
после настройки модели и API по инструкции выше используйте отдельную команду.

```bash
python -m evaluation.run_kt4 --runner both --repeats 3 --output-dir harness_runs/kt4_both
```

Для сравнения с детерминированным движком, который использует модель только
для формулировки уточняющего вопроса:

```bash
python -m evaluation.run_kt4 --runner all --repeats 3 --output-dir harness_runs/kt4_three_arms
```

Модель задаётся через `RESTOKA_LLM_MODEL` или `--model`. Можно передать
`--model-version`, `--temperature`, `--prompt-manifest` и оба тарифа
`--input-price-per-million`, `--output-price-per-million`.

Подробные отчёты находятся в `visible/comparison.json` и `hidden/comparison.json`
внутри папки эксперимента. Оставляйте подробные результаты в локальной
`harness_runs/`. В `summary.json` сохраняются агрегаты без текстов и ID сценариев.
При выборе одного набора файл называется `summary_visible.json` или `summary_hidden.json`.
Ключ `--summary-only` повторно проверяет состав сценариев, контрольные суммы
датасетов, полноту повторов и отсутствие ошибок оценщика без запуска агентов.
Укажите те же параметры набора, агента, числа повторов и пути.

```bash
python -m evaluation.run_kt4 --runner baseline --repeats 3 --output-dir harness_runs/kt4_baseline --summary-only
```

## Дашборд КТ4

Запуск из корня restoka_draft с Python 3.12 и uv:

```bash
uv run --locked --extra dashboard python -m streamlit run dashboard/app.py --server.address localhost
```

Откройте http://localhost:8501. Для просмотра сохранённых данных PostgreSQL
и ключ модели не нужны. По умолчанию открывается «КТ4 · серия 48» из
`reports/kt4/full_deepseek_48.json`. Для этого режима достаточно командного отчёта.
Квантили E2E и TTFT показаны по повторам, отказы и эскалации — по событиям.

### Прямой расчёт из OpenTelemetry

В боковой панели выберите **Источник → OpenTelemetry**. Выберите локальный
`otel.jsonl` или загрузите экспорт из другого каталога. Используйте JSONL
со спанами Restoka в формате из [примера](#локальный-экспорт-трейсов).
Для повторения проверки без обращения к LLM нужны PostgreSQL и переменная
`RESTOKA_DATABASE_URL` в терминале запуска.

```bash
out="harness_runs/trace-demo-$(date +%Y%m%d-%H%M%S)"
RESTOKA_OTEL_OUTPUT="$out/otel.jsonl" uv run --locked python -m evaluation.compare \
  --runner baseline --only R-001 --only MS-V-010 --output-dir "$out"
uv run --locked python -m evaluation.telemetry_summary "$out/otel.jsonl"
```

Фильтр «Тип запуска» разделяет реальный API, baseline, синтетические запуски (mock и `controlled_budget`) и записи с неизвестным источником. Источник передаётся в `restoka.input.source` корневого спана и в `run_source` файла `result.json`. Реальный API определяется по клиенту DigitalOcean. Для старых локальных данных отдельно распознаётся проверенная серия 45 с DeepSeek. Одного имени `llm` недостаточно. Запись оригинала с `--record-replay` учитывается, воспроизведение исключается. В JSON сводки поле `source_by_runner` связывает группы с типами запуска. При совпадении имён используются ключи вида `real:llm` и `synthetic:llm`. В готовой серии 48 контроль бюджета входит в оценку качества, SLI показаны по исполнителям отдельно.

Команда и панель вызывают одну функцию `summarize_telemetry`.
Выберите исполнителя, например baseline. Кнопка «Скачать SLI всех исполнителей»
сохраняет сводку в JSON. Replay исключён. При неполном файле дождитесь окончания
прогона и нажмите «Перечитать экспорт». Сырые файлы с трассировками оставляйте локально.

Новые запуски `evaluation.run_kt4` по умолчанию создают `visible/otel.jsonl`
и `hidden/otel.jsonl` внутри папки эксперимента. Для одного набора явно
заданный `RESTOKA_OTEL_OUTPUT` используется как есть. Для двух наборов
добавляются суффиксы `-visible` и `-hidden` перед расширением. Для сводки
серии 48 исходные JSONL не требуются. Сводка и сырые трассировки не объединяются.

### Локальные отчёты сравнения

Для дополнительных локальных экспериментов панель ищет `harness_runs/<эксперимент>/<набор>/comparison.json`
и каталоги `repeat-N/<агент>/<run_id>/result.json` рядом с отчётом.
Используйте полные папки запусков из `evaluation.run_kt4`. Одна сводка
`summary.json` не содержит шагов, истории и времени отдельных событий.
После добавления нового эксперимента обновите страницу. При замене отдельных
result.json нажмите «Перечитать файлы». Для сравнения агентов используйте
совместный эксперимент с `--runner both`. CSV содержит только агрегаты.

В локальной серии 45 доля отказов и эскалаций считается по последнему решению на запуск,
ошибки инструментов делятся на число вызовов. P95 времени сценария
включает все события. Измерения TTFT относятся к отдельным вызовам LLM.
Стоимость API на успешную задачу включает расходы на неудачные попытки.
Разброс рассчитан по долям успеха отдельных повторов с выборочным
стандартным отклонением. Метрики интерфейса требуют отдельных измерений.

## Почтовая демонстрация MVP

[Почта поставщиков](mail.md) — настройка тестовых ящиков, проверка соединений,
предпросмотр, отправка из baseline, обработка ответа и сравнение предложений.
Для eval сохраняются локальные моки.
