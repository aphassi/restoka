"""Fail-closed replay errors kept separate from model-provider failures."""


class ReplayAbort(RuntimeError):
    """Stop replay when a recorded interaction can no longer be used safely."""

    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category
        self.safe_message = message

