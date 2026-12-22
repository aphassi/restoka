from decimal import Decimal

import streamlit as st

from web.components import format_time, heading, status
from web.services import Approval, ApprovalError, RestokaService


STATUS_LABELS = {
    "pending": "Ожидает решения",
    "clarification_requested": "Запрошено уточнение",
    "approved": "Подтверждено управляющим",
    "rejected": "Отклонено управляющим",
    "unknown": "Статус не распознан",
}


def rubles(value: Decimal) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def decision_form(service: RestokaService, item: Approval) -> None:
    disabled = not service.can_decide_approvals
    with st.form(key=f"approval_form_{item.id}", border=False, enter_to_submit=False):
        verified = item.supplier_terms_verification_required and st.checkbox(
            "Я сверила количество, цену и доставку с поставщиком", disabled=disabled,
            key=f"verify_supplier_terms_{item.id}",
        )
        with st.container(horizontal=True, gap="small"):
            approve = st.form_submit_button("Подтвердить", type="primary", key=f"approve_{item.id}", disabled=disabled)
            reject = st.form_submit_button("Отклонить", key=f"reject_{item.id}", disabled=disabled)
    if not disabled and (approve or reject):
        if approve and item.supplier_terms_verification_required and not verified:
            st.warning("Перед подтверждением заявки отметьте, что вы сверили условия с поставщиком.")
            return
        action = "approved" if approve else "rejected"
        try:
            with st.spinner("Сохраняем решение и проверяем состояние закупки…"):
                if approve and verified:
                    service.apply_approval(item.id, action, supplier_terms_verified=True)
                else:
                    service.apply_approval(item.id, action)
        except ApprovalError as exc:
            st.error(str(exc))
        else:
            st.rerun()


def approval_card(service: RestokaService, item: Approval) -> None:
    quantity = "—" if item.quantity is None else str(item.quantity)
    if isinstance(item.quantity, Decimal):
        quantity = format(item.quantity.normalize(), "f")
    if item.unit:
        quantity += f" {item.unit}"
    if item.unit_price_rub is not None and item.lot_total_rub is None:
        price = rubles(item.unit_price_rub)
        quantity = f"{quantity} × {price}" if item.quantity is not None else f"— (цена за единицу {price})"
    total = item.total_rub if service.is_demo else item.stored_total_rub
    with st.container(border=True):
        st.markdown(f"#### {item.material or 'Заявка на согласование'}")
        st.caption(f"Создано {format_time(item.created_at)} (МСК)")
        status(STATUS_LABELS[item.status])
        if item.order_id or service.is_demo:
            st.markdown(f"**Предлагаемое действие:** согласовать закупку  \n**Поставщик:** {item.supplier or '—'}")
        if item.terms_from_current_order:
            st.caption("Текущие данные заказа. Условия на момент согласования не сохранены.")
        st.markdown(
            f"**Количество:** {quantity}  \n"
            f"**Общая стоимость:** {rubles(total) if total is not None else '—'}"
        )
        if item.fixed_lot:
            st.caption("Партия целиком")
        if item.lot_total_rub is not None:
            st.markdown(f"**Цена партии:** {rubles(item.lot_total_rub)}")
        if item.supplier_terms_verification_required:
            fee = rubles(item.delivery_fee_rub) if item.delivery_fee_rub is not None else "—"
            eta = item.delivery_date.strftime("%d.%m.%Y") if item.delivery_date else "—"
            st.markdown(f"**Доставка:** {fee} · {eta}")
        st.markdown(f"**Причина согласования:** {item.reason}")
        if item.explanation:
            st.markdown(f"**Обоснование агента:** {item.explanation}")

        if item.clarification:
            st.caption(f"Уточнение запрошено {format_time(item.clarification.requested_at)} (МСК)")
            st.text(item.clarification.text)
        if item.awaiting_decision:
            decision_form(service, item)
        elif item.decided_at is not None:
            st.caption(f"Решение принято {format_time(item.decided_at)} (МСК)")
            if item.purchase_status:
                st.markdown(f"**Закупка:** {item.purchase_status}")
            if item.comment:
                st.markdown("**Комментарий управляющего**")
                st.text(item.comment)


def render(service: RestokaService) -> None:
    heading("Закупки салона", "Согласования")
    if service.is_demo:
        st.caption("Демо-режим. Решения сохраняются в этой сессии. Поставщикам заявки не отправляются.")
    elif service.can_decide_approvals:
        st.caption("Внешние действия агента выполняются в тестовом канале.")
    else:
        st.caption("Чтобы принимать решения, включите режим агента.")
    approvals = service.list_approvals()
    waiting = [item for item in approvals if item.awaiting_decision]
    unknown = [item for item in approvals if item.status == "unknown"]
    history = sorted(
        (item for item in approvals if item.status in ("approved", "rejected")),
        key=lambda item: item.decided_at or item.created_at,
        reverse=True,
    )

    st.subheader("Ожидают решения")
    if not waiting:
        with st.container(border=True):
            if history and not unknown:
                st.markdown("✓ **Все заявки рассмотрены**")
            else:
                st.markdown("**Нет заявок на согласование**")
    for item in waiting:
        approval_card(service, item)

    st.subheader("История согласований")
    if not history:
        st.caption("Здесь появятся рассмотренные заявки.")
    for item in history:
        approval_card(service, item)

    if unknown:
        st.subheader("Заявки с неизвестным статусом")
        for item in unknown:
            approval_card(service, item)
