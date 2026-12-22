"""Запуск visible-сценариев через LLM-оркестратор и ScenarioRunner.

Нужны PostgreSQL и API-ключ выбранного провайдера. Скрипт сохраняет результат
и трассировку, но не рассчитывает итоговые метрики eval-сета.
Внешние отправки поставщикам имитируются инфраструктурой тестирования.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from time import perf_counter

from harness import RunConfig, ScenarioRunner
from harness.telemetry import initialize_telemetry
from llm import ChatCompletionsClient, LLMRunner
from llm.prompt_registry import load_prompt_manifest, prompt_block_hashes
from llm.runner import PROMPT_VERSION
from llm.tokens import ContextBudget, default_input_token_reserve, tokenizer_for_model, tokenizer_identity
from llm.prompts import PROMPT_BLOCKS
from evaluation.dataset_paths import VISIBLE_DATASET
from evaluation.model_faults import FinalOutputFault
from evaluation.run_baseline_visible import adapt_case, configure_case_run
from llm.clients import DIGITALOCEAN_ENDPOINT
from replay.clients import RecordingModelClient


def add_llm_arguments(parser):
    parser.add_argument("--model", default=os.environ.get("RESTOKA_LLM_MODEL"))
    parser.add_argument("--model-version", default=None, help="Метка для отчёта. В API передаётся --model")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument(
        "--max-rounds", type=int, default=12,
        help="Максимальное число обращений к модели за событие",
    )
    defaults = ContextBudget()
    parser.add_argument("--max-input-tokens", type=int, default=defaults.total)
    parser.add_argument("--input-token-reserve", type=int, help="Запас оценки входа. Для DeepSeek по умолчанию 500.")
    parser.add_argument("--max-history-tokens", type=int, default=defaults.history)
    parser.add_argument("--max-state-tokens", type=int, default=defaults.business_state)
    parser.add_argument("--context-projection", choices=("compact", "legacy"), default="compact")
    parser.add_argument("--tool-projection", choices=("compact", "full"), default="compact")
    parser.add_argument("--max-tool-result-tokens", type=int, default=defaults.tool_results)
    parser.add_argument("--prompt-manifest", type=Path, help="Закреплённые версии блоков Langfuse")
    parser.add_argument("--record-replay", action="store_true",
                        help="Записать owner-only replay.json для visible synthetic eval")
    parser.add_argument(
        "--input-price-per-million",
        default=os.environ.get("RESTOKA_LLM_PRICE_INPUT_PER_M"),
        help="Стоимость миллиона входных токенов в USD; можно не указывать",
    )
    parser.add_argument(
        "--output-price-per-million",
        default=os.environ.get("RESTOKA_LLM_PRICE_OUTPUT_PER_M"),
        help="Стоимость миллиона выходных токенов в USD; можно не указывать",
    )
    parser.add_argument("--cached-input-price-per-million", default=os.environ.get("RESTOKA_LLM_PRICE_CACHED_INPUT_PER_M"),
                        help="Стоимость чтения миллиона кешированных входных токенов в USD")

def configure_llm(parser, args, config):
    if not args.model:
        parser.error("Укажите --model или RESTOKA_LLM_MODEL")
    if (args.input_price_per_million is None) != (args.output_price_per_million is None):
        parser.error("Укажите оба тарифа или не указывайте ни одного")
    cached_price = getattr(args, "cached_input_price_per_million", None)
    if cached_price is not None and args.input_price_per_million is None:
        parser.error("Для тарифа кэша укажите также входной и выходной тарифы")
    try:
        input_rate = (
            Decimal(args.input_price_per_million)
            if args.input_price_per_million is not None else None
        )
        output_rate = (
            Decimal(args.output_price_per_million)
            if args.output_price_per_million is not None else None
        )
        cached_rate = Decimal(cached_price) if cached_price is not None else None
    except InvalidOperation:
        parser.error("Тарифы должны быть числами")

    client = ChatCompletionsClient.from_env()
    fault_client = FinalOutputFault(client)
    prompt_overrides, prompt_metadata = load_prompt_manifest(
        args.prompt_manifest, client=initialize_telemetry())
    prompt_metadata = prompt_metadata or {"version": PROMPT_VERSION, "block_sha256": prompt_block_hashes()}
    if removed_block := getattr(args, "ablate_prompt_block", None):
        prompt_overrides[removed_block] = ""
        prompt_metadata = {**prompt_metadata, "ablation": {"removed_block": removed_block,
                            "base_version": prompt_metadata["version"]},
                           "version": f'{prompt_metadata["version"]}+ablation:{removed_block}',
                           "block_sha256": prompt_block_hashes(prompt_overrides)}
    # Fail before any scenario is run if its tokenizer cannot be loaded.
    tokenizer_for_model(args.model)
    model_client = RecordingModelClient(fault_client) if getattr(args, "record_replay", False) else fault_client
    reserve = getattr(args, "input_token_reserve", None)
    try:
        budget = ContextBudget(args.max_input_tokens, args.max_history_tokens,
                               args.max_state_tokens, args.max_tool_result_tokens,
                               default_input_token_reserve(args.model) if reserve is None else reserve)
    except ValueError as exc:
        parser.error(str(exc))
    runner = LLMRunner(
        client=model_client,
        model=args.model,
        model_version=args.model_version or args.model,
        temperature=args.temperature,
        max_rounds=args.max_rounds,
        context_budget=budget,
        prompt_overrides=prompt_overrides,
        context_projection=getattr(args, "context_projection", "compact"),
        tool_projection=getattr(args, "tool_projection", "compact"),
        prompt_version=prompt_metadata["version"],
        input_price_per_million=input_rate,
        output_price_per_million=output_rate,
        cached_input_price_per_million=cached_rate,
    )
    endpoint = getattr(client, "endpoint", None)
    source = "unknown"
    if not isinstance(client, ChatCompletionsClient) or str(endpoint).startswith(
            ("http://localhost:", "http://127.0.0.1:")):
        source = "synthetic"
    elif endpoint == DIGITALOCEAN_ENDPOINT:
        source = "real"
    config = config.model_copy(update=dict(
        runner_name="llm",
        runner_version="langgraph-v1",
        model_version=runner.model_version,
        prompt_version=runner.prompt_version,
        temperature=runner.temperature,
        generation_parameters={
            "run_source": source,
            "endpoint_sha256": sha256(endpoint.encode()).hexdigest() if endpoint else None,
            "max_rounds": runner.max_rounds,
            "context_projection": runner.context_projection,
            "tool_projection": runner.tool_projection,
            "context_budget_tokens": asdict(runner.context_budget),
            "tokenizer": tokenizer_identity(args.model),
            "max_completion_tokens": client.max_completion_tokens,
            "stream": client.stream,
            "model_timeout_seconds": client.timeout_seconds,
            "model_retries": client.max_retries,
            "structured_output": client.structured_output,
            "prompt_source": prompt_metadata,
            "input_price_per_million": str(input_rate) if input_rate is not None else None,
            "output_price_per_million": str(output_rate) if output_rate is not None else None,
            "cached_input_price_per_million": str(cached_rate) if cached_rate is not None else None,
        },
        seed_support="unknown",
    ))
    return ScenarioRunner(configure_adapters=fault_client.configure,
                          replay_prompt_blocks=(PROMPT_BLOCKS | prompt_overrides)), config, runner


def main() -> None:
    parser = argparse.ArgumentParser(description="Запустить сценарии Restoka с LLM через ScenarioRunner")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--id", default="R-001")
    selection.add_argument("--all", action="store_true")
    selection.add_argument("--scenario-file", type=Path)
    parser.add_argument("--dataset", type=Path, default=VISIBLE_DATASET)
    parser.add_argument("--max-steps", type=int, default=50)
    parser.add_argument("--max-tool-calls", type=int, default=30)
    parser.add_argument("--output-dir", type=Path, default=Path("harness_runs_llm"))
    add_llm_arguments(parser)
    args = parser.parse_args()

    dataset = (args.scenario_file or args.dataset).read_bytes()
    data = json.loads(dataset.decode("utf-8-sig"))
    if args.scenario_file is not None:
        if not isinstance(data, dict) or "events" not in data:
            parser.error("--scenario-file: ожидается JSON сценария с массивом events")
        cases = [data]
    else:
        cases = data if args.all else [case for case in data if case["id"] == args.id]
        if not cases or len({case["id"] for case in cases}) != len(cases):
            parser.error("Набор должен быть непустым, с уникальными ID сценариев")
    if args.record_replay and (args.scenario_file is not None
                               or any(case.get("split") != "visible" for case in cases)):
        parser.error("Replay recording is allowed only for explicitly visible synthetic eval cases")

    base_config = RunConfig(eval_version=f"sha256:{sha256(dataset).hexdigest()}", runner_name="llm",
                            output_dir=args.output_dir, max_steps=args.max_steps, max_tool_calls=args.max_tool_calls,
                            record_replay=args.record_replay,
                            replay_source_split="visible" if args.record_replay else None)
    harness, config, runner = configure_llm(parser, args, base_config)

    def run_case(case):
        case_config, case_runner = configure_case_run(case, config, runner)
        return harness.run(adapt_case(case), case_config, case_runner)

    if args.all:
        started = perf_counter()
        results = []
        costs = []
        unpriced = 0
        for case in cases:
            record = run_case(case)
            for span in record["llm_usage"]:
                if span.get("cost") is None:
                    unpriced += 1
                else:
                    costs.append(Decimal(str(span["cost"])))
            results.append({"id": case["id"], "result_path": record["result_path"],
                            "runner": record["runner"],
                            "scenario_status": record["scenario_status"],
                            "duration_seconds": record["duration_seconds"]})
            print(f"[{len(results)}/{len(cases)}] {case['id']} {record['scenario_status']}", flush=True)
        summary_path = args.output_dir / "llm_visible_summary.json"
        summary = {
            "config": config.model_dump(mode="json"),
            "duration_seconds": perf_counter() - started,
            "cost_estimate_usd": str(sum(costs, Decimal(0))) if costs else None,
            "llm_calls_without_cost": unpriced,
            "results": results,
        }
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(summary_path)
        return

    record = run_case(cases[0])
    fields = (
        "scenario_id", "runner", "scenario_status", "result", "duration_seconds",
        "tool_calls", "steps", "llm_usage", "technical_errors", "tool_errors",
        "result_path", "evaluator_path", "trace_path",
    )
    print(json.dumps({key: record[key] for key in fields}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
