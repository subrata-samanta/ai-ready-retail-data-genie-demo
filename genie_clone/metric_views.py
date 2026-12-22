"""Compile queries on Unity Catalog metric views to plain SQL, for engines that have no MEASURE().

On Databricks this module is not used: the warehouse understands MEASURE() itself. On DuckDB it rewrites

    SELECT region, MEASURE(gross_margin_pct) AS margin
    FROM   freshcart.semantic.sales_metrics WHERE is_fiscal_ytd GROUP BY ALL

by reading the same YAML that defines the metric view on Databricks. Every SELECT whose source is a metric
view is rewritten in place, so CTEs, subqueries, HAVING, window functions and joins between CTEs all work.

  * the metric view becomes a subquery with only the fields, source columns and joins the query uses
  * MEASURE(x) becomes the measure's expression, with measures that use other measures expanded
  * a semi-additive measure (window: semiadditive: last) is summed only on the last date of each group
"""
from __future__ import annotations

from pathlib import Path

import yaml
from sqlglot import exp, parse_one

DIALECT = "databricks"


class MetricViewError(ValueError):
    """The query breaks a metric view rule. The message says how to fix it: the model reads it."""


def load_specs(directory: str | Path, catalog: str, source_catalog: str = "freshcart") -> dict[str, dict]:
    """{full metric view name: YAML definition}. One file per metric view, named after it."""
    specs = {}
    for path in sorted(Path(directory).glob("*.yaml")):
        text = path.read_text(encoding="utf-8").replace(f"{source_catalog}.", f"{catalog}.")
        spec = yaml.safe_load(text)
        spec["fields"] = {f["name"]: f for f in spec.get("fields") or spec.get("dimensions") or []}
        spec["measures"] = {m["name"]: m for m in spec.get("measures") or []}
        # PyYAML follows YAML 1.1, where an unquoted `on:` key is the boolean True
        spec["joins"] = [{**j, "on": j.get("on") or j.get(True)} for j in spec.get("joins") or []]
        specs[f"{catalog}.semantic.{path.stem}".lower()] = spec
    return specs


def table_name(table: exp.Table) -> str:
    return ".".join(p.name for p in table.parts).lower()


def base_column(spec: dict, field: str) -> tuple[str, str] | None:
    """The table and column a field comes from, or None when it is computed."""
    e = parse_one(spec["fields"][field]["expr"], read=DIALECT)
    if not isinstance(e, exp.Column):
        return None
    if not e.table or e.table == "source":
        return spec["source"].lower(), e.name
    join = next((j for j in spec["joins"] if j["name"] == e.table), None)
    return (join["source"].lower(), e.name) if join else None


def _measure(spec: dict, name: str, source_cols: set[str], alias: str, last: dict[str, str], depth: int = 0) -> exp.Expression:
    m = spec["measures"].get(name.lower())
    if m is None:
        raise MetricViewError(f"MEASURE({name}): {name} is not a measure. Measures: {', '.join(spec['measures'])}")
    if depth > 10:
        raise MetricViewError(f"measure {name} refers to itself")
    e = parse_one(m["expr"], read=DIALECT)
    for c in list(e.find_all(exp.Column)):
        if isinstance(c.parent, exp.Anonymous) and c.parent.name.lower() == "measure":
            continue                                                   # the name inside a nested MEASURE()
        name_ = f"__src_{c.name}" if c.name.lower() in source_cols else c.name
        c.replace(exp.column(name_, table=alias))
    window = (m.get("window") or [None])[0]
    if window:
        if window.get("range") != "current" or window.get("semiadditive") != "last":
            raise MetricViewError(f"measure {name}: only range: current / semiadditive: last is supported on DuckDB")
        order = window["order"]
        last[order] = f"__last_{order}"
        on_last_day = exp.EQ(this=exp.column(order, table=alias), expression=exp.column(last[order], table=alias))
        aggregates = list(e.find_all(exp.AggFunc))
        for a in aggregates:
            wrapped = exp.Filter(this=a.copy(), expression=exp.Where(this=on_last_day.copy()))
            if a is e:
                e = wrapped
            else:
                a.replace(wrapped)
    return _expand(e, spec, source_cols, alias, last, depth + 1)


def _expand(node: exp.Expression, spec: dict, source_cols: set[str], alias: str, last: dict, depth: int = 0) -> exp.Expression:
    def swap(n):
        if isinstance(n, exp.Anonymous) and n.name.lower() == "measure":
            arg = n.expressions[0] if n.expressions else None
            if not isinstance(arg, exp.Column):
                raise MetricViewError("MEASURE() takes the name of one measure, for example MEASURE(net_sales)")
            return exp.paren(_measure(spec, arg.name, source_cols, alias, last, depth))
        return n
    return node.transform(swap, copy=False)


def _group_dims(select: exp.Select, had_measure: set[int]) -> list[exp.Expression]:
    """The grouping expressions of a query on a metric view, with ordinals and aliases resolved."""
    group = select.args.get("group")
    items = select.expressions
    if group is None:
        return []
    if group.args.get("all") or not group.expressions:
        return [i.unalias().copy() for i in items if id(i) not in had_measure and i.find(exp.Column)]
    by_alias = {i.alias.lower(): i.unalias() for i in items if i.alias}
    out = []
    for g in group.expressions:
        if isinstance(g, exp.Literal) and g.is_int:
            g = items[int(g.name) - 1].unalias()
        elif isinstance(g, exp.Column) and not g.table and g.name.lower() in by_alias:
            g = by_alias[g.name.lower()]
        out.append(g.copy())
    return out


def _flatten(spec: dict, fields: set[str], source_cols: set[str]) -> exp.Select:
    """The metric view as a plain SELECT, with only the joins these fields need."""
    select, tables = exp.Select(), set()
    for f in sorted(fields):
        e = parse_one(spec["fields"][f]["expr"], read=DIALECT)
        for c in ([e] if isinstance(e, exp.Column) else e.find_all(exp.Column)):
            if not c.table:
                c.set("table", exp.to_identifier("source"))
            tables.add(c.table)
        select = select.select(exp.alias_(e, f), copy=False)
    for c in sorted(source_cols):
        select = select.select(exp.alias_(exp.column(c, table="source"), f"__src_{c}"), copy=False)
    if not select.expressions:
        select = select.select(exp.alias_(exp.Literal.number(1), "__one"), copy=False)
    conditions = {j["name"]: parse_one(j["on"], read=DIALECT) for j in spec["joins"]}
    size = -1
    while size != len(tables):                       # a join can depend on another join
        size = len(tables)
        for name in list(tables & conditions.keys()):
            tables |= {c.table for c in conditions[name].find_all(exp.Column) if c.table}
    select = select.from_(f"{spec['source']} AS source", dialect=DIALECT, copy=False)
    for j in spec["joins"]:
        if j["name"] in tables:
            select = select.join(exp.to_table(j["source"], alias=j["name"], dialect=DIALECT), on=conditions[j["name"]],
                                 join_type="left", copy=False)
    return select


def compile_tree(tree: exp.Expression, specs: dict[str, dict], source_columns: dict[str, set[str]]) -> exp.Expression:
    """Rewrite every SELECT on a metric view. source_columns: {metric view: lower-case columns of its source table}."""
    tree = tree.copy()
    for select in list(tree.find_all(exp.Select)):
        source = select.args.get("from_")
        table = source.this if source else None
        if not isinstance(table, exp.Table) or table_name(table) not in specs:
            continue
        name = table_name(table)
        spec, alias = specs[name], table.alias_or_name
        if select.args.get("joins"):
            raise MetricViewError(f"{table.name} is a metric view and cannot be joined directly. "
                                  "Aggregate it in a CTE first, then join the CTE.")
        last: dict[str, str] = {}
        had_measure = {id(i) for i in select.expressions
                       if any(a.name.lower() == "measure" for a in i.find_all(exp.Anonymous)) or i.find(exp.AggFunc)}
        dims = _group_dims(select, had_measure)
        for key in ("expressions", "having", "order", "qualify"):
            part = select.args.get(key)
            for node in part if isinstance(part, list) else [part] if part else []:
                _expand(node, spec, source_columns[name], alias, last)
        used_fields, used_source = set(last), set()
        for c in select.find_all(exp.Column):
            if c.table and c.table.lower() != alias.lower():
                continue
            if c.name.startswith("__src_"):
                used_source.add(c.name[len("__src_"):])
            elif c.name.lower() in spec["fields"]:
                used_fields.add(c.name.lower())
        inner = _flatten(spec, used_fields, used_source)
        if last:                                     # WHERE moves inside: the last date is the last one that passes it
            wrap = exp.select(exp.Star()).from_(inner.subquery(alias))
            for order, column in last.items():
                over = exp.Window(this=exp.Max(this=exp.column(order, table=alias)), partition_by=[d.copy() for d in dims] or None)
                wrap = wrap.select(exp.alias_(over, column))
            if select.args.get("where"):
                wrap.set("where", select.args["where"].pop())
            inner = wrap
        table.replace(inner.subquery(alias))
    return tree
