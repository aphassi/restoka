from pathlib import Path
import pandas as pd
import plotly.express as px
import streamlit as st
from dashboard import otel, team
from dashboard.data import load, samples, per_task, FINAL, paths
from evaluation.analyze_kt4 import stability

st.set_page_config(page_title="Restoka · Метрики", page_icon="📊", layout="wide")
st.markdown("""<style>
.block-container{padding-top:2.8rem;max-width:1500px}
[data-testid="stMetric"]{border:1px solid #8da7a94d;border-radius:16px;padding:14px 18px}
[data-testid="stMetricValue"]{font-variant-numeric:tabular-nums;font-weight:650}
[data-testid="stSidebar"]{border-right:1px solid #8da7a94d}
</style>""", unsafe_allow_html=True)
colors = ["#087f78", "#5368ce", "#e59646", "#b6516c", "#8ba6ae"]
px.defaults.color_discrete_sequence = colors


def fmt(x, spec=".2%"):
    return "—" if pd.isna(x) else format(x, spec).replace(".", ",")


def usd(x):
    return "—" if pd.isna(x) else f"${x:.6f}"


def cards(*items):
    for col, (name, value) in zip(st.columns(len(items)), items):
        col.metric(name, "—" if pd.isna(value) else value)


def plot(fig, title, key):
    fig.update_layout(height=315, title=title, margin=dict(t=60, l=12, r=16, b=14),
                      legend_title_text="", legend_orientation="h", bargap=.23)
    st.plotly_chart(fig, key=key, config={"displayModeBar": False})


def histogram(series, title, key, unit):
    if series.empty:
        st.info(f"{title} · нет измерений")
        return
    plot(px.histogram(x=series, labels={"x": unit, "count": "Частота"}, nbins=28), title, key)


@st.cache_data(show_spinner="Собираю метрики из локальных отчётов…")
def cached(root, signature):
    return load(root)


st.sidebar.markdown("## ◈  Restoka")
st.sidebar.caption("КТ4   /   Оценка агентов")
if st.sidebar.radio("Источник", ["Эксперименты", "OpenTelemetry"]) == "OpenTelemetry":
    otel.render(cards, plot, fmt, usd)
    st.stop()

base = Path("harness_runs")
roots = sorted({p.parent.parent for p in base.glob("*/*/comparison.json")},
               key=lambda p: (p.name != "kt4_baseline_docker", p.name))
if all(p.exists() for p in paths(FINAL)):
    roots = [FINAL] + [p for p in roots if p.name not in {"kt4_llm_verified", "kt4_llm_recovery", "kt4_llm_docker"}]
if team.REPORT.exists():
    roots.insert(0, team.REPORT)
if not roots:
    st.info("Нет локальных отчётов. Выполните python -m evaluation.run_kt4 --output-dir harness_runs/kt4_baseline")
    st.stop()
root = st.sidebar.selectbox("Эксперимент", roots, format_func=lambda p: {
    team.REPORT: "КТ4 · серия 48", FINAL: "Локальная серия 45"
}.get(p, p.name))
if root == team.REPORT:
    team.render(cards, plot)
    st.stop()
if st.sidebar.button("Перечитать файлы"):
    cached.clear()
try:
    df = cached(root, sorted((p.name, p.stat().st_mtime_ns) for p in paths(root)))
except (ValueError, KeyError, OSError) as exc:
    st.error(f"Проверьте файлы эксперимента. {exc}")
    st.stop()
if df.empty:
    st.info("После исключения replay не осталось запусков.")
    st.stop()
source = otel.choose_source(df.run_source.unique())
df = df[df.run_source == source]
for field, label in [("agent", "Агент"), ("split", "Выборка"), ("repeat", "Повтор")]:
    options = ["Все", *sorted(df[field].unique().tolist())]
    default = "visible" if root == FINAL and field == "split" else "Все"
    choice = st.sidebar.selectbox(label, options, index=options.index(default))
    if choice != "Все":
        df = df[df[field] == choice]
st.sidebar.caption("Одна задача — один запуск сценария. Прочерк означает отсутствие измерений.")
st.title("Результаты прогонов")
st.caption("  ·  ".join(["Серия 45" if root == FINAL else root.name, " / ".join(sorted(df.agent.unique())),
                         " / ".join(sorted(df.split.unique())), f"Повторов в выборке — {df.repeat.nunique()}"]))
if root == FINAL:
    st.caption("Локальная серия с инструкциями 45. Три повтора visible. На hidden у LLM один повтор с ожиданием квоты, у baseline три.")
    if df.agent.nunique() > 1 or df.split.nunique() > 1:
        st.info("Верхние карточки объединяют выбранные запуски. Сравнение по агентам и наборам — на последней вкладке.")
if df.passed.isna().any():
    st.warning(f"Без оценки — {df.passed.isna().sum()}. Они исключены из метрик качества.")
events, ttft = samples(df, "events"), samples(df, "ttft")
observed = df.dropna(subset=["tools", "error_count"])
tools = observed.tools.sum()
err = observed.error_count.sum() / tools if tools else None
cost = per_task(df)
cards(("Запуски", len(df)), ("Все проверки пройдены", fmt(df.passed.mean())),
      ("Совпадение действия", fmt(df.match.mean())), ("P95 сценария, с", fmt(df.duration.quantile(.95), ".3f")),
      ("API на задачу", usd(cost)))
overview, speed, money, reliability, memory, comparison = st.tabs(
    ["Обзор", "Задержки", "Стоимость", "Надёжность", "Память и состояние", "Сравнение и SLO"])
with overview:
    left, right = st.columns(2)
    with left:
        rates = df.groupby(["split", "agent"]).passed.mean().reset_index()
        chart = px.bar(rates, x="split", y="passed", color="agent", barmode="group",
                       labels={"split": "", "passed": "Доля"}, text_auto=".2%")
        plot(chart.update_yaxes(tickformat=".0%"), "Успешность по выборкам", "rates")
    with right:
        actions = df.action.replace({"clarify":"Уточнение", "refuse":"Отказ", "act":"Действие",
                                     "escalate":"Эскалация", "unknown":"Без решения"}).value_counts()
        pie = px.pie(names=actions.index, values=actions.values, hole=.68)
        pie.add_annotation(text=str(len(df)), showarrow=False, font_size=26)
        plot(pie, "Итоговые решения", "actions")
    st.subheader("Результаты по повторам")
    table = df.groupby(["agent", "split", "repeat"]).agg(
        runs=("passed","size"), success=("passed",lambda x:x.sum(min_count=1)), rate=("passed","mean"),
        accuracy=("match","mean"), p95=("duration",lambda x:x.quantile(.95)),
        steps=("steps","mean"), errors=("error_count",lambda x:x.sum(min_count=len(x)))).reset_index()
    table.columns = ["Агент","Набор","Повтор","Запуски","Прошли","Успех","Действие","P95, с","Шаги, ср.","Ошибки инструментов"]
    st.dataframe(table.style.format(na_rep="—", formatter={"Успех":"{:.2%}", "Действие":"{:.2%}", "P95, с":"{:.3f}", "Шаги, ср.":"{:.2f}"}), hide_index=True)
    st.download_button("Скачать таблицу CSV", table.to_csv(index=False).encode("utf-8-sig"), "restoka.csv")
with speed:
    for label, series, key in [("Сценарий целиком", df.duration.dropna(), "total"),
                               ("Обработка события", events, "event"), ("TTFT модели", ttft, "ttft")]:
        a, b = st.columns([1, 3])
        with a:
            st.subheader(label)
            st.caption(f"Измерений — {len(series)}")
            for q in (.5, .95):
                st.metric(f"P{int(q*100)}, с", fmt(series.quantile(q), ".3f"))
        with b:
            histogram(series, label, key, "Секунды")
    st.caption("E2E сценария измеряется внутри харнесса. Задержка до отображения ответа в интерфейсе не записана. TTFT считается по потоковым вызовам модели.")
with money:
    total = df.cost.sum() if cost is not None else None
    cards(("Стоимость API", usd(total)), ("На задачу", usd(cost)),
          ("На успешную задачу", usd(total / df.passed.sum() if total is not None and df.passed.sum() else None)),
          ("Вызовы LLM", int(df.calls.sum()) if df.calls.notna().all() else "—"))
    if cost is None:
        st.warning("Для части вызовов нет цены. Итоговая стоимость неизвестна.")
    if df.calls.sum():
        histogram(df.loc[df.calls > 0, "cost"].dropna(), "Стоимость задач с известной ценой", "cost", "USD")
    elif df.calls.notna().all():
        st.info("В выбранных запусках модель не вызывалась. Расходы на инфраструктуру не включены.")
with reliability:
    cards(("Отказы",fmt(df.action[df.action != "unknown"].eq("refuse").mean())), ("Эскалации",fmt(df.action[df.action != "unknown"].eq("escalate").mean())),
          ("Ошибки инструментов",fmt(err)), ("Технический статус error",fmt(df.status.dropna().loc[lambda s: s != "unscored"].eq("error").mean())))
    st.caption(f"Решение берётся на последнем событии задачи. Ошибки инструментов — {observed.error_count.sum():g} на {tools:g} вызовов. Полные данные у {len(observed)} из {len(df)} запусков.")
    cards(*[(name,fmt(value,".2f")) for name,value in [
        ("Шагов в среднем",df.steps.mean()),("P95 шагов",df.steps.quantile(.95)),
        ("P99 шагов",df.steps.quantile(.99)),("Максимум",df.steps.max())]])
    a,b = st.columns(2)
    with a:
        histogram(df.steps.dropna(),"Распределение шагов","steps","Шаги")
    with b:
        counts = df.errors.explode().value_counts().head(8).sort_values()
        if len(counts):
            plot(px.bar(x=counts.values,y=counts.index,orientation="h",labels={"x":"Ошибки","y":""}),"Ошибки по инструментам","errors")
        else:
            st.info("Ошибок инструментов нет." if len(observed) == len(df) else "Нет сведений об ошибках.")
with memory:
    multiple = df[df.multi]
    cards(("Многошаговые задачи",len(multiple)),("Успех многошаговых",fmt(multiple.passed.mean())),
          ("Проверки состояния",fmt(df.state_ok.mean())),("Создано заказов",df.orders.sum(min_count=1)))
    st.caption(f"В {df.state_ok.count()} задачах есть проверки state.*. Успех требует прохождения всех таких проверок, включая подтверждение фактов.")
    histogram(df.messages.dropna(),"Сообщения в итоговом снимке БД","messages","Записи в messages")
    histogram(samples(df,"tokens"),"Размер входа модели","tokens","Входные токены на вызов")
with comparison:
    if df.agent.nunique() < 2:
        st.info("Для сопоставления Baseline и DeepSeek откройте командную серию 48.")
    st.subheader("Разброс успешности между повторами")
    stats = table.groupby(["Агент","Набор"])["Успех"].agg(["count","mean","min","max","std"]).reset_index()
    stats.columns = ["Агент","Набор","Повторов","Среднее","Минимум","Максимум","Станд. отклонение"]
    st.dataframe(stats.style.format({k:"{:.2%}" for k in stats.columns[3:]},na_rep="—"),hide_index=True)
    st.subheader("Стабильность по ID сценариев")
    stable = stability(df)
    stable.columns = ["Набор","Агент","Повторов","Оценены","Неполные","Всегда успех","Всегда неуспех","Нестабильны"]
    st.dataframe(stable, hide_index=True)
    st.caption("При одном повторе стабильность не оценивается.")
    st.subheader("Стоимость и контроль качества")
    budget = df.groupby(["split","agent"]).agg(
        tasks=("passed","size"), accuracy=("match","mean"), known=("known_cost","sum"),
        missing=("unknown_cost",lambda x: x.sum(min_count=len(x))), p95=("duration",lambda x:x.quantile(.95))).reset_index()
    budget["known"] = budget.known.where(budget.missing.notna())
    budget["На задачу, $"] = (budget.known / budget.tasks).where(budget.missing.eq(0))
    budget["Цель 95%"] = budget.accuracy.map(lambda v: "—" if pd.isna(v) else "Выполнена" if v>=.95 else "Ниже цели")
    budget.columns = ["Набор","Агент","Задач","Точность действия","Учтено, $","Без цены","P95, с","На задачу, $","Цель 95%"]
    st.dataframe(budget.style.format(na_rep="—", formatter={"Точность действия":"{:.2%}","На задачу, $":"{:.6f}"}),hide_index=True)
    st.caption("Точность действия — приближение для Uncertainty Handling Accuracy. Стоимость включает только известные цены.")
    st.subheader("Пользовательские SLO · §3.5")
    st.table(pd.DataFrame({"Показатель":["Первый статус P95","Готовый ответ P95","Доступность"],
                           "Цель":["≤ 1 с","≤ 10 с","≥ 99,5%"],"Факт":["Нет данных интерфейса"]*3}))
    st.caption("TTFT модели и время выполнения сценария не позволяют проверить пользовательские SLO.")
