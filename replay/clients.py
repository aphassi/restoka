"""ModelClient-compatible recording and fail-closed replay clients."""
from __future__ import annotations

import copy
from typing import Any

from llm.clients import ModelTimeoutError
from .errors import ReplayAbort
from .runtime import active_session


class RecordedModelTimeout(ModelTimeoutError):
    """A source timeout reproduced locally without contacting a provider."""

    restoka_replay = True


class RecordedModelError(RuntimeError):
    """A source provider failure reproduced locally without contacting a provider."""

    restoka_replay = True


def _request(model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
             temperature: float) -> dict[str, Any]:
    return copy.deepcopy({
        "model": model, "messages": messages, "tools": tools, "temperature": temperature,
    })


class RecordingModelClient:
    """Record exactly what LLMRunner sends and receives at the ModelClient boundary."""

    def __init__(self, client):
        self.client = client

    @property
    def response_format(self):
        return getattr(self.client, "response_format", None)

    def complete(self, *, model: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]], temperature: float) -> dict[str, Any]:
        session = active_session()
        if session is None or not hasattr(session, "record_model"):
            raise RuntimeError("RecordingModelClient requires an active synthetic recording session")
        request = _request(model, messages, tools, temperature)
        try:
            response = self.client.complete(model=model, messages=messages, tools=tools,
                                            temperature=temperature)
        except Exception as error:
            session.record_model(request, error=error)
            raise
        session.record_model(request, response=response)
        return response


class ReplayModelClient:
    """Return only recorded responses; this class deliberately has no live-client fallback."""

    def __init__(self, response_format: dict[str, Any] | None = None):
        self.response_format = response_format

    def complete(self, *, model: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]], temperature: float) -> dict[str, Any]:
        session = active_session()
        if session is None or not hasattr(session, "replay_model"):
            raise ReplayAbort("replay_infrastructure_error", "Replay model client has no active session")
        outcome = session.replay_model(_request(model, messages, tools, temperature))
        if outcome[0] == "model_timeout":
            raise RecordedModelTimeout("Recorded model timeout")
        if outcome[0] == "model_error":
            raise RecordedModelError("Recorded model provider failure")
        return outcome[1]
