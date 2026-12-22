"""Unit coverage for fail-closed replay contracts without network or PostgreSQL."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from llm.clients import ModelTimeoutError
from replay.clients import RecordedModelTimeout, RecordingModelClient, ReplayModelClient
from replay.contracts import (
    ExpectedOutcome, ModelConfiguration, ModelInteraction, ReplayBundle, ScenarioPayload,
    SourceMetadata, ToolInteraction, content_hash, load_replay_bundle, write_bundle_atomic,
)
from replay.errors import ReplayAbort
from replay.runtime import ReplayExecutionSession, bind_session
from tools.contracts import ToolResult


def request(text="hello"):
    return {"model": "fake", "messages": [{"role": "user", "content": text}],
            "tools": [], "temperature": 0.0}


def bundle_with(interactions, *, status="complete"):
    scenario = ScenarioPayload(legacy=True, scenario_id="R-TEST", fixture={"now": "2026-01-01T00:00:00+00:00"},
                               events=[], legacy_input={"text": "hello"})
    return ReplayBundle(
        status=status, synthetic=True,
        source=SourceMetadata(run_id="source", scenario_id="R-TEST",
            scenario_sha256=content_hash(scenario.model_dump(mode="json")), fixture_sha256="a" * 64),
        run_config={"eval_version": "test", "runner_name": "llm"}, scenario=scenario,
        model=ModelConfiguration(model="fake", model_version="test", prompt_version="prompt",
            prompt_blocks={"core": "test"}, temperature=0, max_rounds=2,
            context_budget={"total": 100, "history": 20, "business_state": 30, "tool_results": 40},
            generation_parameters={}), interactions=interactions,
        expected=(ExpectedOutcome(final_result={"technical_status": "completed"}, event_results=[],
                                  business_state={}, changes={}) if status == "complete" else None),
    )


def model_record(*, response=None, error_type=None):
    value = request()
    return ModelInteraction(sequence=0, event_id="event", request=value,
        request_sha256=content_hash(value), outcome="error" if error_type else "response",
        response=response, error_type=error_type)


def test_prior_compact_tool_replay_keeps_full_daily_review(monkeypatch):
    from evaluation.replay import _runner

    monkeypatch.setattr("evaluation.replay.tokenizer_for_model", lambda _: len)
    bundle = bundle_with([])
    bundle.model.generation_parameters["tool_projection"] = "compact"
    assert _runner(bundle).tool_projection == "compact"
    assert _runner(bundle).effective_review_projection == "full"
    bundle.model.generation_parameters["review_projection"] = "compact"
    assert _runner(bundle).effective_review_projection == "compact"


def test_recording_model_client_preserves_request_response_and_error():
    class Capture:
        def __init__(self): self.rows = []
        def record_model(self, request, **outcome): self.rows.append((request, outcome))

    class Client:
        def complete(self, **kwargs):
            return {"choices": [{"message": {"content": "bad envelope kept"}, "finish_reason": "length"}]}

    capture = Capture()
    with bind_session(capture, "event"):
        response = RecordingModelClient(Client()).complete(**request())
    assert response["choices"][0]["finish_reason"] == "length"
    assert capture.rows == [(request(), {"response": response})]

    class Timeout:
        def complete(self, **kwargs): raise ModelTimeoutError("secret transport detail")
    with bind_session(capture, "event"), pytest.raises(ModelTimeoutError):
        RecordingModelClient(Timeout()).complete(**request())
    assert isinstance(capture.rows[-1][1]["error"], ModelTimeoutError)


def test_replay_model_client_matches_request_and_has_no_live_fallback():
    response = {"choices": [{"message": {"role": "assistant", "content": "{}"},
                              "finish_reason": "stop"}], "usage": {"prompt_tokens": 2, "completion_tokens": 1}}
    session = ReplayExecutionSession(bundle_with([model_record(response=response)]), "b" * 64)
    with bind_session(session, "event"):
        replayed = ReplayModelClient().complete(**request())
    assert replayed["_restoka_replay"] is True
    assert session.cursor == 1
    assert not hasattr(ReplayModelClient(), "client")


def test_replay_model_client_fails_closed_for_mismatch_exhaustion_and_timeout():
    session = ReplayExecutionSession(bundle_with([model_record(response={"choices": []})]), "b" * 64)
    with bind_session(session, "event"), pytest.raises(ReplayAbort) as mismatch:
        ReplayModelClient().complete(**request("changed"))
    assert mismatch.value.category == "model_request_mismatch"

    session = ReplayExecutionSession(bundle_with([]), "b" * 64)
    with bind_session(session, "event"), pytest.raises(ReplayAbort) as exhausted:
        ReplayModelClient().complete(**request())
    assert exhausted.value.category == "recording_exhausted"

    session = ReplayExecutionSession(bundle_with([model_record(error_type="model_timeout")]), "b" * 64)
    with bind_session(session, "event"), pytest.raises(RecordedModelTimeout) as timeout:
        ReplayModelClient().complete(**request())
    assert timeout.value.restoka_replay is True


def test_bundle_is_owner_only_versioned_and_integrity_checked(tmp_path):
    artifact = tmp_path / "replay.json"
    source = bundle_with([model_record(response={"choices": []})])
    write_bundle_atomic(artifact, source)
    assert os.stat(artifact).st_mode & 0o777 == 0o600
    assert load_replay_bundle(artifact).format_version == 1
    body = json.loads(artifact.read_text())
    body["source"]["run_id"] = "tampered"
    artifact.write_text(json.dumps(body))
    with pytest.raises(ValueError, match="corrupted_bundle"):
        load_replay_bundle(artifact)
    with pytest.raises(FileExistsError):
        write_bundle_atomic(artifact, source)


def test_incomplete_bundle_is_detected(tmp_path):
    artifact = tmp_path / "replay.json"
    write_bundle_atomic(artifact, bundle_with([], status="incomplete"))
    with pytest.raises(ValueError, match="incomplete_bundle"):
        load_replay_bundle(artifact)


def test_replay_database_rejects_missing_marker_and_remote_host():
    from replay.security import validate_replay_database

    with pytest.raises(RuntimeError, match="explicit replay database"):
        validate_replay_database(None, None)
    with pytest.raises(RuntimeError, match="loopback"):
        validate_replay_database("postgresql+psycopg://user:pass@example.com/db", "x" * 32)


def test_prepare_draft_generated_id_is_mapped_without_arbitrary_string_replacement():
    source_result = {"ok": True, "data": {"id": "source-order", "operation_id": "draft-op",
                     "idempotency_key": "draft-key"}, "error": None}
    tool = ToolInteraction(sequence=0, event_id="event", name="prepare_draft", tool_kind="local_write",
        arguments={"operation_id": "draft-op"}, arguments_sha256=content_hash({"operation_id": "draft-op"}),
        tool_call_id="call-1", result=source_result, executed=True)
    session = ReplayExecutionSession(bundle_with([tool]), "b" * 64)
    actual = ToolResult(ok=True, data={"id": "replay-order", "operation_id": "draft-op",
                                      "idempotency_key": "draft-key"})
    with bind_session(session, "event"):
        session.compare_tool(name="prepare_draft", tool_kind="local_write",
            arguments={"operation_id": "draft-op"}, tool_call_id="call-1", result=actual,
            executed=True, blocked_stage=None, fault=None)
    assert session.id_map == {"source-order": "replay-order"}


def test_changed_tool_result_aborts_and_unused_interaction_is_reported():
    source_result = {"ok": True, "data": {"quantity": 8}, "error": None}
    tool = ToolInteraction(sequence=0, event_id="event", name="calc_material_need",
        tool_kind="read_only", arguments={"material": "paint"},
        arguments_sha256=content_hash({"material": "paint"}), tool_call_id="call-1",
        result=source_result, executed=True)
    session = ReplayExecutionSession(bundle_with([tool]), "b" * 64)
    with bind_session(session, "event"), pytest.raises(ReplayAbort) as mismatch:
        session.compare_tool(name="calc_material_need", tool_kind="read_only",
            arguments={"material": "paint"}, tool_call_id="call-1",
            result=ToolResult(ok=True, data={"quantity": 9}), executed=True)
    assert mismatch.value.category == "tool_result_mismatch"

    session = ReplayExecutionSession(bundle_with([tool]), "b" * 64)
    report = session.finish({"run_id": "replay"}, None)
    assert report["status"] == "diverged"
    assert report["first_divergence"]["category"] == "unused_recorded_interactions"


def test_equivalent_source_failure_is_a_successful_reproduction():
    bundle = bundle_with([]).model_copy(update={
        "expected": ExpectedOutcome(
            final_result={"technical_status": "error", "process_status": "error"},
            event_results=[], business_state={}, changes={},
        )
    })
    session = ReplayExecutionSession(bundle, "b" * 64)
    session.set_actual_outcome(
        final_result={"technical_status": "error", "process_status": "error"},
        event_results=[], business_state={}, changes={},
    )
    report = session.finish({"run_id": "replay"}, None)
    assert report["equivalent"] is True
    assert report["status"] == "reproduced_source_failure"


def test_unsupported_generated_id_is_explicit_divergence():
    bundle = bundle_with([]).model_copy(update={
        "expected": ExpectedOutcome(
            final_result={"technical_status": "completed", "entity": {"id": "source-entity"}},
            event_results=[], business_state={}, changes={},
        )
    })
    session = ReplayExecutionSession(bundle, "b" * 64)
    session.set_actual_outcome(
        final_result={"technical_status": "completed", "entity": {"id": "replay-entity"}},
        event_results=[], business_state={}, changes={},
    )
    report = session.finish({"run_id": "replay"}, None)
    assert report["status"] == "diverged"
    assert report["first_divergence"]["category"] == "final_result_mismatch"
