from datetime import date
import json

import pytest

from llm.review_views import compose_review
from tools.review_display import review_display

DAY = date(2026, 12, 19)
LIMITATION = "Only persisted errors and risks are included; rolled-back or unlogged failures are unknown."


@pytest.mark.parametrize("structured", [False, True])
def test_review_localizes_metadata_and_retains_technical_evidence(structured):
    activity = {"report_date": DAY.isoformat(), "events": [], "pending_approvals_current": [{"id": "test"}],
                "completeness": "unknown", "limitations": [LIMITATION]}
    body = compose_review(activity, "Проверка завершена.", structured=structured)

    view = review_display(body, DAY)

    assert view.analysis == "Проверка завершена."
    assert view.completeness == "Полнота отчёта не подтверждена"
    assert view.limitations == (
        "В отчёт вошли только сохранённые ошибки и риски. Сбои, которых нет в журнале, не учтены.",
    )
    assert view.statuses == (("test", "Ожидает согласования"),)
    assert view.technical["report_date"] == DAY.isoformat()
    assert view.technical["events"] == []
    if structured:
        assert view.technical == json.loads(body)


def test_user_markdown_and_unrelated_json_remain_in_report_body():
    text = "Анализ\n\n```json\n{\"note\": true}\n```"
    assert review_display(text, DAY).analysis == text
    assert review_display(text, DAY).technical is None


def test_review_picker_follows_latest_until_user_selects_archive():
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_string("""
        from datetime import date, datetime, timezone
        from types import SimpleNamespace
        import streamlit as st
        from web.services import Review
        from web.views import reviews

        newest = st.session_state["newest"]
        dates = [date(2026, 12, day) for day in range(newest, 17, -1)]
        saved = [Review(day, datetime.now(timezone.utc), f"Отчёт {day}") for day in dates]
        reviews.render(SimpleNamespace(list_reviews=lambda: saved))
    """)
    app.session_state["newest"] = 19
    app.run()
    assert app.selectbox[0].value == DAY

    app.session_state["newest"] = 20
    app.run()
    assert app.selectbox[0].value == date(2026, 12, 20)

    archive = date(2026, 12, 18)
    app.selectbox[0].select(archive).run()
    app.session_state["newest"] = 21
    app.run()
    assert not app.exception
    assert app.selectbox[0].value == archive
