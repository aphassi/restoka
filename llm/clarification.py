"""Text-only generation after the deterministic engine requests clarification."""

from dataclasses import dataclass
from hashlib import sha256
from time import perf_counter, time_ns

from harness.contracts import RunDeadlineExceeded, StepLimitExceeded
from .clients import ModelProviderError, ModelTimeoutError
from .runner import LLMRunner
from .tokens import count_json_tokens, tokenizer_for_model

CLARIFICATION_PROMPT = (
    "Сформулируй один короткий уточняющий вопрос на языке пользователя. "
    "Сохрани смысл базового вопроса. Не отвечай на запрос, не придумывай факты "
    "и не обещай выполнить действия. Верни только вопрос."
)
CLARIFICATION_VERSION = "clarification:" + sha256(CLARIFICATION_PROMPT.encode()).hexdigest()


@dataclass(frozen=True)
class ClarificationWriter:
    model: LLMRunner

    def __call__(self, context, text, fallback):
        messages = [
            {"role": "system", "content": CLARIFICATION_PROMPT},
            {"role": "assistant", "content": fallback.text},
            {"role": "user", "content": text},
        ]
        counter = self.model.token_counter or tokenizer_for_model(self.model.model)
        raw = count_json_tokens({"messages": messages, "tools": []}, counter)
        budget = self.model.context_budget
        estimate = raw + budget.input_reserve
        response = {}
        error = None
        question = None
        with context.trace.span("orchestrator.clarify", kind="orchestration",
                                telemetry_input={"phase": "clarify"}) as span:
            if estimate > budget.total:
                context.trace.event("context.limit", context_window={
                    "raw_estimated_input_tokens": raw, "estimated_input_tokens": estimate,
                    "input_token_reserve": budget.input_reserve, "limit_section": "total",
                })
                return self._result(fallback, status="context_limit")
            try:
                context.step()
            except (RunDeadlineExceeded, StepLimitExceeded):
                return self._result(fallback, status="execution_limit")
            started_ns = time_ns()
            started = perf_counter()
            try:
                response = self.model.client.complete(model=self.model.model, messages=messages,
                                                      tools=[], temperature=self.model.temperature)
            except ModelProviderError as exc:
                error = exc.code
            except ModelTimeoutError:
                error = "provider_timeout"
            duration = perf_counter() - started
            if error is None:
                question = clarification_text(response)
                if question is None:
                    error = "invalid_clarification"
            metrics = response.get("_restoka_metrics") or {}
            self.model._record_completion(context, response, duration, error_code=error, observation={
                "timestamps_ns": (started_ns, started_ns + int(duration * 1e9)),
                "input": {"phase": "clarify", "messages": len(messages), "available_tools": [],
                          "context_window": {"raw_estimated_input_tokens": raw, "estimated_input_tokens": estimate,
                                             "input_token_reserve": budget.input_reserve}},
                "output": {"has_text": question is not None},
                "ttft_seconds": metrics.get("ttft_seconds"),
            })
            span["telemetry_output"] = {"status": "fallback" if question is None else "generated"}
        return self._result(fallback, status="fallback" if question is None else "generated", question=question)

    @staticmethod
    def _result(fallback, *, status, question=None):
        return fallback.model_copy(update={"text": question or fallback.text,
                                           "metadata": {**fallback.metadata, "clarification_generation": status}})


def clarification_text(response):
    choices = response.get("choices") or []
    if not choices or choices[0].get("finish_reason") != "stop":
        return None
    message = choices[0].get("message") or {}
    content = message.get("content")
    if message.get("tool_calls") or message.get("refusal") or not isinstance(content, str):
        return None
    content = content.strip()
    return content if len(content) <= 240 and content.endswith("?") and len(content.splitlines()) == 1 else None
