"""Answer-accuracy gate for recall: does what the model is given contain the right answer?

    python benchmarks/answers/answer_gate.py                 # print the scores
    python benchmarks/answers/answer_gate.py --check         # exit 1 if worse than baseline.json
    python benchmarks/answers/answer_gate.py --write-baseline

R@5 only asks whether a memory id came back. This asks what a model answering from the
recall would see: one database holds the labeled search set (benchmarks/search), the
scenarios in scenarios.json (facts saved over time through the save-time merge and
update) and filler notes; every question goes through compact recall, the hosted
recall path. A question passes when the recalled text contains every expected answer
and presents no stale value as current (an "[outdated: ...]" label is fine).

Deterministic and offline: keyword search unless --semantic, no model API calls, so it
runs in CI (tests/test_answer_gate.py) and fails the build when accuracy per kind drops
or tokens per recall rise by more than TOKEN_SLACK.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(REPO))

from cognicore.memory import compact_recall
from cognicore.memory.base import MemoryEntry, MemoryScope
from cognicore.memory.consolidate import remember
from cognicore.memory.sqlite_backend import SQLiteMemoryBackend

TOP_K = 5
FILLER = 1000
TOKEN_SLACK = 0.05  # tokens per recall may rise 5% before the gate fails
BASELINE = HERE / "baseline.json"
_FILLER_WORDS = (["quarterly report", "vendor contract", "travel booking", "office move", "hiring loop",
                  "budget sheet", "team offsite", "brand refresh", "survey results", "press kit"],
                 ["was postponed", "got approved", "needs a second look", "moved to next sprint", "was archived"],
                 ["after the sync", "per the director's note", "pending the vendor quote", "for Q3 planning"])


def _filler(n: int):
    rng = random.Random(11)
    return [f"Note {i}: the {rng.choice(_FILLER_WORDS[0])} {rng.choice(_FILLER_WORDS[1])} "
            f"{rng.choice(_FILLER_WORDS[2])}" for i in range(n)]


def _day(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%d").timestamp()


def _fact(text: str, when: float) -> MemoryEntry:
    return MemoryEntry(text=text, category="general", scope=MemoryScope.USER, scope_id="", timestamp=when)


def _passes(texts: list[str], answers: list[str], stale: list[str]) -> bool:
    blob = "\n".join(texts).lower()
    if not all(a.lower() in blob for a in answers):
        return False
    current = [t.lower() for t in texts if not t.startswith("[outdated")]
    return not any(s.lower() in t for s in stale for t in current)


def evaluate(filler: int = FILLER, provider=None) -> dict:
    search_set = json.loads((REPO / "benchmarks" / "search" / "search_set.json").read_text(encoding="utf-8"))
    scenarios = json.loads((HERE / "scenarios.json").read_text(encoding="utf-8"))
    questions = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        backend = SQLiteMemoryBackend(str(Path(tmp) / "answers.db"), provider=provider, publish_events=False)
        start = _day("2025-06-01")
        texts = {}
        for i, m in enumerate(search_set["memories"]):
            backend.store(_fact(m["text"], start + i))
            texts[m["id"]] = m["text"]
        for q in search_set["queries"]:
            questions.append({"q": q["q"], "kind": q["kind"], "answer": [texts[q["expect"]]], "stale": []})
        notes = [_fact(t, start + 100 + i) for i, t in enumerate(_filler(filler))]
        for at in range(0, len(notes), 500):
            backend.store_many(notes[at:at + 500])
        for scenario in scenarios["scenarios"]:
            for when, text in scenario["facts"]:
                remember(backend, _fact(text, _day(when)))
            questions.extend(scenario["questions"])

        per_kind: dict = {}
        token_total = 0
        for q in questions:
            results = compact_recall.compact_search(backend, q["q"], top_k=TOP_K)
            recalled = [r.entry.text for r in results]
            token_total += sum(compact_recall._cost(t) for t in recalled)
            k = per_kind.setdefault(q["kind"], {"n": 0, "ok": 0, "failed": []})
            k["n"] += 1
            if _passes(recalled, q["answer"], q["stale"]):
                k["ok"] += 1
            else:
                k["failed"].append(q["q"])
    kinds = {kind: {"accuracy": round(k["ok"] / k["n"], 3), "n": k["n"], "failed": k["failed"]}
             for kind, k in sorted(per_kind.items())}
    total = sum(k["n"] for k in per_kind.values())
    return {
        "filler": filler,
        "questions": total,
        "accuracy": round(sum(k["ok"] for k in per_kind.values()) / total, 3),
        "kinds": kinds,
        "tokens_per_recall": round(token_total / total, 1),
    }


def regressions(result: dict, baseline: dict) -> list[str]:
    """What got worse than the baseline: accuracy per kind, or tokens beyond TOKEN_SLACK."""
    problems = []
    for kind, base in baseline["kinds"].items():
        now = result["kinds"].get(kind)
        if now is None:
            problems.append(f"{kind}: questions missing")
        elif now["accuracy"] < base["accuracy"]:
            newly = sorted(set(now["failed"]) - set(base.get("failed", [])))
            problems.append(f"{kind}: accuracy {base['accuracy']} -> {now['accuracy']} (newly failing: {newly})")
    limit = baseline["tokens_per_recall"] * (1 + TOKEN_SLACK)
    if result["tokens_per_recall"] > limit:
        problems.append(f"tokens per recall {baseline['tokens_per_recall']} -> {result['tokens_per_recall']} "
                        f"(over the {TOKEN_SLACK:.0%} allowance)")
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="exit 1 if worse than baseline.json")
    ap.add_argument("--write-baseline", action="store_true", help="save this run as baseline.json")
    ap.add_argument("--filler", type=int, default=FILLER)
    args = ap.parse_args(argv)
    result = evaluate(args.filler)
    print(f"answer accuracy {result['accuracy']:.3f} over {result['questions']} questions, "
          f"{result['tokens_per_recall']} tokens per recall ({result['filler']} filler memories)")
    for kind, k in result["kinds"].items():
        print(f"  {kind:<10} {k['accuracy']:.3f}  (n={k['n']})" + (f"  failed: {k['failed']}" if k["failed"] else ""))
    if args.write_baseline:
        BASELINE.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {BASELINE.relative_to(REPO)}")
    if args.check:
        problems = regressions(result, json.loads(BASELINE.read_text(encoding="utf-8")))
        for p in problems:
            print("REGRESSION:", p)
        return 1 if problems else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
