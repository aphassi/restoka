"""Транспорт Chat Completions через OpenAI SDK."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from time import perf_counter
from typing import Any, Protocol

from openai import APIConnectionError, APIStatusError, APITimeoutError, LengthFinishReasonError, OpenAI

from .decision import FinalDecision


DIGITALOCEAN_ENDPOINT = "https://inference.do-ai.run/v1/chat/completions"


class ModelTimeoutError(RuntimeError):
    """Истекло время ожидания ответа от API модели."""


class ModelProviderError(RuntimeError):
    def __init__(self, code: str, message: str, http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


class ModelClient(Protocol):
    def complete(self, *, model: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]], temperature: float) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ChatCompletionsClient:
    api_key: str = field(repr=False)
    endpoint: str = DIGITALOCEAN_ENDPOINT
    timeout_seconds: float = 30.0
    max_completion_tokens: int = 1024
    stream: bool = False
    max_retries: int = 1
    structured_output: bool = False
    sdk: OpenAI | None = field(default=None, repr=False, compare=False)
    json_object: bool = False
    reasoning_effort: str | None = None

    def __post_init__(self):
        if not self.api_key.strip():
            raise ValueError("Model API key is required")
        if not self.endpoint.startswith(("https://", "http://127.0.0.1:")):
            raise ValueError("Model endpoint must use HTTPS (or loopback HTTP for testing)")
        if self.timeout_seconds <= 0 or self.max_completion_tokens < 1 or self.max_retries < 0:
            raise ValueError("Invalid model timeout, token limit or retry count")
        if self.sdk is None:
            base_url = self.endpoint.rstrip("/").removesuffix("/chat/completions")
            object.__setattr__(self, "sdk", OpenAI(
                api_key=self.api_key, base_url=base_url,
                timeout=self.timeout_seconds, max_retries=self.max_retries))

    @classmethod
    def from_env(cls) -> ChatCompletionsClient:
        key = (os.environ.get("RESTOKA_LLM_API_KEY") or os.environ.get("DIGITALOCEAN_TOKEN")
               or os.environ.get("DIGITAL_OCEAN_API_KEY"))
        if not key:
            raise RuntimeError("Set RESTOKA_LLM_API_KEY in your local environment")
        return cls(
            api_key=key,
            endpoint=os.environ.get("RESTOKA_LLM_ENDPOINT", DIGITALOCEAN_ENDPOINT),
            timeout_seconds=float(os.environ.get("RESTOKA_LLM_TIMEOUT_SECONDS", "30")),
            max_completion_tokens=int(os.environ.get("RESTOKA_MAX_COMPLETION_TOKENS", "1024")),
            stream=os.environ.get("RESTOKA_LLM_STREAM", "0").lower() in ("1", "true", "yes"),
            max_retries=int(os.environ.get("RESTOKA_LLM_MAX_RETRIES", "1")),
            structured_output=os.environ.get("RESTOKA_LLM_JSON_SCHEMA") == "1",
        )

    def complete(self, *, model: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]], temperature: float) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model, "messages": messages, "temperature": temperature,
            "max_completion_tokens": self.max_completion_tokens,
        }
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        if response_format := self.response_format:
            payload["response_format"] = response_format
        started = perf_counter()
        first_token = None
        try:
            if self.stream:
                with self.sdk.chat.completions.stream(**payload, stream_options={"include_usage": True}) as stream:
                    for event in stream:
                        if first_token is None and event.type == "chunk" and any(
                            choice.delta.content or choice.delta.refusal or any(
                                call.function and (call.function.name or call.function.arguments)
                                for call in choice.delta.tool_calls or ()
                            ) for choice in event.chunk.choices
                        ):
                            first_token = perf_counter() - started
                    reply = stream.get_final_completion()
            else:
                reply = self.sdk.chat.completions.create(**payload)
        except LengthFinishReasonError as exc:
            reply = exc.completion
        except APITimeoutError:
            raise ModelTimeoutError("Model provider network timeout") from None
        except APIStatusError as exc:
            code = {401: "provider_access_denied", 403: "provider_access_denied",
                    402: "provider_payment_required", 429: "provider_rate_limited"}.get(
                        exc.status_code, "provider_http_error")
            if exc.status_code == 429 and exc.response.headers.get("x-ratelimit-remaining-tokens-per-day") == "0":
                code = "provider_daily_token_quota"
            raise ModelProviderError(code, f"Model provider HTTP status {exc.status_code}", exc.status_code) from None
        except APIConnectionError:
            raise ModelProviderError("provider_connection_error", "Model provider network error") from None
        answer = reply.model_dump(exclude_none=True)
        if self.stream:
            # The SDK can emit an accumulated snapshot after an early EOF.
            # Let the runner recover, but never execute its incomplete calls.
            for choice in answer.get("choices", []):
                if not choice.get("finish_reason"):
                    choice["finish_reason"] = "length"
                # The SDK may keep the chunk index on completed tool calls.
                for tool_call in choice["message"].get("tool_calls") or []:
                    tool_call.pop("index", None)
            answer["_restoka_metrics"] = {"ttft_seconds": first_token, "streamed": True}
        return answer

    @property
    def response_format(self) -> dict[str, Any] | None:
        if self.json_object:
            return {"type": "json_object"}
        return FinalDecision.response_format() if self.structured_output else None
