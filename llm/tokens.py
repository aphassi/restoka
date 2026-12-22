"""Local input-token estimates for context limits and experiment metadata."""
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json
from os import getenv
from pathlib import Path


DEEPSEEK_MODEL = "deepseek-v4.1-flash-1017"
DEEPSEEK_TOKENIZER_REPO = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
DEEPSEEK_TOKENIZER_REVISION = "08c8657f02291e11b6f6b63e0e16014f8e748518"


def default_input_token_reserve(model):
    # Rounded up from the P95 residual in the full visible control series.
    return 500 if model == DEEPSEEK_MODEL else 0


@dataclass(frozen=True)
class ContextBudget:
    total: int = 20_000
    history: int = 4_000
    business_state: int = 6_000
    tool_results: int = 10_000
    input_reserve: int = 0

    def __post_init__(self):
        if any(type(n) is not int or n < 1
               for n in (self.total, self.history, self.business_state, self.tool_results)):
            raise ValueError("Context budgets must be positive token counts")
        if type(self.input_reserve) is not int or not 0 <= self.input_reserve < self.total:
            raise ValueError("Input reserve must be nonnegative and smaller than the total budget")


def tokenizer_for_model(model):
    return _load_tokenizer(model, getenv("RESTOKA_TOKENIZER_PATH"))


def tokenizer_identity(model):
    if path := getenv("RESTOKA_TOKENIZER_PATH"):
        return {"sha256": sha256(Path(path).read_bytes()).hexdigest()}
    if model == DEEPSEEK_MODEL:
        return {"repository": DEEPSEEK_TOKENIZER_REPO, "revision": DEEPSEEK_TOKENIZER_REVISION}
    return {"encoding": "o200k_base", "estimated": True}


@lru_cache(maxsize=8)
def _load_tokenizer(model, path):
    if path or model == DEEPSEEK_MODEL:
        from tokenizers import Tokenizer

        if path is None:
            from huggingface_hub import hf_hub_download

            path = hf_hub_download(DEEPSEEK_TOKENIZER_REPO, "tokenizer.json",
                                   revision=DEEPSEEK_TOKENIZER_REVISION, local_files_only=True)
        tokenizer = Tokenizer.from_file(path)
        tokenizer.no_truncation()
        tokenizer.no_padding()
        return lambda text: len(tokenizer.encode(text, add_special_tokens=False).ids)

    import tiktoken

    encoding = tiktoken.get_encoding("o200k_base")
    return lambda text: len(encoding.encode_ordinary(text))


def count_json_tokens(value, count):
    return count(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
