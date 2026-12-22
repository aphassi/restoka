import streamlit as st

from web.components import format_date, format_time, heading, status
from web.services import DELIVERY_LABELS, RestokaService
from tools.review_display import review_display


def _remember_selection(latest):
    selected = st.session_state.restoka_review_picker
    st.session_state.restoka_review_date = None if selected == latest else selected


def render(service: RestokaService) -> None:
    heading("Отчёты салона", "Ежедневное ревью")
    reviews = service.list_reviews()
    if not reviews:
        st.info("Ежедневных ревью пока нет.")
        return

    by_date = {review.report_date: review for review in reviews}
    latest = reviews[0].report_date
    dates = list(by_date)
    selected_date = st.session_state.get("restoka_review_date")
    desired = selected_date if selected_date in by_date else latest
    if st.session_state.get("restoka_review_picker") != desired:
        st.session_state.restoka_review_picker = desired
    selection = st.selectbox(
        "История ревью", dates,
        format_func=lambda value: format_date(value) + (" · последнее" if value == latest else ""),
        key="restoka_review_picker",
        on_change=_remember_selection,
        args=(latest,),
    )
    review = by_date[selection]
    display = review_display(review.text, review.report_date)
    with st.container(border=True):
        st.subheader(format_date(review.report_date))
        st.caption(f"Сформировано {format_time(review.prepared_at)} (МСК)")
        if review.delivery_status:
            label = DELIVERY_LABELS[review.delivery_status]
            status(f"{label} · тестовый канал" if review.simulated_delivery else label)
        if display.analysis:
            st.markdown(display.analysis)
        if display.completeness:
            st.caption(display.completeness)
        limitations = tuple(dict.fromkeys((*display.limitations, *review.limitations)))
        if limitations or display.statuses or display.technical is not None:
            with st.expander("Технические детали", expanded=False):
                if limitations:
                    st.caption("Ограничения отчёта")
                    for limitation in limitations:
                        st.text(limitation)
                if display.statuses:
                    st.caption("Статусы, требующие внимания")
                    for identity, label in display.statuses:
                        st.text(f"{label} · {identity}")
                if display.technical is not None:
                    st.json(display.technical)
