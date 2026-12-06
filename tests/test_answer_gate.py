"""CI gate: recall must not get worse at handing the model the right answer.

Runs benchmarks/answers/answer_gate.py (keyword search, deterministic, no network) and
compares with benchmarks/answers/baseline.json. If a change improves the scores, refresh
the baseline in the same pull request:

    python benchmarks/answers/answer_gate.py --write-baseline
"""

import importlib.util
from pathlib import Path

GATE = Path(__file__).resolve().parent.parent / "benchmarks" / "answers" / "answer_gate.py"


def _gate():
    spec = importlib.util.spec_from_file_location("answer_gate", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_answer_accuracy_and_tokens_are_not_worse_than_the_baseline():
    gate = _gate()
    import json

    baseline = json.loads(gate.BASELINE.read_text(encoding="utf-8"))
    result = gate.evaluate(baseline["filler"])
    assert result["questions"] == baseline["questions"], "questions changed: refresh the baseline"
    assert gate.regressions(result, baseline) == []


def test_the_gate_catches_a_regression():
    gate = _gate()
    baseline = {"kinds": {"update": {"accuracy": 1.0, "failed": []}}, "tokens_per_recall": 100.0}
    worse = {"kinds": {"update": {"accuracy": 0.5, "failed": ["payments API timeout"]}}, "tokens_per_recall": 120.0}
    problems = gate.regressions(worse, baseline)
    assert len(problems) == 2 and "payments API timeout" in problems[0] and "tokens" in problems[1]
