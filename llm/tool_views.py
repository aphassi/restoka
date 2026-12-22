"""Model-facing pages over complete, already validated tool results."""

from collections import Counter
from copy import deepcopy
import json

from .tokens import count_json_tokens
from .review_views import activity_view, review_statuses


_READS = frozenset({
    "get_inventory", "get_appointments", "get_consumption_rules",
    "get_supplier_offers", "get_pending_orders",
})
PAGED_TOOLS = _READS | {"calc_material_need", "compare_suppliers", "get_daily_activity"}
REVIEW_TOOLS = frozenset({"get_daily_activity", "send_review"})
PAGE_SIZE = 12


def enable_pages(specifications, *, review_only=False):
    for spec in specifications:
        tool = spec["function"]
        if tool["name"] in PAGED_TOOLS and (tool["name"] == "get_daily_activity") == review_only:
            tool["parameters"] = deepcopy(tool["parameters"])
            tool["parameters"].setdefault("properties", {})["offset"] = {
                "type": "integer", "minimum": 0,
                "description": "Presentation offset. Repeat the same filters and use next_offset to continue.",
            }
            if tool["name"] == "calc_material_need":
                tool["parameters"]["properties"]["evidence"] = {
                    "type": "boolean",
                    "description": "Set true with an exact material to page through its calculation evidence.",
                }
            if tool["name"] == "get_appointments":
                tool["parameters"]["properties"]["count_only"] = {
                    "type": "boolean",
                    "description": "Return counts for all matching bookings grouped by status, without individual rows.",
                }
            if tool["name"] == "get_daily_activity":
                tool["parameters"]["properties"]["event_id"] = {
                    "type": "string",
                    "description": "Retrieve selected details of a single event from the report's evidence.",
                }


def presentation_args(name, args):
    if name not in PAGED_TOOLS or not isinstance(args, dict):
        return args, {}
    offset = args.get("offset", 0)
    evidence = args.get("evidence", False) if name == "calc_material_need" else False
    counts = args.get("count_only", False) if name == "get_appointments" else False
    event_id = args.get("event_id") if name == "get_daily_activity" else None
    if (type(offset) is not int or offset < 0 or type(evidence) is not bool or type(counts) is not bool
            or counts and offset
            or event_id is not None and (not isinstance(event_id, str) or not event_id.strip() or offset)
            or evidence and (not isinstance(args.get("material"), str) or not args["material"].strip())):
        return args, {}  # The strict gateway rejects the unremoved presentation argument.
    accepted = {"offset"}
    if name == "calc_material_need":
        accepted.add("evidence")
    elif name == "get_appointments":
        accepted.add("count_only")
    elif name == "get_daily_activity":
        accepted.add("event_id")
    return {key: value for key, value in args.items() if key not in accepted}, {
        "offset": offset, "evidence": evidence, "count_only": counts, "event_id": event_id,
    }


def _page(rows, offset, size=PAGE_SIZE):
    end = offset + size
    return rows[offset:end], {
        "offset": offset, "total_count": len(rows),
        "partial": offset != 0 or end < len(rows),
        "next_offset": end if end < len(rows) else None,
    }


def verified_counts(name, data):
    """Aggregates that can be asserted from a complete result, independent of the page."""
    if name in _READS and isinstance(data, list):
        counts = {"total_count": len(data)}
        if name == "get_appointments":
            counts["appointment_count"] = sum(row["count"] for row in data)
        return counts
    if name == "compare_suppliers" and isinstance(data, dict) and isinstance(data.get("offers"), list):
        return {"offers_compared": len(data["offers"])}
    if name == "get_daily_activity" and isinstance(data, dict) and "pending_approvals_current" in data:
        return {
            "event_count": len(data["events"]), "undated_event_count": len(data["undated_events"]),
            "pending_approvals_current_count": len(data["pending_approvals_current"]),
            "unresolved_submissions_count": sum(row["scope"] == "report_day" for row in review_statuses(data)),
        }
    if name == "calc_material_need" and isinstance(data, dict) and "excluded_appointment_ids" in data:
        return {
            "material_count": len(data["materials"]),
            "deficit_count": sum(row["first_shortage_date"] is not None for row in data["materials"]),
            "orders_to_review_count": len(data["orders_to_review"]),
            "excluded_appointment_count": len(data["excluded_appointment_ids"]),
        }
    return {}


def _read_view(name, data, offset, count_only):
    size = 8 if name == "get_inventory" else PAGE_SIZE
    if len(data) <= size and not offset and name != "get_appointments":
        return None
    rows, page = _page(data, offset, size)
    if name == "get_appointments":
        page.update(verified_counts(name, data))
        # Individual rows can represent several bookings.
        counts = Counter()
        for row in data:
            counts[row.get("status") or "unknown"] += row["count"]
        page["appointment_count_by_status"] = dict(counts)
        if count_only:
            summary = verified_counts(name, data)
            return {**summary, "appointment_count_by_status": dict(counts)}, {
                "count_only": True, "details_omitted": True, "partial": False,
            }, summary
        if len(data) != 1 or offset:
            rows = [{key: row.get(key) for key in ("id", "date", "service", "count", "starts_at", "status")}
                    for row in rows]
    return rows, page, {"total_count": page["total_count"],
                        **({"appointment_count": page["appointment_count"]} if name == "get_appointments" else {})}


def _need_view(data, offset, evidence, *, dated_need=False):
    materials = data["materials"]
    reviews = data["orders_to_review"]
    if not evidence and not offset and len(materials) <= PAGE_SIZE and len(reviews) <= PAGE_SIZE and (
        sum(len(row.get("consumption", ())) + len(row.get("timeline", ())) for row in materials) <= 24
        and len(data["excluded_appointment_ids"]) <= PAGE_SIZE
    ):
        return None
    deficits = [row for row in materials if row["first_shortage_date"] is not None]
    ordered = sorted(materials, key=lambda row: (row["first_shortage_date"] or "9999-12-31", row["material"]))
    rows, material_page = _page(ordered, offset)
    review_rows, review_page = _page(reviews, offset)
    summary = {key: data[key] for key in ("date_from", "date_to", "as_of", "requires_order_review")}
    summary.update(verified_counts("calc_material_need", data),
                   earliest_shortage_date=min((row["first_shortage_date"] for row in deficits), default=None))
    if evidence and materials:
        material = materials[0]
        fields = ("consumption", "timeline", "incoming_orders", "orders_to_review")
        pages = {}
        detail = {key: value for key, value in material.items() if key not in fields}
        for field in fields:
            detail[field], pages[field] = _page(material[field], offset, 6)
        next_offsets = [p["next_offset"] for p in pages.values() if p["next_offset"] is not None]
        return {**summary, "materials": [detail]}, {
            "offset": offset, "partial": any(p["partial"] for p in pages.values()),
            "next_offset": min(next_offsets, default=None), "evidence_pages": pages,
        }, summary
    view = {**summary, "materials": [{
        **{key: row[key] for key in (
            "material", "required_quantity", "prior_required_quantity", "inventory", "incoming_quantity",
            "deficit", "first_shortage_date",
        )},
        **({"first_shortage_deficit": next((day["shortage"] for day in row.get("timeline", ())
                                            if day["date"] == row["first_shortage_date"]), None)}
           if dated_need else {}),
    } for row in rows], "orders_to_review": review_rows}
    next_offsets = [p["next_offset"] for p in (material_page, review_page) if p["next_offset"] is not None]
    return view, {"offset": offset, "partial": True, "next_offset": min(next_offsets, default=None),
                  "details_omitted": True}, summary


def _comparison_view(data, offset):
    offers = data["offers"]
    if len(offers) <= 5 and not offset:
        return None
    rows, page = _page(offers, offset, 5)
    summary = {key: data[key] for key in (
        "material", "quantity", "as_of", "required_by", "outcome", "recommended_offer_id",
    )}
    summary.update(verified_counts("compare_suppliers", data), suitability_counts=dict(Counter(row["suitability"] for row in offers)),
                   exclusion_reason_counts=dict(Counter(reason for row in offers for reason in row["reasons"])),
                   missing_policy_fields=sorted({field for row in offers for field in row["missing_policy_fields"]}))
    recommended = next((row for row in offers if row["offer"]["id"] == data["recommended_offer_id"]), None)
    if recommended:
        summary["recommendation"] = {
            "supplier_id": recommended["offer"]["supplier_id"],
            "delivery_date": recommended["offer"]["delivery_date"],
            **{key: recommended[key] for key in ("confirmed_available", "total_rub", "approval_required",
                                                 "approval_reasons", "automatic_ordering_check")},
        }
    return {**summary, "offers": rows}, page, summary


def present(name, payload, offset=0, *, evidence=False, count_only=False, event_id=None, dated_need=False):
    if not payload["ok"]:
        return payload, None
    data = payload.get("data")
    if name == "send_review" and isinstance(data, dict) and "body" in data:
        receipt = {key: value for key, value in data.items() if key != "body"}
        # A delivery receipt is never eligible for page eviction.
        return {**payload, "data": {**receipt, "body_omitted": True}}, None
    if name not in PAGED_TOOLS:
        return payload, None
    if name in _READS and isinstance(data, list):
        projection = _read_view(name, data, offset, count_only)
    elif name == "calc_material_need" and isinstance(data, dict) and "excluded_appointment_ids" in data:
        projection = _need_view(data, offset, evidence, dated_need=dated_need)
    elif name == "get_daily_activity" and isinstance(data, dict) and "pending_approvals_current" in data:
        projection = activity_view(data, offset, event_id)
    elif name == "compare_suppliers" and isinstance(data, dict) and all(
        "missing_policy_fields" in offer for offer in data.get("offers", ())
    ):
        projection = _comparison_view(data, offset)
    else:
        projection = None
    if projection is None:
        summary = verified_counts(name, data)
        if not summary:
            return payload, None
        if isinstance(data, dict):
            payload = {**payload, "data": {**data, **summary}}
        if name == "compare_suppliers":
            summary = {**summary, **{key: data.get(key) for key in
                                    ("material", "quantity", "required_by", "outcome", "recommended_offer_id")}}
        if name == "calc_material_need":
            summary = {**summary, **{key: data[key] for key in (
                "date_from", "date_to", "as_of", "requires_order_review",
            )}}
        return payload, {"ok": True, "data": summary, "page": {
            "offset": offset, "partial": True, "details_evicted": True,
        }}
    view, page, summary = projection
    return {**payload, "data": view, "page": page}, {
        "ok": True, "data": summary, "page": {**page, "partial": True, "details_evicted": True},
    }


def project_history(messages, *, include_review=False):
    """Rebuild the model view of saved tool results without changing stored history."""
    calls = {}
    for message in messages:
        if message["role"] == "user":
            calls.clear()
        for call in message.get("tool_calls") or ():
            calls[call["id"]] = call["function"]
        if message["role"] != "tool" or (function := calls.get(message["tool_call_id"])) is None:
            continue
        if function["name"] not in PAGED_TOOLS | REVIEW_TOOLS:
            continue
        if function["name"] in REVIEW_TOOLS and not include_review:
            continue
        try:
            args = json.loads(function["arguments"])
            payload = json.loads(message["content"])
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict) or "ok" not in payload:
            continue
        _, options = presentation_args(function["name"], args)
        view, _ = present(function["name"], payload, **options)
        message["content"] = json.dumps(view, ensure_ascii=False, allow_nan=False)


def retire_pages(messages, history_end, summaries, tools, response_format, budget, count_tokens):
    """Keep reading pages optional under pressure. Never retire writes, errors or receipts."""
    current = messages[history_end + 1:]
    request = {"messages": messages[:3] + messages[history_end:], "tools": tools}
    if response_format is not None:
        request["response_format"] = response_format

    def too_large():
        return (count_json_tokens([m for m in current if m["role"] == "tool"], count_tokens) > budget.tool_results
                or count_json_tokens(request, count_tokens) + budget.input_reserve > budget.total)

    preview_messages = [message for message in current if id(message) in summaries]
    for message in preview_messages[:-1]:
        if not too_large():
            break
        message["content"] = summaries.pop(id(message))
