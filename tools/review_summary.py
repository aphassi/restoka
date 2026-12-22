"""Facts and presentation shared by the daily review runners."""

from collections import Counter
from decimal import Decimal


def _external_key(event):
    family, _, _ = event["type"].rpartition("_")
    details = event.get("details") or {}
    identity = details.get("message_event_id") or details.get("submission_id")
    return (family, identity) if identity else None


def unresolved_start_ids(events):
    results = {_external_key(event) for event in events if event["type"].endswith("_result")}
    return {event["id"] for event in events if event["type"].endswith("_started")
            and (_external_key(event) is None or _external_key(event) not in results)}


def _amount(value):
    result = format(Decimal(str(value)), "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def _day(value):
    year, month, day = value.split("-")
    return f"{day}.{month}.{year}"


def render_manager_review(activity):
    plan = activity["inventory_plan"]
    stocks = plan["stocks"]
    shortages = plan["shortages"]
    lines = [f"Ежедневное ревью за {_day(activity['report_date'])}", "", "**Остатки и дефицит**"]
    if plan["status"] == "ok":
        lines.append(f"Потребность за {_day(plan['date_from'])}–{_day(plan['date_to'])}. "
                     f"Остатки по снимку на {_day(plan['stock_date'])}.")
        if shortages:
            for row in shortages:
                date_label = f", впервые не хватит {_day(row['first_shortage_date'])}" if row["first_shortage_date"] else ""
                lines.append(f"- {row['material']} — на складе {_amount(row['stock'])}, "
                             f"потребность {_amount(row['required'])}, "
                             f"подтверждённые поставки {_amount(row['incoming'])}, "
                             f"дефицит {_amount(row['deficit'])}{date_label}.")
        elif plan["materials_with_demand"]:
            lines.append("По запланированным услугам дефицита на этот период нет.")
        else:
            lines.append("В этом периоде нет потребности по активным записям.")
    elif stocks:
        reasons = {
            "mixed_stock_dates": "остатки сняты в разные дни",
            "stock_confirmation_required": "нужно подтвердить актуальность складского учёта",
            "stock_newer_than_forecast": "снимок остатков новее начала периода",
            "missing_planning_data": "для расчёта не хватает согласованных данных по записям, нормам или поставкам",
        }
        lines.append(f"Прогноз не рассчитан — {reasons[plan['status']]}.")
    else:
        lines.append("Снимок остатков недоступен. Дефицит оценить не удалось.")

    short_names = {row["material"] for row in shortages}
    remaining = [row for row in stocks if row["material"] not in short_names]
    if remaining:
        lines.extend(("", f"**{'Остальные остатки' if shortages else 'Остатки по данным склада'}**"))
        for row in remaining[:20]:
            stock_date = _day(row['as_of'])
            recorded = f", последнее изменение {stock_date}" if plan.get("managed_stock") else f" на {stock_date}"
            lines.append(f"- {row['material']} — {_amount(row['quantity'])}{recorded}.")
        if len(remaining) > 20:
            lines.append(f"Ещё {len(remaining) - 20} позиций доступны в чате по запросу остатков.")

    events = activity["events"]
    counts = Counter(event["type"] for event in events)
    finished_messages = _external_outcomes(events)
    lines.extend(("", "**Действия за день**",
                  f"- Подготовлено черновиков закупок — {counts['order_draft_prepared']}.",
                  f"- Сейчас ждут согласования — {len(activity['pending_approvals_current'])}."))
    for kind, label in (("supplier_message", "Письма поставщикам"),
                        ("order_submission", "Заказы поставщикам")):
        states = finished_messages.get(kind, {})
        sent = sum(state == "sent" for state in states.values())
        delivered = sum(state == "delivered" for state in states.values())
        if sent or delivered:
            lines.append(f"- {label} — отправлено {sent + delivered}, подтверждена доставка {delivered}.")
    replies = {}
    for event in events:
        if event["type"] != "supplier_email_received":
            continue
        details = event["details"]
        key = (details.get("supplier_id"), details.get("message_id") or event["id"])
        verified = details.get("sender_verified")
        if key not in replies or verified is True:
            replies[key] = verified
    if replies:
        preliminary = sum(verified is False for verified in replies.values())
        lines.append(f"- Входящие ответы поставщиков — {len(replies)}. С предварительными условиями — {preliminary}.")
    if counts["supplier_terms_verified"]:
        lines.append(f"- Сверено условий для согласуемых закупок — {counts['supplier_terms_verified']}.")
    risks, errors = len(activity["risks"]), len(activity["errors"])
    if risks or errors:
        lines.append(f"- Записи о рисках — {risks}, об ошибках и отклонениях — {errors}.")
    return "\n".join(lines)


def _external_outcomes(events):
    """Keep the last observed outcome per external operation."""
    groups = {}
    for event in events:
        if not event["type"].endswith("_result") or not (key := _external_key(event)):
            continue
        family, identity = key
        state = (event.get("details") or {}).get("state")
        if state:
            states = groups.setdefault(family, {})
            if states.get(identity) != "delivered":
                states[identity] = state
    return groups
