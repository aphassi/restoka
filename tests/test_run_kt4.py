import json
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from evaluation.run_kt4 import main, summarize


def test_full_baseline_commands(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RESTOKA_OTEL_OUTPUT", raising=False)
    for split in ("visible", "hidden"):
        Path(f"eval_{split}.json").write_text("[]")
    monkeypatch.setattr("sys.argv", ["run_kt4", "--output-dir", "runs"])
    with patch("evaluation.run_kt4.subprocess.run") as run, patch(
        "evaluation.run_kt4.summarize", return_value={}
    ):
        main()
        assert len(run.call_args_list) == 2
        for call, (split, label) in zip(run.call_args_list, [
            ("visible", "visible"), ("hidden", "held-out")
        ]):
            cmd = call.args[0]
            assert cmd[1:3] == ["-m", "evaluation.compare"]
            assert cmd[cmd.index("--dataset") + 1] == f"eval_{split}.json"
            assert cmd[cmd.index("--split") + 1] == label
            assert cmd[cmd.index("--runner") + 1] == "baseline"
            assert cmd[cmd.index("--repeats") + 1] == "3"
            assert call.kwargs["check"]
            assert Path(call.kwargs["env"]["RESTOKA_OTEL_OUTPUT"]) == Path("runs") / split / "otel.jsonl"
        with pytest.raises(SystemExit):
            main()


@pytest.mark.parametrize("defect", ["missing_repeat", "duplicate_case", "evaluation_error"])
def test_summary_rejects_incomplete_runs(tmp_path, monkeypatch, defect):
    monkeypatch.chdir(tmp_path)
    data = b'[{"id":"a"},{"id":"b"}]'
    Path("eval_visible.json").write_bytes(data)
    run = dict(repeat=1, runner="baseline", scenarios_evaluated=2,
               evaluation_errors=int(defect == "evaluation_error"),
               results=json.loads(data))
    if defect == "duplicate_case":
        run["results"][1]["id"] = "a"
    report = dict(dataset_sha256=sha256(data).hexdigest(), dataset_split="visible",
                  planned_repeats=1, runs=[] if defect == "missing_repeat" else [run])
    path = Path("comparison.json")
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError):
        summarize(path, "visible", "baseline", 1)


@pytest.mark.parametrize("runner", ["llm", "both"])
def test_hidden_uses_visible_configuration(tmp_path, monkeypatch, runner):
    monkeypatch.chdir(tmp_path)
    for split in ("visible", "hidden"):
        Path(f"eval_{split}.json").write_text("[]")
    args = ["run_kt4", "--runner", runner, "--output-dir", "runs"]
    monkeypatch.setattr("sys.argv", args)
    with patch("evaluation.run_kt4.subprocess.run") as run, patch(
        "evaluation.run_kt4.summarize", return_value={}
    ):
        main()
        visible, hidden = (call.args[0] for call in run.call_args_list)
        assert "--freeze-from" not in visible
        assert Path(hidden[hidden.index("--freeze-from") + 1]) == Path("runs/visible/comparison.json")
        args[-1] = "separate"
        args.extend(["--split", "hidden"])
        with pytest.raises(SystemExit):
            main()
        Path("visible.json").write_text("{}")
        args.extend(["--freeze-from", "visible.json"])
        main()
        cmd = run.call_args.args[0]
        assert cmd[cmd.index("--freeze-from") + 1] == "visible.json"
