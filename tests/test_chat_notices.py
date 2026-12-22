import pytest

from web.chat_notices import journal_notices


@pytest.mark.parametrize("technical,metadata,text,expected", [
    ("limit_exceeded", {}, "Model context exceeds configured size limit", "объём контекста"),
    ("limit_exceeded", {"technical_reason": "execution_limit"}, "", "лимита обработки"),
    ("limit_exceeded", {}, "private", "Точная причина не сохранена"),
    ("error", {"technical_reason": "budget_exhausted"}, "", "бюджет обработки"),
    ("error", {"technical_reason": "tool_error"}, "", "Инструмент агента"),
    ("error", {}, "private", "Агент не смог завершить запрос"),
])
def test_journal_displays_only_confirmed_technical_reason(technical, metadata, text, expected):
    notices = journal_notices({"state": "finished", "execution": {"result": {
        "technical_status": technical, "metadata": metadata, "text": text,
    }}})
    assert len(notices) == 1
    assert expected in notices[0].text
    assert "private" not in notices[0].text


@pytest.mark.parametrize("reason", [
    "monthly_budget_exceeded", "missing_stock", "no_suitable_offer", "missing_fields",
])
def test_business_wait_is_not_reported_as_a_technical_error(reason):
    assert not journal_notices({"state": "finished", "execution": {"result": {
        "technical_status": "completed", "process_status": "waiting", "facts": {"reason": reason},
    }}})
