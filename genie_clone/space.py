"""The knowledge a space gives the agent, read from the same file that deploys the Databricks Genie space.

`Space.load` takes the bundle file (genie_bundle/resources/*.space.yml) or a raw exported Genie space
(serialized_space as YAML or JSON), fills in the catalog, and reads columns, types and comments from the
warehouse. Knowledge that editors add in the app (example queries, instructions) is merged on top.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import metric_views
from .settings import Settings
from .warehouse import Warehouse


@dataclass
class Column:
    name: str
    type: str = ""
    comment: str = ""
    synonyms: list[str] = field(default_factory=list)
    kind: str = "column"                             # column | field | measure
    base: tuple[str, str] | None = None              # (table, column) whose stored values it shows
    match: bool = False                              # entity matching: its values are indexed
    format: str = ""                                 # currency | percentage, from the metric view


@dataclass
class Object:
    name: str                                        # catalog.schema.object, lower case
    kind: str                                        # table | metric_view | function
    comment: str = ""
    columns: list[Column] = field(default_factory=list)
    parameters: list[Column] = field(default_factory=list)
    hidden: set[str] = field(default_factory=set)

    def column(self, name: str) -> Column | None:
        return next((c for c in self.columns if c.name.lower() == name.lower()), None)

    def prompt(self, values: dict[tuple[str, str], list[str]] | None = None) -> str:
        """How this object is shown to the model. Short column value lists are printed in full."""
        head = f'<{self.kind} name="{self.name}">\n{self.comment}'
        lines = []
        if self.kind == "function":
            args = ", ".join(p.name for p in self.parameters)
            lines.append(f"call: SELECT * FROM {self.name}({args})")
            lines += [f"parameter {p.name} {p.type} {p.comment}".rstrip() for p in self.parameters]
        for kind, title in (("measure", "measures, always written MEASURE(name):"), ("field", "fields, to group and filter by:"),
                            ("column", "columns:")):
            cols = [c for c in self.columns if c.kind == kind]
            if cols:
                lines.append(title)
            for c in cols:
                line = f"- {c.name}" + (f" {c.type}" if c.type else "")
                if c.comment:
                    line += f": {c.comment}"
                if c.synonyms:
                    line += f" (also called: {', '.join(c.synonyms)})"
                known = (values or {}).get(c.base or (self.name, c.name))
                if known:
                    line += " values: " + ", ".join(f"'{v}'" for v in known)
                lines.append(line)
        return head + "\n" + "\n".join(lines) + f"\n</{self.kind}>"


@dataclass
class Example:
    question: str
    sql: str
    params: list[dict] = field(default_factory=list)  # name, default, description
    source: str = "space"                             # space | app


@dataclass
class Space:
    title: str
    catalog: str
    objects: dict[str, Object]
    examples: list[Example]
    snippets: list[dict]                              # kind, name, sql, synonyms, instruction
    instructions: str
    sample_questions: list[str]
    benchmarks: list[dict]                            # id, question, sql
    joins: list[str] = field(default_factory=list)

    @property
    def version(self) -> str:
        """Changes when anything the agent knows changes. Part of every cache key."""
        parts = [self.instructions, *self.joins, *(json.dumps(s, sort_keys=True) for s in self.snippets),
                 *(e.question + e.sql for e in self.examples), *(o.prompt() for o in self.objects.values())]
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]

    def find(self, name: str) -> Object | None:
        """Look an object up by full name, or by a shorter name when that is unambiguous."""
        name = name.lower()
        if name in self.objects:
            return self.objects[name]
        hits = [o for n, o in self.objects.items() if n.endswith("." + name)]
        return hits[0] if len(hits) == 1 else None

    @classmethod
    def load(cls, settings: Settings, warehouse: Warehouse, added: list[dict] = ()) -> "Space":
        raw = _read(settings)
        specs = metric_views.load_specs(settings.metric_view_dir, settings.catalog) if Path(settings.metric_view_dir).exists() else {}
        sources, inst = raw.get("data_sources") or {}, raw.get("instructions") or {}
        objects = {}
        every = lambda t: t["identifier"].endswith(".*")      # noqa: E731  catalog.schema.* means every table in the schema
        for t in sorted(sources.get("tables") or [], key=every):                 # tables listed by name keep their own settings
            for name in warehouse.tables(t["identifier"].lower()[:-2]) if every(t) else [t["identifier"].lower()]:
                if name not in objects:
                    objects[name] = _table({**t, "identifier": name}, warehouse)
        for m in sources.get("metric_views") or []:
            o = _metric_view(m, warehouse, specs)
            objects[o.name] = o
        for f in inst.get("sql_functions") or []:
            o = _described(f["identifier"].lower(), "function", warehouse)
            objects[o.name] = o
        matched = {(o.name, c.name) for o in objects.values() for c in o.columns if c.match}
        for o in objects.values():                    # a metric view field shows the values of its base column
            for c in o.columns:
                c.match = c.match or c.base in matched
        examples = [Example(_text(e["question"]), _text(e["sql"]).strip(),
                            [{"name": p["name"], "description": _text(p.get("description")),
                              "default": ((p.get("default_value") or {}).get("values") or [None])[0]} for p in e.get("parameters") or []])
                    for e in inst.get("example_question_sqls") or []]
        instructions = "\n\n".join(_text(t["content"]).strip() for t in inst.get("text_instructions") or [])
        for a in added:
            if a["kind"] == "example":
                examples.append(Example(a["question"], a["body"], source="app"))
            else:
                instructions += f"\n\n{a['body']}"
        snippets = [{"kind": kind, "name": _text(s.get("display_name") or s.get("alias")), "sql": _text(s["sql"]),
                     "synonyms": s.get("synonyms") or [], "instruction": _text(s.get("instruction"))}
                    for kind in ("filters", "expressions", "measures") for s in (inst.get("sql_snippets") or {}).get(kind) or []]
        joins = [f"{j['left']['identifier']} AS {j['left'].get('alias', 'l')} JOIN {j['right']['identifier']} AS "
                 f"{j['right'].get('alias', 'r')} ON {_text(j['sql'])}" for j in inst.get("join_specs") or []]
        return cls(
            title=settings.title, catalog=settings.catalog, objects=objects, examples=examples, snippets=snippets,
            instructions=instructions, joins=joins,
            sample_questions=[_text(q["question"]) for q in (raw.get("config") or {}).get("sample_questions") or []],
            benchmarks=[{"id": b["id"], "question": _text(b["question"]), "sql": _text(b["answer"][0]["content"]).strip()}
                        for b in (raw.get("benchmarks") or {}).get("questions") or [] if b.get("answer")])


def _text(v) -> str:
    return "".join(v) if isinstance(v, list) else str(v or "")


def _read(settings: Settings) -> dict:
    text = Path(settings.space_file).read_text(encoding="utf-8").replace("${var.catalog}", settings.catalog)
    raw = yaml.safe_load(text)                        # JSON is YAML
    if "variables" in raw:                            # the bundle wraps the space in a variable
        raw = next(iter(raw["variables"].values()))["default"]
    if isinstance(raw.get("serialized_space"), str):  # the API returns the space as a JSON string
        raw = json.loads(raw["serialized_space"])
    return raw


def _described(name: str, kind: str, warehouse: Warehouse) -> Object:
    info = warehouse.describe(name, kind)
    return Object(name, kind, " ".join(info.comment.split()), [Column(c.name, c.type, c.comment) for c in info.columns],
                  [Column(p.name, p.type, p.comment) for p in info.parameters])


def _table(t: dict, warehouse: Warehouse) -> Object:
    o = _described(t["identifier"].lower(), "table", warehouse)
    if t.get("description"):
        o.comment = _text(t["description"])
    for cfg in t.get("column_configs") or []:
        c = o.column(cfg["column_name"])
        if not c:
            continue
        if cfg.get("exclude"):
            o.hidden.add(c.name)
        c.match = bool(cfg.get("enable_entity_matching"))
        c.comment = _text(cfg.get("description")) or c.comment
        c.synonyms = list(cfg.get("synonyms") or [])
    o.columns = [c for c in o.columns if c.name not in o.hidden]
    return o


def _metric_view(m: dict, warehouse: Warehouse, specs: dict) -> Object:
    name = m["identifier"].lower()
    spec = specs.get(name)
    if not spec:                                      # no YAML at hand: the catalog lists measures with a "measure" type
        o = _described(name, "metric_view", warehouse)
        for c in o.columns:
            c.kind = "measure" if "measure" in c.type.lower() else "field"
        return o
    o = Object(name, "metric_view", " ".join((spec.get("comment") or "").split()))
    for kind in ("fields", "measures"):
        for d in spec[kind].values():
            label = d.get("display_name", "")
            comment = ". ".join(x for x in (label if label.lower().replace(" ", "_") != d["name"] else "", d.get("comment", "")) if x)
            base = metric_views.base_column(spec, d["name"]) if kind == "fields" else None
            o.columns.append(Column(d["name"], "", comment, list(d.get("synonyms") or []), kind[:-1], base,
                                    format=(d.get("format") or {}).get("type", "")))
    return o
