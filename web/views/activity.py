import streamlit as st

from web.components import format_date, heading, status
from web.services import RestokaService


def render(service: RestokaService) -> None:
    heading("Журнал салона", "История действий")
    events = service.list_activity()
    if not events:
        st.info("В журнале пока нет событий.")
        return

    previous_date = None
    for event in events:
        day = event.occurred_at.date()
        if day != previous_date:
            st.subheader(format_date(day))
            previous_date = day
        with st.container(key=f"restoka_activity_row_{event.id}", gap="small"):
            st.caption(f"{event.occurred_at:%H:%M} МСК" if event.has_time else "Время не указано")
            st.markdown(f"**{event.title}**")
            st.write(event.description)
            if event.status:
                status(event.status)
