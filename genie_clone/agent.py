"""The agent: from a question to a checked, explained answer.

    understand -> find context -> write queries -> check, run, repair -> choose -> explain

Each step is described in genie_clone/docs/02-how-it-works.md. `Agent.ask` is a generator: it yields a Step for
every stage so the UI can show progress, a Preview as soon as rows exist, and the finished Answer last.
"""
from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import date

from sqlglot import exp, parse_one

from freshcart import config as demo

from . import compare, prompts
from .guard import DIALECT, Checked, check
from .index import Index, phrases_in
from .llm import LLM, LLMError, Usage, open_llm, parse_sql
from .settings import Settings
from .space import Space
from .store import Store
from .warehouse import QueryError, Result, Warehouse, open_warehouse

FIRST_ROUND = ("direct", "plan")                      # two independent attempts; if they agree, stop
SECOND_ROUND = ("decompose", "challenge")             # only when they do not
MAX_REPAIRS = 2


@dataclass
class Step:
    text: str


@dataclass
class Preview:
    """The chosen query and its rows, before the written summary is ready."""
    sql: str
    result: Result


@dataclass
class Candidate:
    strategy: str
    sql: str = ""
    problems: list[str] = field(default_factory=list)  # what is still wrong; empty means it passed every check
    result: Result | None = None
    repairs: int = 0

    @property
    def ran(self) -> bool:
        return self.result is not None


@dataclass
class Answer:
    kind: str                                         # data | clarify | unavailable | chat | error
    question: str
    text: str = ""
    sql: str = ""
    columns: list[str] = field(default_factory=list)
    rows: list[list] = field(default_factory=list)
    truncated: bool = False
    trusted: str = ""                                 # the verified query or function that answered, if any
    confidence: str = ""                              # high | medium | low
    why: str = ""                                     # the reason for that confidence, in plain words
    follow_ups: list[str] = field(default_factory=list)
    attempts: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    seconds: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


class Agent:
    def __init__(self, settings: Settings | None = None, warehouse: Warehouse | None = None, llm: LLM | None = None,
                 store: Store | None = None, rebuild_index: bool = False):
        self.settings = settings or Settings()
        self.warehouse = warehouse or open_warehouse(self.settings)
        self.llm = llm or open_llm(self.settings)
        self.store = store or Store(self.settings.store_url)
        self.pool = ThreadPoolExecutor(max_workers=self.settings.max_llm_calls, thread_name_prefix="agent")
        self.space = Space.load(self.settings, self.warehouse, self.store.knowledge())
        self.index = Index.open(self.space, self.warehouse, self.settings.index_dir, self.settings.max_values_per_column,
                                self.llm.embed, rebuild_index)
        self.lists = self.index.short_lists()
        shown = [o.prompt(self.lists) for o in self.space.objects.values()]
        self.fits = sum(map(len, shown)) <= self.settings.schema_budget
        self.shown_as: dict[tuple[str, str], list[str]] = {}         # stored column -> the fields that show its values
        for o in self.space.objects.values():
            for c in o.columns:
                self.shown_as.setdefault(c.base or (o.name, c.name), []).append(f"{o.name.rsplit('.', 1)[-1]}.{c.name}")
        self.static_context = prompts.system(self.space, list(self.space.objects.values()), self.lists, True) if self.fits else ""

    @property
    def today(self) -> str:
        if not self.settings.as_of_date and self.settings.warehouse == "duckdb":
            return demo.AS_OF_DATE.isoformat()        # the demo data stands still on this day
        return self.settings.as_of_date or date.today().isoformat()

    # ---- the question -----------------------------------------------------------------------
    def ask(self, question: str, history: list[dict] = (), token: str | None = None, thorough: bool = True, reuse: bool = True):
        """history: earlier turns as {question, sql, summary}. token: the user's Databricks token, if any.
        thorough=False writes one query instead of comparing several. reuse=False always writes SQL from scratch (benchmarks)."""
        t0, usage = time.monotonic(), Usage()
        try:
            answer = yield from self._ask(question.strip(), list(history), token, thorough, reuse, usage)
        except LLMError as e:
            answer = Answer("error", question, str(e))
        except QueryError as e:
            answer = Answer("error", question, f"The warehouse could not run the query: {e}")
        answer.usage, answer.seconds = usage.to_dict(), round(time.monotonic() - t0, 2)
        yield answer

    def answer(self, question: str, history: list[dict] = (), token: str | None = None, thorough: bool = True, reuse: bool = True) -> Answer:
        """ask() for callers that only want the end result."""
        for event in self.ask(question, history, token, thorough, reuse):
            pass
        return event

    def _ask(self, question, history, token, thorough, reuse, usage):
        # 1. A verified question, or one answered before on the same knowledge: no model needed to write SQL
        known = self._known_sql(question, history) if reuse else None
        if known:
            yield Step("Found a verified query for this question" if known[1] else "Reusing the query from an earlier identical question")
            return (yield from self._finish(question, Candidate("reused", known[0]), token, usage,
                                            "high", known[1] or "The same question was answered before with this query."))
        if not self.llm.ready:
            return Answer("unavailable", question, "No language model is connected, so I can only answer the verified questions:\n"
                          + "\n".join(f"- {e.question}" for e in self.space.examples if not e.params))

        # 2. Understand: route the question and make follow-ups stand on their own
        yield Step("Reading the question")
        values = self.index.match_values(phrases_in(question))
        context = self.static_context or self._context_for(question, values)
        plan = self.llm.json(context, prompts.UNDERSTAND.format(context=prompts.conversation(history, question, self.today, self._where(values))),
                             prompts.UNDERSTAND_SCHEMA, usage=usage)
        if plan["intent"] != "data" and plan["reply"]:
            return Answer(plan["intent"], question, plan["reply"])
        asked = plan["question"].strip() or question
        if any(not any(name.lower() in asked.lower() for name in [phrase, *names]) for phrase, names in _by_phrase(values).items()):
            asked = question                          # the rewrite lost a name the user typed: "only Canada" must stay about Canada
        if history and asked != question:
            yield Step(f"Understood as: {asked}")

        # 3. Context: stored values, similar verified queries, and (for large catalogs) the right tables
        entities = [e for e in plan["entities"] if e.strip()]
        values = self.index.match_values(entities or phrases_in(asked)) or values
        if values:
            yield Step("Found names like " + "; ".join(f"“{phrase}”: {', '.join(names[:3])}" for phrase, names in list(_by_phrase(values).items())[:3]))
        if not self.fits:
            context = self._context_for(" ".join([asked, *plan["search_terms"]]), values)
            yield Step(f"Picked {context.count('</table>') + context.count('</metric_view>') + context.count('</function>')} "
                       f"of {len(self.space.objects)} tables")
        prompt = prompts.question_context(asked, question, self.today, self._where(values), self._similar(asked),
                                          history[-1].get("sql", "") if history else "")

        # 4. Write queries in different ways, in parallel; stop early when independent attempts agree
        yield Step("Writing SQL")
        tried = self._attempts(FIRST_ROUND if thorough else FIRST_ROUND[:1], context, prompt, token, usage)
        chosen, confidence, why = self._vote(tried)
        if thorough and confidence != "high":
            yield Step("The first queries disagree, so I am trying two more ways" if sum(c.ran for c in tried) > 1
                       else "Trying two more ways to answer")
            tried += self._attempts(SECOND_ROUND, context, prompt, token, usage)
            chosen, confidence, why = self._vote(tried)
            if chosen and confidence == "low" and len(self._groups(tried)) > 1:
                yield Step("Comparing the different answers")
                chosen, confidence, why = self._judge(context, prompt, tried, usage)
        attempts = [{"strategy": c.strategy, "sql": c.sql, "problems": c.problems, "repairs": c.repairs, "ran": c.ran,
                     "rows": len(c.result.rows) if c.result else None, "chosen": c is chosen} for c in tried]
        if chosen is None:
            last = next((c for c in tried if c.problems), None)
            return Answer("error", asked, "I could not write a query that runs for this question. Try naming the measure, the period and the "
                          "level of detail you need." + (f"\n\nLast problem: {last.problems[0]}" if last else ""),
                          sql=last.sql if last else "", attempts=attempts)
        answer = yield from self._finish(asked, chosen, token, usage, confidence, why, attempts)
        if reuse and not history and answer.confidence == "high":
            self.store.remember_sql(self._key(question), chosen.sql)
        return answer

    # ---- context ----------------------------------------------------------------------------
    def _context_for(self, text: str, values: list[dict] = (), with_examples: bool = True) -> str:
        """For catalogs larger than the prompt budget: what similar examples use, then metric views and functions (their numbers are
        defined once, so they go before raw tables), then tables."""
        ranked = self.index.search("governed", text, 12) + self.index.search("table", text, 40)
        for i in self.index.search("example", text, 3) if with_examples else []:
            ranked = check(_literal(self.space.examples[int(i)]), self.space).objects + ranked
        ranked += [v["table"] for v in values]
        size, picked = 0, []
        for name in dict.fromkeys(ranked):
            o = self.space.objects.get(name)
            size += len(o.prompt(self.lists)) if o else 0
            if o and (size <= self.settings.schema_budget or not picked):
                picked.append(o)
        return prompts.system(self.space, sorted(picked, key=lambda o: o.name), self.lists, False)

    def _similar(self, question: str) -> str:
        if len(self.space.examples) <= prompts.STATIC_EXAMPLES:
            return ""                                 # they are all in the system prompt already
        return prompts.examples([self.space.examples[int(i)] for i in self.index.search("example", question, 5)])

    def _where(self, values: list[dict]) -> list[dict]:
        """Say which columns hold a matched value, including metric view fields that show the same column."""
        return [{**v, "where": " or ".join(self.shown_as.get((v["table"], v["column"]), [])[:4])} for v in values]

    def _key(self, question: str) -> str:
        words = " ".join(re.findall(r"[\w%]+", question.lower()))
        return f"{self.space.version}|{self.today}|{words}"

    def _known_sql(self, question: str, history: list[dict]) -> tuple[str, str] | None:
        """(sql, why it is trusted or ''). Only an identical question counts: 'last week' and 'last month' are near neighbours
        in meaning but have different answers. An earlier answer is reused only for a first question, since "and for Canada?"
        means something else in every conversation."""
        same = lambda a, b: re.findall(r"[\w%]+", a.lower()) == re.findall(r"[\w%]+", b.lower())      # noqa: E731
        for e in self.space.examples:
            if not e.params and same(e.question, question):
                return e.sql, f"Verified example query: {e.question}"
        sql = None if history else self.store.recall_sql(self._key(question))
        return (sql, "") if sql and check(sql, self.space, self.index).ok else None

    # ---- candidates -------------------------------------------------------------------------
    def _attempts(self, strategies, context, prompt, token, usage) -> list[Candidate]:
        return list(self.pool.map(lambda s: self._attempt(s, context, prompt, token, usage), strategies))

    def _attempt(self, strategy: str, context: str, prompt: str, token: str | None, usage: Usage) -> Candidate:
        """Write one query, then check, run and repair it until it passes or the repairs run out."""
        c, fallback = Candidate(strategy), None
        try:
            reply = self.llm.complete(context, prompts.generate(prompt, strategy), usage=usage)
            for c.repairs in range(MAX_REPAIRS + 1):
                sql = parse_sql(reply)
                if c.repairs and sql.strip() == c.sql.strip():
                    break                             # the model stands by its query
                c.sql = sql
                self._run(c, token)
                if not c.problems:
                    return c
                if c.ran and fallback is None:        # it runs but looks wrong: keep it in case the repair is worse
                    fallback = Candidate(strategy, c.sql, c.problems, c.result, c.repairs)
                if c.repairs < MAX_REPAIRS:
                    reply = self.llm.complete(context, prompts.repair(prompt, c.sql, c.problems), usage=usage)
        except LLMError as e:
            c.problems = c.problems or [str(e)]
        return c if c.ran or fallback is None else fallback

    def _run(self, c: Candidate, token: str | None) -> None:
        c.result = None
        checked: Checked = check(c.sql, self.space, self.index)
        c.sql, c.problems = checked.sql, checked.errors
        if checked.errors:
            return
        c.problems = checked.hints
        try:
            c.result = self.warehouse.run(c.sql, token=token)
        except QueryError as e:
            c.problems = c.problems + [f"The warehouse said: {e}"]
            return
        if compare.empty(c.result):
            c.problems = c.problems + ["The query ran but returned no data. Check the filter values and the period."]

    @staticmethod
    def _groups(tried: list[Candidate]) -> list[list[Candidate]]:
        """Candidates whose results say the same thing, largest group first. Clean candidates count before doubtful ones."""
        groups: list[list[Candidate]] = []
        for c in (c for c in tried if c.ran):
            home = next((g for g in groups if compare.agree(g[0].result, c.result)), None)
            home.append(c) if home else groups.append([c])
        return sorted(groups, key=lambda g: (-sum(not c.problems for c in g), -len(g)))

    def _vote(self, tried: list[Candidate]) -> tuple[Candidate | None, str, str]:
        groups = self._groups(tried)
        if not groups:
            return None, "", ""
        best = groups[0]
        clean = [c for c in best if not c.problems]
        pick = min(clean or best, key=lambda c: (not self._trusted(c.sql), len(c.result.columns), tried.index(c)))      # verified, else leanest
        ran = sum(len(g) for g in groups)
        runner_up = sum(not c.problems for c in groups[1]) if len(groups) > 1 else 0
        if len(clean) >= 2 and len(clean) > runner_up:
            return pick, "high", f"{len(clean)} of {ran} independently written queries gave this result."
        if len(tried) == 1:
            return pick, "medium" if clean else "low", "One query was written and passed every check." if clean else pick.problems[0]
        return pick, "low", pick.problems[0] if pick.problems else "The queries written for this question gave different results."

    def _judge(self, context, prompt, tried, usage) -> tuple[Candidate, str, str]:
        """Let the model compare one candidate per distinct result. Asked twice with the order reversed, because models favour
        what they read first; only a repeated choice counts."""
        reps = [min(g, key=lambda c: (bool(c.problems), len(c.result.columns))) for g in self._groups(tried)[:3]]
        orders = [reps, reps[::-1]]

        def decide(order):
            shown = [(c.sql, compare.preview(c.result, 12)) for c in order]
            try:
                reply = self.llm.json(context, prompts.judge(prompt, shown), prompts.JUDGE_SCHEMA, usage=usage, fast=False)
            except LLMError:
                return None, ""
            letter = re.search(r"\b([A-C])\b", reply["choice"].upper())
            i = ord(letter.group(1)) - 65 if letter else 99
            return (order[i] if i < len(order) else None), reply["reason"]

        (first, reason), (second, _) = self.pool.map(decide, orders)
        if first is not None and first is second:
            return first, "medium", f"The queries gave different results. This one was chosen after comparing them: {reason}"
        return reps[0], "low", "The queries gave different results and a comparison did not settle it. Check the SQL before you rely on this."

    # ---- the answer -------------------------------------------------------------------------
    def _finish(self, question, c: Candidate, token, usage, confidence, why, attempts=()):
        if c.result is None:
            c.result = self.warehouse.run(c.sql, token=token)
        yield Preview(c.sql, c.result)
        trusted = self._trusted(c.sql)
        if trusted:
            confidence, why = "high", trusted
        text, follow_ups = self._explain(question, c, usage)
        return Answer("data", question, text, c.sql, c.result.columns, c.result.plain(), c.result.truncated, trusted,
                      confidence, why, follow_ups, list(attempts))

    def _trusted(self, sql: str) -> str:
        """Why this SQL is verified, or ''. Decided by comparing queries, never by asking the model."""
        shape = _canonical(sql)
        for e in self.space.examples:
            if re.fullmatch(_template(e), shape):
                return f"Verified example query: {e.question}"
        tree = parse_one(sql, read=DIALECT)
        source = tree.args.get("from_")
        as_is = isinstance(tree, exp.Select) and all(isinstance(e, (exp.Star, exp.Column)) for e in tree.expressions)      # nothing computed or renamed
        plain = as_is and set(k for k, v in tree.args.items() if v) <= {"expressions", "from_", "order", "limit"}
        if plain and source and isinstance(source.this, exp.Table) and isinstance(source.this.this, exp.Func):
            return f"Trusted function: {source.this.this.name.lower()}"
        return ""

    def _explain(self, question: str, c: Candidate, usage: Usage) -> tuple[str, list[str]]:
        r = c.result
        if compare.empty(r):
            return "The query ran, but there is no data for this question. Check the period and the filters in the SQL.", []
        plain = f"The result has {len(r.rows):,}{'+' if r.truncated else ''} row{'s' if len(r.rows) != 1 else ''}."
        if not self.llm.ready:
            return plain, []
        note = " (the first rows; more exist, so do not state totals)" if r.truncated or len(r.rows) > 50 else ""
        prompt = prompts.respond(question, c.sql, compare.preview(r, 50), note, compare.extremes(r))
        context = self.static_context or prompts.RULES.format(title=self.space.title) + "\n\n" + self.space.instructions
        try:
            reply = self.llm.json(context, prompt, prompts.RESPOND_SCHEMA, usage=usage)
            wrong = ungrounded(reply["summary"], r, f"{question} {c.sql} {self.today}")
            if wrong:                                 # a number that is not in the result: ask once more, then leave the text out
                retry = f"{prompt}\n\nA draft used numbers that are not in the result: {', '.join(wrong)}. Use only numbers from the result."
                reply = self.llm.json(context, retry, prompts.RESPOND_SCHEMA, usage=usage)
                if ungrounded(reply["summary"], r, f"{question} {c.sql} {self.today}"):
                    return plain, reply["follow_ups"][:3]
        except LLMError:
            return plain, []                          # the rows are right; do not lose them over the wording
        return reply["summary"], reply["follow_ups"][:3]


def _by_phrase(values: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for v in values:
        out.setdefault(v["asked"], []).append(v["value"])
    return out


NUMBER = re.compile(r"(?<![\w.])[-−]?\$?\d+(?:,\d+)*(?:\.\d+)?\s?(?:%|[KMBkmb]\b|thousand\b|million\b|billion\b)?")
SCALE = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "b": 1e9, "billion": 1e9}


def ungrounded(text: str, r: Result, given: str) -> list[str]:
    """Numbers in the summary that the result (or the question) does not contain, allowing for rounding and percent."""
    have = [abs(float(v)) for row in r.plain() for v in row if isinstance(v, (int, float)) and not isinstance(v, bool)]
    for row in r.plain():
        have += [float(n) for v in row if isinstance(v, str) for n in re.findall(r"\d+(?:\.\d+)?", v)]
    have += [float(n) for n in re.findall(r"\d+(?:\.\d+)?", given)] + [float(len(r.rows)), float(len(r.columns))]
    wrong = []
    for raw in NUMBER.findall(text):
        body = re.sub(r"[^\d.]", "", raw).rstrip(".")
        unit = re.sub(r"[^a-z%]", "", raw.lower())
        if not body:
            continue
        value, digits = float(body), len(body.partition(".")[2])
        if not unit and digits == 0 and value <= 12:
            continue                                  # "top 3", "two of 5": counting words, not data
        scale = SCALE.get(unit, 1.0)
        targets = [h * 100 for h in have] + have if unit == "%" else have
        step = 0.5000001 * 10 ** -digits * scale
        trailing = 0.5 * 10 ** (len(body) - len(body.rstrip("0"))) if digits == 0 and scale == 1 else 0      # "about 12,800"
        if not any(abs(t - value * scale) <= max(step, trailing) for t in targets):
            wrong.append(raw.strip())
    return wrong


def _canonical(sql: str) -> str:
    try:
        return parse_one(sql, read=DIALECT).sql(dialect=DIALECT, normalize=True, comments=False)
    except Exception:                                 # noqa: BLE001  not parseable means not a verified query
        return ""


def _template(e) -> str:
    """A verified query as a pattern: its parameters match any literal, everything else must be identical."""
    pattern = re.escape(_canonical(e.sql))
    for p in e.params:
        pattern = pattern.replace(re.escape(f":{p['name']}"), r"(?:'(?:[^']|'')*'|-?\d+(?:\.\d+)?)")
    return pattern


def _literal(e) -> str:
    """A verified query with its default parameter values filled in."""
    sql = e.sql
    for p in e.params:
        value = str(p["default"])
        sql = re.sub(rf":{p['name']}\b", lambda _: value if re.fullmatch(r"-?\d+(\.\d+)?", value) else exp.Literal.string(value).sql(), sql)
    return sql
