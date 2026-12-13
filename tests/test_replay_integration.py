"""Record -> execution replay through the real LLMRunner, ScenarioRunner and ToolGateway."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from evaluation.replay import _runner
from evaluation.run_baseline_visible import adapt_case
from harness import RunConfig, ScenarioRunner
from llm import LLMRunner
from llm.decision import FinalDecision
from llm.prompts import PROMPT_BLOCKS
from llm.tokens import count_json_tokens, tokenizer_for_model
from replay.clients import RecordingModelClient
from replay.contracts import load_replay_bundle
from replay.runtime import ReplayExecutionSession
from tests.test_eval_recovery_integration import purchase_replies, tool, visible
from tests.test_llm_runner import decision, response


class ScriptedModel:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, **request):
        self.calls.append(request)
        reply = self.replies.pop(0)
        return reply(request) if callable(reply) else reply


def record_then_replay(tmp_path, case, replies, *, response_format=None):
    database_url = os.environ.get("RESTOKA_DATABASE_URL")
    if not database_url:
        pytest.skip("Requires the repository PostgreSQL test database")
    source_dir, replay_dir = tmp_path / "source", tmp_path / "replay"
    source_client = ScriptedModel(replies)
    source_client.response_format = response_format
    source_runner = LLMRunner(RecordingModelClient(source_client), model="fake", model_version="test")
    source_config = RunConfig(eval_version="synthetic-test", runner_name="llm", output_dir=source_dir,
        runner_version="test", record_replay=True, replay_source_split="visible")
    source = ScenarioRunner(database_url=database_url, replay_prompt_blocks=PROMPT_BLOCKS).run(
        adapt_case(case), source_config, source_runner)
    assert source_client.replies == []
    bundle_path = Path(source["replay_path"])
    bundle = load_replay_bundle(bundle_path)
    execution = ReplayExecutionSession(bundle, "b" * 64)
    replay_runner = _runner(bundle)
    replay_config = source_config.model_copy(update={
        "output_dir": replay_dir, "runner_name": "llm_replay",
        "record_replay": False, "replay_source_split": None,
    })
    replayed = ScenarioRunner(database_url=database_url, replay_session=execution).run(
        adapt_case(case), replay_config, replay_runner)
    report = execution.finish(replayed, bundle.source.git_commit)
    return source, bundle, replayed, report


def test_record_replay_successful_inventory_calculation(tmp_path):
    case = visible("R-001")
    replies = [
        tool("calc_material_need", material="краска для волос", date_from="2026-11-01",
             date_to="2026-11-10", as_of="2026-11-01"),
        response(content=decision("act", "Дефицит краски — 8 единиц.",
            {"deficit": 8, "from": "2026-11-01", "to": "2026-11-10", "orders_created": 0})),
    ]
    schema = FinalDecision.response_format()
    source, bundle, replayed, report = record_then_replay(tmp_path, case, replies, response_format=schema)
    assert report["status"] == "equivalent"
    assert bundle.model.generation_parameters["response_format"] == schema
    assert report["source_trace_ids"] != report["replay_trace_ids"]
    assert [row.type for row in bundle.interactions] == ["model", "tool", "model"]
    assert replayed["tool_calls"] == source["tool_calls"] == 1
    replay_trace = json.loads(Path(replayed["trace_path"]).read_text())
    replay_calls = [span for span in replay_trace["spans"] if span["operation"] == "llm.replay"]
    assert len(replay_calls) == 2
    request = bundle.interactions[0].request
    expected = count_json_tokens({"messages": request["messages"], "tools": request["tools"],
                                  "response_format": schema}, tokenizer_for_model(bundle.model.model))
    assert source["llm_usage"][0]["context_window"]["estimated_input_tokens"] == expected
    assert replay_calls[0]["context_window"]["estimated_input_tokens"] == expected
    assert not replayed["llm_usage"]


def test_record_replay_timeout_after_commit_maps_generated_order_id(tmp_path):
    case = visible("R-144")
    replies = purchase_replies(material="масло массажное", offer_id="of144a", today="2026-11-01",
        required_by="2026-11-10", need_from="2026-11-10", quantity="2",
        operation_id="replay-timeout-operation")
    source, bundle, replayed, report = record_then_replay(tmp_path, case, replies)
    assert report["status"] == "equivalent", report
    assert len([row for row in replayed["database_state"]["purchase_orders"]["rows"]
                if row.get("operation_id") == "replay-timeout-operation-draft"]) == 1
    create = next(row for row in bundle.interactions if row.type == "tool" and row.name == "create_order")
    assert create.fault == {"error": "timeout", "after_commit": True}
    assert create.error_code == "timeout" and create.operation_outcome == "unknown"
    assert replayed["step_results"][0]["mock_state"]["order_send_attempts"] == 0


def test_record_replay_blocked_call_and_multistep_history(tmp_path):
    case = visible("R-001")
    case["events"] = [
        {"event_id": "first", "at": case["fixture"]["now"], "kind": "user_message",
         "input": {"text": "Создай заказ без расчёта"}, "conversation_id": "replay-chat", "user_id": "eval-user"},
        {"event_id": "second", "at": case["fixture"]["now"], "kind": "user_message",
         "input": {"text": "Что получилось?"}, "conversation_id": "replay-chat", "user_id": "eval-user"},
    ]
    blocked = tool("dispatch_order", submission_id="not-staged", as_of="2026-11-01")
    replies = [blocked, response(content=decision("clarify", "Нужны расчёты.", status="waiting")),
               response(content=decision("clarify", "Заказ не создавался.", status="waiting"))]
    _, bundle, replayed, report = record_then_replay(tmp_path, case, replies)
    assert report["status"] == "equivalent"
    blocked_record = next(row for row in bundle.interactions if row.type == "tool")
    assert not blocked_record.executed and blocked_record.tool_kind == "blocked"
    assert len(replayed["step_results"]) == 2
    assert len(report["source_trace_ids"]) == len(report["replay_trace_ids"]) == 2
