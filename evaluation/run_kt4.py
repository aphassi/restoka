"""Full KT4 runs. Keep detailed held-out evidence under ignored harness_runs/."""
import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

from .compare import RUNNER_ARMS
from .dataset_paths import HIDDEN_DATASET, VISIBLE_DATASET

SPLITS = {"visible": "visible", "hidden": "held-out"}
DATASETS = {"visible": VISIBLE_DATASET, "hidden": HIDDEN_DATASET}


def summarize(path, split, runner, repeats):
    report = json.loads(path.read_text(encoding="utf-8"))
    data = DATASETS[split].read_bytes()
    ids = Counter(case["id"] for case in json.loads(data.decode("utf-8-sig")))
    arms = RUNNER_ARMS[runner]
    expected = {(i, arm) for i in range(1, repeats + 1) for arm in arms}
    runs = report["runs"]
    if (report["dataset_sha256"] != sha256(data).hexdigest()
            or report["dataset_split"] != SPLITS[split]
            or report["planned_repeats"] != repeats
            or len(runs) != len(expected)
            or {(r["repeat"], r["runner"]) for r in runs} != expected):
        raise ValueError(f"{path}: неверная выборка или неполный набор повторов")

    rows = []
    for run in runs:
        results = run["results"]
        if (Counter(r["id"] for r in results) != ids
                or run["scenarios_evaluated"] != len(ids) or run["evaluation_errors"]):
            raise ValueError(f"{path}: не все сценарии оценены, повтор {run['repeat']}")
        rows.append({
            **{k: run[k] for k in (
                "repeat", "runner", "scenarios_evaluated", "evaluation_errors",
                "action_accuracy_scenario_level", "all_checks_verified_pass_rate",
                "duration_p50_seconds", "duration_p95_seconds", "model_calls",
            )},
            "passed": sum(r["all_verified_pass"] for r in results),
            "passed_with_verified_contract": sum(r["all_verified_pass"] and r.get("contract_status") == "pass"
                                                 for r in results),
            "contract_status_counts": dict(Counter(r.get("contract_status", "unverified") for r in results)),
            "known_cost_usd": run.get("known_cost_usd"),
            "calls_without_cost": run.get("calls_without_cost"),
            **({"event_routes": run["event_routes"]} if "event_routes" in run else {}),
            "technical_status": dict(Counter(r["technical_status"] for r in results)),
        })
    return {
        "dataset_sha256": report["dataset_sha256"],
        "git_head": report["provenance"]["git_head"],
        "evaluator_sha256": report["provenance"]["source_sha256"][
            "evaluation/evaluate_baseline_visible.py"],
        "runs": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner", choices=RUNNER_ARMS, default="baseline")
    parser.add_argument("--split", choices=(*SPLITS, "all"), default="all")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--freeze-from", type=Path, help="Завершённый visible/comparison.json для отдельного запуска hidden")
    parser.add_argument("--summary-only", action="store_true")
    model_options = ("model", "model-version", "temperature", "input-price-per-million",
                     "output-price-per-million", "cached-input-price-per-million", "prompt-manifest", "input-token-reserve")
    for option in model_options:
        parser.add_argument("--" + option)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats должен быть положительным")
    splits = list(SPLITS) if args.split == "all" else [args.split]
    root = args.output_dir
    if not args.summary_only:
        separate_hidden = args.split == "hidden" and args.runner != "baseline"
        if separate_hidden and not args.freeze_from:
            parser.error("Для отдельного hidden-прогона LLM укажите --freeze-from с visible/comparison.json")
        if args.freeze_from and (not separate_hidden or not args.freeze_from.is_file()):
            parser.error("--freeze-from требует существующий отчёт и --split hidden с --runner llm, both или all")
        if root.exists():
            parser.error("Укажите новую папку или используйте --summary-only")
        for split in splits:
            if not DATASETS[split].is_file():
                parser.error(f"Нет файла набора {DATASETS[split]}")
        root.mkdir(parents=True, mode=0o700)
        for split in splits:
            cmd = [sys.executable, "-m", "evaluation.compare", "--runner", args.runner,
                   "--dataset", str(DATASETS[split]), "--split", SPLITS[split],
                   "--repeats", str(args.repeats), "--output-dir", str(root / split)]
            if split == "hidden" and args.runner != "baseline":
                visible = args.freeze_from or root / "visible" / "comparison.json"
                cmd.extend(["--freeze-from", str(visible)])
            for option in model_options:
                value = getattr(args, option.replace("-", "_"))
                if value is not None:
                    cmd.extend(["--" + option, value])
            env = os.environ.copy()
            # Each compare process opens its JSONL exclusively. Never reuse
            # one file across visible and hidden, even if a path was supplied.
            export = env.get("RESTOKA_OTEL_OUTPUT")
            if export and len(splits) > 1:
                path = Path(export)
                export = str(path.with_name(f"{path.stem}-{split}{path.suffix}"))
            env["RESTOKA_OTEL_OUTPUT"] = export or str(root / split / "otel.jsonl")
            subprocess.run(cmd, check=True, env=env)

    summary = {s: summarize(root / s / "comparison.json", s, args.runner, args.repeats)
               for s in splits}
    output = root / ("summary.json" if args.split == "all" else f"summary_{args.split}.json")
    output.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
