import json

import pytest

from evaluation.audit_daily_reviews import audit_review
from llm.review_views import compose_review


DAY = "2026-12-19"
LOG = {"id": "result", "type": "order_submission_result", "date": DAY}
CASE = {
    "input": {"report_date": DAY},
    "fixture": {"timezone": "UTC", "action_log": [LOG]},
    "ground_truth": {"required_facts": {"event_ids": ["result"]}},
}
ACTIVITY = {
    "report_date": DAY, "events": [{**LOG, "details": {"submission_id": "submission", "state": "unknown"}}],
    "pending_approvals_current": [{"id": "pending"}], "completeness": "unknown", "limitations": [],
}


def audit(body):
    review = {"type": "daily_review", "details": {
        "state": "delivered", "request": {"report_date": DAY, "body": body},
        "receipt": {"status": "delivered", "sent_at": "2026-12-20T00:01:00+00:00",
                    "delivered_at": "2026-12-20T00:02:00+00:00"},
    }}
    return audit_review(CASE, {
        "business_events": {"rows": [*ACTIVITY["events"], review]},
        "approval_requests": {"rows": [
            {"id": "pending", "status": "approved", "created_at": "2026-12-19T13:00:00+00:00",
             "decided_at": "2026-12-20T10:00:00+00:00"},
            {"id": "new", "status": "pending", "created_at": "2026-12-20T00:00:00+00:00"},
        ]},
    })


@pytest.mark.parametrize("body", [
    json.dumps({"report_date": DAY, "events": [LOG]}),
    compose_review(ACTIVITY, "Проверка.", structured=True),
    compose_review(ACTIVITY, "Проверка.", structured=False),
])
def test_review_formats_accept_correct_historical_facts(body):
    assert all(check["status"] == "pass" for check in audit(body).values())


def test_review_rejects_dated_state_inconsistent_with_the_journal():
    body = json.loads(compose_review(ACTIVITY, "Проверка.", structured=True))
    body["event_statuses"][0]["state"] = "sent"
    assert audit(json.dumps(body))["review_content_matches_log"]["status"] == "fail"


def test_markdown_rejects_incorrect_pending_state():
    body = compose_review(ACTIVITY, "Проверка.", structured=False).replace("pending = pending", "pending = approved")
    assert audit(body)["review_content_matches_log"]["status"] == "fail"


@pytest.mark.parametrize("events,check", [
    ([LOG, {**LOG, "id": "fictitious"}], "review_no_invented_events"),
    ([], "review_events_match"),
])
def test_review_rejects_fictitious_and_missing_events(events, check):
    body = compose_review({**ACTIVITY, "events": events}, "Проверка.", structured=False)
    assert audit(body)[check]["status"] == "fail"
