"""Paths to the datasets distributed with the evaluation tools."""

from pathlib import Path

DATASET_DIR = Path(__file__).resolve().with_name("datasets")
VISIBLE_DATASET = DATASET_DIR / "eval_visible.json"
HIDDEN_DATASET = DATASET_DIR / "eval_hidden.json"
DOUBLE_ANNOTATION = DATASET_DIR / "double_annotation_50.csv"
