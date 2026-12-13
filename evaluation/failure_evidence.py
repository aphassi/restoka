"""Export only diagnostic fields for the three cases discussed in §9.7."""
from hashlib import sha256
import json
from pathlib import Path

ROOT = Path("harness_runs/kt4_llm_hidden_final/hidden")
CASES = ("R-136", "MS-H-005", "R-077")


def build(root=ROOT):
    comparison = root / "comparison.json"
    report = json.loads(comparison.read_bytes())
    run, = [r for r in report["runs"] if r["runner"] == "llm" and r["repeat"] == 1]
    scores = {r["id"]: r for r in run["results"]}
    rows = {}
    for path in (root / "repeat-1/llm").glob("*/result.json"):
        record = json.loads(path.read_bytes())
        key = record["scenario_id"]
        if key not in CASES:
            continue
        if (key in rows or record["config"]["prompt_version"] != "restoka-llm-instructions-45"
                or record["eval_version"] != "sha256:" + report["dataset_sha256"]
                or scores[key]["all_verified_pass"] is not False):
            raise ValueError("Unexpected case, score or provenance")
        paths = sorted(path.parent.glob("trace*.json"))
        if len(paths) != (4 if key == CASES[1] else 1):
            raise ValueError("Incomplete event sequence")
        checks = [{k: c[k] for k in ("source", "op", "path", "status")} |
                  ({"actual": c["actual"]} if c["path"] == "action" else {})
                  for c in scores[key]["checks"] if c["status"] == "fail"]
        if not checks:
            raise ValueError("Missing failed checks")
        rows[key] = dict(case_in_section=CASES.index(key)+1, all_verified_pass=False,
                         result_sha256=sha256(path.read_bytes()).hexdigest(),
                         final_action=record["result"]["action"], failed_checks=checks,
                         events=[excerpt(t, record, i) for i, t in enumerate(paths, 1)])
    return dict(section="9.7", source="kt4_llm_hidden_final", prompt_version=45, repeat=1,
                dataset_sha256=report["dataset_sha256"],
                comparison_sha256=sha256(comparison.read_bytes()).hexdigest(),
                cases=[rows[key] for key in CASES])


def excerpt(path, record, number):
    raw = path.read_bytes()
    data = json.loads(raw)
    if any(data[k] != record[k] for k in ("run_id", "scenario_id")):
        raise ValueError("Trace does not belong to run")
    spans = []
    for span in data["spans"]:
        if span["trace_id"] != data["trace_id"]:
            raise ValueError("Inconsistent trace ID")
        item = {k: span[k] for k in (
            "operation", "span_id", "parent_span_id", "status", "error_code", "duration_seconds",
            "model", "prompt_version", "input_tokens", "output_tokens", "cost", "operation_outcome",
            "state_operation", "state_entity", "transaction_outcome", "record_count"
        ) if k in span}
        op = span["operation"]
        result = span.get("result") or {}
        if op == "event_received":
            item["result"] = {"scenario_time": result["scenario_time"]}
        elif op in ("decision", "runner.run"):
            item["result"] = {k: result[k] for k in ("action", "process_status") if k in result}
            if op == "runner.run" and record["scenario_id"] == CASES[0]:
                item["delivery_date_present"] = "delivery_date" in (result.get("facts") or {})
        elif op in ("get_daily_activity", "send_review"):
            item["arguments"] = {"report_date": span["arguments"]["report_date"]}
            if op == "send_review":
                item["result"] = {"data": {k: result["data"][k] for k in ("status", "delivered_at")}}
        spans.append(item)
    return dict(event_number=number, trace_id=data["trace_id"],
                trace_sha256=sha256(raw).hexdigest(), spans=spans)


if __name__ == "__main__":
    report = build()
    folder = Path("reports/kt4/failures")
    folder.mkdir(exist_ok=True)
    for case in report["cases"]:
        target = folder / f"case-{case['case_in_section']}.json"
        payload = (json.dumps(case.pop("events"), indent=2) + "\n").encode()
        target.write_bytes(payload)
        case.update(traces="failures/" + target.name, excerpt_sha256=sha256(payload).hexdigest())
    print(json.dumps(report, indent=2))
