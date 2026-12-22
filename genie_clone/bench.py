"""Score the agent on the space's benchmark questions by comparing results, not SQL text.

    python -m genie_clone bench                   # every benchmark, several queries per question
    python -m genie_clone bench --fast            # one query per question, to see what comparing several adds
    python -m genie_clone bench --min 0.9         # fail (exit code 1) below 90%: use it as a release gate

A question is correct when its rows equal the expected rows, whatever the row order, column order and column names.
Extra columns are allowed and counted apart. Verified queries are not reused, and questions that also appear among
the example queries are reported apart, because the model has seen their answer.
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .agent import Agent
from .compare import preview, same_result
from .warehouse import QueryError, Result


def grade(agent: Agent, item: dict, thorough: bool = True) -> dict:
    a = agent.answer(item["question"], thorough=thorough, reuse=False)
    want = agent.warehouse.run(item["sql"])
    got = Result(a.columns, [tuple(r) for r in a.rows], a.truncated)
    exact = a.kind == "data" and same_result(want, got)
    ok = exact or (a.kind == "data" and same_result(want, got, extra_columns=True))
    fewer = not ok and a.kind == "data" and bool(got.columns) and same_result(got, want, extra_columns=True)      # what it gave is right, but columns are missing
    for t in a.attempts:                              # which of the queries were right, whatever was chosen
        try:
            t["right"] = t["ran"] and same_result(want, agent.warehouse.run(t["sql"]), extra_columns=True)
        except QueryError:
            t["right"] = False
    key = lambda q: re.findall(r"\w+", q.lower())      # noqa: E731
    return {"question": item["question"], "correct": ok, "exact": exact, "fewer_columns": fewer, "kind": a.kind, "sql": a.sql,
            "expected_sql": item["sql"], "text": a.text, "confidence": a.confidence, "why": a.why, "seconds": a.seconds,
            "usage": a.usage, "attempts": a.attempts, "seen": any(key(e.question) == key(item["question"]) for e in agent.space.examples),
            "expected": preview(want, 5), "got": preview(got, 5)}


def run(agent: Agent, thorough: bool = True, workers: int = 4, only: str = "", show=print) -> list[dict]:
    items = [b for b in agent.space.benchmarks if only.lower() in b["question"].lower()]
    with ThreadPoolExecutor(workers) as pool:
        out = []
        for r in pool.map(lambda b: grade(agent, b, thorough), items):
            out.append(r)
            show(f"{'PASS' if r['correct'] else 'FAIL'}  {r['question'][:78]:<78} {r['confidence'] or r['kind']:<8} {r['seconds']:>6.1f}s")
        return out


def report(results: list[dict]) -> str:
    def rate(rows):
        return f"{sum(r['correct'] for r in rows)}/{len(rows)}" + (f" ({sum(r['correct'] for r in rows) / len(rows):.0%})" if rows else "")
    new = [r for r in results if not r["seen"]]
    high = [r for r in results if r["confidence"] == "high"]
    seconds = sorted(r["seconds"] for r in results)
    lines = [f"Correct, questions the model has not seen: {rate(new)}",
             f"Correct, questions that are also example queries: {rate([r for r in results if r['seen']])}",
             f"Counted as wrong only because columns are missing: {sum(r['fewer_columns'] for r in results)}",
             f"Correct among answers marked high confidence: {rate(high)}",
             f"The first query alone would have been right: {sum(r['attempts'][0]['right'] for r in results if r['attempts'])}/{len(results)}",
             f"At least one of the queries was right: {sum(any(t['right'] for t in r['attempts']) for r in results)}/{len(results)}",
             f"Median time {seconds[len(seconds) // 2]:.1f}s, model calls per question {sum(r['usage']['calls'] for r in results) / len(results):.1f}"]
    return "\n".join(lines)


def main(args) -> int:
    agent = Agent()
    t0 = time.time()
    results = run(agent, not args.fast, args.workers, args.only, lambda s: print(s, flush=True))
    if not results:
        print("No benchmark matches.")
        return 1
    print("\n" + report(results) + f"\nTotal {time.time() - t0:.0f}s, model {agent.settings.model or 'none'}")
    if args.out:
        Path(args.out).write_text(json.dumps(results, indent=1, default=str), encoding="utf-8")
    return 0 if sum(r["correct"] for r in results) / len(results) >= args.min else 1
