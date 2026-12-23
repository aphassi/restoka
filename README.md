# Restoka

Restoka помогает управляющим салонов и других сервисных бизнесов заранее замечать нехватку расходников. Агент сверяет записи клиентов, нормы расхода и остатки, сравнивает предложения поставщиков и показывает, какие закупки нужно согласовать.

[Открыть демо Restoka](https://restoka.streamlit.app) · [Презентация](presentation/defense_plan.html) · [Архитектура и контракт](docs/design.md) · [Итоговый отчёт КТ4](reports/kt4/feedback_rerun_20261220.md)

## Демо

Откройте [Restoka в браузере](https://restoka.streamlit.app). В демо доступны чат, ревью, история действий и согласования на синтетических данных.

### Локальный запуск

Из корня репозитория выполните команды с установленным [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
uv sync --locked --extra dashboard
RESTOKA_WEB_DATA_MODE=demo uv run --locked --extra dashboard --no-sync \
  python -m streamlit run web/app.py --server.address localhost --server.port 8511
```

После запуска откройте [localhost:8511](http://localhost:8511). Для сквозного запуска с PostgreSQL и планировщиком используйте [инструкцию локального стенда](docs/live-setup.md).

## Где что лежит

| Папка | Содержимое |
|---|---|
| [docs/](docs/) | Финальный дизайн-док, инструкции запуска и записи об архитектурных решениях |
| [presentation/](presentation/) | Презентация для защиты |
| [web/](web/) · [runtime/](runtime/) | Интерфейс, обработка событий, почта и планировщик |
| [llm/](llm/) · [harness/](harness/) · [tools/](tools/) | Оркестратор LangGraph, шлюз и закупочные инструменты |
| [common/](common/) | Общие схемы, журналирование и замеры производительности |
| [database/](database/) · [data/](data/) | PostgreSQL, импорт и синтетические данные стенда |
| [evaluation/](evaluation/) · [baseline/](baseline/) · [replay/](replay/) | Наборы сценариев, оценивание, контрольный режим и воспроизведение запусков |
| [dashboard/](dashboard/) · [reports/](reports/) | Дашборд, результаты прогонов и материалы для проверки |

Для проверок и воспроизведения результатов используйте [инструкцию оценки](docs/setup.md). Для настройки внешних каналов откройте [почтовый режим](docs/mail.md) и [развёртывание](docs/deployment/streamlit.md).
