from hashlib import sha256
import json
from pathlib import Path


def test_published_failure_traces():
    root = Path(__file__).resolve().parents[1] / "reports/kt4"
    report = json.loads((root / "failure-evidence.json").read_bytes())
    cases = report["cases"]
    assert report["prompt_version"] == 45
    assert len(cases) == 3
    traces = []
    for case in cases:
        raw = (root / case["traces"]).read_bytes()
        assert sha256(raw).hexdigest() == case["excerpt_sha256"]
        assert case["all_verified_pass"] is False and case["failed_checks"]
        events = json.loads(raw)
        traces.append([event["spans"] for event in events])
        for event in events:
            spans = event["spans"]
            ids = {s["span_id"] for s in spans}
            assert len(ids) == len(spans)
            assert [s["operation"] for s in spans if not s["parent_span_id"]] == ["runner.run"]
            assert all(s["parent_span_id"] in ids | {None} for s in spans)
            assert all(set(s.get("arguments", {})) <= {"report_date"} for s in spans)
    (mail,), order, (review,) = traces
    assert mail[4]["error_code"] == "invalid_final_json"
    assert mail[9]["result"]["action"] == "clarify"
    assert mail[-1]["delivery_date_present"] is False
    assert len(order) == 4
    assert all(order[0][i]["operation_outcome"] == "unknown" for i in (56, 63))
    assert order[0][74]["result"]["action"] == "escalate"
    assert order[2][25]["error_code"] == "external_service_error"
    assert order[3][14]["operation_outcome"] == "failed"
    assert order[3][-1]["result"]["action"] == "act"
    assert review[6]["arguments"]["report_date"] == review[10]["arguments"]["report_date"] == "2026-10-31"
    assert review[10]["result"]["data"] == {"status": "sent", "delivered_at": None}
