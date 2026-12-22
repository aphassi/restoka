"""Translate trusted journal outcomes into user-facing messages."""

from web.services import ChatNotice


UNRESOLVED = ChatNotice("warning", "Выполнение ещё не подтверждено. Проверьте историю диалога и активность агента.")

_REASONS = {
    "timeout": ("warning", "Истекло время ожидания. Подтверждённые результаты доступны в переписке."),
    "provider_unavailable": ("error", "Сервис модели сейчас недоступен."),
    "provider_error": ("error", "Модель не смогла обработать запрос."),
    "provider_payment_required": ("error", "Провайдер модели требует пополнить баланс."),
    "budget_exhausted": ("warning", "Исчерпан бюджет обработки запросов агента."),
    "provider_daily_token_quota": ("warning", "Исчерпана дневная квота токенов провайдера модели."),
    "context_limit": ("warning", "Данные запроса превысили допустимый объём контекста модели."),
    "execution_limit": ("warning", "Запрос достиг настроенного лимита обработки."),
    "limit_exceeded": ("warning", "Достигнут лимит обработки. Точная причина не сохранена."),
    "tool_error": ("error", "Инструмент агента завершился с ошибкой. Проверьте состояние операции в журнале активности."),
    "error": ("error", "Агент не смог завершить запрос."),
    "cancelled": ("warning", "Обработка запроса прервалась."),
}

_LEGACY_REASONS = {
    ("limit_exceeded", "Model context exceeds configured size limit"): "context_limit",
    ("limit_exceeded", "Harness step limit reached"): "execution_limit",
    ("limit_exceeded", "LLM round limit reached"): "execution_limit",
    ("error", "Model provider failure"): "provider_error",
}


def journal_notices(details: dict) -> tuple[ChatNotice, ...]:
    if details.get("state") == "running":
        return (UNRESOLVED,)
    execution = details.get("execution") or {}
    result = execution.get("result") or {}
    metadata = result.get("metadata") or {}
    facts = result.get("facts") or {}
    technical = result.get("technical_status")
    notices = []
    reason = metadata.get("technical_reason")
    if not isinstance(reason, str) or reason not in _REASONS:
        key = (technical, result.get("text"))
        reason = _LEGACY_REASONS.get(key, technical) if all(isinstance(item, str) for item in key) else technical
    if isinstance(reason, str) and reason in _REASONS:
        notices.append(ChatNotice(*_REASONS[reason]))
    if execution.get("operation_outcome") == "unknown":
        notices.append(ChatNotice("warning", "Исход бизнес-операции неизвестен. Сначала сверьте её статус в журнале активности."))
    if result.get("process_status") == "waiting" and (facts.get("approval_id") or
                                                       facts.get("reason") == "approval_required_by_policy"):
        text = "Ожидается решение управляющего."
        if facts.get("approval_id"):
            text += " Заявка доступна в разделе «Согласования»."
        notices.append(ChatNotice("info", text))
    return tuple(notices)


def confirmed_effect(tool: str | None, result: dict, *, simulated: bool) -> ChatNotice | None:
    """Keep the saved effect visible when a later failure prevented a final answer."""
    data = result.get("data")
    if result.get("ok") is not True or not isinstance(data, dict):
        return None
    status = data.get("status")
    if tool == "dispatch_order" and status == "submitted" and data.get("id"):
        text = "Отправка заказа подтверждена."
    elif tool in ("send_review", "send_supplier_message") and status in ("sent", "delivered") and data.get("reference"):
        text = "Доставка сообщения подтверждена." if status == "delivered" else "Отправка сообщения подтверждена."
    elif tool == "request_approval" and status == "pending" and data.get("id"):
        return ChatNotice("info", "Заявка на согласование сохранена. Ожидается решение управляющего.")
    elif tool == "prepare_draft" and status == "draft" and data.get("id"):
        return ChatNotice("info", "Черновик закупки сохранён.")
    else:
        return None
    if simulated or str(data.get("reference") or "").startswith(("mock-message:", "mock-order:")):
        text += " Тестовый канал."
    return ChatNotice("info", text)
