"""LongMemEval retrieval through SQLiteMemoryBackend.search, no LLM.

    python benchmarks/longmemeval/sqlite_retrieval.py --dataset oracle --top-k 5 [--semantic]
        [--code-root PATH] [--limit N] [--out preds.jsonl]

For each question, the question's history is loaded into a fresh database in
windows of 5 turns overlapping by 2 (the multi-hop adapter's chunking), the
question is searched, and the top-k chunk texts are written as predictions in
the runner's format. Score them with the repo's own scorer:

    python benchmarks/longmemeval/analysis/eval_r5.py --preds preds.jsonl --oracle <dataset file>

--code-root imports cognicore from another checkout (e.g. a worktree of main),
so the same questions can be run against old and new code.
--semantic uses SentenceTransformerProvider; without it search is keyword only.
"""
import argparse
import json
import logging
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DATASETS = {
    "oracle": REPO / "benchmarks" / "data" / "longmemeval" / "longmemeval_oracle.json",
    "s": REPO / "benchmarks" / "data" / "longmemeval" / "longmemeval_s_cleaned.json",
}
WINDOW, OVERLAP = 5, 2


def chunks(item):
    turns = [t for session in item.get("haystack_sessions", []) for t in session]
    if not turns:
        return []
    fmt = lambda window: "\n".join(f"{t['role']}: {t['content']}" for t in window)  # noqa: E731
    if len(turns) < WINDOW:
        return [fmt(turns)]
    step = WINDOW - OVERLAP
    return [fmt(turns[i:i + WINDOW]) for i in range(0, len(turns) - WINDOW + 1, step)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", choices=DATASETS, default="oracle")
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--semantic", action="store_true")
    ap.add_argument("--code-root", help="checkout to import cognicore from (default: this repo)")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    sys.path.insert(0, str(Path(args.code_root).resolve() if args.code_root else REPO))
    logging.disable(logging.WARNING)
    from cognicore.memory.base import MemoryEntry
    from cognicore.memory.sqlite_backend import SQLiteMemoryBackend
    import cognicore.memory.sqlite_backend as backend_module
    print(f"cognicore from {Path(backend_module.__file__).parents[2]}")

    provider = None
    if args.semantic:
        from cognicore.memory.providers.sentence_transformers import SentenceTransformerProvider
        provider = SentenceTransformerProvider()

    data = json.loads(DATASETS[args.dataset].read_text(encoding="utf-8"))[: args.limit]
    search_ms = []
    started = time.time()
    with open(args.out, "w", encoding="utf-8") as out, \
            tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for n, item in enumerate(data, 1):
            backend = SQLiteMemoryBackend(str(Path(tmp) / f"q{n}.db"), provider=provider)
            texts = chunks(item)
            if texts:
                backend.store_many([MemoryEntry(text=t, category="history", timestamp=1000.0 + i)
                                    for i, t in enumerate(texts)])
            t0 = time.perf_counter()
            results = backend.search(item["question"], top_k=args.top_k)
            search_ms.append((time.perf_counter() - t0) * 1000)
            out.write(json.dumps({
                "question_id": item["question_id"],
                "_telemetry": {"retrieved_memories": [r.entry.text for r in results]},
            }) + "\n")
            if n % 25 == 0:
                print(f"  {n}/{len(data)}  ({time.time() - started:.0f}s)", flush=True)

    search_ms.sort()
    print(f"{len(data)} questions, search p50 {search_ms[len(search_ms) // 2]:.1f} ms, "
          f"p95 {search_ms[int(0.95 * (len(search_ms) - 1))]:.1f} ms, total {time.time() - started:.0f}s")


if __name__ == "__main__":
    main()
