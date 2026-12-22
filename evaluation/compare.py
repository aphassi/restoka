"""Compare runners on one frozen dataset with the same evaluator."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from shutil import which
import subprocess
from time import perf_counter

from baseline.runner import BaselineRunner
from harness import RunConfig, ScenarioRunner
from llm.clarification import CLARIFICATION_VERSION, ClarificationWriter
from llm.clients import ChatCompletionsClient
from llm.prompts import PROMPT_BLOCKS
from .evaluate_baseline_visible import evaluate, summary_results
from .run_baseline_visible import adapt_case, configure_case_run
from .run_llm_visible_one import add_llm_arguments, configure_llm

RUNNER_ARMS = {"baseline": ("baseline",), "llm": ("llm",), "both": ("baseline", "llm"),
               "all": ("baseline", "llm", "hybrid")}


def _json(path, value, *, mode="w"):
    with path.open(mode, encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False, indent=2, default=str)
        file.write("\n")


def _usage_summary(calls):
    def total(field):
        known = [row[field] for row in calls if row.get(field) is not None]
        return sum(known) if known else (None if calls else 0)

    costs = [Decimal(str(call["cost"])) for call in calls if call.get("cost") is not None]
    return {
        "model_calls": len(calls),
        "calls_without_usage": sum(not call.get("usage_reported") for call in calls),
        "calls_without_cost": len(calls) - len(costs),
        "input_tokens_reported": total("input_tokens"),
        "output_tokens_reported": total("output_tokens"),
        "cached_input_tokens_reported": total("cached_input_tokens"),
        "known_cost_usd": str(sum(costs)) if costs else (None if calls else "0"),
    }


def _run_arm(cases, harness, config, runner):
    results = []
    calls = []
    generation_routes = Counter()
    started = perf_counter()
    for index, case in enumerate(cases, 1):
        case_config, case_runner = configure_case_run(case, config, runner)
        record = harness.run(adapt_case(case), case_config, case_runner)
        calls.extend(record["llm_usage"])
        if config.runner_name == "hybrid":
            generation_routes.update(step["result"].get("metadata", {}).get(
                "clarification_generation", "deterministic") for step in record["step_results"])
        try:
            evidence = json.loads(Path(record["evaluator_path"]).read_text(encoding="utf-8"))
            results.append(evaluate(case, record, evidence))
        except Exception as error:
            results.append({"id": case["id"], "evaluation_error": type(error).__name__})
        results[-1].update(executor=record["runner"], model_calls=len(record["llm_usage"]))
        status = "PASS" if results[-1].get("all_verified_pass") else record["scenario_status"]
        print(f"{config.runner_name} [{index}/{len(cases)}] {status}", flush=True)
    summary = summary_results(results)
    execution_counts = Counter(row["executor"] for row in results)
    summary["by_executor"] = {
        executor: {"total": total, "passed": sum(row["executor"] == executor and row.get("all_verified_pass") is True
                                                for row in results),
                   "with_model_calls": sum(row["executor"] == executor and row["model_calls"] > 0 for row in results),
                   "passed_with_model_calls": sum(row["executor"] == executor and row["model_calls"] > 0
                                                  and row.get("all_verified_pass") is True for row in results)}
        for executor, total in execution_counts.items()
    }
    summary.update(_usage_summary(calls),
                   duration_seconds=perf_counter() - started, config=config.model_dump(mode="json"))
    if config.runner_name == "hybrid":
        summary["event_routes"] = dict(generation_routes)
    return summary


def _paired_outcomes(left, right, *, left_arm="baseline", right_arm="llm"):
    right_by_id = {row["id"]: row for row in right["results"]}
    left_only, right_only = f"{left_arm}_only", f"{right_arm}_only"
    outcomes = {key: [] for key in ("both_pass", left_only, right_only, "neither_pass", "unscored")}
    for row in left["results"]:
        scenario_id = row["id"]
        scores = row.get("all_verified_pass"), right_by_id[scenario_id].get("all_verified_pass")
        bucket = {
            (True, True): "both_pass", (True, False): left_only,
            (False, True): right_only, (False, False): "neither_pass",
        }.get(scores, "unscored")
        outcomes[bucket].append(scenario_id)
    return outcomes


def _config_provenance(root):
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True) if which("git") else None
    files = [*root.glob("llm/*.py"), *root.glob("evaluation/*.py"), *root.glob("baseline/*.py"),
             *root.glob("harness/*.py"), *root.glob("tools/*.py"), *root.glob("database/*.py"),
             *root.glob("replay/*.py"),
             root / "schemas.py", root / "structured_logging.py", root / "pyproject.toml", root / "uv.lock"]
    return {
        "git_head": revision.stdout.strip() if revision and revision.returncode == 0 else None,
        "source_sha256": {str(p.relative_to(root)): sha256(p.read_bytes()).hexdigest()
                          for p in sorted(files) if p.is_file()},
        "local_prompt_block_sha256": {name: sha256(body.encode()).hexdigest()
                                      for name, body in sorted(PROMPT_BLOCKS.items())},
    }


def _frozen_configuration(provenance, arms, model):
    settings = {name: config.model_dump(mode="json", exclude={
                    "output_dir", "eval_version", "record_replay", "replay_source_split"})
                for name, (_, config, _) in arms.items()}
    return {"git_head": provenance["git_head"], "source_sha256": provenance["source_sha256"],
            "model": model if "llm" in arms else None, "runner_settings": settings}


def _repeat_variation(runs):
    variation = {}
    for arm in dict.fromkeys(item["runner"] for item in runs):
        rates = [item["all_checks_verified_pass_rate"] for item in runs
                 if item["runner"] == arm and not item["evaluation_errors"]]
        if rates:
            variation[arm] = {"pass_rates": rates, "mean": sum(rates) / len(rates),
                              "min": min(rates), "max": max(rates), "range": max(rates) - min(rates)}
    return variation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("eval_visible.json"))
    parser.add_argument("--split", choices=("visible", "held-out"), default="visible")
    parser.add_argument("--only", action="append", metavar="SCENARIO_ID")
    parser.add_argument("--runner", choices=RUNNER_ARMS, default="both")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--freeze-from", type=Path, help="Проверить конфигурацию по comparison.json видимого прогона")
    parser.add_argument("--ablate-prompt-block", choices=("user_comparison", "calculation"),
                        help="Убрать один блок промпта в эксперименте на видимом наборе")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--read-timeout", type=float, default=5.0)
    add_llm_arguments(parser)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    dataset = args.dataset.read_bytes()
    if args.ablate_prompt_block and (
        args.split != "visible" or args.runner not in ("llm", "both") or dataset != (root / "eval_visible.json").read_bytes()
    ):
        parser.error("Эксперимент с блоком промпта применим только к LLM на eval_visible.json. Для подвыборки используйте --only")
    cases = json.loads(dataset.decode("utf-8-sig"))
    ids = {case["id"] for case in cases}
    if not cases or len(ids) != len(cases) or args.repeats < 1:
        parser.error("Нужен непустой набор с уникальными ID и хотя бы один повтор")
    if args.split == "held-out":
        if any(case.get("split") != "hidden" for case in cases):
            parser.error("Для held-out нужен набор, в котором все сценарии размечены как hidden")
        if args.runner != "baseline" and not args.freeze_from:
            parser.error("Для запуска LLM на held-out укажите --freeze-from с завершённым visible-отчётом")
    elif any(case.get("split") not in (None, "visible") for case in cases):
        parser.error("Для visible нужен видимый набор")
    if args.only:
        if set(args.only) - ids:
            parser.error("В наборе нет всех выбранных ID")
        cases = [case for case in cases if case["id"] in args.only]

    if args.output_dir.exists():
        parser.error("Выберите новую папку отчёта, чтобы сохранить предыдущий прогон")
    digest = sha256(dataset).hexdigest()
    if args.record_replay and args.split != "visible":
        parser.error("Replay recording is allowed only for the visible synthetic split")
    if args.record_replay and args.runner not in ("llm", "both"):
        parser.error("Replay recording requires --runner llm or both")
    common = RunConfig(eval_version=f"sha256:{digest}", runner_name="baseline",
                       runner_version="baseline-v1", read_timeout_seconds=args.read_timeout,
                       record_replay=args.record_replay,
                       replay_source_split="visible" if args.record_replay else None)
    arms = {}
    selected_arms = RUNNER_ARMS[args.runner]
    if "baseline" in selected_arms:
        baseline_config = common.model_copy(update={"record_replay": False, "replay_source_split": None})
        arms["baseline"] = ScenarioRunner(), baseline_config, BaselineRunner()
    if "llm" in selected_arms:
        arms["llm"] = configure_llm(parser, args, common)
    if "hybrid" in selected_arms:
        _, llm_config, model = arms["llm"]
        client = replace(ChatCompletionsClient.from_env(), structured_output=False)
        writer = ClarificationWriter(replace(model, client=client, prompt_version=CLARIFICATION_VERSION))
        generation = {k: v for k, v in llm_config.generation_parameters.items()
                      if k not in {"max_rounds", "context_projection", "tool_projection", "prompt_source"}}
        generation.update(structured_output=False, prompt_source={"version": CLARIFICATION_VERSION},
                          max_rounds=1, use="unresolved_user_clarification")
        hybrid_config = llm_config.model_copy(update={
            "runner_name": "hybrid", "runner_version": "baseline-with-clarification-v1",
            "prompt_version": CLARIFICATION_VERSION, "generation_parameters": generation,
        })
        arms["hybrid"] = ScenarioRunner(), hybrid_config, BaselineRunner(clarify_user_request=writer)

    provenance = _config_provenance(root)
    frozen = _frozen_configuration(provenance, arms, args.model)
    if args.freeze_from:
        try:
            frozen_report = json.loads(args.freeze_from.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            parser.error("Не удалось прочитать comparison.json для заморозки конфигурации")
        if (frozen_report.get("dataset_split") != "visible" or frozen_report.get("status") != "completed"
                or not frozen_report.get("runs") or any(
                    run.get("scenarios_evaluated") != frozen_report.get("selected_scenarios")
                    or run.get("evaluation_errors") != 0 for run in frozen_report["runs"]
                )):
            parser.error("Для заморозки нужен завершённый visible-отчёт")
        if args.split == "held-out" and ids.intersection(frozen_report.get("scenario_ids", [])):
            parser.error("Visible-отчёт и held-out не должны содержать общие ID сценариев")
        if frozen_report.get("frozen_configuration") != frozen:
            parser.error("Версии исходников, модели, промпта или настройки запуска отличаются от видимого прогона")

    report = {"status": "running", "started_at": datetime.now(timezone.utc).isoformat(), "dataset": args.dataset.name,
              "dataset_sha256": digest, "dataset_split": args.split, "selected_scenarios": len(cases),
              "scenario_ids": [case["id"] for case in cases],
              "planned_repeats": args.repeats, "evaluator": "evaluation.evaluate_baseline_visible",
              "provenance": provenance, "frozen_configuration": frozen, "runs": [], "repeat_variation": {},
              "paired_outcomes": []}
    # Telemetry can already have opened its own file under this new directory.
    args.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    output = args.output_dir / "comparison.json"
    try:
        _json(output, report, mode="x")
    except FileExistsError:
        parser.error("Отчёт уже существует, выберите новую папку")
    for repeat in range(1, args.repeats + 1):
        repeat_results = {}
        for name, (harness, config, runner) in arms.items():
            config = config.model_copy(update={
                "output_dir": args.output_dir / f"repeat-{repeat}" / name,
            })
            result = _run_arm(cases, harness, config, runner)
            repeat_results[name] = result
            report["runs"].append({"repeat": repeat, "runner": name, **result})
            report["repeat_variation"] = _repeat_variation(report["runs"])
            _json(output, report)
        if "baseline" in repeat_results and "llm" in repeat_results:
            baseline, llm = repeat_results["baseline"], repeat_results["llm"]
            report["paired_outcomes"].append({"repeat": repeat, **_paired_outcomes(baseline, llm)})
            if "hybrid" in repeat_results:
                report.setdefault("hybrid_paired_outcomes", []).append({
                    "repeat": repeat,
                    "versus_baseline": _paired_outcomes(baseline, repeat_results["hybrid"], right_arm="hybrid"),
                    "versus_llm": _paired_outcomes(llm, repeat_results["hybrid"], left_arm="llm", right_arm="hybrid"),
                })
            _json(output, report)
    print(output)
    failed = any(run["evaluation_errors"] for run in report["runs"])
    report["status"] = "evaluation_error" if failed else "completed"
    _json(output, report)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
