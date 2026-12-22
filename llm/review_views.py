"""Model-facing projections and the authoritative appendix for daily reviews."""

from collections import Counter
from datetime import UTC, datetime
import json
import re

from tools.review_summary import render_manager_review


REVIEW_PAGE_SIZE = 8


def _fields(row, keys):
    return {key: row[key] for key in keys if row.get(key) is not None}


def _object(value):
    return value if isinstance(value, dict) else {}


def _observation_time(event):
    stamp = _object(event.get("details")).get("occurred_at")
    if isinstance(stamp, str):
        try:
            time = datetime.fromisoformat(stamp)
            if time.utcoffset() is not None:
                return time.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return datetime.min.replace(tzinfo=UTC)


def _event_header(row):
    return {key: row[key] for key in ("id", "type", "date")}


def review_statuses(activity):
    """Keep dated observations and current pending approvals explicitly separate."""
    submissions = {}
    phases = {"order_submission": 0, "order_submission_started": 1, "order_submission_result": 2}
    for event in sorted(activity["events"], key=lambda row: (
        _observation_time(row), phases.get(row["type"], 0), row["id"],
    )):
        details = event.get("details") or {}
        if event["type"] not in ("order_submission", "order_submission_started", "order_submission_result"):
            continue
        identity = details.get("submission_id") or (event["id"] if event["type"] == "order_submission" else None)
        if identity and details.get("state"):
            submissions[identity] = details["state"]
    return [
        {"id": identity, "state": state, "scope": "report_day"}
        for identity, state in sorted(submissions.items()) if state in ("unknown", "sending")
    ] + [
        {"id": row["id"], "state": "pending", "scope": "current"}
        for row in activity["pending_approvals_current"]
    ]


def _event_view(row, categories):
    details = _object(row.get("details"))
    request = _object(details.get("request"))
    result = _object(details.get("result"))
    view = {**_event_header(row), "categories": categories}
    view.update(_fields(details, ("state", "order_id", "approval_id", "submission_id",
                                  "message_event_id", "occurred_at", "historical_state_unknown")))
    if row["type"] == "salon_data_changed":
        view.update(_fields(details, ("changes", "conflicts")))
    if row["type"] == "salon_data_analyzed":
        view.update(_fields(details, ("change_id", "state")))
    if row["type"] == "supplier_quote_extracted":
        view.update(_fields(details, ("supplier_id", "extraction_reason", "options", "option_ids")))
    if row["type"] == "supplier_email_received":
        view.update(_fields(details, ("supplier_id", "sender_verified")))
    if "state" not in view and row["type"].endswith("_started"):
        view["stage"] = "started"
    if order := _object(details.get("order")) or (result if row["type"] == "order_draft_prepared" else None):
        view["order"] = _fields(order, ("id", "supplier_id", "material", "quantity", "total_rub", "eta", "status"))
    if patch := _object(request.get("patch")):
        view["offer_changes"] = _fields(patch, ("quantity", "unit_price_rub", "delivery_fee_rub",
                                               "delivery_date", "confirmed", "confirmed_quantity", "clear_fields"))
        if patch.get("clear_fields"):
            view["offer_changes"]["clear_fields"] = patch["clear_fields"]
        if current := _object(result.get("data")):
            view["offer_terms_after_change"] = _fields(current, (
                "material", "supplier_id", "quantity", "unit_price_rub", "delivery_fee_rub", "delivery_date",
                "confirmed", "confirmed_quantity",
            ))
    if offer_id := details.get("offer_id") or request.get("offer_id"):
        view["offer_id"] = offer_id
    for field in ("error", "risk"):
        value = details.get(field)
        if isinstance(value, dict):
            view[field] = _fields(value, ("code", "operation_outcome", "reason"))
        elif isinstance(value, str) and len(value) <= 100:
            view[field] = value
    return view


def activity_view(activity, offset, event_id):
    """Aggregate across all evidence, then select a bounded, deduplicated detail page."""
    events = activity["events"]
    undated = activity["undated_events"]
    groups = {name: {row["id"] for row in activity[name]} for name in ("external_results", "errors", "risks")}
    prioritize = groups["errors"] | groups["risks"]
    statuses = review_statuses(activity)
    summary = _fields(activity, ("report_date", "timezone", "facts_digest", "complete", "completeness",
                                 "limitations", "current_state_only"))
    summary.update(
        event_count=len(events), undated_event_count=len(undated),
        unattributed_order_count=len(activity["unattributed_order_ids"]),
        event_counts=dict(Counter(row["type"] for row in events)),
        procurement={
            "drafts_prepared": sum(row["type"] == "order_draft_prepared" for row in events),
            "sent_submission_count": len({
                row["details"]["submission_id"] for row in events
                if row["type"] == "order_submission_result"
                and row["details"].get("state") == "sent" and row["details"].get("submission_id")
            }),
        },
        category_counts={name: len(members) for name, members in groups.items()},
        external_states=dict(Counter(
            (row.get("details") or {}).get("state") or "unrecorded" for row in activity["external_results"]
        )),
        approvals_current_by_status=dict(Counter(row["status"] for row in activity["approvals"])),
        approval_transitions_by_state=dict(Counter(row["state"] for row in activity["approval_transitions"])),
        pending_approvals_current_count=len(activity["pending_approvals_current"]),
        unresolved_submissions_count=sum(row["scope"] == "report_day" for row in statuses),
    )
    if plan := activity.get("inventory_plan"):
        shortages = plan["shortages"]
        summary["inventory_summary"] = {
            "status": plan["status"], "stock_items": len(plan["stocks"]),
            "shortage_items": len(shortages), "date_from": plan["date_from"], "date_to": plan["date_to"],
            **_fields(plan, ("stock_date",)),
            "shortages": [_fields(row, ("material", "stock", "required", "incoming", "deficit", "first_shortage_date"))
                          for row in shortages[:REVIEW_PAGE_SIZE]],
            "shortages_omitted": max(0, len(shortages) - REVIEW_PAGE_SIZE),
        }
    if event_id is not None:
        rows = [row for row in (*events, *undated) if row["id"] == event_id]
        page = {"event_id": event_id, "found": bool(rows), "partial": True, "next_offset": None}
    else:
        # Stable journal order within each priority band.
        ordered = sorted(events, key=lambda row: row["id"] not in prioritize)
        rows = ordered[offset:offset + REVIEW_PAGE_SIZE]
        end = offset + len(rows)
        page = {"offset": offset, "total_count": len(events),
                "partial": offset != 0 or end < len(events), "next_offset": end if end < len(events) else None}
    page["details_omitted"] = True  # Full journal records can contain nested messages and repeated evidence.
    views = [_event_view(row, [name for name, members in groups.items() if row["id"] in members]) for row in rows]
    return {**summary, "events": views}, page, summary


def compose_review(activity, analysis, *, structured):
    """Render a manager's report with its separate, auditable activity appendix."""
    analysis = "\n".join(line for line in analysis.strip().splitlines()
                         if not re.fullmatch(r"\s*(?:-\s+)?`?[^=\s`]+\s*=\s*[\w-]+`?\s*", line)).strip()
    if activity.get("inventory_plan") is not None:
        facts = render_manager_review(activity)
        analysis = f"{facts}\n\n**Выводы и рекомендации**\n\n{analysis}" if analysis else facts
    if not analysis.strip():
        return ""
    events = [_event_header(event) for event in activity["events"]]
    statuses = review_statuses(activity)
    event_statuses = [
        {"id": event["id"], "state": state}
        for event in activity["events"]
        if isinstance(state := (event.get("details") or {}).get("state"), str) and state
    ]
    footer = {"report_date": activity["report_date"], "events": events, "event_statuses": event_statuses}
    if structured:
        return json.dumps({**footer, "analysis": analysis, "review_statuses": statuses,
                           "completeness": activity["completeness"], "limitations": activity["limitations"]},
                          ensure_ascii=False)
    lines = [f'{item["id"]} = {item["state"]}' for item in statuses]
    warnings = "\n".join(f"- {item}" for item in activity["limitations"])
    return (f"{analysis}\n\nПолнота: {activity['completeness']}\n{warnings}\n\n"
            + "\n".join(lines)
            + f"\n\nЖурнал за {activity['report_date']}\n"
              "```json\n" + json.dumps(footer, ensure_ascii=False) + "\n```")
