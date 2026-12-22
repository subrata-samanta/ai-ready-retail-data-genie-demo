"""Do two query results say the same thing? Used to vote between candidates and to score benchmarks."""
from __future__ import annotations

import re
from collections import Counter

from .warehouse import Result, _plain

TIME = re.compile(r"(^|_)(date|day|week|month|period|quarter|year)(_|$)")      # columns that say when, not how much


def _cell(v):
    v = _plain(v)
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return float(f"{v:.6g}")                      # ignore rounding noise, keep real differences
    return str(v).strip()


def same_result(a: Result, b: Result, extra_columns: bool = False) -> bool:
    """Same rows, whatever the row order, column order and column names.

    extra_columns=True also accepts a result that has all of `a` plus more columns: a user who asked for sales by
    region and also got the margin was answered correctly.
    """
    if len(a.rows) != len(b.rows) or (len(a.columns) != len(b.columns) and not extra_columns) or len(a.columns) > len(b.columns):
        return False
    left = [[_cell(r[i]) for r in a.rows] for i in range(len(a.columns))]
    right = [[_cell(r[i]) for r in b.rows] for i in range(len(b.columns))]
    options = [[j for j, col in enumerate(right) if Counter(col) == Counter(want)] for want in left]
    target = Counter(zip(*left)) if left else Counter()
    twins = {col: i for i, col in reversed(list(enumerate(map(tuple, right))))}       # equal columns are interchangeable: try one of them
    twin = [twins[tuple(col)] for col in right]

    def assign(i: int, used: tuple[int, ...]) -> bool:
        if i == len(options):
            return Counter(zip(*(right[j] for j in used))) == target
        free = {twin[j]: j for j in options[i] if j not in used}
        return any(assign(i + 1, used + (j,)) for j in free.values())

    return assign(0, ())


def agree(a: Result, b: Result) -> bool:
    return same_result(a, b, True) or same_result(b, a, True)


def empty(r: Result) -> bool:
    """No rows, or one row of nothing: usually a wrong filter rather than an answer."""
    return not r.rows or all(v is None for row in r.rows for v in row)


def shown(v) -> str:
    return "" if v is None else f"{v:.6g}" if isinstance(v, float) and abs(v) < 1 else f"{v:,.2f}" if isinstance(v, float) else str(v)[:80]


def extremes(r: Result) -> str:
    """The lowest and highest of each measure and the rows they are in. Models misread these from a long table."""
    if r.truncated or len(r.rows) < 3:
        return ""
    rows, lines = r.plain(), []
    measures = [i for i, name in enumerate(r.columns) if not TIME.search(name.lower())
                and all(v is None or isinstance(v, (int, float)) and not isinstance(v, bool) for v in (row[i] for row in rows))]
    names = [i for i in range(len(r.columns)) if i not in measures]
    for i in measures:
        known = sorted((row for row in rows if row[i] is not None), key=lambda row: row[i])
        if known and names:
            low, high = (f"{shown(row[i])} ({', '.join(f'{r.columns[j]} {shown(row[j])}' for j in names)})" for row in (known[0], known[-1]))
            lines.append(f"{r.columns[i]}: lowest {low}, highest {high}")
    return "\n".join(lines)


def preview(r: Result, rows: int = 20) -> str:
    """A result as a small text table for a prompt."""
    lines = [" | ".join(r.columns)]
    for row in r.plain(rows):
        lines.append(" | ".join(map(shown, row)))
    more = len(r.rows) - rows
    if more > 0 or r.truncated:
        lines.append(f"... {'more than ' if r.truncated else ''}{max(more, 0):,} more rows")
    return "\n".join(lines) if r.rows else "(no rows)"
