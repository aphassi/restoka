"""Summarize measured runner events from the OpenTelemetry JSONL export."""

import argparse
from collections import Counter, defaultdict
import json
from math import fsum
from pathlib import Path
from evaluation.run_source import classify
from harness.trace import error_category
from statistics import mean, median, quantiles


def _distribution(values):
    values = [value for value in values if type(value) in (int, float)]
    return {"samples": len(values), "mean": mean(values) if values else None,
            "p50": median(values) if values else None,
            "p95": quantiles(values, n=20, method="inclusive")[-1] if len(values) > 1 else next(iter(values), None)}


def _payload(attributes, name):
    return json.loads(attributes.get(f"restoka.{name}") or "{}") or {}


def tool_outcome(attributes):
    if attributes.get("restoka.tool.kind") == "blocked":
        return "blocked"
    if attributes.get("restoka.status") != "error":
        return "ok"
    if outcome := attributes.get("restoka.tool.outcome"):
        return outcome
    code = attributes.get("restoka.error_code")
    # Older exports did not distinguish a gateway limit from a policy denial.
    if not code or (code == "business_rule_violation" and attributes.get("restoka.tool.executed") is not True):
        return "unclassified_error"
    category = attributes.get("restoka.error_category") or error_category(code, "tool")
    return "business_refusal" if category in ("policy_block", "data") else "technical_error"


def _runner_summary(traces):
    counts = defaultdict(int)
    provider_errors = Counter()
    latency, ttft, steps, known_event_costs, windows, reported_costs = [], [], [], [], [], []
    input_token_deltas, raw_input_token_deltas = [], []
    event_count = len(traces)
    for root, spans in traces:
        output = _payload(root, "output")
        latency.append(root.get("restoka.duration_seconds"))
        steps.append(output.get("steps"))
        counts["decisions"] += output.get("action") is not None
        counts["statuses"] += root.get("restoka.status") is not None
        for action in ("refuse", "escalate"):
            counts[action] += output.get("action") == action
        counts["technical_error"] += root.get("restoka.status") not in (None, "completed")
        event_costs = []
        for name, attributes in spans:
            span_kind = attributes.get("restoka.span.kind")
            if span_kind == "llm":
                ttft.append(attributes.get("restoka.ttft_seconds"))
                event_costs.append(attributes.get("restoka.cost_usd"))
                observed = _payload(attributes, "output")
                if type(valid := observed.get("raw_final_schema_valid")) is bool:
                    counts["raw_finals"] += 1
                    counts["valid_finals"] += valid
                counts["injected_final_faults"] += observed.get("injected_final_fault") is True
                if (error_code := attributes.get("restoka.error_code") or "").startswith("provider_"):
                    provider_errors[error_code] += 1
                window = _payload(attributes, "input").get("context_window")
                if window:
                    windows.append(window)
                    estimate = window.get("estimated_input_tokens")
                    measured = attributes.get("gen_ai.usage.input_tokens")
                    if type(estimate) is int and type(measured) is int:
                        input_token_deltas.append(measured - estimate)
                        raw = window.get("raw_estimated_input_tokens")
                        raw_input_token_deltas.append(measured - (raw if type(raw) is int else estimate))
            elif span_kind == "tool":
                outcome = tool_outcome(attributes)
                counts[f"tool_{outcome}"] += 1
                counts["tool"] += outcome != "blocked"
            elif name == "context.limit":
                counts["context_limit"] += 1
        if None not in event_costs:
            known_event_costs.append(fsum(event_costs))
        reported_costs.extend(cost for cost in event_costs if cost is not None)

    return {
        "events": event_count,
        "end_to_end_seconds": _distribution(latency), "model_ttft_seconds": _distribution(ttft),
        "steps": _distribution(steps),
        "refusals": counts["refuse"], "escalations": counts["escalate"],
        "refusal_rate": counts["refuse"] / counts["decisions"] if counts["decisions"] else None,
        "escalation_rate": counts["escalate"] / counts["decisions"] if counts["decisions"] else None,
        "provider_errors": dict(provider_errors),
        "raw_finals_checked": counts["raw_finals"], "raw_finals_schema_valid": counts["valid_finals"],
        "raw_final_schema_validity_rate": counts["valid_finals"] / counts["raw_finals"] if counts["raw_finals"] else None,
        "injected_final_faults": counts["injected_final_faults"],
        "technical_error_rate": counts["technical_error"] / counts["statuses"] if counts["statuses"] else None,
        "tool_calls": counts["tool"], "tool_errors": counts["tool_technical_error"],
        "tool_error_rate": counts["tool_technical_error"] / counts["tool"] if counts["tool"] else None,
        "tool_business_refusals": counts["tool_business_refusal"],
        "tool_limit_refusals": counts["tool_limit"],
        "tool_unclassified_errors": counts["tool_unclassified_error"],
        "tool_blocked_before_gateway": counts["tool_blocked"],
        "reported_cost_usd": fsum(reported_costs) if reported_costs or not ttft else None,
        "cost_usd_per_event": _distribution(known_event_costs),
        "events_with_unknown_cost": event_count - len(known_event_costs),
        "context_limit_events": counts["context_limit"],
        "context_calls_with_eviction": sum((window.get("history_turns_evicted") or 0) > 0 for window in windows),
        "input_tokens_above_estimate": sum(delta > 0 for delta in input_token_deltas),
        "input_tokens_above_raw_estimate": sum(delta > 0 for delta in raw_input_token_deltas),
        "input_token_estimate_delta": _distribution(input_token_deltas),
        "raw_input_token_estimate_delta": _distribution(raw_input_token_deltas),
        "context_tokens": {field: _distribution([window.get(field) for window in windows])
                           for field in ("estimated_input_tokens", "history_tokens", "business_state_tokens", "tool_result_tokens")},
    }


def summarize_telemetry(spans, *, include_replay=False):
    """Summarize ordinary runs, excluding replay traces by default.

    Replay is identified once from the root span and then removed by trace id,
    so none of its child spans can contribute to SLI or cost metrics.  Passing
    ``include_replay=True`` keeps the same aggregator available for a separate
    replay-only analysis.
    """
    spans = list(spans)
    def source_of(attrs, children=()):
        if attrs.get("restoka.replay.is_replay") is True:
            return "replay"
        data = _payload(attrs, "input")
        models = [a.get(k) for _, a in children for k in ("gen_ai.request.model", "restoka.model_version")]
        return classify(data.get("runner"), data.get("source"), models)

    replay_trace_ids = {
        span["context"]["trace_id"]
        for span in spans
        if (span.get("attributes") or {}).get("restoka.span.kind") == "run"
        and source_of(span["attributes"]) == "replay"
    }
    if not include_replay:
        spans = [span for span in spans if span["context"]["trace_id"] not in replay_trace_ids]

    traces, roots, runners = defaultdict(list), {}, defaultdict(list)
    for span in spans:
        attributes = span.get("attributes") or {}
        if "restoka.span.kind" not in attributes:
            continue
        trace_id = span["context"]["trace_id"]
        if attributes["restoka.span.kind"] == "run":
            if trace_id in roots or span.get("parent_id") is not None:
                raise ValueError(f"Expected a single root runner span for trace {trace_id}")
            roots[trace_id] = attributes
        else:
            traces[trace_id].append((span["name"], attributes))
    for trace_id, root in roots.items():
        runner = _payload(root, "input").get("runner", "unknown")
        source = "combined" if include_replay else source_of(root, traces[trace_id])
        runners[runner, source].append((root, traces[trace_id]))
    counts = Counter(name for name, _ in runners)
    summaries, sources = {}, {}
    for (name, source), group in runners.items():
        key = name if counts[name] == 1 else f"{source}:{name}"
        if key in summaries:
            raise ValueError("Ambiguous runner identifiers")
        summaries[key] = _runner_summary(group)
        sources[key] = source
    return {"by_runner": summaries, "source_by_runner": sources,
            "excluded_replay_traces": 0 if include_replay else len(replay_trace_ids),
            "traces_without_root": len(traces.keys() - roots.keys())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path, help="Локальный OpenTelemetry JSONL")
    args = parser.parse_args()
    with args.trace.open(encoding="utf-8") as source:
        print(json.dumps(summarize_telemetry(json.loads(line) for line in source if line.strip()), indent=2))


if __name__ == "__main__":
    main()
