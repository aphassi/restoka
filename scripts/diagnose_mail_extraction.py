"""Make one explicit model request for a synthetic supplier reply."""

import argparse
from contextlib import closing
from datetime import datetime
import json
from os import environ

from harness.trace import TraceCollector
from llm.clients import ChatCompletionsClient
from llm.tokens import DEEPSEEK_MODEL
from runtime.mail_extraction import REASONING_EFFORTS, configured_extraction_client, extract


MATERIAL = "Краситель 7.0 (г)"
SAMPLE = (
    "Здравствуйте,\n"
    "Есть только 600 г красителя 7.0, стоить будет 3500 рублей или есть 700 г этого красителя, "
    "но стоить будет 5000 рублей. Стоимость доставки 1500 рублей. "
    "Можем доставить 600 г красителя к 23.12.2026 или 700 г красителя к 25.12.2026.\n"
    "Будете заказывать?"
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Authorize one paid model request")
    parser.add_argument("--model")
    parser.add_argument("--reasoning-effort", choices=REASONING_EFFORTS)
    parser.add_argument("--max-completion-tokens", type=int)
    args = parser.parse_args(argv)
    if not args.live:
        parser.error("--live is required to send the request")

    # Diagnostics go to stdout. Only the model endpoint is used.
    environ["RESTOKA_LANGFUSE_ENABLED"] = "0"
    environ.pop("RESTOKA_OTEL_OUTPUT", None)
    model = args.model or environ.get("RESTOKA_MAIL_LLM_MODEL") or environ.get("RESTOKA_LLM_MODEL") or DEEPSEEK_MODEL
    try:
        base = ChatCompletionsClient.from_env()
        with closing(base.sdk):
            client = configured_extraction_client(base, reasoning_effort=args.reasoning_effort,
                                                  max_completion_tokens=args.max_completion_tokens)
            trace = TraceCollector()
            with closing(client.sdk):
                options, reason = extract(client, model, None, SAMPLE, [MATERIAL],
                                          datetime.fromisoformat("2026-12-21T11:00:00+03:00"),
                                          "Europe/Moscow", trace=trace)
    except (RuntimeError, ValueError) as exc:
        parser.exit(2, f"Could not run extraction: {type(exc).__name__}. Check model credentials and settings.\n")

    span, = trace.spans
    settings = span["telemetry_metrics"]
    report = {
        "model": model, "status": span["status"], "error_code": reason,
        "duration_seconds": round(span["duration_seconds"], 3),
        "input_tokens": span.get("input_tokens"), "output_tokens": span.get("output_tokens"),
        "reasoning_tokens": settings.get("restoka.reasoning_tokens"),
        "response_chars": settings.get("restoka.response_chars"),
        "finish_reason": settings.get("restoka.finish_reason"),
        "provider_http_status": settings.get("restoka.provider_http_status"),
        "generation": {
            "reasoning_effort": settings["restoka.reasoning_effort"],
            "max_completion_tokens": settings["restoka.max_completion_tokens"],
            "temperature": settings["restoka.temperature"],
            "response_format": settings["restoka.response_format"],
            "timeout_seconds": client.timeout_seconds, "max_retries": client.max_retries,
        },
        "options": options,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if reason else 0


if __name__ == "__main__":
    raise SystemExit(main())
