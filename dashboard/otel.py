"""Display the same Restoka OpenTelemetry JSONL aggregates as the CLI."""
import json
import re
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st

from evaluation.telemetry_summary import summarize_telemetry


def exports():
    files = []
    for root in (Path("harness_runs"), Path("harness_runs_llm")):
        if not root.is_dir():
            continue
        files.extend(root.glob("otel*.jsonl"))
        for experiment in root.iterdir():
            # Legacy single-run directories contain only harness JSON files.
            if re.fullmatch(r"[a-f0-9]{32}", experiment.name) or not experiment.is_dir():
                continue
            for folder in (experiment, experiment / "visible", experiment / "hidden"):
                files.extend(folder.glob("otel*.jsonl"))
    return sorted((p for p in files if p.is_file()), key=lambda p: p.stat().st_mtime_ns, reverse=True)


def summarize_file(source):
    def spans():
        for number, line in enumerate(source, 1):
            if line.strip():
                try:
                    span = json.loads(line)
                    if not isinstance(span, dict) or not span["context"]["trace_id"]:
                        raise ValueError
                except (ValueError, KeyError, TypeError) as error:
                    raise ValueError(f"Invalid span at line {number}") from error
                yield span
    return summarize_telemetry(spans())


def choose_source(available):
    labels = {"real": "Реальный API", "baseline": "Baseline",
              "synthetic": "Синтетические / mock", "unknown": "Не определён"}
    source = st.sidebar.selectbox("Тип запуска", [k for k in labels if k in available],
                                  format_func=labels.get)
    if source == "unknown":
        st.warning("Нет подтверждения источника. Эти данные исключены из показателей реального API.")
    return source


def render(cards, plot, fmt, usd):
    st.title("OpenTelemetry")
    st.caption("Локальный экспорт JSONL · evaluation.telemetry_summary · replay исключён")
    upload = st.sidebar.file_uploader("Загрузить экспорт Restoka", type=["jsonl"])
    try:
        if upload is not None:
            upload.seek(0)
            report = summarize_file(upload)
            name = upload.name
        else:
            files = exports()
            if not files:
                st.info("Загрузите otel.jsonl или запустите evaluation.run_kt4. Инструкции — в docs/setup.md.")
                return
            path = st.sidebar.selectbox("Экспорт", files, format_func=str)
            st.sidebar.button("Перечитать экспорт")
            with path.open("rb") as source:
                report = summarize_file(source)
            name = str(path)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        st.error("Проверьте формат JSONL и завершение записи. Нужен экспорт спанов Restoka без дубликатов.")
        return
    st.caption(name)
    if report["traces_without_root"]:
        st.warning(f"Трассы без корневого события не учтены — {report['traces_without_root']}.")
    st.caption(f"Исключено replay-трасс — {report['excluded_replay_traces']}")
    runners = report["by_runner"]
    if not runners:
        st.info("Нет завершённых runner.run для расчёта SLI. Проверьте, не содержит ли файл только replay.")
        return
    sources = report["source_by_runner"]
    selected = choose_source(sources.values())
    runners = {k: v for k, v in runners.items() if sources[k] == selected}
    runner = st.sidebar.selectbox("Исполнитель", sorted(runners, key=lambda x: (x=="controlled_budget",x)))
    st.sidebar.download_button("Скачать SLI всех исполнителей", json.dumps(report, indent=2),
                               "sli.json", "application/json")
    t = runners[runner]
    st.subheader(f"Исполнитель · {runner}")
    latency, ttft = t["end_to_end_seconds"], t["model_ttft_seconds"]
    cards(("События", t["events"]), ("E2E P50, с", fmt(latency["p50"], ".3f")),
          ("E2E P95, с", fmt(latency["p95"], ".3f")), ("TTFT P50, с", fmt(ttft["p50"], ".3f")),
          ("TTFT P95, с", fmt(ttft["p95"], ".3f")))
    st.caption(f"E2E внутри runner.run · {latency['samples']} измерений. TTFT по вызовам модели · {ttft['samples']} измерений.")
    reliability, cost, memory, objectives = st.tabs(["Надёжность", "Стоимость", "Контекст", "SLI и SLO"])
    with reliability:
        cards(("Ошибки инструментов",fmt(t["tool_error_rate"])), ("Отказы",fmt(t["refusal_rate"])),
              ("Эскалации",fmt(t["escalation_rate"])), ("Технические ошибки",fmt(t["technical_error_rate"])))
        left, right = st.columns(2)
        with left:
            counts = {"Успешные": t["tool_calls"]-t["tool_errors"], "Ошибки":t["tool_errors"],
                      "До шлюза":t["tool_blocked_before_gateway"]}
            fig = px.bar(x=list(counts),y=list(counts.values()),text_auto=True,
                         labels={"x":"","y":"Количество"})
            plot(fig,"Вызовы инструментов","otel-tools")
        with right:
            steps = t["steps"]
            st.markdown("#### Шаги на событие")
            st.table(pd.DataFrame({"Среднее":[steps["mean"]],"P50":[steps["p50"]],"P95":[steps["p95"]]}))
            st.write(f"Отказов — {t['refusals']}, эскалаций — {t['escalations']}.")
            st.caption("В долю ошибок инструментов входят только вызовы, принятые шлюзом.")
        if t["provider_errors"]:
            st.write("Ошибки провайдера",t["provider_errors"])
    with cost:
        c = t["cost_usd_per_event"]
        cards(("Учтено, USD",usd(t["reported_cost_usd"])), ("Среднее на событие",usd(c["mean"])),
              ("P95 на событие",usd(c["p95"])), ("Без полной цены",t["events_with_unknown_cost"]))
        st.caption("В среднем и P95 учитываются только события с полной стоимостью. Итог включает все известные цены вызовов.")
    with memory:
        cards(("События с лимитом контекста",t["context_limit_events"]),
              ("Вызовы с вытеснением истории",t["context_calls_with_eviction"]),
              ("Ввод выше оценки",t["input_tokens_above_estimate"]))
        labels = {"estimated_input_tokens":"Весь вход", "history_tokens":"История",
                  "business_state_tokens":"Бизнес-состояние", "tool_result_tokens":"Ответы инструментов"}
        st.dataframe(pd.DataFrame([{"Токены":labels[k],**v} for k,v in t["context_tokens"].items()])
                     .rename(columns={"samples":"Замеры","mean":"Среднее"}),hide_index=True)
    with objectives:
        rate = t["raw_final_schema_validity_rate"]
        st.metric("Валидность сырых финалов · цель ≥99,5%",fmt(rate))
        st.caption(f"Проверено {t['raw_finals_checked']}, валидных {t['raw_finals_schema_valid']}, тестовых подмен {t['injected_final_faults']}.")
        st.table(pd.DataFrame({"Пользовательский SLO":["Первый статус P95","Готовый ответ P95","Доступность"],
                               "Цель":["≤ 1 с","≤ 10 с","≥ 99,5%"], "Факт":["Нет данных интерфейса"]*3}))
        st.info("Для проверки нужны все попытки отправки из интерфейса, время первого видимого статуса, показа ответа и исход каждой попытки. TTFT измеряет работу модели, E2E здесь ограничена обработчиком.")
