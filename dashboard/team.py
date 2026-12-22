"""Team report contains per-repeat aggregates, not raw observations."""
from pathlib import Path
import json

import pandas as pd
import plotly.express as px
import streamlit as st

REPORT = Path("reports/kt4/full_deepseek_48.json")


def load_team(path=REPORT):
    report = json.loads(path.read_bytes())
    if report.get("measurement") != "real_deepseek_full_comparison":
        raise ValueError("Ожидается отчёт реального API и baseline")
    version = report["frozen_configuration"]["runner_settings"]["llm"]["prompt_version"]
    if version != "restoka-llm-instructions-48" or report["series_status"] != "completed":
        raise ValueError("Ожидается завершённая серия 48")
    rows = []
    for r in report["results"]:
        if r["status"] != "completed" or r["evaluated"] != r["selected"] or r["errors"]:
            raise ValueError("Есть незавершённые оценки")
        if (r["runner"] not in ("llm", "baseline")
                or set(r["executors"]) - {r["runner"], "controlled_budget"}
                or r["telemetry"].get("source_by_runner", {}).get(r["runner"]) not in
                (None, {"llm": "real", "baseline": "baseline"}[r["runner"]])):
            raise ValueError("Неожиданный источник телеметрии")
        t = r["telemetry"]["by_runner"][r["runner"]]
        cost = float(r["known_cost_usd"]) if r.get("known_cost_usd") is not None else float("nan")
        complete = cost if r.get("calls_without_cost") == 0 else float("nan")
        steps = t.get("steps") or {}
        context = t.get("context_tokens") or {}
        row = {"Набор": {"visible":"visible","held-out":"hidden"}[r["split"]],
               "Агент": {"baseline":"Baseline","llm":"DeepSeek"}[r["runner"]],
               "Повтор": r["repeat"], "Задачи": r["evaluated"], "Прошли": r["passed"],
               "Успех": r["passed"]/r["evaluated"], "События": t.get("events"),
               "Учтено, $": cost, "На задачу, $": complete/r["evaluated"],
               "На успех, $": complete/r["passed"] if r["passed"] else None,
               "Без цены": r.get("calls_without_cost"), "Отказы": t.get("refusal_rate"),
               "Эскалации": t.get("escalation_rate"), "Вызовы": t.get("tool_calls"),
               "Ошибки": t.get("tool_errors"), "Доля ошибок": t.get("tool_error_rate"),
               "Шаги, среднее": steps.get("mean"), "Шаги P95": steps.get("p95"),
               "Лимит контекста": t.get("context_limit_events"),
               "Вытеснения": t.get("context_calls_with_eviction"),
               "Финалы": t.get("raw_finals_checked"), "Валидные": t.get("raw_finals_schema_valid"),
               "Контракт без подтверждения": r["contract_unverified_among_passed"]}
        for name, key in [("E2E","end_to_end_seconds"), ("TTFT","model_ttft_seconds")]:
            for q in ("p50","p95"):
                row[f"{name} {q.upper()}, с"] = (t.get(key) or {}).get(q)
        for name, key in [("История","history_tokens"), ("Состояние","business_state_tokens"),
                          ("Инструменты","tool_result_tokens")]:
            row[name+" P95"] = (context.get(key) or {}).get("p95")
        rows.append(row)
    df = pd.DataFrame(rows)
    expected = {(s,a,n) for s in ("visible","hidden") for a in ("Baseline","DeepSeek") for n in (1,2)}
    if len(df) != len(expected) or set(map(tuple, df.iloc[:,:3].values)) != expected:
        raise ValueError("Неполная серия повторов")
    return df


def render(cards, plot):
    df = load_team()
    for label in ("Агент", "Набор", "Повтор"):
        value = st.sidebar.selectbox(label, ["Все", *df[label].unique().tolist()], key="team_"+label)
        if value != "Все":
            df = df[df[label] == value]
    st.sidebar.caption("Источник · full_deepseek_48.json")
    st.sidebar.download_button("Скачать CSV", df.to_csv(index=False).encode("utf-8-sig"), "restoka-48.csv")
    st.title("Сравнение агентов")
    st.caption("КТ4   /   Инструкции 48   ·   13 декабря 2026   ·   Данные командного отчёта")
    st.caption("Качество включает контроль бюджета. SLI исполнителей рассчитаны отдельно от controlled_budget.")
    summary = df.groupby(["Набор","Агент"],sort=False)[["Задачи","Прошли"]].sum().reset_index()
    summary["Успех"] = summary["Прошли"]/summary["Задачи"]
    cards(*[(f"{s} · {a}", f"{rate:.2%}".replace(".",",")) for s,a,_,_,rate in summary.values])
    tabs = st.tabs(["Обзор","Задержки","Стоимость","Надёжность","Память и состояние","Сравнение и SLO"])

    def table(*fields):
        data = df[["Набор","Агент","Повтор",*fields]]
        formats = {f: ("{:.2%}" if f in ("Успех","Отказы","Эскалации","Доля ошибок")
                       else "{:.6f}" if "$" in f else "{:.3f}") for f in fields
                   if pd.api.types.is_float_dtype(data[f])}
        st.dataframe(data.style.format(formats,na_rep="—",decimal=","), hide_index=True)

    def bars(data, field, title, percent=False):
        fig = px.bar(data, x="Набор", y=field, color="Агент", barmode="group",
                     text_auto=".2%" if percent else True, labels={"Набор":"","Агент":""},
                     color_discrete_map={"Baseline":"#087f78","DeepSeek":"#5368ce"})
        if percent:
            fig.update_yaxes(tickformat=".0%",range=[0,1.08])
        plot(fig, title, field)

    with tabs[0]:
        left,right = st.columns(2)
        with left:
            bars(summary,"Успех","Доля успешных запусков", True)
        with right:
            bars(summary,"Прошли","Пройдено сценариев с учётом повторов")
        table("Задачи","Прошли","Успех","События","Учтено, $")
        st.caption("В visible один сценарий каждого повтора проверяет бюджет без модели. Телеметрия событий исключает этот контроль.")
    with tabs[1]:
        table("События","E2E P50, с","E2E P95, с","TTFT P50, с","TTFT P95, с")
        st.caption("E2E измеряется внутри runner.run, TTFT — по вызовам модели. Квантили показаны отдельно для каждого повтора.")
    with tabs[2]:
        total = df["Учтено, $"].sum(min_count=len(df))
        st.metric("Учтено за принятые запуски", "—" if pd.isna(total) else f"${total:.4f}")
        table("Учтено, $","На задачу, $","На успех, $","Без цены")
        st.caption("Стоимость API без инфраструктуры и отброшенных попыток.")
    with tabs[3]:
        calls = df["Вызовы"].sum(min_count=len(df))
        errors = df["Ошибки"].sum(min_count=len(df))
        cards(("События",df["События"].sum(min_count=len(df))), ("Вызовы инструментов",calls),
              ("Ошибки",errors), ("Доля ошибок",f"{errors/calls:.2%}".replace(".",",") if pd.notna(calls) and calls and pd.notna(errors) else "—"))
        table("Отказы","Эскалации","Вызовы","Ошибки","Доля ошибок","Шаги, среднее","Шаги P95")
        st.caption("Доли отказов и эскалаций рассчитаны по событиям. Ошибки делятся на число вызовов инструментов.")
    with tabs[4]:
        table("История P95","Состояние P95","Инструменты P95","Лимит контекста","Вытеснения")
        st.caption("P95 объёма контекста в токенах. Последние столбцы показывают события достижения лимита и вызовы с вытеснением истории.")
    with tabs[5]:
        stats = df.groupby(["Набор","Агент"])["Успех"].agg(["mean","std","min","max"])
        stats.columns = ["Среднее","Ст. отклонение","Минимум","Максимум"]
        st.dataframe(stats.style.format("{:.2%}", na_rep="—"))
        valid = df.dropna(subset=["Финалы","Валидные"])
        checked = valid["Финалы"].sum()
        if checked:
            st.metric("Валидность финальных ответов · цель ≥99,5%", f"{valid['Валидные'].sum()/checked:.2%}")
        table("Финалы","Валидные","Контракт без подтверждения")
        st.caption("Статус контракта указан среди зачтённых запусков. Для SLO интерфейса нужны отдельные измерения.")
