"""Pick and draw a chart for a result, by rule: the shape of the data decides, not the model.

  one row                      -> number tiles
  a date or period + numbers   -> line, one line per category when there are at most eight
  a category + numbers         -> horizontal bars, one hue, in the order of the result
  anything else                -> no chart, the table is the answer

One measure at a time (never two y-axes): the UI lets the user switch measure.
Colours are a palette validated for colour-blind readers, in a light and a dark version.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import altair as alt
import pandas as pd
from sqlglot import exp, parse_one

from .space import Space

LIGHT = {"series": ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"],
         "ink": "#191919", "muted": "#666666", "grid": "#e7e7e7", "surface": "#ffffff"}
DARK = {"series": ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"],
        "ink": "#efefef", "muted": "#9c9c9c", "grid": "#303030", "surface": "#191919"}
TIME = re.compile(r"(^|_)(date|day|week|month|period|quarter|year)(_|$)")
MAX_BARS = 25


@dataclass
class Spec:
    form: str                                         # tiles | line | bar | none
    x: str = ""                                       # category or time column
    series: str = ""
    measures: list[str] = field(default_factory=list)


def escape(text: str) -> str:
    """Model text for st.markdown, with bold and lists only. A link or image could carry data to another site when it loads, and a
    dollar sign would start a formula."""
    return re.sub(r"([$\[\]<])", r"\\\1", text)


def label(name: str) -> str:
    text = name.replace("_", " ").strip()
    text = re.sub(r"\bpct\b", "%", text)
    text = re.sub(r"\b(usd|ytd|lfl|yoy)\b", lambda m: m.group(0).upper(), text)
    return text[:1].upper() + text[1:]


def formats(sql: str, columns: list[str], df: pd.DataFrame, space: Space) -> dict[str, str]:
    """{column: currency | percentage | number | whole}. A MEASURE() keeps the format its metric view defines."""
    known = {c.name: c.format for o in space.objects.values() for c in o.columns if c.kind == "measure" and c.format}
    by_alias = {}
    for select in parse_one(sql, read="databricks").find_all(exp.Select):
        for item in select.expressions:
            calls = [a for a in item.find_all(exp.Anonymous) if a.name.lower() == "measure"]
            inner = item.unalias()
            if len(calls) == 1 and inner is calls[0]:
                by_alias.setdefault(item.alias or "", known.get(calls[0].expressions[0].name.lower(), ""))
    out = {}
    for c in columns:
        if not pd.api.types.is_numeric_dtype(df[c]) or pd.api.types.is_bool_dtype(df[c]):
            continue
        biggest = df[c].abs().max()
        if by_alias.get(c):
            out[c] = by_alias[c]
        elif re.search(r"(pct|percent|share|rate|growth)", c.lower()) and biggest <= 10:
            out[c] = "percentage"
        elif re.search(r"(sales|revenue|usd|margin|value|amount|discount)", c.lower()) and not re.search(r"(count|units|stores)", c.lower()):
            out[c] = "currency"
        else:
            out[c] = "whole" if (df[c].dropna() % 1 == 0).all() else "number"
    return out


def show(value, fmt: str, compact: bool = False, biggest: float | None = None) -> str:
    """biggest: the largest value shown next to this one, so a set of labels has the same number of decimals."""
    if value is None or pd.isna(value):
        return "–"
    if fmt == "percentage":
        return f"{value:.1%}"
    sign, money, v = "-" if value < 0 else "", "$" if fmt == "currency" else "", abs(value)
    if compact and v >= 1e4:
        for size, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
            if v >= size:
                return f"{sign}{money}{v / size:,.1f}{unit}"
    digits = 0 if fmt == "whole" or (fmt == "currency" and max(v, biggest or 0) >= 1000) else 2
    return f"{sign}{money}{v:,.{digits}f}"


def pick(df: pd.DataFrame) -> Spec:
    if df.empty:
        return Spec("none")
    numeric = [c for c in df.columns if pd.api.types.is_numeric_dtype(df[c]) and not pd.api.types.is_bool_dtype(df[c])]
    time = [c for c in df.columns if TIME.search(c.lower()) and (c not in numeric or (df[c].dropna() % 1 == 0).all())
            and not re.search(r"(sales|units|count|value|rate|days)", c.lower())]
    measures = [c for c in numeric if c not in time]
    text = [c for c in df.columns if c not in numeric and c not in time]
    if not measures:
        return Spec("none")
    if len(df) == 1:
        return Spec("tiles", measures=measures[:6])
    varying = sorted((c for c in time if df[c].nunique() > 1), key=lambda c: (-df[c].nunique(), "date" not in c))
    if varying and df[varying[0]].nunique() >= 4:
        t = varying[0]
        if df[t].is_unique:
            return Spec("line", t, "", measures)
        split = next((c for c in text + [v for v in varying[1:]] if 2 <= df[c].nunique() <= 8 and not df.duplicated([t, c]).any()), "")
        return Spec("line", t, split, measures) if split else Spec("none")
    names = text + varying
    one = next((c for c in reversed(names) if df[c].is_unique), None)
    if one:
        return Spec("bar", one, "", measures)
    if names and not df.duplicated(names).any():
        return Spec("bar", " · ".join(names), "", measures)       # no single column names a row: use them together
    return Spec("none")


def draw(df: pd.DataFrame, spec: Spec, measure: str, fmt: str, dark: bool = False) -> alt.Chart | alt.LayerChart:
    c = DARK if dark else LIGHT
    d3 = {"currency": "$,.3~s", "percentage": ".0%"}.get(fmt, ",.3~s" if df[measure].abs().max() >= 1e4 else ",.4~g")
    data = df.copy()
    if " · " in spec.x and spec.x not in data:
        data[spec.x] = data[spec.x.split(" · ")].astype(str).agg(" · ".join, axis=1)
    data["__label"] = [show(v, fmt, True, data[measure].abs().max()) for v in data[measure]]
    tooltip = [alt.Tooltip(f"{_q(spec.x)}:N", title=label(spec.x)), *([alt.Tooltip(f"{_q(spec.series)}:N", title=label(spec.series))] if spec.series else []),
               alt.Tooltip("__label:N", title=label(measure))]
    value = dict(title=None, axis=alt.Axis(format=d3, labelExpr="replace(replace(datum.label, 'k', 'K'), 'G', 'B')", grid=True, tickCount=5, domain=False, ticks=False))
    if spec.form == "line":
        is_date = not pd.api.types.is_numeric_dtype(data[spec.x])
        if is_date:
            data[spec.x] = pd.to_datetime(data[spec.x], errors="coerce")
            tooltip[0] = alt.Tooltip(f"{_q(spec.x)}:T", title=label(spec.x), format="%d %b %Y")
        x = alt.X(f"{_q(spec.x)}:{'T' if is_date else 'Q'}", title=label(spec.x),
                  axis=alt.Axis(grid=False, tickCount=8, **({} if is_date else {"format": "d", "tickMinStep": 1})),
                  scale=alt.Scale(nice=False, zero=False) if not is_date else alt.Undefined)
        color = (alt.Color(f"{_q(spec.series)}:N", title=None, sort=sorted(data[spec.series].unique(), key=str),
                           scale=alt.Scale(range=c["series"]), legend=alt.Legend(orient="top", symbolType="stroke"))
                 if spec.series else alt.value(c["series"][0]))
        y = alt.Y(f"{_q(measure)}:Q", scale=alt.Scale(zero=fmt != "percentage"), **value)
        near = alt.selection_point(nearest=True, on="pointerover", encodings=["x"], empty=False)
        base = alt.Chart(data).encode(x=x)
        line = base.mark_line(strokeWidth=2, strokeJoin="round", strokeCap="round").encode(y=y, color=color)
        dots = base.mark_circle(size=80, stroke=c["surface"], strokeWidth=2, opacity=1).encode(
            y=y, color=color, opacity=alt.condition(near, alt.value(1), alt.value(0)), tooltip=tooltip).add_params(near)
        rule = base.mark_rule(color=c["muted"], strokeWidth=1).transform_filter(near)
        chart = alt.layer(line, rule, dots).properties(height=300)
    else:
        data = data.head(MAX_BARS)
        order = [str(v) for v in data[spec.x]]
        data[spec.x] = order
        y = alt.Y(f"{_q(spec.x)}:N", sort=order, title=None, axis=alt.Axis(labelLimit=260, ticks=False, domain=True, labelPadding=8))
        x = alt.X(f"{_q(measure)}:Q", scale=alt.Scale(zero=True, padding=0), **value)
        base = alt.Chart(data).encode(y=y)
        bars = base.mark_bar(height={"band": 0.62}, cornerRadiusEnd=4, color=c["series"][0]).encode(x=x, tooltip=tooltip)
        up = base.transform_filter(alt.datum[measure] >= 0).mark_text(align="left", dx=6, color=c["ink"], fontSize=12).encode(x=x, text="__label:N")
        down = base.transform_filter(alt.datum[measure] < 0).mark_text(align="right", dx=-6, color=c["ink"], fontSize=12).encode(x=x, text="__label:N")
        chart = alt.layer(bars, up, down).properties(height=max(90, 34 * len(data) + 40))
    return (chart.configure_view(strokeWidth=0).configure(background="transparent", font="system-ui, -apple-system, 'Segoe UI', sans-serif")
            .configure_axis(gridColor=c["grid"], domainColor=c["grid"], labelColor=c["muted"], titleColor=c["muted"], titleFontWeight="normal")
            .configure_legend(labelColor=c["ink"]))


def _q(name: str) -> str:
    """Column names go into Vega-Lite field strings, where . [ ] and : have a meaning."""
    return re.sub(r"([.\[\]:])", r"\\\1", name)
