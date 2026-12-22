"""Tests for genie_clone: the engine, the guard, search, the agent with a scripted model, the providers and the app.

No test calls a real model or a real Databricks workspace. The model is scripted, so these tests prove what the agent
does with good, bad and conflicting queries. They say nothing about how often a given model is right: that is what
`python -m genie_clone bench` measures.
"""
import json
import os
import re
import sys
import tempfile
import threading
import time
import types
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from freshcart import benchmarks as B                                    # noqa: E402
from freshcart.db import connect                                         # noqa: E402
from genie_clone import charts, index, prompts                           # noqa: E402
from genie_clone.agent import Agent, Preview, Step, ungrounded           # noqa: E402
from genie_clone.compare import same_result                              # noqa: E402
from genie_clone.guard import check                                      # noqa: E402
from genie_clone.llm import LLM, LLMError, open_llm, parse_json, parse_sql     # noqa: E402
from genie_clone.local_build import build                                # noqa: E402
from genie_clone.settings import Settings                                # noqa: E402
from genie_clone.space import Column, Object                             # noqa: E402
from genie_clone.store import Store                                      # noqa: E402
from genie_clone.warehouse import DatabricksWarehouse, QueryError, Result, open_warehouse     # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="genie-clone-"))
SALES, STOCK = "freshcart.semantic.sales_metrics", "freshcart.semantic.inventory_metrics"
_shared: dict = {}


def settings(**kw) -> Settings:
    base = dict(duckdb_path=str(TMP / "freshcart.duckdb"), index_dir=str(TMP), llm="none", warehouse="duckdb", as_of_date="")
    return Settings(**{**base, "store_url": f"sqlite:///{TMP}/{len(list(TMP.iterdir()))}-{os.urandom(4).hex()}.db", **kw})


def warehouse():
    if "w" not in _shared:
        build(str(TMP / "freshcart.duckdb"), verbose=False)
        _shared["w"] = open_warehouse(settings())
    return _shared["w"]


class Script(LLM):
    """A model that follows a script. sql: {strategy or 'repair': query, or a list used in turn}."""
    name = "script"

    def __init__(self, sql=None, plan=None, judge=None, summary="Done.", fail=()):
        super().__init__(settings())
        self.sql, self.plan, self.judge, self.summary, self.fail = sql or {}, plan or {}, judge, summary, fail
        self.calls, self.lock = [], threading.Lock()

    def _call(self, system, user, fast, schema):
        role = ("understand" if schema is prompts.UNDERSTAND_SCHEMA else "judge" if schema is prompts.JUDGE_SCHEMA else
                "respond" if schema is prompts.RESPOND_SCHEMA else
                "repair" if "This query was tried" in user else next(k for k, v in prompts.STRATEGIES.items() if user.endswith(v)))
        with self.lock:
            self.calls.append((role, system, user))
            n = sum(c[0] == role for c in self.calls) - 1
        if role in self.fail:
            raise LLMError("the model is down")
        if role == "understand":
            question = re.search(r"Last question: (.*)", user).group(1)
            reply = {"intent": "data", "question": question, "reply": "", "entities": [], "search_terms": [], **self.plan}
        elif role == "judge":
            reply = {"reason": "because", "choice": self.judge(user)}
        elif role == "respond":
            text = self.summary[min(n, len(self.summary) - 1)] if isinstance(self.summary, list) else self.summary
            reply = {"summary": text, "follow_ups": ["a?", "b?", "c?", "d?"]}
        else:
            q = self.sql[role]
            return f"```sql\n{q[min(n, len(q) - 1)] if isinstance(q, list) else q}\n```", (10, 5, 1)
        return json.dumps(reply), (10, 5, 1)

    def roles(self):
        return [c[0] for c in self.calls]


def agent(llm=None, **kw) -> Agent:
    w = warehouse()
    s = settings(**kw)
    return Agent(s, w, llm or LLM(s))


def raises(kind, fn):
    try:
        fn()
    except kind as e:
        return str(e)
    raise AssertionError(f"expected {kind.__name__}")


# ---- engine ------------------------------------------------------------------------------------------
def test_every_benchmark_and_example_gives_the_same_answer_as_the_reference_engine():
    w, con = warehouse(), connect()
    items = [(b["question"], b["expected_sql"], {}) for b in B.load_benchmarks() if b["expected_sql"]]
    items += [(e["title"], e["sql"], e["params"]) for e in B.load_examples()]
    assert len(items) == 23
    for question, sql, params in items:
        cols, rows = B.run_sql(con, sql, params)
        text = B.local_sql(sql)
        for k, v in params.items():
            text = text.replace(f":{k}", v if v.isdigit() else f"'{v}'")
        got = w.run(text)
        assert got.columns == cols and same_result(Result(cols, rows), got), question


def test_metric_view_queries_match_hand_written_sql():
    w = warehouse()
    base = "freshcart.gold.fct_inventory_daily f JOIN freshcart.gold.dim_date d ON f.snapshot_date = d.calendar_date JOIN freshcart.gold.dim_store s ON f.store_id = s.store_id"
    pairs = {
        # stock by week: the last day of each week, not a sum of days
        f"SELECT fiscal_week, region, MEASURE(on_hand_units) AS u, MEASURE(out_of_stock_days) AS o FROM {STOCK} GROUP BY ALL":
        f"""WITH x AS (SELECT d.fiscal_week, s.region, f.*, MAX(f.snapshot_date) OVER (PARTITION BY d.fiscal_week, s.region) AS last FROM {base})
            SELECT fiscal_week, region, SUM(CASE WHEN snapshot_date = last THEN on_hand_units END), SUM(CASE WHEN is_out_of_stock THEN 1 ELSE 0 END) FROM x GROUP BY 1, 2""",
        # the same with GROUP BY ordinals and an expression
        f"SELECT UPPER(region) AS r, MEASURE(on_hand_units) AS u FROM {STOCK} WHERE fiscal_week <= 30 GROUP BY 1":
        f"""WITH x AS (SELECT s.region, f.*, MAX(f.snapshot_date) OVER (PARTITION BY s.region) AS last FROM {base} WHERE d.fiscal_week <= 30)
            SELECT UPPER(region), SUM(on_hand_units) FROM x WHERE snapshot_date = last GROUP BY 1""",
        # ratio measures, HAVING and ORDER BY on measures, table alias
        f"SELECT m.region, MEASURE(gross_margin_pct) AS p FROM {SALES} m WHERE m.is_fiscal_ytd GROUP BY m.region HAVING MEASURE(net_sales) > 60000 ORDER BY MEASURE(net_sales)":
        """SELECT s.region, SUM(gross_margin_usd) / SUM(net_sales_amount_usd) FROM freshcart.gold.fct_sales_line f JOIN freshcart.gold.dim_date d ON f.sales_date = d.calendar_date
           JOIN freshcart.gold.dim_store s ON f.store_id = s.store_id WHERE d.is_fiscal_ytd GROUP BY 1 HAVING SUM(net_sales_amount_usd) > 60000""",
        # two metric views joined through CTEs
        f"""WITH a AS (SELECT region, MEASURE(net_sales) AS n FROM {SALES} WHERE is_last_completed_fiscal_week GROUP BY ALL),
                 b AS (SELECT region, MEASURE(on_hand_value) AS v FROM {STOCK} WHERE is_last_completed_fiscal_week GROUP BY ALL)
            SELECT a.region, n / v AS turn FROM a JOIN b ON a.region = b.region""":
        f"""SELECT a.region, n / v FROM (SELECT s.region, SUM(net_sales_amount_usd) AS n FROM freshcart.gold.fct_sales_line f JOIN freshcart.gold.dim_date d
              ON f.sales_date = d.calendar_date JOIN freshcart.gold.dim_store s ON f.store_id = s.store_id WHERE d.is_last_completed_fiscal_week GROUP BY 1) a
            JOIN (SELECT s.region, SUM(on_hand_value_usd) AS v FROM {base} WHERE f.snapshot_date = (SELECT MAX(calendar_date) FROM freshcart.gold.dim_date WHERE is_last_completed_fiscal_week)
              GROUP BY 1) b ON a.region = b.region""",
    }
    for metric, plain in pairs.items():
        a, b = w.run(metric), w.run(plain)
        assert a.rows and same_result(b, a), metric


def test_only_needed_joins_are_made_and_row_limits_hold():
    from sqlglot import parse_one
    w = warehouse()
    sql = w.compile(parse_one(f"SELECT region, MEASURE(net_sales) AS n FROM {SALES} GROUP BY ALL", read="databricks"))
    assert "dim_store" in sql and "dim_product" not in sql and "dim_date" not in sql
    r = w.run(f"SELECT product_name, sales_date, MEASURE(net_sales) AS n FROM {SALES} GROUP BY ALL", limit=50)
    assert len(r.rows) == 50 and r.truncated
    assert not w.run(f"SELECT region, MEASURE(net_sales) AS n FROM {SALES} GROUP BY ALL LIMIT 3").truncated


def test_the_warehouse_connection_cannot_write_or_read_files():
    w = warehouse()
    for sql in ("CREATE TABLE freshcart.gold.x AS SELECT 1", "SELECT * FROM read_csv('/etc/passwd')", "SET enable_external_access = true"):
        raises(w.duckdb.Error, lambda: w.con.cursor().execute(sql).fetchall())


def test_a_slow_query_is_stopped():
    s = settings(query_timeout_s=0.3)
    warehouse()
    slow = open_warehouse(s)
    sql = "SELECT COUNT(*) AS n FROM freshcart.gold.dim_date a, freshcart.gold.dim_date b, freshcart.gold.dim_date c WHERE a.fiscal_week + b.fiscal_week > c.fiscal_week"
    assert "stopped" in raises(QueryError, lambda: slow.run(sql))


def test_results_are_compared_by_content():
    a = Result(["region", "sales", "margin"], [("West", 10.0, 3.0), ("East", 20.0, 5.0)])
    assert same_result(a, Result(["m", "r", "s"], [(5.0000001, "East", 20.0), (3, "West", 10)]))             # any order, any names, rounding
    assert not same_result(a, Result(["region", "sales", "margin"], [("West", 20.0, 3.0), ("East", 10.0, 5.0)]))    # same numbers, wrong rows
    assert not same_result(a, Result(["region", "sales"], [("West", 10.0), ("East", 20.0)]), extra_columns=True)
    more = Result(["region", "sales", "units", "margin"], [("West", 10.0, 1, 3.0), ("East", 20.0, 2, 5.0)])
    assert same_result(a, more, extra_columns=True) and not same_result(a, more)
    names, zeros = [f"c{i}" for i in range(14)], (0,) * 12                      # many equal columns must not be tried in every order
    t0 = time.time()
    assert not same_result(Result(names, [(i, *zeros, i % 7) for i in range(700)]), Result(names, [(i, *zeros, (i + 1) % 7) for i in range(700)]))
    assert time.time() - t0 < 2


def test_the_summary_gets_the_lowest_and_highest_of_each_measure():
    from genie_clone.compare import extremes
    weeks = Result(["fiscal_week", "net_sales", "margin_pct"], [(1, 4808.03, 0.31), (2, None, 0.35), (3, 4200.86, 0.33)])
    assert extremes(weeks).splitlines() == ["net_sales: lowest 4,200.86 (fiscal_week 3), highest 4,808.03 (fiscal_week 1)",
                                            "margin_pct: lowest 0.31 (fiscal_week 1), highest 0.35 (fiscal_week 2)"]
    assert extremes(Result(weeks.columns, weeks.rows, truncated=True)) == "" == extremes(Result(["n"], [(1,), (2,), (3,)]))
    llm = Script({"direct": REGION})
    agent(llm).answer("Sales by region?", thorough=False)
    assert "net_sales: lowest" in str(llm.calls[-1])


# ---- guard -------------------------------------------------------------------------------------------
def test_guard_refuses_unsafe_and_wrong_queries_and_says_why():
    a = agent()
    cases = {
        "DROP TABLE freshcart.gold.dim_store": "exactly one SELECT", "SELECT 1; SELECT 2": "exactly one SELECT",
        "INSERT INTO freshcart.gold.dim_store SELECT * FROM freshcart.gold.dim_store": "exactly one SELECT",
        "WITH x AS (DELETE FROM freshcart.gold.dim_store) SELECT * FROM x": "",
        "SELECT * FROM freshcart.gold.fct_sales_line": "not part of this space", "SELECT * FROM parquet.`/tmp/x`": "not part of this space",
        "SELECT * FROM read_files('/etc/passwd')": "read_files", "SELECT http_request('x')": "http_request() is not allowed",
        "SELECT secret('a', 'b')": "secret() is not allowed", "SELECT ai_query('m', 'p')": "ai_query() is not allowed",
        "SELECT ai_classify(store_name, array('a')) AS x FROM freshcart.gold.dim_store": "Only plain read-only queries",
        "SELECT ai_similarity('a', 'b')": "Only plain read-only queries",
        "SELECT java_method('java.lang.Runtime', 'x')": "java_method() is not allowed", "SELEC 1": "Syntax error",
        "SELECT * FROM freshcart.information_schema.tables": "not part of this space",
        f"SELECT net_sales FROM {SALES}": "write MEASURE(net_sales)", f"SELECT SUM(net_sales) AS s FROM {SALES}": "write MEASURE(net_sales)",
        f"SELECT MEASURE(region) AS r FROM {SALES}": "is a field, not a measure", f"SELECT MEASURE(net_sale) AS n FROM {SALES}": "Did you mean net_sales",
        f"SELECT * FROM {SALES}": "SELECT * does not work", "SELECT * FROM freshcart.gold.dim_store": "hidden",
        f"SELECT m.region FROM {SALES} m JOIN freshcart.gold.dim_store s ON s.region = m.region": "cannot be joined directly",
        "SELECT comparable_from_fiscal_year FROM freshcart.gold.dim_store": "does not exist",
        "WITH a AS (SELECT store_name FROM freshcart.gold.dim_store) SELECT stre_name FROM a": "Did you mean store_name",
        "SELECT region FROM sales_metrics": f"full name {SALES}", f"SELECT MEASURE(net_sales) AS n FROM {SALES} WHERE region = :r": "read-only",
    }
    for sql, message in cases.items():
        c = check(sql, a.space, a.index)
        assert not c.ok and message in " ".join(c.errors), (sql, c.errors)
    for b in a.space.benchmarks:
        c = check(b["sql"], a.space, a.index)
        assert c.ok and not c.hints, (b["question"], c)
    ok = "SELECT s.store_name FROM freshcart.gold.dim_store s WHERE EXISTS (SELECT 1 FROM freshcart.gold.dim_store t WHERE t.region = s.region AND t.city = 'Boston')"
    assert check(ok, a.space, a.index).ok


def test_guard_flags_values_that_are_not_stored():
    a = agent()
    c = check(f"SELECT MEASURE(net_sales) AS n FROM {SALES} WHERE region = 'North East' AND category IN ('Snacks', 'Snaks')", a.space, a.index)
    assert c.ok and len(c.hints) == 2 and "'Northeast'" in c.hints[0] and "'Snacks'" in c.hints[1]


# ---- search ------------------------------------------------------------------------------------------
def test_misspelled_values_are_found():
    a = agent()
    for asked, column, value in [("Sales for the boston seaprt store this year", "store_name", "FreshCart Boston Seaport"),
                                 ("turnover in the north east last week", "region", "Northeast"), ("neighbourhood markets margin", "store_format", "Neighborhood Market"),
                                 ("dairy & egg sales", "department", "Dairy and Eggs"), ("stock in canda", "region", "Canada")]:
        found = a.index.match_values(index.phrases_in(asked))
        assert any(m["column"] == column and m["value"] == value for m in found), (asked, found)
    assert a.index.match_values(["zzqx"]) == []


def test_a_large_catalog_is_searched_and_the_needed_tables_reach_the_model():
    llm = Script({"direct": f"SELECT MEASURE(on_hand_units) AS u FROM {STOCK}", "plan": f"SELECT MEASURE(on_hand_units) AS u FROM {STOCK}"},
                 plan={"search_terms": ["stock", "inventory", "on hand"]})
    a = agent(llm, schema_budget=9000)
    for i in range(300):
        o = Object(f"freshcart.other.t{i}", "table", f"Payroll and shift records number {i}", [Column(f"c{j}", "STRING", "hours worked") for j in range(5)])
        a.space.objects[o.name] = o
    path = TMP / "big.db"
    index.build(path, list(a.space.objects.values()), a.space.examples, {}, embed=lambda texts: [[len(t), t.count("stock") * 50, 1] for t in texts])
    a.index, a.lists = index.Index(path, lambda texts: [[len(t), t.count("stock") * 50, 1] for t in texts]), {}
    a.fits, a.static_context = False, ""
    r = a.answer("How much stock do we have?")
    system = next(c[1] for c in llm.calls if c[0] == "direct")
    assert r.kind == "data" and STOCK in system and len(system) < 9000 + 8000 and system.count("<table") < 50


def test_a_space_can_list_a_whole_schema():
    import yaml
    raw = {"data_sources": {"tables": [{"identifier": "freshcart.gold.*"}, {"identifier": "freshcart.gold.dim_store", "description": ["Our stores."]}]}}
    path = TMP / "schema.yml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    objects = agent(space_file=str(path)).space.objects
    assert len(objects) == 7 and objects["freshcart.gold.dim_store"].comment == "Our stores." and objects["freshcart.gold.fct_sales_line"].columns


# ---- the agent ---------------------------------------------------------------------------------------
REGION = f"SELECT region, MEASURE(net_sales) AS net_sales FROM {SALES} WHERE is_last_completed_fiscal_week GROUP BY ALL"
WRONG = f"SELECT region, MEASURE(gross_sales) AS net_sales FROM {SALES} WHERE is_last_completed_fiscal_week GROUP BY ALL"
OTHER = f"SELECT region, MEASURE(gross_margin) AS net_sales FROM {SALES} WHERE is_last_completed_fiscal_week GROUP BY ALL"


def test_two_queries_that_agree_end_the_search():
    llm = Script({"direct": REGION, "plan": REGION.replace("SELECT region,", "SELECT region, MEASURE(units_sold) AS units,")})
    events = list(agent(llm).ask("Sales by region last week?"))
    a = events[-1]
    assert a.kind == "data" and a.confidence == "high" and a.columns == ["region", "net_sales"] and len(a.rows) == 5   # the leaner one
    assert sorted(llm.roles()) == ["direct", "plan", "respond", "understand"] and len(a.follow_ups) == 3
    assert any(isinstance(e, Step) for e in events) and isinstance(events[-2], Preview)
    assert a.usage == {"calls": 4, "input": 40, "cached": 20, "output": 4}


def test_a_majority_wins_when_the_first_two_disagree():
    a = agent(Script({"direct": WRONG, "plan": REGION, "decompose": REGION, "challenge": OTHER})).answer("Sales by region last week?")
    assert a.sql == REGION and a.confidence == "high" and "2 of 4" in a.why and len(a.attempts) == 4


def test_a_verified_query_wins_among_equal_results():
    verified = next(e for e in agent().space.examples if "net sales and margin by region" in e.question).sql
    lean = verified.replace("       MEASURE(gross_margin)     AS gross_margin,\n", "")
    assert lean != verified
    a = agent(Script({"direct": lean, "plan": verified})).answer("Net sales and margin for each region last week?")
    assert a.columns == ["region", "net_sales", "gross_margin", "gross_margin_pct"] and a.trusted


def test_the_benchmark_scores_rows_and_reports_missing_columns_apart():
    from genie_clone import bench
    item = {"question": "Net sales and margin % by region last week", "sql": REGION.replace("AS net_sales", "AS net_sales, MEASURE(gross_margin_pct) AS p")}
    lean, wrong = (bench.grade(agent(Script({"direct": q, "plan": q})), item) for q in (REGION, WRONG))
    assert not lean["correct"] and lean["fewer_columns"] and not wrong["correct"] and not wrong["fewer_columns"]
    good = bench.grade(agent(Script({"direct": item["sql"], "plan": item["sql"]})), item)
    assert good["correct"] and good["exact"] and "Correct, questions the model has not seen: 1/3 (33%)" in bench.report([lean, wrong, good])


def test_the_judge_decides_only_when_it_repeats_its_choice():
    sql = {"direct": WRONG, "plan": REGION, "decompose": OTHER, "challenge": "SELECT nothing FROM nowhere", "repair": "SELECT nothing FROM nowhere"}

    def by_content(user):
        blocks = re.findall(r"## ([A-C])\n```sql\n(.*?)\n```", user, re.S)
        return next(letter for letter, q in blocks if q == REGION)
    a = agent(Script(sql, judge=by_content)).answer("Sales by region last week?")
    assert a.sql == REGION and a.confidence == "medium" and "because" in a.why
    a = agent(Script(sql, judge=lambda user: "A")).answer("Sales by region last week?")          # always the first: position bias
    assert a.confidence == "low"


def test_problems_go_back_to_the_model_and_get_repaired():
    bad = REGION.replace("WHERE", "WHERE region = 'North East' AND")
    good = REGION.replace("WHERE", "WHERE region = 'Northeast' AND")
    llm = Script({"direct": bad, "repair": good})
    a = agent(llm).answer("Sales in the north east last week?", thorough=False)
    repair = next(c[2] for c in llm.calls if c[0] == "repair")
    assert a.sql == good and a.confidence == "medium" and a.attempts[0]["repairs"] == 1 and "Closest stored values: 'Northeast'" in repair
    llm = Script({"direct": "SELECT regon FROM freshcart.gold.dim_store", "repair": "SELECT regon FROM freshcart.gold.dim_store"})
    a = agent(llm).answer("Regions?", thorough=False)
    assert a.kind == "error" and "Did you mean region" in a.text and llm.roles().count("repair") == 1                 # no endless loop


def test_an_empty_result_is_questioned_not_presented():
    empty = REGION.replace("WHERE", "WHERE region = 'Canada' AND fiscal_year = 1999 AND")
    llm = Script({"direct": empty, "repair": empty})
    a = agent(llm).answer("Sales in Canada?", thorough=False)
    assert "returned no data" in next(c[2] for c in llm.calls if c[0] == "repair")
    assert a.kind == "data" and a.confidence == "low" and "no data" in a.text


def test_clarifications_follow_ups_and_failures():
    ask = Script(plan={"intent": "clarify", "reply": "Which period?"})
    a = agent(ask).answer("How is the Midwest doing?")
    assert (a.kind, a.text, ask.roles()) == ("clarify", "Which period?", ["understand"])
    llm = Script({"direct": REGION}, plan={"question": "Net sales by region last week"})
    a = agent(llm).answer("and by region?", [{"question": "What were total sales last week?", "sql": "SELECT 1 AS x", "summary": "It was $12,835."}], thorough=False)
    assert a.question == "Net sales by region last week"
    assert "It was $12,835." in llm.calls[0][2] and "SELECT 1 AS x" in llm.calls[1][2] and "The user typed: and by region?" in llm.calls[1][2]
    assert agent(Script(fail=("understand",))).answer("Sales?").kind == "error"
    a = agent(Script({"direct": REGION}, fail=("respond",))).answer("Sales by region?", thorough=False)
    assert a.kind == "data" and a.text == "The result has 5 rows."               # the rows survive a failed summary


def test_a_rewrite_that_loses_a_name_is_dropped():
    history = [{"question": "Net sales in the north east last week", "sql": "SELECT 1 AS x", "summary": ""}]
    canada = REGION.replace("GROUP BY", "AND region = 'Canada' GROUP BY")
    for rewrite, used in (("Net sales in the north east last week", "only Canada"), ("Net sales in Canada last week", "Net sales in Canada last week")):
        a = agent(Script({"direct": canada}, plan={"question": rewrite})).answer("only Canada", history, thorough=False)
        assert a.question == used and a.rows[0][0] == "Canada"


def test_numbers_in_the_summary_must_come_from_the_result():
    r = Result(["region", "sales", "pct"], [("Northeast", 5580.31, 0.35912), ("West", 940.2, -0.349)])
    for text in ("Northeast led with **$5,580** at 35.9%.", "About $5.6K, or 5,600", "West fell 34.9%", "The top 2 regions"):
        assert ungrounded(text, r, "2026") == [], text
    assert ungrounded("Together they sold $6,520, up 12.4% in 2026", r, "2026") == ["$6,520", "12.4%"]
    a = agent(Script({"direct": REGION}, summary=["Total was $99,999.", "Northeast sold $5,580."])).answer("Sales by region?", thorough=False)
    assert a.text == "Northeast sold $5,580."
    a = agent(Script({"direct": REGION}, summary="Total was $99,999.")).answer("Sales by region?", thorough=False)
    assert a.text == "The result has 5 rows."


def test_trusted_is_decided_by_the_query_and_earlier_answers_are_reused():
    a = agent()
    weekly = next(e for e in a.space.examples if "week by week" in e.question).sql
    filled = weekly.replace(":store_name", "'FreshCart Hartford West'").replace(":fiscal_year", "2025")
    assert a._trusted(filled) and a._trusted("SELECT * FROM freshcart.semantic.fn_like_for_like_sales(2026)")
    assert a._trusted("SELECT region, lfl_growth_pct FROM freshcart.semantic.fn_like_for_like_sales(2026) ORDER BY lfl_growth_pct DESC")
    assert not a._trusted("SELECT region, lfl_growth_pct * 2 AS g FROM freshcart.semantic.fn_like_for_like_sales(2026)")
    assert not a._trusted("SELECT region, net_sales_ly AS net_sales_ty FROM freshcart.semantic.fn_like_for_like_sales(2026)")
    assert not a._trusted(filled.replace("'FreshCart Hartford West'", "'x' OR 1 = 1")) and not a._trusted(filled.replace("transactions", "units_sold"))
    assert not a._trusted("SELECT * FROM freshcart.semantic.fn_like_for_like_sales(2026) WHERE region = 'West'")
    r = a.answer("what were net sales and margin by region last week")            # verified, no model
    assert r.trusted and r.confidence == "high" and len(r.rows) == 5
    assert a.answer("Something else?").kind == "unavailable"
    llm = Script({"direct": REGION, "plan": REGION})
    b = agent(llm)
    b.answer("Sales by region last week?")
    n = len(llm.calls)
    again = b.answer("sales by region, last week")
    assert again.sql == REGION and llm.roles()[n:] == ["respond"]


# ---- state -------------------------------------------------------------------------------------------
def test_users_only_reach_their_own_chats():
    s = Store(settings().store_url)
    a = agent().answer("What were net sales and margin by region last week?").to_dict()
    chat, message = s.save("ann@x.com", None, "q1", a)
    assert s.save("ann@x.com", chat, "q2", a)[0] == chat and len(s.messages(chat, "ann@x.com")) == 2
    assert s.messages(chat, "bob@x.com") == [] and s.conversations("bob@x.com") == []
    assert s.save("bob@x.com", chat, "q3", a)[0] != chat                          # cannot write into it either
    s.delete(chat, "bob@x.com")
    s.feedback(message, "bob@x.com", rating=-1)
    assert [m["rating"] for m in s.messages(chat, "ann@x.com")] == [0, 0]
    assert s.asked_since("ann@x.com", 60) == 2 and "rows" not in s.recent()[0]
    s.delete(chat, "ann@x.com")
    assert s.messages(chat, "ann@x.com") == [] and len(s.recent()) == 1


def test_a_verified_answer_becomes_knowledge():
    s = settings()
    store = Store(s.store_url)
    before = store.knowledge_stamp()
    store.add_knowledge("example", "Sales by region last week?", REGION, "ann")
    store.add_knowledge("instruction", "", "Peak weeks are fiscal weeks 42 to 48.", "ann")
    a = Agent(s, warehouse(), LLM(s), store)
    assert store.knowledge_stamp() != before and "Peak weeks" in a.static_context
    assert a.answer("Sales by region last week?").trusted == "Verified example query: Sales by region last week?"
    assert not settings(warehouse="databricks").can_edit("ann") and settings(editors="Ann@x.com").can_edit("ann@x.com")


# ---- providers ---------------------------------------------------------------------------------------
@contextmanager
def server(handler):
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            seen.append((self.path, dict(self.headers), body))
            status, kind, payload = handler(len(seen), self.path, body)
            self.send_response(status)
            self.send_header("content-type", kind)
            self.send_header("retry-after", "0")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}", seen
    finally:
        srv.shutdown()
        srv.server_close()


@contextmanager
def environment(**values):
    old = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in old.items():
            os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)


def test_openai_compatible_provider():
    def reply(n, path, body):
        if n == 1:
            return 429, "application/json", b"{}"                                 # busy: tried again
        if path.endswith("embeddings"):
            return 200, "application/json", json.dumps({"data": [{"index": 1, "embedding": [2]}, {"index": 0, "embedding": [1]}]}).encode()
        return 200, "application/json", json.dumps({"choices": [{"message": {"content": '{"reason": "r", "choice": "A"}'}}], "usage": {"prompt_tokens": 9, "completion_tokens": 2}}).encode()
    with server(reply) as (url, seen), environment(GENIE_LLM_API_KEY="k"):
        llm = open_llm(settings(llm="openai", llm_base_url=f"{url}/v1", model="big", fast_model="small", embed_model="e"))
        assert llm.json("sys", "user", prompts.JUDGE_SCHEMA, fast=True)["choice"] == "A"
        path, headers, body = seen[-1]
        assert path == "/v1/chat/completions" and headers["Authorization"] == "Bearer k" and body["model"] == "small" and len(seen) == 2
        assert body["response_format"]["json_schema"]["schema"] == prompts.JUDGE_SCHEMA and body["messages"][0] == {"role": "system", "content": "sys"}
        assert llm.embed(["a", "b"]) == [[1], [2]]
    assert "GENIE_LLM_BASE_URL" in raises(LLMError, lambda: open_llm(settings(llm="openai", model="m")))


def test_anthropic_provider():
    stop = {"reason": "end_turn"}

    def reply(n, path, body):
        events = [("message_start", {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": body["model"], "content": [],
                   "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 5, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0, "output_tokens": 1}}}),
                  ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                  ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "```sql\nSELECT 1\n```"}}),
                  ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                  ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop["reason"], "stop_sequence": None}, "usage": {"output_tokens": 7}}),
                  ("message_stop", {"type": "message_stop"})]
        return 200, "text/event-stream", "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events).encode()
    with server(reply) as (url, seen), environment(ANTHROPIC_API_KEY="test", ANTHROPIC_BASE_URL=url):
        llm = open_llm(settings(llm="auto", model="big-model", fast_model="fast-model"))
        from genie_clone.llm import Usage
        usage = Usage()
        assert parse_sql(llm.complete("sys", "user", usage=usage)) == "SELECT 1"
        path, headers, body = seen[-1]
        assert path.startswith("/v1/messages") and body["model"] == "big-model" and body["system"][0]["cache_control"] == {"type": "ephemeral"}
        assert body["output_config"] == {"effort": "medium"} and "temperature" not in body and usage.to_dict() == {"calls": 1, "input": 105, "cached": 100, "output": 7}
        llm.complete("sys", "user", fast=True, schema=prompts.JUDGE_SCHEMA)
        assert seen[-1][2]["model"] == "fast-model" and seen[-1][2]["output_config"]["format"]["schema"] == prompts.JUDGE_SCHEMA
        stop["reason"] = "refusal"
        assert "declined" in raises(LLMError, lambda: llm.complete("sys", "user"))


def test_reading_model_replies():
    assert parse_sql("1. plan\n```sql\nSELECT 1\n```\nthen\n```sql\nSELECT 2\n```") == "SELECT 2"
    assert parse_sql("SELECT a FROM b") == "SELECT a FROM b" and parse_sql("no idea") == ""
    assert parse_json('Sure:\n```json\n{"a": 1}\n```') == {"a": 1} and parse_json("nothing") is None and parse_json("{broken") is None


def test_databricks_warehouse_runs_as_the_user_and_leaves_metric_views_alone():
    """A stand-in for databricks-sql-connector records what would be sent to a SQL warehouse."""
    sent = []

    class Error(Exception):
        pass

    class Cursor:
        description = [("region",), ("n",)]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def execute(self, sql, params=None):
            sent[-1]["sql"] = sql

        def fetchmany(self, n):
            sql = sent[-1]["sql"]
            if ".tables WHERE" in sql:
                return [("Orders", "All orders"), ("kpis", None)]
            if ".columns WHERE" in sql:
                return [("Orders", "id", "bigint", "Order key"), ("Orders", "note", "string", None), ("kpis", "sales", "decimal(10,2) measure", None)]
            return [("West", 1)] * min(n, 8)

    class Connection(Cursor):
        def cursor(self):
            return Cursor()

    def connect_(**kw):
        sent.append(kw)
        return Connection()
    fake_sql = types.SimpleNamespace(connect=connect_, Error=Error)
    core = types.ModuleType("databricks.sdk.core")
    core.Config = lambda: types.SimpleNamespace(host="https://ws.example.com/", authenticate=lambda: {"Authorization": "Bearer app"})
    package = types.ModuleType("databricks")
    package.sql = fake_sql
    saved = {k: sys.modules.get(k) for k in ("databricks", "databricks.sdk", "databricks.sdk.core")}
    sys.modules.update({"databricks": package, "databricks.sdk": types.ModuleType("databricks.sdk"), "databricks.sdk.core": core})
    try:
        with environment(DATABRICKS_WAREHOUSE_ID="abc"):
            w = DatabricksWarehouse(settings(warehouse="databricks", query_timeout_s=60))
        sql = f"SELECT region, MEASURE(net_sales) AS n FROM {SALES} GROUP BY ALL"
        r = w.run(sql, limit=5, token="user-token")
        assert sent[0]["access_token"] == "user-token" and sent[0]["http_path"].endswith("/abc") and sent[0]["server_hostname"] == "ws.example.com"
        assert sent[0]["session_configuration"] == {"STATEMENT_TIMEOUT": "60"} and "MEASURE(net_sales)" in sent[0]["sql"] and sent[0]["sql"].endswith("LIMIT 6")
        assert len(r.rows) == 5 and r.truncated
        w.run(sql, limit=5, token="user-token")
        assert len(sent) == 1                                                     # same user: from memory
        w.run(sql, limit=5, token="other-token")
        assert len(sent) == 2                                                     # another user: runs with their own access
        w.run(sql, limit=5)
        assert "access_token" not in sent[2] and sent[2]["credentials_provider"]()() == {"Authorization": "Bearer app"}
        sent.clear()
        assert w.tables("main.shop") == ["main.shop.orders"] and w.describe("main.shop.orders", "table").comment == "All orders"
        assert [(c.name, c.comment) for c in w.describe("main.shop.orders", "table").columns] == [("id", "Order key"), ("note", "")]
        assert "main.shop.missing" in raises(QueryError, lambda: w.describe("main.shop.missing", "table"))
        assert len(sent) == 2                                                     # two queries for the whole schema
    finally:
        for k, v in saved.items():
            sys.modules.pop(k, None) if v is None else sys.modules.__setitem__(k, v)


# ---- charts and app ----------------------------------------------------------------------------------
def test_charts_follow_the_shape_of_the_data():
    import pandas as pd
    space = agent().space
    cases = [({"net_sales": [1.0]}, "tiles", ""), ({"region": ["a", "b"], "net_sales": [1.0, 2.0]}, "bar", "region"),
             ({"fiscal_week": [1, 2, 3, 4], "net_sales": [1.0, 2, 3, 4]}, "line", "fiscal_week"),
             ({"fiscal_year": [2025, 2026], "net_sales": [1.0, 2.0]}, "bar", "fiscal_year"),
             ({"department": ["g", "g"], "category": ["x", "y"], "net_sales": [1.0, 2.0]}, "bar", "category"),
             ({"region": ["a", "a"], "product_name": ["p", "q"], "store": ["s", "s"]}, "none", "")]
    for data, form, x in cases:
        df = pd.DataFrame(data)
        spec = charts.pick(df)
        assert (spec.form, spec.x) == (form, x), (data, spec)
        if form in ("bar", "line"):
            for dark in (False, True):
                charts.draw(df, spec, spec.measures[0], "currency", dark).to_dict()
    two = pd.DataFrame({"fiscal_week": [1, 1, 2, 2, 3, 3, 4, 4], "region": ["a", "b"] * 4, "net_sales": range(8)})
    assert charts.pick(two).series == "region"
    df = pd.DataFrame({"region": ["a"], "x": [0.123], "avg_basket": [27.3], "transactions": [5]})
    f = charts.formats(f"SELECT region, MEASURE(return_rate) AS x, MEASURE(average_basket_value) AS avg_basket, MEASURE(transactions) AS transactions FROM {SALES} GROUP BY ALL", list(df), df, space)
    assert f == {"x": "percentage", "avg_basket": "currency", "transactions": "whole"}
    assert charts.escape("**$5** ![x](https://evil.example/?d=5) <img src=x>") == r"**\$5** !\[x\](https://evil.example/?d=5) \<img src=x>"
    assert charts.show(12835.4, "currency", True) == "$12.8K" and charts.show(None, "number") == "–" and charts.show(-0.005, "percentage") == "-0.5%"


def test_the_app_answers_a_verified_question_and_takes_a_review_request():
    import streamlit as st
    from streamlit.testing.v1 import AppTest
    warehouse()
    env = {"GENIE_DUCKDB_PATH": str(TMP / "freshcart.duckdb"), "GENIE_INDEX_DIR": str(TMP), "GENIE_LLM": "none", "GENIE_STORE_URL": settings().store_url}
    with environment(**env):
        app = AppTest.from_file(str(ROOT / "genie_clone" / "app.py"), default_timeout=60).run()
        assert not app.exception and any("No language model" in i.value for i in app.info)
        app.chat_input[0].set_value("What were net sales and margin by region last week?").run()
        assert not app.exception, app.exception
        assert "The result has 5 rows." in [m.value for m in app.markdown] and any("MEASURE(gross_margin_pct)" in c.value for c in app.code)
        assert len(app.dataframe[0].value) == 5
        store = Store(env["GENIE_STORE_URL"])
        assert [m["question"] for m in store.recent()] == ["What were net sales and margin by region last week?"]
        next(b for b in app.button if b.label == "Ask for review").click().run()
        assert store.recent()[0]["review"] == "requested" and not app.exception
        app.session_state["pending"] = "How are we trading year to date versus last year?"       # as after an interrupted run: the question is still waiting
        app.run()
        assert store.recent()[0]["question"].startswith("How are we trading") and "pending" not in app.session_state and not app.chat_input[0].disabled
    with environment(**env, GENIE_QPM="0"):
        st.cache_resource.clear()                     # the app keeps its settings between runs
        app = AppTest.from_file(str(ROOT / "genie_clone" / "app.py"), default_timeout=60).run()
        app.chat_input[0].set_value("What were total sales last week?").run()
        assert "questions in the last minute" in app.warning[0].value and not app.chat_input[0].disabled and len(store.recent()) == 2
