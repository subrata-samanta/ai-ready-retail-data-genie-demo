"""Measure how the parts of the agent behave when things get large. No language model is needed.

    python -m genie_clone scale rows --size 100       benchmark queries on the facts repeated 100 times
    python -m genie_clone scale catalog --size 5000   are the right tables found among 5,000 others?
    python -m genie_clone scale values --size 1000000 are misspelled names found among a million?
    python -m genie_clone scale users --size 50       50 people asking at once; the model is a stand-in with a fixed delay

The extra tables and names are made up. They share words with the real ones on purpose, so the search has something to
confuse. Everything is written to a temporary folder and removed afterwards.
"""
from __future__ import annotations

import itertools
import json
import random
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from . import index as ix
from . import prompts
from .agent import Agent
from .guard import check
from .llm import LLM
from .settings import Settings
from .space import Column, Object
from .store import Store
from .warehouse import open_warehouse

SUBJECTS = """sales store product inventory promotion customer loyalty return basket margin supplier shipment invoice payroll shift energy
lease campaign click email ticket complaint recipe price competitor forecast budget ledger asset vehicle route delivery refund coupon
survey audit incident training visit weather traffic device sensor contract tender waste recall shelf planogram pallet dock""".split()
SHAPES = """daily weekly monthly history snapshot summary detail staging archive header line forecast target adjustment exception mapping
reference audit event score segment plan actual variance backup export""".split()
COLUMNS = """id code name status type region store_id product_id customer_id created_at updated_at amount quantity unit_cost currency
fiscal_week fiscal_year channel category source_system owner comment is_active start_date end_date score rate total""".split()


def _percentile(times: list[float], p: float) -> float:
    return sorted(times)[min(len(times) - 1, int(p * len(times)))]


def _line(label: str, times: list[float]) -> str:
    return f"{label}: median {_percentile(times, .5) * 1000:,.1f} ms, 95th percentile {_percentile(times, .95) * 1000:,.1f} ms"


def rows(settings: Settings, size: int, folder: Path) -> None:
    from .local_build import build
    path = folder / Path(settings.duckdb_path).name
    build(str(path), size)
    warehouse, times = open_warehouse(replace(settings, duckdb_path=str(path))), []
    for b in Agent(settings, llm=LLM(settings)).space.benchmarks:
        t = time.perf_counter()
        warehouse.run(b["sql"])
        times.append(time.perf_counter() - t)
        print(f"  {times[-1] * 1000:>8,.0f} ms  {b['question'][:90]}", flush=True)
    print(_line(f"{len(times)} benchmark queries, {size} copies of the facts, each run once", times))


def catalog(settings: Settings, size: int, folder: Path) -> None:
    agent, rng = Agent(settings, llm=LLM(settings)), random.Random(7)
    space, value_index = agent.space, agent.index
    asked = {" ".join(ix.words(b["question"])) for b in space.benchmarks}         # an example that is the question itself would be too easy
    space.examples = [e for e in space.examples if " ".join(ix.words(e.question)) not in asked]
    needed = [set(check(b["sql"], space).objects) for b in space.benchmarks]
    kinds = [(a, b, s) for a in SUBJECTS for b in SUBJECTS for s in SHAPES if a != b]
    for i, (a, b, shape) in enumerate(rng.sample(kinds, size)):
        kind = "table" if i % 20 else "metric_view"
        o = Object(f"freshcart.area_{i % 90}.{a}_{b}_{shape}", kind, f"{shape.capitalize()} records of {a} by {b}.",
                   [Column(c, "STRING", f"{c.replace('_', ' ')} of the {a}") for c in rng.sample(COLUMNS, 14)])
        space.objects[o.name] = o
    path, t = folder / "catalog.db", time.perf_counter()
    ix.build(path, list(space.objects.values()), space.examples, {})
    agent.index = ix.Index(path)
    print(f"Indexed {len(space.objects):,} tables in {time.perf_counter() - t:.1f}s ({path.stat().st_size / 1e6:.0f} MB)")

    for label, with_examples in (("Table descriptions alone", False), ("Descriptions and example queries", True)):
        found, times, sizes = 0, [], []
        for b, names in zip(space.benchmarks, needed):
            matched = value_index.match_values(ix.phrases_in(b["question"]))
            t = time.perf_counter()
            text = agent._context_for(b["question"], matched, with_examples)
            times.append(time.perf_counter() - t)
            sizes.append(len(text))
            missing = [n for n in names if f'name="{n}"' not in text]
            found += not missing
            if missing:
                print(f"  {label.lower()} missed {', '.join(missing)}: {b['question']}")
        print(f"{label}: every needed table reached the model for {found} of {len(needed)} questions, "
              f"with {_percentile(sizes, .5):,} characters of context. {_line('Search', times)}")


def _typo(text: str, rng: random.Random) -> str:
    i = rng.randrange(1, len(text) - 1)
    return rng.choice([text[:i] + text[i + 1:], text[:i] + text[i + 1] + text[i] + text[i + 2:], text[:i] + rng.choice("aeiorst") + text[i:]]).lower()


def values(settings: Settings, size: int, folder: Path) -> None:
    rng = random.Random(7)
    parts = ["".join(p) for p in itertools.product("BCDFGKLMNPRSTV", "aeiou", "lmnrst", ["ton", "field", "bury", "ville", "ford", "wick", "ham", "mere"])]
    names = list(dict.fromkeys(f"{rng.choice(parts)} {rng.choice(parts)} {rng.choice(['Market', 'Express', 'Foods', 'Depot'])}" for _ in range(int(size * 1.2))))[:size]
    path, t = folder / "values.db", time.perf_counter()
    ix.build(path, [], [], {("freshcart.gold.dim_store", "store_name"): [(n, 1) for n in names]})
    print(f"Indexed {len(names):,} values in {time.perf_counter() - t:.1f}s ({path.stat().st_size / 1e6:.0f} MB)")
    index, first, top, times = ix.Index(path), 0, 0, []
    for name in rng.sample(names, 60):
        t = time.perf_counter()
        hits = [m["value"] for m in index.match_values(ix.phrases_in(f"What did {_typo(name, rng)} sell last week?"))]
        times.append(time.perf_counter() - t)
        first, top = first + (hits[:1] == [name]), top + (name in hits)
    print(f"60 questions that each misspell one name: the right one came first {first / .6:.0f}% of the time and was among the 8 offered {top / .6:.0f}% of the time. {_line('Search', times)}")


class StandIn(LLM):
    """Not a model: waits like one, then returns the known query. It measures everything around the model, never accuracy."""
    def __init__(self, settings, answers: dict[str, str], delay: float):
        super().__init__(settings)
        self.answers, self.delay = answers, delay

    ready = True

    def _call(self, system, user, fast, schema):
        time.sleep(self.delay)
        question = next(q for q in self.answers if q in user)
        if schema is prompts.UNDERSTAND_SCHEMA:
            return json.dumps({"intent": "data", "question": question, "reply": "", "entities": [], "search_terms": []}), (0, 0, 0)
        if schema is prompts.RESPOND_SCHEMA:
            return json.dumps({"summary": "Done.", "follow_ups": []}), (0, 0, 0)
        return self.answers[question], (0, 0, 0)


def users(settings: Settings, size: int, folder: Path, delay: float = 2.0, each: int = 3) -> None:
    settings = replace(settings, store_url=f"sqlite:///{folder}/store.db")
    agent = Agent(settings, llm=LLM(settings))
    agent.llm = StandIn(settings, {b["question"]: b["sql"] for b in agent.space.benchmarks}, delay)
    agent.warehouse.cache.size = 0                    # every query really runs
    questions, store = agent.space.benchmarks, Store(settings.store_url)

    def person(n: int) -> list[float]:
        times, chat = [], None
        for i in range(each):
            q = questions[(n + i * 5) % len(questions)]["question"]
            a = agent.answer(q, reuse=False)
            assert a.kind == "data" and a.confidence == "high", a.text
            chat, _ = store.save(f"person{n}", chat, q, a.to_dict())
            times.append(a.seconds)
        return times
    t = time.perf_counter()
    with ThreadPoolExecutor(size) as pool:
        times = [s for r in pool.map(person, range(size)) for s in r]
    took = time.perf_counter() - t
    print(f"{size} people, {len(times)} questions, {settings.max_llm_calls} model calls at a time, {delay:.0f}s per call: "
          f"{len(times) / took * 60:.0f} questions a minute. Seconds per question: median {_percentile(times, .5):.1f}, "
          f"95th percentile {_percentile(times, .95):.1f}; three model calls in a row take {3 * delay:.0f}.")


def main(args) -> int:
    run, size = {"rows": (rows, 100), "catalog": (catalog, 5000), "values": (values, 1_000_000), "users": (users, 50)}[args.what]
    with tempfile.TemporaryDirectory(prefix="genie-scale-") as folder:
        run(Settings(), args.size or size, Path(folder))
    return 0
