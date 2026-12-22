"""Model configuration shared by the web and scheduler entry points."""

from os import environ

from common.performance_profile import measure

from llm.clients import ChatCompletionsClient
from llm.runner import LLMRunner
from llm.tokens import DEEPSEEK_MODEL, tokenizer_for_model


DEFAULT_MODE = "stub"


def configured_runner(mode, resources, *, stub_client, stub_token_counter, stub_name):
    if mode == "stub":
        client = stub_client()
        with measure("tokenizer.load"):
            counter = stub_token_counter()
        return LLMRunner(client, model=stub_name, model_version="stub", token_counter=counter)
    if mode != "deepseek":
        raise ValueError("Set RESTOKA_WEB_MODEL_MODE to stub or deepseek")

    model = environ.get("RESTOKA_LLM_MODEL", DEEPSEEK_MODEL)
    model_version = environ.get("RESTOKA_LLM_MODEL_VERSION", model)
    if not model.strip() or not model_version.strip():
        raise ValueError("Set a nonempty model and model version")
    client = ChatCompletionsClient.from_env()
    resources.callback(client.sdk.close)
    try:
        # Preflight the local tokenizer before a worker can claim any events.
        with measure("tokenizer.load"):
            counter = tokenizer_for_model(model)
    except Exception as exc:
        raise ValueError("Prepare the local model tokenizer as described in llm/README.md") from exc
    return LLMRunner(client, model=model, model_version=model_version, token_counter=counter)
