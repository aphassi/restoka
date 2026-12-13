"""Shared input for the purchase, lifecycle and idempotency integration tests."""
import json
import os
from pathlib import Path

import pytest


@pytest.fixture(name="fixture")
def purchase_fixture():
    """Use the same R-029 data as the three standalone test entry points."""
    if not os.environ.get("RESTOKA_DATABASE_URL"):
        pytest.skip("Requires the local PostgreSQL test database")
    dataset = Path(__file__).resolve().parents[1] / "eval_visible.json"
    cases = json.loads(dataset.read_text(encoding="utf-8-sig"))
    return next(case["fixture"] for case in cases if case["id"] == "R-029")
