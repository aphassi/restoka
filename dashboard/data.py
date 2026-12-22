"""Read only metrics from local KT4 reports. Never export messages or fixtures."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import pandas as pd
from evaluation.run_source import classify


def read(path):
    return json.loads(path.read_bytes())


def extract(path):
    d = read(path)
    calls = d.get("llm_usage") or []
    usage_known = d.get("llm_usage") is not None
    events = d.get("step_results") or []
    state = d.get("database_state") or {}
    config = d.get("config") or {}
    runner = d.get("runner") or config.get("runner_name")
    source = d.get("run_source") or (config.get("generation_parameters") or {}).get("run_source")
    # Verified historical series predates the explicit API marker.
    if (source is None and runner == "llm" and len(path.parents) > 4 and path.parents[4] in
            (FINAL.parent / "kt4_llm_verified", FINAL.parent / "kt4_llm_hidden_final")
            and config.get("model_version") == "deepseek-v4.1-flash-1017"):
        source = "real"
    return d["scenario_id"], dict(
        run_source=classify(runner, source, [config.get("model_version"), *(c.get("model") for c in calls)],
                            replay=d.get("is_replay") is True or any(c.get("replay_is_replay") for c in calls)),
        fixture=d.get("fixture_sha256"), model_errors=[c["error_code"] for c in calls if c.get("error_code")],
        known_cost=sum(float(c["cost"]) for c in calls if c.get("cost") is not None),
        unknown_cost=sum(c.get("cost") is None for c in calls) if usage_known else None,
        version=d["eval_version"], steps=d.get("steps"), tools=d.get("tool_calls"),
        errors=[t.get("operation") or "unknown" for t in (d.get("tool_errors") or [])],
        error_count=len(d["tool_errors"]) if d.get("tool_errors") is not None else None,
        action=(d.get("result") or {}).get("action") or "unknown",
        events=[e.get("duration_seconds") for e in events],
        messages=(state.get("messages") or {}).get("count"),
        orders=len(d["changes"]["orders_created"]) if (d.get("changes") or {}).get("orders_created") is not None else None,
        calls=len(calls) if usage_known else None,
        ttft=[c["ttft_seconds"] for c in calls if c.get("ttft_seconds") is not None],
        cost=sum(float(c["cost"]) for c in calls) if usage_known and all(c.get("cost") is not None for c in calls) else None,
        tokens=[c["input_tokens"] for c in calls if c.get("input_tokens") is not None],
    )


FINAL = Path("harness_runs/КТ4 · итог")
SOURCES = {
    ("baseline", "visible"): ("kt4_baseline_docker", 3),
    ("baseline", "hidden"): ("kt4_baseline_docker", 3),
    ("llm", "visible"): ("kt4_llm_verified", 3),
    ("llm", "hidden"): ("kt4_llm_hidden_final", 1),
}


def paths(root):
    if root == FINAL:
        return [root.parent / name / split / "comparison.json"
                for (_, split), (name, _) in SOURCES.items()]
    return sorted(Path(root).glob("*/comparison.json"))


def load(root):
    rows = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for path in paths(root):
            report = read(path)
            split = report["dataset_split"]
            if root == FINAL:
                label = path.parent.name
                arm = "baseline" if "baseline" in path.parent.parent.name else "llm"
                n = SOURCES[arm, label][1]
                if (split != ("held-out" if label == "hidden" else "visible")
                        or report["selected_scenarios"] != (38 if label == "hidden" else 130)
                        or sorted((r["runner"], r["repeat"]) for r in report["runs"])
                        != [(arm, i+1) for i in range(n)]):
                    raise ValueError(f"Неполная серия {path}")
            for run in report["runs"]:
                arm, rep = run["runner"], run["repeat"]
                folder = path.parent / f"repeat-{rep}" / arm
                records = list(pool.map(extract, folder.glob("*/result.json")))
                metrics = dict(records)
                if (len(metrics) != len(records) or len(metrics) != report["selected_scenarios"]
                        or set(metrics) != {r["id"] for r in run["results"]}
                        or any(m["version"] != "sha256:" + report["dataset_sha256"] for m in metrics.values())):
                    raise ValueError(f"Неполные или несовместимые результаты в {folder}")
                for r in run["results"]:
                    checks = [c for c in (r.get("checks") or []) if (c.get("path") or "").startswith("state.")]
                    rows.append(dict(
                        scenario=r["id"], contract=r.get("contract_status"),
                        evaluator=report.get("provenance", {}).get("source_sha256", {}).get("evaluation/evaluate_baseline_visible.py"),
                        split="hidden" if split == "held-out" else split, agent=arm, repeat=rep,
                        passed=r.get("all_verified_pass"), match=r.get("action_match"),
                        status=r.get("technical_status", "unscored"),
                        duration=r.get("duration_seconds"),
                        state_ok=all(c["status"] == "pass" for c in checks) if checks else None,
                        **metrics[r["id"]],
                    ))
    df = pd.DataFrame(rows)
    if df.empty:
        raise ValueError("Нет завершённых повторов")
    if root == FINAL:
        if (len(df) != 932 or df.passed.isna().any() or df.fixture.isna().any()
                or df.evaluator.isna().any() or df.evaluator.nunique() != 1
                or df.groupby("split").version.nunique().max() != 1
                or df.groupby(["split", "scenario"]).fixture.nunique().max() != 1
                or df.duplicated(["split","agent","repeat","scenario"]).any()
                or df.groupby("split").scenario.nunique().to_dict() != {"hidden":38, "visible":130}):
            raise ValueError("Различаются сценарии, фикстуры, оценщик или версии набора")
    df["multi"] = df.events.str.len() > 1
    for field in ("steps", "duration", "cost", "calls", "tools", "error_count", "messages",
                  "orders", "unknown_cost", "passed", "match", "state_ok"):
        if df[field].isna().any():
            df[field] = pd.to_numeric(df[field], errors="coerce").astype(float)
    return df[df.run_source != "replay"].copy()


def samples(df, name):
    return pd.to_numeric(df[name].explode().dropna()).astype(float)


def per_task(df):
    return df.cost.mean() if df.cost.notna().all() else None
