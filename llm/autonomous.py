"""Use dated demand evidence to scope autonomous approvals and supplier inquiries."""

from decimal import Decimal
from hashlib import sha256
import json


_INQUIRY_REASONS = frozenset({
    "offer_not_confirmed", "unknown_unit_price_rub", "unknown_delivery_fee_rub", "unknown_delivery_date",
})
_APPROVAL_LABELS = {
    "new_supplier": "Новый поставщик",
    "auto_order_limit_exceeded": "Превышен лимит автоматической закупки",
    "mandatory_human_approval": "Закупка требует решения управляющей",
}


def operation_key(purpose, *scope):
    digest = sha256(json.dumps(scope, ensure_ascii=False).encode()).hexdigest()
    return f"autonomous-{purpose}:{digest}"


def first_shortages(successful_tools, today, stock_day):
    needs = {}
    seen = set()
    for name, result in reversed(successful_tools):
        if name != "calc_material_need" or result.get("date_from") != today or result.get("as_of") != stock_day:
            continue
        for material in result["materials"]:
            key = material["material"]
            if key in seen:
                continue
            seen.add(key)
            due = material["first_shortage_date"]
            quantity = next((Decimal(day["shortage"]) for day in material.get("timeline", ()) if day["date"] == due), 0)
            if quantity > 0:
                needs[key] = (due, quantity)
    return needs


def dated_comparisons(successful_tools, today, needs):
    comparisons = {}
    for name, result in reversed(successful_tools):
        if name != "compare_suppliers" or result["as_of"] != today or result["material"] in comparisons:
            continue
        if needs.get(result["material"]) == (result["required_by"], Decimal(result["quantity"])):
            comparisons[result["material"]] = result
    return comparisons


def approval_arguments(order_id, candidate):
    reasons = [_APPROVAL_LABELS[reason] for reason in candidate["approval_reasons"] if reason in _APPROVAL_LABELS]
    return {"order_id": order_id, "request_id": operation_key("approval", order_id),
            "reason": ". ".join(reasons) or "Требуется проверка условий закупки"}


def supplier_inquiries(comparison):
    if comparison["outcome"] != "incomplete" or comparison["recommended_offer_id"]:
        return
    quantity = Decimal(comparison["quantity"]).normalize()
    material, due = comparison["material"], comparison["required_by"]
    for candidate in comparison["offers"]:
        reasons = set(candidate["reasons"])
        offer = candidate["offer"]
        if (candidate["suitability"] != "incomplete" or not reasons or not reasons <= _INQUIRY_REASONS
                or candidate["missing_policy_fields"] or not offer["supplier_approved"]):
            continue
        supplier = offer["supplier_id"]
        yield {
            "supplier_id": supplier,
            "operation_id": operation_key("quote", supplier, material, due),
            "text": (f"Здравствуйте! Уточните, пожалуйста, наличие материала «{material}» "
                     f"в количестве {quantity:f}, цену, стоимость доставки и возможность "
                     f"поставки к {due}. Это запрос условий поставки."),
        }
