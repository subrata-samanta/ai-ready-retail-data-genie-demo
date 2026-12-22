"""Check a query before it runs: is it safe, does it only use this space, and does it follow the data's rules?

Every check is deterministic and needs no model. Errors stop the query. Hints do not, but both go back to the
model with a suggested fix, which repairs most mistakes without spending a warehouse query on them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import get_close_matches

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from .index import Index
from .metric_views import table_name
from .space import Object, Space

DIALECT = "databricks"

# Functions sqlglot does not know are refused unless listed here. Databricks has functions that read files, call URLs,
# reveal secrets or run code (read_files, http_request, secret, java_method, ai_query ...): an allowlist keeps them all out.
KNOWN_SAFE = set("""measure percentile percentile_approx approx_percentile median mode kurtosis skewness make_date make_timestamp
date_part dayname monthname weekday weekofyear dayofweek dayofyear last_day next_day add_months months_between date_format
from_unixtime unix_timestamp to_unix_timestamp format_number format_string printf width_bucket try_add try_subtract try_multiply
try_sum try_avg try_to_number try_to_timestamp bround positive negative nvl2 zeroifnull nullifzero equal_null any_value bool_and
bool_or every some count_if regr_slope regr_r2 regr_intercept sequence slice array_size cardinality named_struct struct
split_part char_length character_length left right lpad rpad ltrim rtrim btrim overlay translate soundex levenshtein collate
listagg string_agg hour minute second quarter year month day week extract to_char to_varchar pmod div cbrt""".split())
# Functions sqlglot does know by name are fine, except the ones that call a model or reach files (ai_classify, ml_predict ...).
RISKY = tuple(f for f in exp.ALL_FUNCTIONS if re.match(
    r"(AI|ML)[A-Z]|Read|ToFile|Predict|VectorSearch|FeaturesAtTime|Generate(Text|Table|Embedding|Bool|Int|Double)$", f.__name__))
REFUSED = (exp.DML, exp.DDL, exp.Command, exp.Into, exp.Placeholder, exp.Parameter, exp.SessionParameter, *RISKY)


@dataclass
class Checked:
    sql: str
    errors: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    objects: list[str] = field(default_factory=list)  # space objects the query reads

    @property
    def ok(self) -> bool:
        return not self.errors


def check(sql: str, space: Space, index: Index | None = None) -> Checked:
    sql = sql.strip().rstrip(";").strip()
    out = Checked(sql)
    try:
        trees = [t for t in sqlglot.parse(sql, read=DIALECT) if t]
    except sqlglot.errors.SqlglotError as e:
        first = e.errors[0] if getattr(e, "errors", None) else {}
        near = f" near '{first.get('highlight')}'" if first.get("highlight") else ""
        out.errors.append(f"Syntax error{near}: {first.get('description') or str(e)[:300]}")
        return out
    if len(trees) != 1 or not isinstance(trees[0], exp.Query):
        out.errors.append("Write exactly one SELECT statement (WITH ... SELECT is fine).")
        return out
    tree = trees[0]
    bad = next((n for n in tree.walk() if isinstance(n, REFUSED)), None)
    if bad is not None:
        out.errors.append(f"Only plain read-only queries are allowed; remove {bad.sql(dialect=DIALECT)[:80]}")
        return out
    functions = {o.name.rsplit(".", 1)[-1] for o in space.objects.values() if o.kind == "function"}
    for f in tree.find_all(exp.Anonymous, exp.AnonymousAggFunc, exp.Secret):
        name = "secret" if isinstance(f, exp.Secret) else f.name.lower()
        if name not in KNOWN_SAFE and name not in functions:
            out.errors.append(f"Function {name}() is not allowed. Use standard SQL functions.")
    try:
        scopes = traverse_scope(tree)
    except sqlglot.errors.SqlglotError as e:
        out.errors.append(f"Cannot resolve the query: {e}")
        return out
    for scope in scopes:
        _check_scope(scope, space, index, out)
    out.errors, out.hints = list(dict.fromkeys(out.errors)), list(dict.fromkeys(out.hints))
    out.objects = list(dict.fromkeys(out.objects))
    return out


def _source(source, space: Space, out: Checked) -> Object | set[str] | None:
    """What a FROM item offers: a space object, the column names of a subquery, or None when unknown."""
    if isinstance(source, Scope):
        names = {n.lower() for n in source.expression.named_selects}
        return None if "*" in names or not isinstance(source.expression, exp.Query) else names
    if not isinstance(source, exp.Table):
        return None
    if isinstance(source.this, exp.Func):             # a table function
        full = ".".join([p.name for p in (source.args.get("catalog"), source.args.get("db")) if p] + [source.this.name]).lower()
        found = space.find(full)
        if not found or found.kind != "function":
            out.errors.append(f"Table function {full}() is not part of this space.")
            return None
    else:
        full = table_name(source)
        found = space.find(full)
        if not found or found.kind == "function":
            near = get_close_matches(full, space.objects, n=1, cutoff=0.5)
            out.errors.append(f"Table {full} is not part of this space." + (f" Did you mean {near[0]}?" if near else "")
                              + f" Available: {', '.join(list(space.objects)[:12])}")
            return None
        if full != found.name:
            out.errors.append(f"Write the full name {found.name} instead of {full}.")
    out.objects.append(found.name)
    return found


def _check_scope(scope: Scope, space: Space, index: Index | None, out: Checked) -> None:
    select = scope.expression
    if not isinstance(select, exp.Select):
        return
    sources = {name.lower(): _source(s, space, out) for name, s in scope.sources.items()
               if not (isinstance(s, Scope) and s.is_cte and name not in scope.selected_sources)}
    outer, parent = {}, scope.parent
    while parent is not None and scope.is_subquery:   # a correlated subquery can use the outer query's columns
        outer.update({n.lower(): (space.find(table_name(s)) if isinstance(s, exp.Table) and not isinstance(s.this, exp.Func) else None)
                      for n, s in parent.sources.items()})
        parent = parent.parent
    views = {n: s for n, s in sources.items() if isinstance(s, Object) and s.kind == "metric_view"}
    if views and len(scope.selected_sources) > 1:
        out.errors.append(f"{next(iter(views.values())).name} is a metric view and cannot be joined directly. "
                          "Aggregate it in a CTE first, then join the CTE.")
    if views and any(isinstance(s, exp.Star) for s in select.expressions):
        out.errors.append("SELECT * does not work on a metric view. List the fields and MEASURE(...) you need.")
    if select.is_star:
        hidden = sorted({h for s in sources.values() if isinstance(s, Object) for h in s.hidden})
        if hidden:
            out.errors.append(f"SELECT * would return columns hidden from this space ({', '.join(hidden)}). List the columns you need.")
    aliases = {s.alias.lower() for s in select.expressions if s.alias}
    for c in scope.columns:
        name, table = c.name.lower(), c.table.lower()
        measured = isinstance(c.parent, (exp.Anonymous, exp.AnonymousAggFunc)) and c.parent.name.lower() == "measure"
        if table and table not in sources and table not in outer:
            continue                                  # a struct field, or an alias the engine will judge
        places = [sources[table]] if table in sources else [outer[table]] if table else list(sources.values())
        hit = next((p for p in places if isinstance(p, Object) and p.column(name)), None)
        if hit is None:
            unknown = any(p is None for p in places + ([] if table else list(outer.values())))
            derived = any(isinstance(p, set) and name in p for p in places)
            correlated = not table and any(o and o.column(name) for o in outer.values())
            if unknown or derived or correlated or (not table and name in aliases) or not places:
                continue
            out.errors.append(_unknown_column(name, places, space))
            continue
        col = hit.column(name)
        if hit.kind != "metric_view":
            pass
        elif measured and col.kind != "measure":
            out.errors.append(f"{col.name} is a field, not a measure: use it without MEASURE().")
        elif col.kind == "measure" and not measured and not (name in aliases and c.find_ancestor(exp.Order, exp.Having)):
            out.errors.append(f"{col.name} is a measure: write MEASURE({col.name}).")
        if index is not None:
            _check_value(c, hit, col, index, out)


def _unknown_column(name: str, places: list, space: Space) -> str:
    here = {c.name for p in places if isinstance(p, Object) for c in p.columns} | {n for p in places if isinstance(p, set) for n in p}
    near = get_close_matches(name, here, n=3, cutoff=0.6)
    if near:
        return f"Column {name} does not exist here. Did you mean {', '.join(near)}?"
    elsewhere = [o.name for o in space.objects.values() if o.column(name)]
    if elsewhere:
        return f"Column {name} does not exist here. It is in {', '.join(elsewhere)}."
    return f"Column {name} does not exist. Columns here: {', '.join(sorted(here)[:60])}"


def _check_value(c: exp.Column, obj: Object, col, index: Index, out: Checked) -> None:
    """A filter on a value that is not stored returns nothing and looks like a real answer. Catch it."""
    parent = c.parent
    if isinstance(parent, exp.EQ):
        literals = [parent.expression if parent.this is c else parent.this]
    elif isinstance(parent, exp.In) and parent.this is c:
        literals = parent.expressions
    else:
        return
    base = col.base or (obj.name, col.name)
    for lit in literals:
        if not (isinstance(lit, exp.Literal) and lit.is_string) or index.has_value(*base, lit.name) is not False:
            continue
        near = index.match_values([lit.name], limit=3, floor=0.6, only=base)
        fix = f" Closest stored values: {', '.join(repr(m['value']) for m in near)}." if near else ""
        out.hints.append(f"{col.name} has no value {lit.name!r}.{fix}")
