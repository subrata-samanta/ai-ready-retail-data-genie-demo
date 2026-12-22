"""Run Databricks SQL on Databricks, or on a local DuckDB file that stands in for it.

The agent always writes Databricks SQL. Both classes take it as is:
  * DatabricksWarehouse sends it to a SQL warehouse, as the signed-in user when a user token is given
  * DuckDBWarehouse compiles metric views (metric_views.py) and translates the dialect with sqlglot

Both cap the rows that leave the engine, stop slow queries, and keep short-lived results per user.
"""
from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from sqlglot import exp, parse_one

from . import metric_views
from .settings import Settings

DIALECT = "databricks"


class QueryError(RuntimeError):
    """The engine rejected or stopped the query. The message goes back to the model."""


@dataclass
class Result:
    columns: list[str]
    rows: list[tuple]
    truncated: bool = False
    seconds: float = 0.0

    def plain(self, limit: int | None = None) -> list[list]:
        """Rows with JSON-friendly values."""
        return [[_plain(v) for v in r] for r in self.rows[:limit]]


@dataclass
class ColumnInfo:
    name: str
    type: str = ""
    comment: str = ""


@dataclass
class ObjectInfo:
    comment: str = ""
    columns: list[ColumnInfo] = field(default_factory=list)
    parameters: list[ColumnInfo] = field(default_factory=list)         # functions only


def _plain(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v if v is None or isinstance(v, (str, int, float, bool)) else str(v)


def quote(name: str) -> str:
    return ".".join(f"`{p}`" for p in name.split("."))


class _Cache:
    """Results of the last few minutes. The key holds the user, so nobody sees rows another user may read."""

    def __init__(self, size: int = 256, ttl: float = 300):
        self.size, self.ttl, self.items, self.lock = size, ttl, OrderedDict(), threading.Lock()

    def get(self, key):
        with self.lock:
            hit = self.items.get(key)
            if hit and time.monotonic() - hit[0] < self.ttl:
                self.items.move_to_end(key)
                return hit[1]
        return None

    def put(self, key, value):
        with self.lock:
            self.items[key] = (time.monotonic(), value)
            while len(self.items) > self.size:
                self.items.popitem(last=False)


class Warehouse:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.cache = _Cache()

    def run(self, sql: str, limit: int | None = None, token: str | None = None) -> Result:
        """Run one checked Databricks SQL query. Never returns more than `limit` rows."""
        limit = limit or self.settings.row_limit
        key = (hashlib.sha256((token or "").encode()).hexdigest(), sql, limit)
        hit = self.cache.get(key)
        if hit:
            return hit
        tree = parse_one(sql, read=DIALECT)
        current = tree.args.get("limit")
        size = current.expression if current else None
        if not (isinstance(size, exp.Literal) and size.is_int and int(size.name) <= limit):
            tree = tree.limit(limit + 1)             # one extra row tells us the result was cut
        t0 = time.monotonic()
        columns, rows = self._execute(tree, limit + 1, token)
        result = Result(columns, rows[:limit], len(rows) > limit, time.monotonic() - t0)
        self.cache.put(key, result)
        return result

    def _execute(self, tree: exp.Expression, fetch: int, token: str | None):
        raise NotImplementedError

    def describe(self, name: str, kind: str) -> ObjectInfo:
        raise NotImplementedError

    def tables(self, schema: str) -> list[str]:
        """Full names of the tables in catalog.schema, for a space that lists a whole schema as catalog.schema.*"""
        raise NotImplementedError

    def values(self, table: str, column: str, limit: int) -> list[tuple[str, int]]:
        """Distinct values of a text column, most frequent first."""
        sql = (f"SELECT {quote(column)} AS v, COUNT(*) AS n FROM {quote(table)} WHERE {quote(column)} IS NOT NULL "
               f"GROUP BY {quote(column)} ORDER BY n DESC, v")
        return [(str(v), n) for v, n in self._execute(parse_one(sql, read=DIALECT).limit(limit), limit, None)[1]]


class DuckDBWarehouse(Warehouse):
    def __init__(self, settings: Settings):
        import duckdb
        super().__init__(settings)
        self.duckdb = duckdb
        # The file's stem is its catalog name in DuckDB, so freshcart.gold.dim_store resolves as on Databricks.
        # No reading of files or URLs from SQL, and no query can turn that back on.
        self.con = duckdb.connect(settings.duckdb_path, read_only=True,
                                  config={"enable_external_access": "false", "lock_configuration": "true"})
        self.specs = metric_views.load_specs(settings.metric_view_dir, settings.catalog)
        self.source_columns = {n: {c.name.lower() for c in self.describe(s["source"], "table").columns}
                               for n, s in self.specs.items()}

    def compile(self, tree: exp.Expression) -> str:
        return metric_views.compile_tree(tree, self.specs, self.source_columns).sql(dialect="duckdb")

    def _execute(self, tree, fetch, token):
        try:
            sql = self.compile(tree)
        except metric_views.MetricViewError as e:
            raise QueryError(str(e)) from e
        cur = self.con.cursor()                       # one cursor per query: safe across threads
        timer = threading.Timer(self.settings.query_timeout_s, cur.interrupt)
        timer.start()
        try:
            cur.execute(sql)
            return [d[0] for d in cur.description], cur.fetchmany(fetch)
        except self.duckdb.InterruptException as e:
            raise QueryError(f"The query ran longer than {self.settings.query_timeout_s:.0f} seconds and was stopped.") from e
        except self.duckdb.Error as e:
            raise QueryError(str(e).split("\n\nLINE")[0]) from e
        finally:
            timer.cancel()
            cur.close()

    def describe(self, name, kind):
        catalog, schema, obj = name.split(".")
        cur = self.con.cursor()
        if kind == "metric_view":
            spec = self.specs[name.lower()]
            return ObjectInfo(" ".join((spec.get("comment") or "").split()), [])
        if kind == "function":
            found = cur.execute("SELECT comment, parameters FROM duckdb_functions() WHERE database_name = ? AND schema_name = ? "
                                "AND function_name = ?", [catalog, schema, obj]).fetchall()
            if not found:
                raise QueryError(f"function {name} does not exist")
            text, params = found[0]
            comment, _, notes = (text or "").partition("\nParameters: ")
            args = ", ".join("NULL" for _ in params)
            cols = cur.execute(f'DESCRIBE SELECT * FROM "{catalog}"."{schema}"."{obj}"({args})').fetchall()
            return ObjectInfo(comment, [ColumnInfo(c[0], c[1]) for c in cols], [ColumnInfo(p, "", notes) for p in params])
        where = "WHERE database_name = ? AND schema_name = ? AND table_name = ?"
        found = cur.execute(f"SELECT comment FROM duckdb_tables() {where}", [catalog, schema, obj]).fetchall()
        if not found:
            raise QueryError(f"table {name} does not exist")
        cols = cur.execute(f"SELECT column_name, data_type, comment FROM duckdb_columns() {where} ORDER BY column_index",
                           [catalog, schema, obj]).fetchall()
        return ObjectInfo(found[0][0] or "", [ColumnInfo(n, t, c or "") for n, t, c in cols])


    def tables(self, schema):
        found = self.con.cursor().execute("SELECT table_name FROM duckdb_tables() WHERE database_name = ? AND schema_name = ? ORDER BY 1",
                                          schema.split(".")).fetchall()
        return [f"{schema}.{t}" for t, in found]


class DatabricksWarehouse(Warehouse):
    """A Databricks SQL warehouse. Needs DATABRICKS_HOST and DATABRICKS_WAREHOUSE_ID (set by Databricks Apps).

    With a user token every query runs as that user, so row filters, column masks and grants apply to each
    person. Without one it runs as the app's service principal or your own login (Databricks SDK auth).
    """

    def __init__(self, settings: Settings):
        import os

        from databricks import sql
        from databricks.sdk.core import Config
        super().__init__(settings)
        self.sql, self.config, self.schemas = sql, Config(), {}
        self.host = self.config.host.replace("https://", "").rstrip("/")
        self.path = f"/sql/1.0/warehouses/{os.environ['DATABRICKS_WAREHOUSE_ID']}"

    def _connect(self, token: str | None):
        auth = {"access_token": token} if token else {"credentials_provider": lambda: self.config.authenticate}
        return self.sql.connect(server_hostname=self.host, http_path=self.path, catalog=self.settings.catalog,
                                session_configuration={"STATEMENT_TIMEOUT": str(int(self.settings.query_timeout_s))}, **auth)

    def _execute(self, tree, fetch, token):
        return self._fetch(tree.sql(dialect=DIALECT), fetch, token)

    def _fetch(self, sql: str, fetch: int, token: str | None = None, params: dict | None = None):
        try:
            with self._connect(token) as con, con.cursor() as cur:
                cur.execute(sql, params)
                return [d[0] for d in cur.description], [tuple(r) for r in cur.fetchmany(fetch)]
        except self.sql.Error as e:
            raise QueryError(str(e).split("\nJVM stacktrace")[0][:2000]) from e

    def describe(self, name, kind):
        catalog, schema, obj = name.split(".")
        info, p = f"`{catalog}`.information_schema", {"s": schema, "o": obj}
        if kind == "function":
            _, rows = self._fetch(f"SELECT comment FROM {info}.routines WHERE routine_schema = :s AND routine_name = :o", 1, None, p)
            where = "WHERE specific_schema = :s AND specific_name = :o ORDER BY ordinal_position"
            _, args = self._fetch(f"SELECT parameter_name, data_type, comment FROM {info}.parameters {where}", 1000, None, p)
            _, cols = self._fetch(f"SELECT column_name, data_type, comment FROM {info}.routine_columns {where}", 1000, None, p)
            return ObjectInfo((rows[0][0] if rows else "") or "", [ColumnInfo(a, b, c or "") for a, b, c in cols],
                              [ColumnInfo(a, b, c or "") for a, b, c in args])
        found = self._schema(f"{catalog}.{schema}").get(name)
        if not found:
            raise QueryError(f"table {name} does not exist or the app cannot see it")
        return found

    def tables(self, schema):
        return [n for n, t in self._schema(schema).items() if not any("measure" in c.type.lower() for c in t.columns)]      # metric views are listed by name

    def _schema(self, schema: str) -> dict[str, ObjectInfo]:
        """Every table of a schema in two queries, however many there are. Read once, when a space is loaded."""
        if schema not in self.schemas:
            info, p = f"`{schema.split('.')[0]}`.information_schema", {"s": schema.split(".")[1]}
            _, rows = self._fetch(f"SELECT table_name, comment FROM {info}.tables WHERE table_schema = :s ORDER BY table_name", 100_000, None, p)
            found = {f"{schema}.{t}".lower(): ObjectInfo(c or "", []) for t, c in rows}
            _, rows = self._fetch(f"SELECT table_name, column_name, full_data_type, comment FROM {info}.columns WHERE table_schema = :s "
                                  "ORDER BY table_name, ordinal_position", 5_000_000, None, p)
            for t, name, kind, comment in rows:
                if f"{schema}.{t}".lower() in found:
                    found[f"{schema}.{t}".lower()].columns.append(ColumnInfo(name, kind, comment or ""))
            self.schemas[schema] = found
        return self.schemas[schema]


def open_warehouse(settings: Settings) -> Warehouse:
    if settings.warehouse == "databricks":
        return DatabricksWarehouse(settings)
    return DuckDBWarehouse(settings)
