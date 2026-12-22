"""Classify execution, independently of synthetic business fixtures."""


def classify(runner, source=None, models=(), *, replay=False):
    runner = str(runner).lower()
    if replay or source == "replay" or runner in ("replay", "llm_replay"):
        return "replay"
    if runner == "baseline":
        return "baseline"
    synthetic = ("mock", "fake", "scripted", "synthetic", "stub", "test", "controlled_budget")
    if any(str(value).lower().startswith(synthetic) for value in (runner, source, *models)):
        return "synthetic"
    if runner in ("llm", "hybrid") and source == "real":
        return "real"
    return "unknown"
