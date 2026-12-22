"""Replay a protected synthetic eval bundle without constructing a live LLM client."""
from __future__ import annotations

import argparse
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from harness import RunConfig, ScenarioRunner
from harness.contracts import MultiStepScenario
from harness.telemetry import flush_telemetry
from llm import LLMRunner
from llm.tokens import ContextBudget, tokenizer_for_model
from replay.clients import ReplayModelClient
from replay.contracts import load_replay_bundle
from replay.runtime import ReplayExecutionSession
from replay.security import authorize_replay_database, validate_replay_database


def _git_commit() -> str | None:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def _write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.parent.chmod(0o700)
    if path.exists():
        raise FileExistsError(f"Replay report already exists: {path}")
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write("\n")
        os.replace(temporary, path)
        path.chmod(0o600)
    finally:
        if temporary.exists():
            temporary.unlink()


def _scenario(bundle):
    data = bundle.scenario
    if data.legacy:
        return {"id": data.scenario_id, "fixture": data.fixture, "input": data.legacy_input}
    return MultiStepScenario.model_validate({
        "scenario_id": data.scenario_id, "fixture": data.fixture, "events": data.events,
    })


def _runner(bundle):
    model = bundle.model
    tokenizer_for_model(model.model)  # Local-only loader; fails if the pinned tokenizer is absent.
    return LLMRunner(
        client=ReplayModelClient(model.generation_parameters.get("response_format")),
        model=model.model, model_version=model.model_version,
        temperature=model.temperature, prompt_version=model.prompt_version,
        max_rounds=model.max_rounds, context_budget=ContextBudget(**model.context_budget),
        prompt_overrides=model.prompt_blocks,
        context_projection=model.generation_parameters.get("context_projection", "legacy"),
        tool_projection=model.generation_parameters.get("tool_projection", "full"),
        review_projection=model.generation_parameters.get("review_projection", "full"),
        input_price_per_million=(Decimal(model.input_price_per_million)
                                 if model.input_price_per_million is not None else None),
        output_price_per_million=(Decimal(model.output_price_per_million)
                                  if model.output_price_per_million is not None else None),
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--mode", choices=("execution",), default="execution")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--authorize-database", action="store_true",
                        help="Create/update the replay safety marker in the configured loopback test DB")
    args = parser.parse_args(argv)
    database_url = os.environ.get("RESTOKA_REPLAY_DATABASE_URL")
    marker = os.environ.get("RESTOKA_REPLAY_DATABASE_TOKEN")

    if args.authorize_database:
        if args.bundle or args.output_dir:
            parser.error("--authorize-database cannot be combined with a replay run")
        authorize_replay_database(database_url, marker)
        print("Replay database authorized")
        return 0
    if args.bundle is None or args.output_dir is None:
        parser.error("--bundle and --output-dir are required")
    if args.output_dir.exists():
        parser.error("Choose a new replay output directory")

    args.output_dir.mkdir(parents=True, mode=0o700)
    report_path = args.output_dir / "replay_report.json"
    try:
        safe_url = validate_replay_database(database_url, marker)
        bundle_bytes = args.bundle.read_bytes()
        bundle = load_replay_bundle(args.bundle)
        bundle_sha256 = sha256(bundle_bytes).hexdigest()
        session = ReplayExecutionSession(bundle, bundle_sha256)
        config_data = dict(bundle.run_config)
        config_data.update(output_dir=args.output_dir, runner_name="llm_replay",
                           record_replay=False, replay_source_split=None)
        config = RunConfig.model_validate(config_data)
        harness = ScenarioRunner(database_url=safe_url, replay_session=session)
        record = harness.run(_scenario(bundle), config, _runner(bundle))
        report = session.finish(record, _git_commit())
        report["result_path"] = record["result_path"]
        report["trace_path"] = record["trace_path"]
        _write_report(report_path, report)
        flush_telemetry()
    except Exception as error:
        report = {
            "format": "restoka-replay-report", "format_version": 1,
            "status": "infrastructure_error", "equivalent": False,
            "category": (str(error) if str(error) in {"corrupted_bundle", "incomplete_bundle"}
                         else "replay_infrastructure_error"),
            "error_type": type(error).__name__,
        }
        _write_report(report_path, report)
        print(report_path)
        return 1
    print(report_path)
    return 0 if report["equivalent"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
