from pathlib import Path
import json
import pytest

pytest.importorskip("streamlit")
from dashboard.data import load, samples, per_task


def test_dashboard_metrics(tmp_path):
    split = tmp_path / "visible"
    folder = split / "repeat-1" / "llm" / "run"
    folder.mkdir(parents=True)
    result = dict(id="A", all_verified_pass=False, action_match=None,
                  checks=[dict(path="state.x", status="unverified")])
    run = dict(runner="llm", repeat=1, results=[result])
    report = dict(dataset_split="visible", dataset_sha256="hash", selected_scenarios=1, runs=[run])
    (split / "comparison.json").write_text(json.dumps(report))
    record = dict(scenario_id="A", eval_version="sha256:hash", steps=2, tool_calls=1,
                  tool_errors=[dict(operation="lookup")], result=dict(action="escalate"),
                  step_results=[dict(duration_seconds=.7), dict(duration_seconds=.2)],
                  llm_usage=[dict(cost="0.03", ttft_seconds=.1), dict(cost=None)])
    path = folder / "result.json"
    path.write_text(json.dumps(record))
    df = load(tmp_path)
    assert df.multi.all() and not df.match.any() and not df.state_ok.any()
    assert df.error_count.sum() == 1
    assert samples(df, "ttft").tolist() == [.1]
    assert per_task(df) is None
    record["llm_usage"][1]["cost"] = ".02"
    path.write_text(json.dumps(record))
    assert per_task(load(tmp_path)) == pytest.approx(.05)
    record.update(runner="llm", run_source="real", config={"record_replay": True})
    path.write_text(json.dumps(record))
    assert load(tmp_path).run_source.tolist() == ["real"]
    record["llm_usage"][0]["replay_is_replay"] = True
    path.write_text(json.dumps(record))
    assert load(tmp_path).empty
    record.update(llm_usage=None, step_results=None, steps=None, tool_errors=None, tool_calls=None)
    path.write_text(json.dumps(record))
    missing = load(tmp_path)
    assert missing[["duration", "steps", "error_count", "cost", "calls", "match"]].isna().all().all()
    assert per_task(missing) is None


def test_stability_tracks_ids_with_equal_success_rates():
    import pandas as pd
    from evaluation.analyze_kt4 import stability
    frame = pd.DataFrame(dict(split="visible", agent="llm", repeat=[1,1,2,2],
                              scenario=["a","b","a","b"], passed=[True,False,False,True]))
    assert stability(frame).iloc[0].unstable == 2
    assert pd.isna(stability(frame.iloc[:2]).iloc[0].unstable)


def test_team_report_matches_design_doc():
    from dashboard.team import load_team
    df = load_team()
    assert df["Задачи"].sum() == 672
    assert df.groupby(["Набор", "Агент"])["Прошли"].sum().to_dict() == {
        ("hidden", "Baseline"): 6, ("hidden", "DeepSeek"): 66,
        ("visible", "Baseline"): 46, ("visible", "DeepSeek"): 259,
    }
    assert df["Вызовы"].sum() == 2623
    assert df["Ошибки"].sum() == 165
    assert df["Учтено, $"].sum() == pytest.approx(1.331023692)


def test_otel_file_matches_summary_and_excludes_replay(tmp_path, monkeypatch):
    from dashboard.otel import exports, summarize_file
    from evaluation.telemetry_summary import summarize_telemetry
    monkeypatch.chdir(tmp_path)
    path = Path("harness_runs/demo/visible/otel.jsonl")
    path.parent.mkdir(parents=True)
    spans = [
        {"context": {"trace_id": tid}, "name": name, "attributes": {"restoka.span.kind": kind, **attrs}}
        for tid, name, kind, attrs in [
            ("one", "runner.run", "run", {"restoka.input": '{"runner":"llm"}',
                                          "restoka.duration_seconds": 3, "restoka.status": "completed"}),
            ("one", "llm.call", "llm", {"restoka.ttft_seconds": .2, "restoka.cost_usd": .01}),
            ("two", "runner.run", "run", {"restoka.replay.is_replay": True}),
            ("two", "llm.call", "llm", {"restoka.cost_usd": 99}),
            ("three", "tool.call", "tool", {}),
        ]
    ]
    path.write_text("\n".join(map(json.dumps, spans)))
    assert exports() == [path]
    with path.open("rb") as f:
        report = summarize_file(f)
    assert report == summarize_telemetry(spans)
    assert report["traces_without_root"] == 1
    assert report["by_runner"]["llm"]["reported_cost_usd"] == .01
    assert report["by_runner"]["llm"]["model_ttft_seconds"]["p95"] == .2
    with pytest.raises(ValueError):
        summarize_file([b"not a span"])


def test_mixed_otel_sources_keep_children_separate():
    from dashboard.otel import summarize_file
    spans = []
    for tid, runner, source, model, cost in [
        ("a", "llm", "real", "deepseek", 1),
        ("b", "llm", "synthetic", "deepseek", 2),
        ("c", "llm", None, "mock-model", 3),
        ("d", "llm", None, "deepseek", 4),
        ("e", "llm", "replay", "deepseek", 100),
        ("f", "baseline", None, None, 0),
        ("g", "controlled_budget", "real", None, 0),
    ]:
        if model:
            spans.append(dict(context=dict(trace_id=tid), name="llm.call", attributes={
                "restoka.span.kind": "llm", "gen_ai.request.model": model,
                "restoka.cost_usd": cost, "restoka.ttft_seconds": cost}))
        spans.append(dict(context=dict(trace_id=tid), name="runner.run", attributes={
            "restoka.span.kind": "run", "restoka.replay.is_replay": False,
            "restoka.input": json.dumps(dict(runner=runner, source=source))}))
    report = summarize_file([json.dumps(s).encode() for s in spans])
    assert report["excluded_replay_traces"] == 1
    assert report["source_by_runner"] == {
        "real:llm": "real", "synthetic:llm": "synthetic", "unknown:llm": "unknown",
        "baseline": "baseline", "controlled_budget": "synthetic"}
    groups = report["by_runner"]
    assert groups["real:llm"]["model_ttft_seconds"]["p95"] == 1
    assert groups["synthetic:llm"]["reported_cost_usd"] == 5
    assert groups["unknown:llm"]["reported_cost_usd"] == 4


def test_missing_measurements_are_not_zero(tmp_path):
    from dashboard.team import load_team, REPORT
    from evaluation.telemetry_summary import summarize_telemetry
    data = json.loads(REPORT.read_bytes())
    row = data["results"][0]
    row["known_cost_usd"] = None
    t = row["telemetry"]["by_runner"][row["runner"]]
    t.update(model_ttft_seconds=None, steps=None, context_tokens=None)
    path = tmp_path / "report.json"
    path.write_text(json.dumps(data))
    assert load_team(path).iloc[0][["Учтено, $", "На задачу, $", "Шаги P95", "TTFT P95, с"]].isna().all()
    report = summarize_telemetry([
        dict(context=dict(trace_id="a"), name="runner.run",
             attributes={"restoka.span.kind": "run", "restoka.input": None, "restoka.output": "null"}),
        dict(context=dict(trace_id="a"), name="llm.call",
             attributes={"restoka.span.kind": "llm", "restoka.error_code": None,
                         "restoka.input": '{"context_window":{"history_turns_evicted":null}}'}),
    ])["by_runner"]["unknown"]
    assert report["technical_error_rate"] is report["refusal_rate"] is report["reported_cost_usd"] is None
