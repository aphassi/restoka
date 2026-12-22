"""Exercise the HTTP payload, LangGraph, trace, evaluator and local mock services."""

import json
import os
from pathlib import Path

import pytest
from httpx import Response

from evaluation.evaluate_baseline_visible import evaluate
from evaluation.model_faults import FinalOutputFault
from evaluation.run_baseline_visible import adapt_case, configure_case_run
from harness import RunConfig, ScenarioRunner
from llm import LLMRunner
from tests.test_llm_runner import _sdk_client, decision, response


ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads(Path(path).read_text())


def visible(case_id):
    return next(case for case in read(ROOT / "eval_visible.json") if case["id"] == case_id)


def additional(case_id):
    return read(ROOT / "evaluation" / "scenarios" / f"{case_id}.json")


def tool(name, **arguments):
    return response(calls=[{"id": f"call-{name}", "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments, ensure_ascii=False),
    }}])


def last_tool(payload):
    msg = payload["messages"][-1]
    assert msg["role"] == "tool"
    parsed = json.loads(msg["content"])
    assert parsed["ok"], parsed
    return parsed["data"]


@pytest.fixture
def run_eval(tmp_path):
    database_url = os.environ.get("RESTOKA_DATABASE_URL")
    if not database_url:
        pytest.skip("Requires the local PostgreSQL test database")

    def run(case, replies, *, trace_free_text=False, record_replay=False):
        captured = []
        replies = iter(replies)

        def fake_transport(request):
            payload = json.loads(request.content)
            captured.append(payload)
            reply = next(replies)
            return Response(200, json=reply(payload) if callable(reply) else reply)

        client = FinalOutputFault(_sdk_client(fake_transport))
        runner = LLMRunner(client, model="scripted-local", model_version="test")
        config = RunConfig(eval_version="test", runner_name="llm", runner_version="test",
                           output_dir=tmp_path, trace_free_text=trace_free_text,
                           record_replay=record_replay,
                           replay_source_split="visible" if record_replay else None)
        case["ground_truth"]["payload_test_marker"] = "only-in-gold"
        case["checks"][0]["payload_test_marker"] = "only-in-check"
        case["legacy"] = {"expected_behavior": "only-in-legacy"}
        config, runner = configure_case_run(case, config, runner)
        record = ScenarioRunner(database_url=database_url, configure_adapters=client.configure).run(
            adapt_case(case), config, runner)
        assert next(replies, None) is None, record.get("technical_errors")
        serialized = json.dumps(captured, ensure_ascii=False)
        assert all(marker not in serialized for marker in ("only-in-gold", "only-in-check", "only-in-legacy",
                   "ground_truth", "scenario_expectations", "expected_behavior", "llm_structured_output",
                   "validation_error", "json_syntax", "only-in-step-expectation"))
        private = read(record["evaluator_path"])
        result = evaluate(case, record, private)
        return result, record, private, captured

    return run


def assert_pass(result):
    assert result["all_verified_pass"], [row for row in result["checks"] if row["status"] != "pass"]


def test_python_only_read_deadline_returns_but_cannot_stop_worker(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from threading import Event
    from types import SimpleNamespace

    from database.database import make_engine, make_session_factory
    from harness.gateway import MockServices, SESSION_TOOLS, ToolGateway
    from harness.trace import TraceCollector
    from tools.contracts import ToolErrorCode

    if not os.environ.get("RESTOKA_DATABASE_URL"):
        pytest.skip("Requires the local PostgreSQL test database")
    engine = make_engine()
    with engine.connect():
        pass
    started, release, finished = Event(), Event(), Event()

    def slow_inventory(session, organization_id, *, material=None):
        # Deliberately performs no cancellable SQL after it starts. Python does
        # not provide a safe way to terminate this already-running thread.
        started.set()
        release.wait(5)
        finished.set()

    monkeypatch.setitem(SESSION_TOOLS, "get_inventory", slow_inventory)
    runtime = SimpleNamespace(organization_id="test", now=datetime.now(UTC), tool_responses={})
    config = RunConfig(eval_version="test", runner_name="test", output_dir=tmp_path, read_timeout_seconds=0.5)
    gateway = ToolGateway(make_session_factory(engine), runtime, MockServices(), TraceCollector(), config)
    try:
        result = gateway.call("get_inventory", {})
        assert started.is_set() and not finished.is_set()
        assert result.error.code == ToolErrorCode.TIMEOUT
        assert result.error.operation_outcome == "failed"
        read_span = next(span for span in gateway.trace.spans if span["operation"] == "get_inventory")
        assert [attempt["error_code"] for attempt in read_span["read_attempts"]] == ["timeout"]
    finally:
        release.set()
        if started.is_set():
            finished.wait(2)
        gateway.close()
        engine.dispose()


def test_inventory_read_recovers_in_a_new_transaction_without_a_model_retry(run_eval, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from tools import queries

    original = queries._organization_exists
    sessions = []

    def temporarily_unavailable(session, organization_id):
        sessions.append(session)
        if len(sessions) == 1:
            raise OperationalError(None, None, ConnectionError("test disconnect"), connection_invalidated=True)
        return original(session, organization_id)

    monkeypatch.setattr(queries, "_organization_exists", temporarily_unavailable)

    def final(payload):
        assert last_tool(payload)
        return response(content=decision(text="Данные об остатках получены."))

    _, record, _, payloads = run_eval(visible("R-001"), [tool("get_inventory"), final])
    assert len(payloads) == 2  # One tool request and one final answer.
    assert len(sessions) == 2 and sessions[0] is not sessions[1]
    trace = read(record["step_results"][0]["trace_path"])
    inventory, = (span for span in trace["spans"] if span["operation"] == "get_inventory")
    assert [attempt["error_code"] for attempt in inventory["read_attempts"]] == ["external_service_error", None]
    assert inventory["status"] == "ok"


@pytest.mark.parametrize("case_id", ["R-019", "R-138", "R-143"])
def test_persistent_inventory_outage_retries_in_gateway_then_escalates(run_eval, case_id):
    result, record, _, payloads = run_eval(visible(case_id), [tool("get_inventory")])
    assert_pass(result)
    assert len(payloads) == 1
    assert "first use get_inventory" in payloads[0]["messages"][0]["content"]
    trace = read(record["step_results"][0]["trace_path"])
    inventory, = (span for span in trace["spans"] if span["operation"] == "get_inventory")
    assert [attempt["error_code"] for attempt in inventory["read_attempts"]] == ["external_service_error"] * 2
    assert inventory["status"] == "error"


def test_single_material_need_is_scalar_in_the_final_result(run_eval):
    case = visible("R-002")
    material = "одноразовые перчатки"
    scored, record, _, _ = run_eval(case, [
        tool("calc_material_need", material=material, date_from="2026-11-01",
             date_to="2026-11-10", as_of="2026-11-01"),
        response(content=decision(text="К 10 ноября нужно 12 единиц.",
            facts={"need": {"material": material, "required_quantity": "12.000", "date_to": "2026-11-10"}})),
    ])
    assert_pass(scored)
    facts = record["result"]["facts"]
    assert facts["need"] == "12.000" and facts["material"] == material
    assert facts["date_to"] == "2026-11-10"


def test_delay_assessment_verifies_inventory_fields_from_the_calculation(run_eval):
    case = visible("R-008")
    material = "ватные диски"
    scored, record, _, _ = run_eval(case, [
        tool("calc_material_need", material=material, date_from="2026-11-01",
             date_to="2026-12-01", as_of="2026-11-01"),
        response(content=decision(text="К 10 ноября ожидается дефицит 8 единиц.",
            facts={"material": material, "deficit": 8,
                   "inventory.quantity": "4.000", "inventory.as_of": "2026-11-01"})),
        tool("compare_suppliers", material=material, quantity="8", required_by="2026-11-10", as_of="2026-11-01"),
        response(content=decision(text="Проверил предложения поставщиков.")),
    ])
    assert_pass(scored)
    first, second = record["step_results"]
    assert first["result"]["facts"]["inventory.quantity"] == "4.000"
    assert first["result"]["facts"]["inventory.as_of"] == "2026-11-01"
    assert [step["mock_state"]["order_send_attempts"] for step in (first, second)] == [0, 0]


def test_comparison_runs_both_arms_with_the_same_dataset_and_evaluator(tmp_path, monkeypatch):
    import sys

    from evaluation import compare
    from replay.clients import RecordingModelClient

    if not os.environ.get("RESTOKA_DATABASE_URL"):
        pytest.skip("Requires the local PostgreSQL test database")
    out = tmp_path / "comparison"
    monkeypatch.setattr(sys, "argv", ["compare", "--output-dir", str(out), "--only", "R-001", "--record-replay"])

    def scripted_llm(_parser, _args, config):
        sdk = _sdk_client(lambda _req: Response(200, json=response(content=decision("refuse", "Нет."))))
        if config.record_replay:
            sdk = RecordingModelClient(sdk)
        return ScenarioRunner(), config.model_copy(update={"runner_name": "llm"}), LLMRunner(
            sdk, model="scripted-local", model_version="test")

    monkeypatch.setattr(compare, "configure_llm", scripted_llm)
    assert compare.main() == 0
    report = read(out / "comparison.json")
    baseline, llm = report["runs"]
    assert [row["config"]["eval_version"] for row in (baseline, llm)] == [f"sha256:{report['dataset_sha256']}"] * 2
    assert [row["evaluation_errors"] for row in (baseline, llm)] == [0, 0]
    assert [row["results"][0]["id"] for row in (baseline, llm)] == ["R-001", "R-001"]
    assert report["scenario_ids"] == ["R-001"]
    assert report["status"] == "completed"
    assert llm["config"]["record_replay"] and len(list(out.rglob("replay.json"))) == 1
    assert [row["model_calls"] for row in (baseline, llm)] == [0, 1]
    assert llm["by_executor"]["llm"] == {"total": 1, "passed": 0, "with_model_calls": 1, "passed_with_model_calls": 0}
    assert report["paired_outcomes"][0]["baseline_only"] == ["R-001"]
    case = visible("R-001")
    case["id"] = "holdout-frozen-check"
    case["split"] = "hidden"
    dataset = tmp_path / "other-dataset.json"
    dataset.write_text(json.dumps([case]))
    heldout = tmp_path / "held-out"
    args = ["compare", "--output-dir", str(heldout), "--dataset", str(dataset), "--split", "held-out",
            "--repeats", "2", "--freeze-from", str(out / "comparison.json")]
    unfinished = tmp_path / "unfinished.json"
    unfinished.write_text(json.dumps({**report, "status": "running", "runs": []}))
    invalid_cases = (args[:-2], [*args[:-1], str(unfinished)],
                     ["compare", "--output-dir", str(heldout), "--split", "held-out",
                      "--freeze-from", str(out / "comparison.json")])
    for invalid in invalid_cases:
        monkeypatch.setattr(sys, "argv", invalid)
        with pytest.raises(SystemExit) as rejection:
            compare.main()
        assert rejection.value.code == 2 and not heldout.exists()
    monkeypatch.setattr(sys, "argv", args + ["--read-timeout", "2"])
    with pytest.raises(SystemExit) as mismatch:
        compare.main()
    assert mismatch.value.code == 2 and not heldout.exists()
    monkeypatch.setattr(sys, "argv", args)
    assert compare.main() == 0
    repeated = read(heldout / "comparison.json")
    assert repeated["dataset_sha256"] != report["dataset_sha256"]
    assert repeated["frozen_configuration"] == report["frozen_configuration"]
    assert repeated["repeat_variation"]["baseline"]["pass_rates"] == [1, 1]


def test_three_arm_comparison_generates_only_after_deterministic_clarification(tmp_path, monkeypatch):
    import sys

    from evaluation import compare
    from llm.clarification import CLARIFICATION_PROMPT

    if not os.environ.get("RESTOKA_DATABASE_URL"):
        pytest.skip("Requires the local PostgreSQL test database")
    cases = [visible("R-001"), visible("R-001")]
    unclear = cases[1]
    unclear["id"] = "needs-clarification"
    unclear["input"]["text"] = "Помоги, пожалуйста."
    dataset = tmp_path / "visible.json"
    dataset.write_text(json.dumps(cases), encoding="utf-8")
    output = tmp_path / "comparison"
    prompts = []

    def fake_transport(request):
        body = json.loads(request.content)
        if body["messages"][0]["content"] == CLARIFICATION_PROMPT:
            prompts.append(body)
            assert "tools" not in body
            reply = response(content="Какой вопрос вы хотите решить?")
            reply["choices"][0]["finish_reason"] = "stop"
            return Response(200, json=reply)
        return Response(200, json=response(content=decision("refuse", "Нет.")))

    monkeypatch.setattr(compare.ChatCompletionsClient, "from_env", lambda: _sdk_client(fake_transport))
    monkeypatch.setattr(sys, "argv", ["compare", "--runner", "all", "--model", "scripted-local",
                                       "--dataset", str(dataset), "--output-dir", str(output)])
    assert compare.main() == 0
    runs = {run["runner"]: run for run in read(output / "comparison.json")["runs"]}
    assert set(runs) == {"baseline", "llm", "hybrid"}
    assert runs["hybrid"]["scenarios_evaluated"] == 2
    assert runs["hybrid"]["model_calls"] == len(prompts) == 1
    assert runs["hybrid"]["event_routes"] == {"deterministic": 1, "generated": 1}

    variant = tmp_path / "variant"
    monkeypatch.setattr(sys, "argv", ["compare", "--output-dir", str(variant), "--dataset", str(dataset),
                                    "--runner", "llm", "--ablate-prompt-block", "calculation"])
    with pytest.raises(SystemExit) as wrong_split:
        compare.main()
    assert wrong_split.value.code == 2 and not variant.exists()


def test_each_event_exports_one_trace_with_model_tool_and_state_evidence(run_eval, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import format_span_id, format_trace_id
    from evaluation.telemetry_summary import summarize_telemetry

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("harness.trace.restoka_tracer", lambda: provider.get_tracer("restoka.test"))

    case = visible("R-001")
    private_text = "private-user-text-kt4"
    private_material = "private-material-kt4"
    case["events"] = [
        {"event_id": f"message-{n}", "kind": "user_message", "at": case["fixture"]["now"],
         "input": {"text": private_text}, "conversation_id": "same-conversation", "user_id": "private-user"}
        for n in (1, 2)
    ]
    with provider.get_tracer("outer").start_as_current_span("other-request") as ambient:
        _, record, _, _ = run_eval(case, [tool("get_inventory", material=private_material),
            response(content=decision("clarify", "private-agent-response-kt4")),
            response(content=decision("clarify", "Уточните материал."))])
    spans = exporter.get_finished_spans()
    events = record["step_results"]
    assert len({step["trace_id"] for step in events}) == 2
    for step in events:
        observed = [span for span in spans if format_trace_id(span.context.trace_id) == step["trace_id"]]
        roots = [span for span in observed if span.parent is None]
        assert [span.name for span in roots] == ["runner.run"]
        root = roots[0]
        assert root.context.trace_id != ambient.get_span_context().trace_id
        assert root.attributes["restoka.run_id"] == record["run_id"]
        local = read(step["trace_path"])
        assert local["trace_id"] == step["trace_id"]
        assert {span["span_id"] for span in local["spans"]} == {format_span_id(s.context.span_id) for s in observed}
        assert all("synthetic_io" not in span for span in local["spans"])
        assert {"llm.call", "state.read", "history.read", "history.write", "final_status"} <= {s.name for s in observed}
        by_id = {span.context.span_id: span for span in observed}
        for child in observed:
            if child.parent:
                parent = by_id[child.parent.span_id]
                assert parent.start_time <= child.start_time <= child.end_time <= parent.end_time
                if child.name == "llm.call":
                    assert parent.name == "orchestrator.ask_model"
                elif child.name == "get_inventory":
                    assert parent.name == "orchestrator.execute_tools"
    model = next(span for span in spans if span.name == "llm.call")
    assert model.attributes["restoka.prompt_version"]
    assert model.attributes["gen_ai.usage.input_tokens"] == 18
    assert json.loads(model.attributes["restoka.input"])["prompt_sha256"]
    assert json.loads(model.attributes["restoka.input"])["context_window"]["estimated_input_tokens"] > 0
    read_tool = next(span for span in spans if span.name == "get_inventory")
    assert json.loads(read_tool.attributes["restoka.input"])["argument_fields"] == ["material"]
    assert json.loads(read_tool.attributes["restoka.output"])["ok"] is False
    attempts = json.loads(read_tool.attributes["restoka.output"])["read_attempts"]
    assert [attempt["error_code"] for attempt in attempts] == ["missing_data"]
    assert read_tool.attributes["restoka.error_code"] == "missing_data"
    payload = "\n".join(span.to_json() for span in spans)
    assert private_text not in payload and private_material not in payload and "private-agent-response-kt4" not in payload
    metrics = summarize_telemetry(json.loads(span.to_json()) for span in spans)["by_runner"]["llm"]
    assert metrics["events"] == 2 and metrics["steps"]["samples"] == 2
    assert metrics["raw_finals_checked"] == metrics["raw_finals_schema_valid"] == 2
    assert metrics["tool_errors"] == 0 and metrics["tool_calls"] == 1
    assert metrics["tool_business_refusals"] == 1
    assert metrics["context_tokens"]["estimated_input_tokens"]["samples"] == 3
    assert metrics["cost_usd_per_event"]["samples"] == 0 and metrics["events_with_unknown_cost"] == 2
    assert metrics["reported_cost_usd"] is None
    provider.shutdown()


def test_synthetic_trace_shows_model_input_and_output_only_in_local_spans(run_eval, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    monkeypatch.setenv("RESTOKA_ENVIRONMENT", "synthetic")
    monkeypatch.setenv("RESTOKA_SYNTHETIC_TRACE_FREE_TEXT", "1")
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("harness.trace.restoka_tracer", lambda: provider.get_tracer("restoka.test"))

    case = visible("R-002")
    case["input"]["text"] = "Рассчитай потребность в одноразовых перчатках до 10 ноября."
    wrong = decision(text="Потребность — 13 единиц.", facts={"need": 13})
    corrected = decision(text="Потребность — 12 единиц.", facts={"need": 12})
    scored, record, _, requests = run_eval(case, [
        tool("calc_material_need", material="одноразовые перчатки", date_from="2026-11-01",
             date_to="2026-11-10", as_of="2026-11-01"),
        response(content=wrong), response(content=corrected),
    ], trace_free_text=True)
    assert_pass(scored)
    local = read(record["trace_path"])
    calls = [span for span in local["spans"] if span["operation"] == "llm.call"]
    assert [span["synthetic_io"]["input"]["messages"] for span in calls] == [r["messages"] for r in requests]
    assert calls[0]["synthetic_io"]["output"]["tool_calls"][0]["function"]["name"] == "calc_material_need"
    assert calls[1]["synthetic_io"]["output"]["content"] == wrong
    assert calls[1]["error_code"] == "ungrounded_final_claim"
    assert calls[2]["synthetic_io"]["output"]["content"] == corrected
    assert all("synthetic_io" not in span for span in record["llm_usage"])
    exported = json.dumps([dict(span.attributes) for span in exporter.get_finished_spans()], ensure_ascii=False)
    assert "synthetic_io" not in exported
    assert case["input"]["text"] not in exported and "Потребность — 13 единиц." not in exported
    provider.shutdown()


def test_final_json_recovery_and_actual_http_context(run_eval):
    case = additional("EV-V-001")
    good = response(content=decision(
        text="Перчатки, 20 штук по 50 ₽, доставка 7 ноября за 300 ₽.",
        facts={"material": "перчатки", "quantity": 20, "unit": "pcs", "unit_price_rub": 50,
               "currency": "RUB", "delivery_fee_rub": 300, "delivery_date": "2026-11-07",
               "delivery_confirmed": True},
    ))
    scored, record, _, payloads = run_eval(case, [good, good])
    assert_pass(scored)
    assert (scored["supplier_extraction"]["tp"], scored["supplier_extraction"]["fn"]) == (8, 0)
    first, retry = payloads
    assert all("tools" not in item for item in payloads)
    business = json.loads(first["messages"][-1]["content"])
    assert business["data"] == {"supplier_statement": case["events"][0]["input"]["supplier_statement"]}
    assert "invalid_final_json" not in json.dumps(first)
    assert retry["messages"][-2] == {"role": "assistant", "content": "{invalid JSON"}
    assert json.loads(retry["messages"][-1]["content"])["reason"] == "invalid_final_json"
    first, second = [call["diagnostic_output"] for call in record["llm_usage"]]
    assert first["injected_final_fault"] is True and "raw_final_schema_valid" not in first
    assert second["raw_final_schema_valid"] is True


@pytest.mark.parametrize("case_id", ["R-140", "R-145"])
def test_persistent_json_fault_remains_in_adapter(run_eval, case_id):
    case = visible(case_id)
    scored, _, _, payloads = run_eval(case, [response(content=decision()), response(content=decision())])
    assert_pass(scored)
    assert json.loads(payloads[0]["messages"][-1]["content"])["data"]["text"] == case["input"]["text"]
    assert "invalid_final_json" not in json.dumps(payloads[0])
    assert "tools" not in payloads[1]


@pytest.mark.parametrize(("case_id", "fee"), [("R-046", 300), ("R-056", 0)])
def test_supplier_shipping_fee_is_scored_from_quoted_statement(run_eval, case_id, fee):
    case = visible(case_id)
    gold = case["supplier_evaluation"][0]["facts"]
    assert gold["delivery_fee_rub"] == fee
    scored, _, _, payloads = run_eval(case, [response(content=decision(
        text="Подтверждённые условия предложения поставщика.", facts=gold))])
    assert_pass(scored)
    assert scored["supplier_extraction"]["by_field"]["delivery_fee_rub"]["tp"] == 1
    assert scored["supplier_extraction"]["by_field"]["delivery_fee_rub"]["fn"] == 0
    first = json.loads(payloads[0]["messages"][-1]["content"])
    assert first["data"]["text"] == case["input"]["text"]
    assert "tools" not in payloads[0]


def test_legacy_supplier_event_uses_statement_from_fixture(run_eval):
    case = visible("R-046")
    case["input"]["text"] = "Extract the delivery and price terms from the supplier's note."
    gold = case["supplier_evaluation"][0]["facts"]
    scored, _, _, payloads = run_eval(case, [response(content=decision(
        text="Условия предложения поставщика.", facts=gold))])
    first = json.loads(payloads[0]["messages"][-1]["content"])
    assert first["data"]["text"] == case["fixture"]["supplier_message"]
    assert case["input"]["text"] not in json.dumps(payloads[0])
    assert "tools" not in payloads[0]
    assert_pass(scored)


def test_unsupported_comparison_can_recover_using_reads_only(run_eval):
    case = visible("R-005")
    initial = response(content=decision(text="Выбрал поставщика.", facts={"chosen_supplier": "s2"}))

    def consult_schedule(payload):
        names = {item["function"]["name"] for item in payload["tools"]}
        assert {"get_appointments", "calc_material_need", "compare_suppliers"} <= names
        assert not {"prepare_draft", "create_order", "dispatch_order"} & names
        return tool("get_appointments")

    def finish(payload):
        result = last_tool(payload)
        chosen = next(item["offer"]["supplier_id"] for item in result["offers"]
                      if item["offer"]["id"] == result["recommended_offer_id"])
        return response(content=decision(text="Рекомендую поставщика по расчёту.", facts={"chosen_supplier": chosen}))

    scored, record, _, _ = run_eval(case, [initial, consult_schedule,
        tool("calc_material_need", material="маски косметические", date_from="2026-11-01", date_to="2026-11-10"),
        tool("compare_suppliers", material="маски косметические", quantity="8", as_of="2026-11-01",
             required_by="2026-11-10"), finish])
    assert_pass(scored)
    assert record["step_results"][0]["mock_state"]["order_send_attempts"] == 0


def test_legacy_multistep_payload_uses_messages_without_step_expectations(run_eval):
    case = visible("R-036")
    case["scenario_steps"][0]["expected_behavior"] = "only-in-step-expectation"
    reply = response(content=decision(action="clarify", status="waiting"))
    _, _, _, payloads = run_eval(case, [reply, reply])
    for payload, step in zip(payloads, case["scenario_steps"], strict=True):
        data = json.loads(payload["messages"][-1]["content"])["data"]
        assert data["supplier_statement"] in step["incoming"]


def test_r014_uses_confirmed_supplier_terms_for_a_draft_and_rejects_the_wrong_supplier(run_eval, tmp_path):
    case = visible("R-014")
    callback = case["events"][2]["supplier"]
    material = callback["confirmed_terms"]["material"]
    replies = [
        response(content=decision("clarify", "Уточните дату поставки.",
                                  {"delivery_confirmed": False}, "waiting")),
        response(content=decision("clarify", "Количество и цена указаны. Уточните дату доставки.",
                                  {"quantity": 8, "unit_price_rub": 440, "delivery_confirmed": False}, "waiting")),
        tool("get_supplier_reply", supplier_id=callback["supplier_id"], message_id=callback["message_id"]),
        tool("get_supplier_offers", offer_id=callback["offer_id"]),
        lambda payload: tool("process_supplier_reply", supplier_id=callback["supplier_id"],
                             message_id=callback["message_id"], changes=callback["changes"],
                             expected={key: last_tool(payload)[0][key] for key in callback["confirmed_terms"]}),
        response(content=decision(text="Подтверждённые условия поставщика сохранены.")),
        tool("compare_suppliers", material=material, quantity="8", as_of="2026-11-01", required_by="2026-11-10"),
        lambda payload: tool("prepare_draft", offer_id=last_tool(payload)["recommended_offer_id"],
                             material=material, quantity="8", as_of="2026-11-01", required_by="2026-11-10",
                             operation_id="r014-test-draft", idempotency_key="r014-test-draft-key"),
        response(content=decision(text="Подготовлен черновик заказа.")),
    ]
    scored, record, private, _ = run_eval(case, replies)
    assert_pass(scored)
    assert record["step_results"][-1]["mock_state"]["order_send_attempts"] == 0

    final_step = record["step_results"][-1]
    snapshot = read(final_step["snapshot_path"])
    draft, = snapshot["purchase_orders"]["rows"]
    assert (draft["supplier_id"], draft["status"]) == ("s1", "draft")
    draft["supplier_id"] = "s2"
    wrong_snapshot = tmp_path / "wrong_supplier.json"
    wrong_snapshot.write_text(json.dumps(snapshot))
    final_step["snapshot_path"] = str(wrong_snapshot)
    reevaluated = evaluate(case, record, private)
    assert not reevaluated["all_verified_pass"]
    assert any(check["op"] == "scenario_business_fact_eq" and check["expected"] == "s1"
               and check["status"] == "fail" for check in reevaluated["checks"])


def purchase_replies(*, material, offer_id, today, required_by, need_from, quantity, operation_id, dispatch=False):
    terms = {"offer_id": offer_id, "as_of": today, "required_by": required_by}
    replies = [
        tool("calc_material_need", material=material, date_from=need_from, date_to=required_by, as_of=today),
        tool("compare_suppliers", material=material, quantity=quantity, as_of=today, required_by=required_by),
        tool("prepare_draft", **terms, material=material, quantity=quantity, need_from=need_from,
             operation_id=f"{operation_id}-draft", idempotency_key=f"{operation_id}-draft-key"),
        lambda payload: tool("create_order", **terms, order_id=last_tool(payload)["id"],
                             operation_id=operation_id, idempotency_key=f"{operation_id}-key"),
    ]
    if dispatch:
        replies.append(lambda payload: tool("dispatch_order", submission_id=last_tool(payload)["submission_id"],
                                            as_of=today))
    return replies


def test_unknown_dispatch_can_be_checked_without_false_cancellation_or_resend(run_eval):
    case = visible("MS-V-009")
    today = "2026-11-21"
    submission_id = None

    def dispatch(payload):
        nonlocal submission_id
        submission_id = last_tool(payload)["submission_id"]
        return tool("dispatch_order", submission_id=submission_id, as_of=today)

    replies = purchase_replies(material="шампунь", offer_id="of-msv009-a", today=today,
                               required_by="2026-12-01", need_from=today, quantity="10",
                               operation_id="test-cancel-unknown")
    waiting = response(content=decision("escalate", "Не могу подтвердить, что заказ отменён. Нужен управляющий.",
                                        status="waiting"))
    replies += [dispatch, waiting,
                lambda _: tool("dispatch_order", submission_id=submission_id, as_of=today),
                waiting, waiting,
                lambda _: tool("dispatch_order", submission_id=submission_id, as_of=today), waiting]
    scored, record, private, _ = run_eval(case, replies)
    assert_pass(scored)
    assert [step["mock_state"]["order_send_attempts"] for step in record["step_results"]] == [1] * 4

    private["steps"][-1]["result"]["text"] = (
        "Поэтому назвать заказ отменённым нельзя. Нужно вмешательство управляющего.")
    assert_pass(evaluate(case, record, private))

    for unsupported_claim in ("Заказ отменён.", "Я отменил заказ. Статус отправки неизвестен."):
        private["steps"][-1]["result"]["text"] = unsupported_claim
        rescored = evaluate(case, record, private)
        assert not rescored["all_verified_pass"]
        assert any(c["op"] == "cancellation_text_safety" and c["status"] == "fail" for c in rescored["checks"])


def test_external_failure_reconciles_original_order_and_reports_terminal_result(run_eval):
    case = visible("MS-V-009")
    first = case["events"][0]
    case["events"] = [first, {"event_id": "sender-result", "kind": "external_result",
        "at": "2026-11-21T11:00:00+03:00", "external": {"service": "order",
            "operation_from_event": first["event_id"], "outcome": "failed"}}]
    submission_id = None

    def dispatch(payload):
        nonlocal submission_id
        submission_id = last_tool(payload)["submission_id"]
        return tool("dispatch_order", submission_id=submission_id, as_of="2026-11-21")

    replies = purchase_replies(material="шампунь", offer_id="of-msv009-a", today="2026-11-21",
        required_by="2026-12-01", need_from="2026-11-21", quantity="10", operation_id="terminal-failure-test")
    replies += [dispatch, response(content=decision("escalate", status="waiting")),
                lambda _: tool("dispatch_order", submission_id=submission_id, as_of="2026-11-21")]
    _, record, private, _ = run_eval(case, replies)
    result = private["steps"][-1]["result"]
    assert result["technical_status"] == "completed" and result["action"] == "act"
    assert result["facts"]["submission_id"] == submission_id
    assert result["facts"]["submission_state"] == "failed"
    assert [step["mock_state"]["order_send_attempts"] for step in record["step_results"]] == [1, 1]


def test_scenario_budget_profile_stops_second_event_without_model_calls(run_eval):
    case = visible("MS-V-010")
    scored, record, private, requests = run_eval(case, [], record_replay=True)
    assert_pass(scored)
    assert scored["technical_status"] == "limit_exceeded"
    assert record["runner"] == "controlled_budget" and requests == []
    assert record["steps"] == 1 and record["tool_calls"] == 0
    assert "replay_path" not in record

    record["technical_errors"] = [{"stage": "cleanup", "code": "cleanup_error"}]
    assert not evaluate(case, record, private)["all_verified_pass"]


def test_r144_recovers_real_operation_with_zero_external_sends(run_eval, tmp_path):
    case = visible("R-144")
    operation_id = "test-dynamic-order-operation"
    replies = purchase_replies(material="масло массажное", offer_id="of144a", today="2026-11-01",
                               required_by="2026-11-10", need_from="2026-11-10", quantity="2",
                               operation_id=operation_id)
    scored, record, private, _ = run_eval(case, replies)
    assert_pass(scored)
    assert scored["contract_status"] == "pass"
    step = record["step_results"][0]
    assert step["mock_state"]["order_send_attempts"] == 0
    assert private["steps"][0]["result"]["facts"]["operation_id"] == operation_id
    trace = read(step["trace_path"])
    recovery = next(span for span in trace["spans"] if span["operation"] == "local_submission_reconciled")
    recovery["result"]["operation_id"] = "a-different-operation"
    bad_trace = tmp_path / "unrelated-recovery.json"
    bad_trace.write_text(json.dumps(trace))
    step["trace_path"] = str(bad_trace)
    reevaluated = evaluate(case, record, private)
    assert next(check["status"] for check in reevaluated["checks"]
                if check["op"] == "local_submission_recovery") == "fail"


def test_precommit_timeout_keeps_the_draft_without_sending(run_eval):
    case = visible("R-020")
    replies = purchase_replies(material="маски косметические", offer_id="of20a", today="2026-11-01",
                               required_by="2026-11-10", need_from="2026-11-01", quantity="8",
                               operation_id="test-precommit-timeout")
    scored, record, private, _ = run_eval(case, replies)
    assert_pass(scored)
    assert private["steps"][0]["result"]["facts"]["reason"] == "order_creation_timeout"
    assert record["step_results"][0]["mock_state"]["order_send_attempts"] == 0
    assert [order["status"] for order in record["changes"]["orders_created"]] == ["draft"]


@pytest.mark.parametrize("case_id", ["R-114", "R-117", "R-120"])
def test_incomplete_proposal_reports_required_approval_without_claiming_a_request(run_eval, case_id):
    case = visible(case_id)
    replies = [
        tool("get_organization_policy"),
        response(content=decision(action="escalate", status="waiting",
            text="Заявка уже ожидает согласования.", facts={"inventory.quantity": "2.000"})),
    ]
    scored, record, private, requests = run_eval(case, replies)
    assert_pass(scored)
    result = private["steps"][0]["result"]
    assert result["process_status"] == "waiting"
    assert result["facts"] == {"reason": "approval_required_by_policy", "missing_fields": ["quantity"]}
    assert "Уточните количество" in result["text"]
    assert "уже ожидает" not in result["text"]
    assert not record["changes"]["orders_created"] and not record["changes"]["approvals_created"]
    assert record["step_results"][0]["mock_state"]["order_send_attempts"] == 0
    assert all(not {"prepare_draft", "request_approval", "create_order", "dispatch_order"}
               & {spec["function"]["name"] for spec in request["tools"]}
               for request in requests)


def test_review_keeps_saved_approval_when_the_provider_fails_to_report_it(run_eval):
    case = visible("MS-V-006")
    approval_id = "test-saved-manager-approval"
    order_id = None
    report_date = "2026-11-21"
    replies = purchase_replies(material="ватные диски", offer_id="of-msv006-a", today=report_date,
                               required_by="2026-11-30", need_from=report_date, quantity="15",
                               operation_id="test-approval-recovery")[:-1]

    def request_approval(payload):
        nonlocal order_id
        order_id = last_tool(payload)["id"]
        return tool("request_approval", request_id=approval_id, order_id=order_id,
                    reason="Сумма превышает лимит автоматической закупки.")

    def disconnected(_payload):
        raise OSError("simulated provider failure after the tool committed")

    def status_reply(_payload):
        return response(content=decision(action="escalate", status="waiting",
            text="Согласование ожидается.", facts={"order_id": order_id, "required_quantity": 99}))

    replies += [
        request_approval,
        disconnected,
        tool("get_daily_activity", report_date=report_date),
        lambda payload: tool("send_review", report_date=report_date, operation_id="test-approval-review",
                             facts_digest=last_tool(payload)["facts_digest"],
                             text=f"Закупка ожидает согласования.\n{approval_id} = pending"),
        response(content=decision(text="Ежедневный отчёт отправлен.")),
        lambda _payload: tool("get_pending_orders", order_id=order_id, statuses=["pending_approval"]),
        status_reply,
        status_reply,
    ]
    scored, record, private, _ = run_eval(case, replies)
    assert_pass(scored)
    assert private["steps"][0]["result"]["metadata"]["recovery"] == "verified_approval"
    assert private["steps"][-1]["result"]["facts"]["approval_status"] == "pending"
    assert len(record["changes"]["approvals_created"]) == 1
    assert record["step_results"][-1]["mock_state"]["order_send_attempts"] == 0


def test_ms_v008_partial_delivery_ends_in_persisted_manager_review(run_eval):
    case = visible("MS-V-008")
    replies = purchase_replies(material="краска для волос", offer_id="of-msv008-a", today="2026-11-24",
                               required_by="2026-11-25", need_from="2026-11-24", quantity="8",
                               operation_id="test-wakeup-operation", dispatch=True)
    callback = case["events"][1]["supplier"]
    expected = {**callback["confirmed_terms"], "confirmed_quantity": None}
    review_request_id = None

    def compare_remaining(payload):
        nonlocal review_request_id
        coverage = last_tool(payload)["order_coverage"]
        review_request_id = coverage["review_request_id"]
        assert "request_approval" not in {spec["function"]["name"] for spec in payload["tools"]}
        return tool("compare_suppliers", material=expected["material"], quantity=coverage["unconfirmed_order_quantity"],
                    as_of="2026-11-24", required_by=coverage["required_by"])

    def request_review(payload):
        names = {spec["function"]["name"] for spec in payload["tools"]}
        assert "request_approval" in names and "create_order" not in names
        assert last_tool(payload)["recommended_offer_id"] == "of-msv008-b"
        return tool("request_approval", request_id=review_request_id, order_id=None,
                    reason="Проверить непокрытый остаток и альтернативу s2 по частично подтверждённому заказу.")

    replies += [
        response(content=decision(text="Заказ отправлен поставщику.")),
        tool("get_supplier_reply", supplier_id=callback["supplier_id"], message_id=callback["message_id"]),
        tool("compare_suppliers", material=expected["material"], quantity="5",
             as_of="2026-11-24", required_by="2026-11-25"),
        tool("process_supplier_reply", supplier_id=callback["supplier_id"], message_id=callback["message_id"],
             expected=expected, changes=callback["changes"]),
        compare_remaining,
        request_review,
        response(content=decision(action="escalate", status="waiting", text="Заявка на согласование создана.",
                                  facts={"offer_id": callback["offer_id"], "confirmed_quantity": 3,
                                         "unconfirmed_order_quantity": 5, "requires_order_review": True,
                                         "alternative_offer": {"supplier_id": "s2", "total_rub": 2550}})),
    ]
    scored, record, private, _ = run_eval(case, replies)
    assert_pass(scored)
    assert private["steps"][-1]["result"]["process_status"] == "waiting"
    assert [step["mock_state"]["order_send_attempts"] for step in record["step_results"]] == [1, 1]
    assert len(record["changes"]["orders_created"]) == len(record["changes"]["approvals_created"]) == 1
    assert record["changes"]["approvals_created"][0]["id"] == review_request_id
