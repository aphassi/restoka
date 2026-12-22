"""Optional Langfuse export reuses Restoka's OTel spans without exposing evidence."""

import json
from argparse import ArgumentParser
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from threading import Event
from time import perf_counter
from uuid import uuid4

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult, SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from harness import telemetry
from harness.contracts import RunConfig
from harness.evidence import state_metrics
from harness.gateway import MockServices, ToolGateway
from harness.trace import TraceCollector
from tools.contracts import ToolError, ToolErrorCode, ToolResult
from common import structured_logging


@pytest.fixture(autouse=True)
def reset_telemetry(monkeypatch):
    telemetry._configured_runtime.cache_clear()
    for name in (
        "RESTOKA_OTEL_OUTPUT", "RESTOKA_LANGFUSE_ENABLED", "RESTOKA_TELEMETRY_HASH_KEY",
        "RESTOKA_SYNTHETIC_TRACE_FREE_TEXT", "RESTOKA_LOG_OUTPUT",
        "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    yield
    runtime = telemetry._configured_runtime.cache_info().currsize and telemetry._configured_runtime()
    if runtime:
        runtime.provider.shutdown()
    telemetry._configured_runtime.cache_clear()
    monkeypatch.delenv("RESTOKA_LOG_OUTPUT", raising=False)
    structured_logging._configure_file_handler()


def _langfuse_client(monkeypatch, exporter):
    # Langfuse intentionally caches one resource manager per public key.
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test-" + uuid4().hex)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    provider = TracerProvider(shutdown_on_exit=False)
    client = telemetry._create_langfuse_client(provider, span_exporter=exporter)
    return provider, client


def test_langfuse_sdk_exports_existing_hierarchy_with_allowlisted_attributes(monkeypatch):
    exporter = InMemorySpanExporter()
    provider, client = _langfuse_client(monkeypatch, exporter)
    monkeypatch.setenv("RESTOKA_TELEMETRY_HASH_KEY", "test-only-hmac-key")
    monkeypatch.setattr("harness.trace.restoka_tracer",
                        lambda: provider.get_tracer("restoka.harness"))

    trace = TraceCollector(run_id="random-run", organization_id="private-org",
                           user_id="private-user", conversation_id="private-dialog")
    with trace.span("runner.run", kind="run", telemetry_input={
            "event_type": "user_message", "private": "raw message"}):
        with trace.span("get_inventory", kind="tool", telemetry_input={
                "kind": "read", "argument_fields": ["material"],
                "state_changes": {"orders_created": 2, "private_rows": "secret"}}) as child:
            child.update(status="error", error_code="missing_data", telemetry_output={
                "ok": False, "data_fields": ["quantity"], "message": "SDK secret"})
        trace.record_llm(model="test-model", model_version="2026-01", prompt_version="prompt-v2",
                         input_tokens=12, output_tokens=4, cached_input_tokens=7, cost=Decimal("0.0007"),
                         duration_seconds=0.25, observation={
                             "input": {"prompt_sha256": "a" * 64, "messages": 3,
                                       "context_window": {"estimated_input_tokens": 9, "history_turns_evicted": 1,
                                                          "private": "unexported-context-secret"}},
                             "output": {"finish_reason": "stop", "has_text": True}})

    assert provider.force_flush(timeout_millis=1_000)
    spans = exporter.get_finished_spans()
    assert [span.name for span in spans] == ["get_inventory", "llm.call", "runner.run"]
    root = next(span for span in spans if span.parent is None)
    child = next(span for span in spans if span.parent is not None)
    assert child.context.trace_id == root.context.trace_id
    assert child.parent.span_id == root.context.span_id
    assert set(root.attributes) <= telemetry.CENTRAL_ATTRIBUTE_ALLOWLIST
    assert set(child.attributes) <= telemetry.CENTRAL_ATTRIBUTE_ALLOWLIST
    assert root.attributes["restoka.organization_id_hash"] != "private-org"
    assert root.attributes["restoka.conversation_id_hash"] == child.attributes["restoka.conversation_id_hash"]
    assert json.loads(root.attributes["restoka.input"]) == {"event_type": "user_message"}
    assert json.loads(child.attributes["restoka.input"])["state_changes"] == {"orders_created": 2}
    model = next(span for span in spans if span.name == "llm.call")
    assert model.attributes["gen_ai.request.model"] == "test-model"
    assert model.attributes["restoka.prompt_version"] == "prompt-v2"
    assert model.attributes["gen_ai.usage.input_tokens"] == 12
    assert model.attributes["gen_ai.usage.cache_read.input_tokens"] == 7
    assert model.attributes["restoka.cost_usd"] == 0.0007
    assert model.attributes["gen_ai.usage.cost"] == 0.0007
    assert model.attributes["langfuse.observation.type"] == "generation"
    assert json.loads(model.attributes["restoka.output"]) == {"finish_reason": "stop", "has_text": True}
    assert json.loads(model.attributes["restoka.input"])["context_window"] == {
        "estimated_input_tokens": 9, "history_turns_evicted": 1}
    payload = "\n".join(span.to_json() for span in spans)
    assert all(secret not in payload for secret in (
        "private-org", "private-user", "private-dialog", "raw message", "SDK secret", "unexported-context-secret"))
    client.shutdown()
    provider.shutdown()


def test_tracecollector_exception_span_keeps_hierarchy_without_sensitive_exception(monkeypatch):
    exporter = InMemorySpanExporter()
    provider, client = _langfuse_client(monkeypatch, exporter)
    monkeypatch.setenv("RESTOKA_TELEMETRY_HASH_KEY", "test-only-hmac-key")
    monkeypatch.setattr("harness.trace.restoka_tracer",
                        lambda: provider.get_tracer("restoka.harness"))

    trace = TraceCollector(run_id="synthetic-run")
    with trace.span("runner.run", kind="run"):
        with pytest.raises(RuntimeError, match="private exception text"):
            with trace.span("state.read", kind="state"):
                raise RuntimeError("private exception text")

    assert provider.force_flush(timeout_millis=1_000)
    spans = exporter.get_finished_spans()
    assert [span.name for span in spans] == ["state.read", "runner.run"]
    root = next(span for span in spans if span.parent is None)
    failed = next(span for span in spans if span.name == "state.read")
    assert failed.parent.span_id == root.context.span_id
    assert failed.status.status_code is StatusCode.ERROR
    assert failed.status.description is None
    assert failed.events == ()
    assert failed.attributes["restoka.error_code"] == "unhandled_exception"
    assert failed.attributes["restoka.error_category"] == "exception"
    assert failed.attributes["restoka.duration_seconds"] >= 0
    assert "private exception text" not in "\n".join(span.to_json() for span in spans)
    client.shutdown()
    provider.shutdown()


def test_tool_state_hierarchy_native_io_and_correlated_json_logs(tmp_path, monkeypatch):
    exporter = InMemorySpanExporter()
    provider, client = _langfuse_client(monkeypatch, exporter)
    monkeypatch.setenv("RESTOKA_TELEMETRY_HASH_KEY", "test-only-hmac-key")
    log_path = tmp_path / "structured.jsonl"
    monkeypatch.setenv("RESTOKA_LOG_OUTPUT", str(log_path))
    monkeypatch.setattr("harness.trace.restoka_tracer",
                        lambda: provider.get_tracer("restoka.harness"))
    runtime = SimpleNamespace(organization_id="synthetic-org", now=datetime.now(UTC),
                              tool_responses={})
    trace = TraceCollector(run_id="synthetic-tool-run")
    gateway = ToolGateway(None, runtime, MockServices(), trace,
        RunConfig(eval_version="synthetic", runner_name="mock", output_dir=tmp_path))
    gateway._read_with_timeout = lambda read, timeout: ToolResult(ok=True, data=[{
        "material": "commercial-secret", "quantity": "99.000",
    }])

    with trace.span("runner.run", kind="run"):
        result = gateway.call("compare_suppliers", {
            "material": "commercial-secret", "quantity": "3.000",
            "as_of": "2026-12-01", "required_by": "2026-12-10",
        }, tool_call_id="private-model-call-id")
    gateway.close()
    structured_logging.log_event("outside.trace", component="test")

    assert result.ok and provider.force_flush(timeout_millis=1_000)
    spans = exporter.get_finished_spans()
    root = next(span for span in spans if span.name == "runner.run")
    tool = next(span for span in spans if span.name == "compare_suppliers")
    state = next(span for span in spans if span.name == "state.read")
    assert tool.parent.span_id == root.context.span_id
    assert state.parent.span_id == tool.context.span_id
    assert json.loads(tool.attributes["langfuse.observation.input"])["quantity"] == "3.000"
    tool_output = json.loads(tool.attributes["langfuse.observation.output"])
    assert tool_output["item_count"] == 1
    assert len(tool_output["read_attempts"]) == 1
    assert tool_output["read_attempts"][0]["error_code"] is None
    assert tool.attributes["restoka.tool.kind"] == "compute"
    assert tool.attributes["restoka.tool.executed"] is True
    assert tool.attributes["restoka.tool.call_id_hash"] != "private-model-call-id"
    assert state.attributes["restoka.state.operation"] == "read"
    assert state.attributes["restoka.state.record_count"] == 1
    payload = "\n".join(span.to_json() for span in spans)
    assert all(secret not in payload for secret in (
        "commercial-secret", "99.000", "private-model-call-id"))
    local_tool = next(span for span in trace.spans if span["operation"] == "compare_suppliers")
    assert local_tool["diagnostic_input"]["quantity"] == "3.000"
    assert local_tool["diagnostic_output"]["item_count"] == 1
    assert json.loads(tool.attributes["langfuse.observation.input"]) == local_tool["diagnostic_input"]
    assert json.loads(tool.attributes["langfuse.observation.output"]) == local_tool["diagnostic_output"]

    rows = [json.loads(row) for row in log_path.read_text().splitlines()]
    assert [row["event"] for row in rows] == [
        "tool.started", "state.operation_completed", "tool.completed", "outside.trace"]
    tool_log = rows[0]
    assert tool_log["trace_id"] == f"{tool.context.trace_id:032x}"
    assert tool_log["span_id"] == f"{tool.context.span_id:016x}"
    assert rows[-1]["trace_id"] is None and rows[-1]["span_id"] is None
    assert all("commercial-secret" not in json.dumps(row) for row in rows)
    client.shutdown()
    provider.shutdown()


def test_state_writes_report_commit_rollback_and_unknown(monkeypatch):
    trace = TraceCollector(run_id="synthetic-state-run")
    runtime = SimpleNamespace(organization_id="synthetic-org", now=datetime.now(UTC),
                              tool_responses={})
    gateway = ToolGateway(None, runtime, MockServices(), trace,
        RunConfig(eval_version="synthetic", runner_name="mock"))
    failed = ToolResult(ok=False, error=ToolError(
        code=ToolErrorCode.DATABASE_ERROR, message="Safe failure", operation_outcome="failed"))
    unknown = ToolResult(ok=False, error=ToolError(
        code=ToolErrorCode.OPERATION_OUTCOME_UNKNOWN, message="Safe unknown",
        operation_outcome="unknown"))
    succeeded = ToolResult(ok=True, data={"status": "created"})
    assert gateway._observe_state("prepare_draft", "local_write", lambda: succeeded) is succeeded
    assert gateway._observe_state("prepare_draft", "local_write", lambda: failed) is failed
    assert gateway._observe_state("dispatch_order", "external", lambda: unknown) is unknown
    outcomes = [span["transaction_outcome"] for span in trace.spans
                if span["operation"] == "state.write"]
    assert outcomes == ["committed", "rolled_back", "unknown"]
    gateway.close()


def test_blocked_tool_is_an_error_tool_observation(monkeypatch):
    from evaluation.telemetry_summary import summarize_telemetry

    exporter = InMemorySpanExporter()
    provider, client = _langfuse_client(monkeypatch, exporter)
    monkeypatch.setattr("harness.trace.restoka_tracer",
                        lambda: provider.get_tracer("restoka.harness"))
    trace = TraceCollector(run_id="synthetic-blocked")
    with trace.span("runner.run", kind="run"):
        trace.event("tool_call_blocked", tool="create_order",
                    stage="permission_denied", critical=True)
    assert provider.force_flush(timeout_millis=1_000)
    spans = exporter.get_finished_spans()
    blocked = next(span for span in spans if span.name == "tool_call_blocked")
    assert blocked.status.status_code is StatusCode.ERROR
    assert blocked.attributes["langfuse.observation.type"] == "tool"
    assert blocked.attributes["restoka.tool.executed"] is False
    assert blocked.attributes["restoka.error_category"] == "policy_block"
    assert json.loads(blocked.attributes["langfuse.observation.output"])["operation_outcome"] == "not_started"
    metrics = summarize_telemetry(json.loads(span.to_json()) for span in spans)["by_runner"]["unknown"]
    assert metrics["tool_blocked_before_gateway"] == 1
    assert metrics["tool_calls"] == metrics["tool_errors"] == 0
    client.shutdown()
    provider.shutdown()


def test_telemetry_summary_excludes_replay_trace_and_supports_separate_analysis():
    from evaluation.telemetry_summary import summarize_telemetry

    def span(trace_id, kind, *, replay=False, parent_id=None, name="runner.run", **attrs):
        attributes = {"restoka.span.kind": kind, **attrs}
        if replay:
            attributes["restoka.replay.is_replay"] = True
        return {"name": name, "context": {"trace_id": trace_id},
                "parent_id": parent_id, "attributes": attributes}

    ordinary = [
        span("ordinary", "run", name="runner.run",
             **{"restoka.input": '{"runner":"llm"}',
                "restoka.output": '{"steps": 2}',
                "restoka.status": "completed", "restoka.duration_seconds": 1.0}),
        span("ordinary", "llm", parent_id="root", name="llm.call",
             **{"restoka.cost_usd": 0.25, "restoka.ttft_seconds": 0.2,
                "restoka.output": '{"raw_final_schema_valid": true}'}),
        span("ordinary", "tool", parent_id="root", name="tool.call",
             **{"restoka.status": "ok", "restoka.tool.kind": "read"}),
    ]
    replay = [
        span("replay", "run", replay=True, name="runner.run",
             **{"restoka.input": '{"runner":"llm"}',
                "restoka.output": '{"steps": 99}',
                "restoka.status": "error", "restoka.duration_seconds": 99.0}),
        span("replay", "llm", parent_id="replay-root", name="llm.replay",
             **{"restoka.cost_usd": 99.0, "restoka.ttft_seconds": 99.0}),
        span("replay", "tool", parent_id="replay-root", name="tool.call",
             **{"restoka.status": "error", "restoka.tool.kind": "read"}),
    ]

    ordinary_metrics = summarize_telemetry([*ordinary, *replay])
    metrics = ordinary_metrics["by_runner"]["llm"]
    assert metrics["events"] == 1
    assert metrics["end_to_end_seconds"]["p50"] == 1.0
    assert metrics["model_ttft_seconds"]["p50"] == 0.2
    assert metrics["reported_cost_usd"] == 0.25
    assert metrics["tool_calls"] == 1 and metrics["tool_errors"] == 0

    replay_metrics = summarize_telemetry([*ordinary, *replay], include_replay=True)
    all_metrics = replay_metrics["by_runner"]["llm"]
    assert all_metrics["events"] == 2
    assert all_metrics["tool_errors"] == 0
    assert all_metrics["tool_unclassified_errors"] == 1


def test_tool_outcomes_separate_business_refusals_limits_and_technical_failures():
    from evaluation.telemetry_summary import _runner_summary

    spans = [("tool.call", {"restoka.span.kind": "tool", "restoka.status": "error",
                            "restoka.tool.kind": "external", "restoka.tool.outcome": outcome})
             for outcome in ("technical_error", "business_refusal", "limit")]
    spans.append(("tool.call", {"restoka.span.kind": "tool", "restoka.status": "error",
                                "restoka.tool.kind": "blocked"}))
    metrics = _runner_summary([({}, spans)])
    assert metrics["tool_calls"] == 3
    assert metrics["tool_errors"] == metrics["tool_business_refusals"] == metrics["tool_limit_refusals"] == 1
    assert metrics["tool_blocked_before_gateway"] == 1


def test_state_metrics_are_snapshot_gauges_and_event_deltas():
    before = {
        "purchase_orders": {"count": 1, "rows": [{"status": "draft"}]},
        "approval_requests": {"count": 0, "rows": []},
        "business_events": {"count": 1, "rows": []},
        "messages": {"count": 2, "rows": []},
    }
    after = {
        "purchase_orders": {"count": 2, "rows": [{"status": "draft"}, {"status": "pending_approval"}]},
        "approval_requests": {"count": 1, "rows": [{"status": "pending"}]},
        "business_events": {"count": 2, "rows": [{
            "type": "order_submission", "details": {"state": "unknown"},
        }]},
        "messages": {"count": 3, "rows": []},
    }
    diagnostics, attributes = state_metrics(before, after)
    assert diagnostics["state_table_counts"]["messages"] == 3
    assert diagnostics["state_table_deltas"]["purchase_orders"] == 1
    assert diagnostics["external_operations_unfinished"] == 1
    assert diagnostics["external_operations_unknown"] == 1
    assert diagnostics["approvals_pending"] == 1
    assert diagnostics["orders_pending_approval"] == 1
    assert attributes["restoka.state.messages.count"] == 3
    assert attributes["restoka.state.purchase_orders.delta"] == 1


def test_exception_events_links_and_foreign_scopes_are_not_exported(monkeypatch):
    exporter = InMemorySpanExporter()
    provider, client = _langfuse_client(monkeypatch, exporter)
    tracer = provider.get_tracer("restoka.harness")
    with tracer.start_as_current_span("unsafe-event") as span:
        span.add_event("exception", {"exception.message": "private SDK exception"})
        span.add_link(span.get_span_context())
        span.set_status(StatusCode.ERROR, "private status description")
    with provider.get_tracer("foreign.library").start_as_current_span("foreign"):
        pass
    with tracer.start_as_current_span("safe") as span:
        span.set_attribute("restoka.status", "ok")

    assert provider.force_flush(timeout_millis=1_000)
    assert [span.name for span in exporter.get_finished_spans()] == ["safe"]
    client.shutdown()
    provider.shutdown()


def test_optional_initialization_is_cached_and_missing_config_is_fail_open(monkeypatch):
    exporter = InMemorySpanExporter()
    calls = []

    class Client:
        def shutdown(self):
            return None

    def initialize(provider):
        calls.append(provider)
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        return Client()

    monkeypatch.setattr(telemetry, "_create_langfuse_client", initialize)
    monkeypatch.setenv("RESTOKA_LANGFUSE_ENABLED", "1")
    # Missing credentials means local tracing remains available and Langfuse is not initialized.
    first = telemetry._configured_runtime()
    assert first.langfuse_client is None and not calls
    telemetry._configured_runtime.cache_clear()
    for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "RESTOKA_TELEMETRY_HASH_KEY"):
        monkeypatch.setenv(name, "test-value")
    first = telemetry._configured_runtime()
    second = telemetry._configured_runtime()
    assert first is second and calls == [first.provider]
    with telemetry.restoka_tracer().start_as_current_span("one-span"):
        pass
    assert [span.name for span in exporter.get_finished_spans()] == ["one-span"]


def test_prompt_registry_initialized_first_is_not_silently_duplicated(monkeypatch):
    from langfuse import Langfuse

    exporter = InMemorySpanExporter()
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test-" + uuid4().hex)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    first_provider = TracerProvider(shutdown_on_exit=False)
    client = Langfuse(tracer_provider=first_provider, span_exporter=exporter)
    second_provider = TracerProvider(shutdown_on_exit=False)
    with pytest.raises(RuntimeError, match="another TracerProvider"):
        telemetry._create_langfuse_client(second_provider, span_exporter=InMemorySpanExporter())
    assert client._resources.tracer_provider is first_provider
    client.shutdown()
    first_provider.shutdown()
    second_provider.shutdown()


def test_tracing_initialized_first_is_reused_by_prompt_registry(monkeypatch):
    from langfuse import Langfuse

    exporter = InMemorySpanExporter()
    provider, tracing_client = _langfuse_client(monkeypatch, exporter)
    prompt_client = Langfuse()
    assert prompt_client._resources is tracing_client._resources
    assert prompt_client._resources.tracer_provider is provider
    with provider.get_tracer("restoka.harness").start_as_current_span("shared"):
        pass
    assert provider.force_flush(timeout_millis=1_000)
    assert [span.name for span in exporter.get_finished_spans()] == ["shared"]
    tracing_client.shutdown()
    provider.shutdown()


@pytest.mark.parametrize("manifest", [
    {}, {"core": {"name": "restoka/core", "version": True}},
    {"core": {"name": "restoka/core", "version": "1"}},
    {"core": {"name": "restoka/core", "version": 0}},
    {"core": {"name": "  ", "version": 1}},
    {"typo": {"name": "restoka/core", "version": 1}},
])
def test_invalid_prompt_manifest_fails_before_sdk_lookup(tmp_path, manifest):
    from llm.prompt_registry import load_prompt_manifest

    path = tmp_path / "prompts.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError):
        load_prompt_manifest(path, client=object())


def test_llm_startup_shares_tracing_client_with_prompt_registry(tmp_path, monkeypatch):
    from evaluation import run_llm_visible_one

    exporter = InMemorySpanExporter()
    original_create = telemetry._create_langfuse_client
    clients = []
    requested_prompts = []

    def create_client(provider):
        client = original_create(provider, span_exporter=exporter)

        def get_prompt(name, *, version, type):
            requested_prompts.append((name, version, type, client))
            return SimpleNamespace(version=version, prompt="Synthetic test instructions.")

        client.get_prompt = get_prompt
        clients.append(client)
        return client

    class MockLLMClient:
        endpoint = "https://provider-one.example/v1/chat/completions"
        stream = False
        max_completion_tokens = 128
        timeout_seconds = 1
        max_retries = 0
        structured_output = False

    manifest = tmp_path / "prompts.json"
    manifest.write_text(json.dumps({
        "user_request": {"name": "synthetic/user-request", "version": 1},
    }))
    monkeypatch.setenv("RESTOKA_LANGFUSE_ENABLED", "1")
    monkeypatch.setenv("RESTOKA_TELEMETRY_HASH_KEY", "test-only-hmac-key")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test-" + uuid4().hex)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setattr(telemetry, "_create_langfuse_client", create_client)
    monkeypatch.setattr(run_llm_visible_one.ChatCompletionsClient, "from_env",
                        lambda: MockLLMClient())
    monkeypatch.setattr(run_llm_visible_one, "tokenizer_for_model", lambda model: object())
    monkeypatch.setattr(run_llm_visible_one, "tokenizer_identity",
                        lambda model: {"name": "synthetic-tokenizer"})
    args = SimpleNamespace(
        model="synthetic-model", model_version=None, temperature=0.0, max_rounds=2,
        max_input_tokens=100, max_history_tokens=20, max_state_tokens=30,
        max_tool_result_tokens=10, prompt_manifest=manifest,
        input_price_per_million=None, output_price_per_million=None,
    )

    harness, config, runner = run_llm_visible_one.configure_llm(
        ArgumentParser(), args, RunConfig(eval_version="synthetic", runner_name="llm"))
    assert harness is not None and config.prompt_version == runner.prompt_version
    assert len(clients) == 1
    assert requested_prompts == [("synthetic/user-request", 1, "text", clients[0])]
    assert telemetry.initialize_telemetry() is clients[0]
    args.ablate_prompt_block = "user_comparison"
    _, ablated, ablated_runner = run_llm_visible_one.configure_llm(
        ArgumentParser(), args, RunConfig(eval_version="synthetic", runner_name="llm"))
    original_blocks = config.generation_parameters["prompt_source"]["block_sha256"]
    changed_blocks = ablated.generation_parameters["prompt_source"]["block_sha256"]
    assert {block for block in original_blocks if original_blocks[block] != changed_blocks[block]} == {"user_comparison"}
    assert ablated_runner.prompt_version != runner.prompt_version
    monkeypatch.setattr(MockLLMClient, "endpoint", "https://provider-two.example/v1/chat/completions")
    _, changed_endpoint, _ = run_llm_visible_one.configure_llm(
        ArgumentParser(), args, RunConfig(eval_version="synthetic", runner_name="llm"))
    assert changed_endpoint.generation_parameters["endpoint_sha256"] != ablated.generation_parameters["endpoint_sha256"]

    with TraceCollector(run_id="synthetic-startup").span("runner.run", kind="run"):
        pass
    assert telemetry.flush_telemetry(1_000)
    assert [span.name for span in exporter.get_finished_spans()] == ["runner.run"]


def test_local_jsonl_survives_without_langfuse(tmp_path, monkeypatch):
    output = tmp_path / "otel.jsonl"
    monkeypatch.setenv("RESTOKA_OTEL_OUTPUT", str(output))
    with telemetry.restoka_tracer().start_as_current_span("local-only"):
        pass
    assert telemetry.flush_telemetry(1_000)
    rows = [json.loads(row) for row in output.read_text().splitlines()]
    assert [row["name"] for row in rows] == ["local-only"]


class _DelayedExporter(SpanExporter):
    def __init__(self, release, *, result=SpanExportResult.SUCCESS):
        self.started = Event()
        self.release = release
        self.result = result
        self.shutdown_called = False

    def export(self, spans):
        self.started.set()
        self.release.wait(2)
        return self.result

    def shutdown(self):
        self.shutdown_called = True


@pytest.mark.parametrize("result", [SpanExportResult.SUCCESS, SpanExportResult.FAILURE])
def test_slow_or_failed_exporter_does_not_block_span_completion(monkeypatch, result):
    release = Event()
    exporter = _DelayedExporter(release, result=result)
    monkeypatch.setenv("LANGFUSE_FLUSH_INTERVAL", "0.01")
    provider, client = _langfuse_client(monkeypatch, exporter)
    started = perf_counter()
    with provider.get_tracer("restoka.harness").start_as_current_span("request"):
        pass
    elapsed = perf_counter() - started
    assert elapsed < 0.2
    assert exporter.started.wait(1)
    release.set()
    assert provider.force_flush(timeout_millis=1_000)
    client.shutdown()
    provider.shutdown()
    assert exporter.shutdown_called


def test_shutdown_wait_is_bounded(monkeypatch):
    release = Event()

    class BlockingClient:
        def shutdown(self):
            release.wait(2)

    monkeypatch.setenv("RESTOKA_LANGFUSE_ENABLED", "1")
    for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "RESTOKA_TELEMETRY_HASH_KEY"):
        monkeypatch.setenv(name, "test-value")
    monkeypatch.setattr(telemetry, "_create_langfuse_client", lambda provider: BlockingClient())
    telemetry._configured_runtime()
    started = perf_counter()
    assert telemetry.shutdown_telemetry(timeout_millis=20) is False
    assert perf_counter() - started < 0.2
    release.set()


def test_free_text_requires_explicit_synthetic_mode(monkeypatch):
    with pytest.raises(ValueError, match="RESTOKA_SYNTHETIC_TRACE_FREE_TEXT"):
        TraceCollector(free_text=True)
    monkeypatch.setenv("RESTOKA_ENVIRONMENT", "synthetic")
    monkeypatch.setenv("RESTOKA_SYNTHETIC_TRACE_FREE_TEXT", "1")
    assert TraceCollector(free_text=True).free_text is True
