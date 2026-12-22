"""Search over the space: stored values, example questions, and tables. One SQLite file, no search server.

Three questions it answers, all in milliseconds:
  values    "boston seaprt" -> store_name = 'FreshCart Boston Seaport'      (trigram index, survives typos)
  examples  which verified queries look like this question                  (BM25, plus embeddings if set)
  objects   which of thousands of tables this question needs                (BM25, plus embeddings if set)

A space that fits in the prompt skips the last two: showing the model everything beats guessing what it needs.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path

from .space import Example, Object, Space
from .warehouse import Warehouse

STOP = set("""a about all an and any are as at be been by can compare compared did do does each for from get give has have how i in
is it last list many me month more most much my of on or our over per quarter rank sales share show so store stores tell than that the their them
then there these they this to top total under us versus vs was we week weeks were what when where which who why will with year you your
ytd date between highest lowest best worst number average trend""".split())
COMMON = set("""a about all an and any are as at be been by can did do does each for from get give has have how i in is it many me my of on
or our show tell than that the their them then there these they this to us was we were what when where which who why will with you
your""".split())
FORMAT = 2                                            # raise it when build() changes, so old files are not read
READ_LIMIT = 100_000                                  # index entries read per phrase: keeps typo search fast on millions of values
SHORT_LIST = 15                                       # columns with at most this many values are shown in full


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _match(terms: list[str]) -> str:
    return " OR ".join(f'"{t}"' for t in dict.fromkeys(terms))


def similarity(asked: str, stored: str) -> float:
    """0 to 1. Compares without spaces ('north east' = 'Northeast') and word by word ('boston seaprt' in a long name)."""
    a, b = words(asked), words(stored)
    if not a or not b:
        return 0.0
    whole = SequenceMatcher(None, "".join(a), "".join(b)).ratio()
    best = [max(SequenceMatcher(None, x, y).ratio() for y in b) for x in a]
    by_word = sum(best) / len(best) if min(best) >= 0.6 else 0.0
    return max(whole, by_word * (0.9 + 0.1 * min(1.0, len(a) / len(b))))


class Index:
    def __init__(self, path: str | Path, embed=None):
        self.path, self.embed, self.local = str(path), embed, threading.local()
        self._vectors: dict[str, tuple[list[str], object]] = {}

    @property
    def con(self) -> sqlite3.Connection:              # SQLite connections stay on the thread that made them
        if not hasattr(self.local, "con"):
            self.local.con = sqlite3.connect(self.path)
        return self.local.con

    # ---- build ------------------------------------------------------------------------------
    @classmethod
    def open(cls, space: Space, warehouse: Warehouse, directory: str, max_values: int, embed=None, rebuild: bool = False) -> "Index":
        """The index for this version of the space; built once, then shared by every session and replica start."""
        path = Path(directory) / f"index-{FORMAT}-{space.version}.db"
        if rebuild or not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.unlink(missing_ok=True)
            values = {(o.name, c.name): warehouse.values(o.name, c.name, max_values)
                      for o in space.objects.values() for c in o.columns if c.match and o.kind == "table"}
            build(tmp, list(space.objects.values()), space.examples, values, embed, max_values)
            os.replace(tmp, path)
        return cls(path, embed)

    # ---- values -----------------------------------------------------------------------------
    def short_lists(self) -> dict[tuple[str, str], list[str]]:
        out = defaultdict(list)
        for t, c, v in self.con.execute(
                "SELECT object, col, value FROM vals WHERE (object, col) IN "
                "(SELECT object, col FROM vals GROUP BY 1, 2 HAVING COUNT(*) <= ?) ORDER BY 1, 2, 3", (SHORT_LIST,)):
            out[(t, c)].append(v)
        return dict(out)

    def has_value(self, table: str, column: str, value: str) -> bool | None:
        """Is this exact value stored? None when the column's values are not indexed."""
        if self.con.execute("SELECT 1 FROM vals WHERE object = ? AND col = ? AND value = ?", (table, column, value)).fetchone():
            return True
        known = self.con.execute("SELECT complete FROM val_columns WHERE object = ? AND col = ?", (table, column)).fetchone()
        return False if known and known[0] else None

    def match_values(self, phrases: list[str], limit: int = 8, floor: float = 0.72, only: tuple[str, str] | None = None) -> list[dict]:
        """Stored values that look like the phrases, best first."""
        best: dict[tuple, dict] = {}
        for phrase in phrases:
            text = " ".join(words(phrase))
            grams = {text[i:i + 3] for i in range(len(text) - 2)} | {g for g in ("".join(words(phrase)),) if len(g) >= 3}
            rows = self.con.execute("SELECT object, col, value FROM vals WHERE lower(value) = ?", (phrase.strip().lower(),)).fetchall()
            rare = self._rare(grams)
            if rare:
                rows += self.con.execute(
                    "SELECT v.object, v.col, v.value FROM (SELECT rowid AS id FROM vals_fts WHERE vals_fts MATCH ? "
                    "ORDER BY rank LIMIT 200) f JOIN vals v ON v.id = f.id", (_match(rare),)).fetchall()
            for t, c, v in rows:
                if only and (t, c) != only:
                    continue
                score = similarity(phrase, v)
                if score >= floor and score > best.get((t, c, v), {"score": 0})["score"]:
                    best[(t, c, v)] = {"table": t, "column": c, "value": v, "asked": phrase, "score": round(score, 3)}
        return sorted(best.values(), key=lambda m: -m["score"])[:limit]

    def _rare(self, grams: set[str], most: int = 8) -> list[str]:
        """The rarest trigrams: they tell values apart. Common ones are left out once READ_LIMIT entries would be read."""
        marks, out, read = ",".join("?" * len(grams)), [], 0
        for term, n in self.con.execute(f"SELECT term, n FROM grams WHERE term IN ({marks}) ORDER BY n LIMIT ?", (*grams, most)):
            if read + n > READ_LIMIT:
                break
            out.append(term)
            read += n
        return out

    # ---- examples and objects ---------------------------------------------------------------
    def search(self, kind: str, query: str, k: int) -> list[str]:
        """kind: table, governed (metric views and functions) or example. Returns names, or positions of examples, best first."""
        terms = [w for w in words(query) if w not in COMMON or kind == "example"]
        ranked = []
        if terms:
            ranked.append([r[0] for r in self.con.execute(
                "SELECT ref FROM docs WHERE docs MATCH ? AND kind = ? ORDER BY bm25(docs, 0, 0, 4.0, 1.0) LIMIT ?",
                (_match(terms), kind, k * 4))])
        if self.embed:
            ranked.append(self._nearest(kind, query, k * 4))
        score = defaultdict(float)                    # reciprocal rank fusion
        for refs in ranked:
            for i, ref in enumerate(refs):
                score[ref] += 1 / (60 + i)
        return sorted(score, key=lambda r: -score[r])[:k]

    def _nearest(self, kind: str, query: str, k: int) -> list[str]:
        import numpy as np
        if kind not in self._vectors:
            rows = self.con.execute("SELECT ref, vector FROM vectors WHERE kind = ? ORDER BY ref", (kind,)).fetchall()
            self._vectors[kind] = ([r[0] for r in rows], np.array([np.frombuffer(r[1], "float32") for r in rows]))
        refs, matrix = self._vectors[kind]
        if not refs:
            return []
        q = _unit(np.array(self.embed([query]), "float32"))[0]
        return [refs[i] for i in np.argsort(-(matrix @ q))[:k]]


def _unit(m):
    import numpy as np
    return m / np.maximum(np.linalg.norm(m, axis=1, keepdims=True), 1e-9)


def build(path: str | Path, objects: list[Object], examples: list[Example], values: dict[tuple[str, str], list[tuple[str, int]]],
          embed=None, max_values: int | None = None) -> None:
    con = sqlite3.connect(path)
    con.executescript("""
        PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF;
        CREATE TABLE vals (id INTEGER PRIMARY KEY, object TEXT, col TEXT, value TEXT, n INTEGER);
        CREATE TABLE val_columns (object TEXT, col TEXT, complete INTEGER, PRIMARY KEY (object, col));
        CREATE VIRTUAL TABLE vals_fts USING fts5(value, content='vals', content_rowid='id', tokenize='trigram');
        CREATE VIRTUAL TABLE vals_vocab USING fts5vocab(vals_fts, 'row');
        CREATE TABLE grams (term TEXT PRIMARY KEY, n INTEGER) WITHOUT ROWID;
        CREATE VIRTUAL TABLE docs USING fts5(kind UNINDEXED, ref UNINDEXED, name, body, tokenize='porter unicode61');
        CREATE TABLE vectors (kind TEXT, ref TEXT, vector BLOB, PRIMARY KEY (kind, ref));""")
    for (t, c), pairs in values.items():
        con.executemany("INSERT INTO vals (object, col, value, n) VALUES (?, ?, ?, ?)", ((t, c, v, n) for v, n in pairs))
        con.execute("INSERT INTO val_columns VALUES (?, ?, ?)", (t, c, int(max_values is None or len(pairs) < max_values)))
    con.executescript("""
        INSERT INTO vals_fts (vals_fts) VALUES ('rebuild');
        INSERT INTO vals_fts (vals_fts) VALUES ('optimize');
        INSERT INTO grams SELECT term, doc FROM vals_vocab;
        CREATE INDEX vals_exact ON vals (object, col, value);
        CREATE INDEX vals_lower ON vals (lower(value));""")
    docs = [("example", str(i), e.question, e.sql) for i, e in enumerate(examples)]
    for o in objects:
        name = " ".join(words(o.name.split(".", 1)[-1].replace("_", " ")))
        body = [o.comment] + [f"{c.name.replace('_', ' ')} {c.comment} {' '.join(c.synonyms)}" for c in o.columns]
        docs.append(("table" if o.kind == "table" else "governed", o.name, name, "\n".join(body)))
    con.executemany("INSERT INTO docs VALUES (?, ?, ?, ?)", docs)
    if embed and docs:
        import numpy as np
        for i in range(0, len(docs), 64):
            part = docs[i:i + 64]
            vectors = _unit(np.array(embed([(f"{d[2]}\n{d[3]}" if d[0] != "example" else d[2])[:6000] for d in part]), "float32"))
            con.executemany("INSERT INTO vectors VALUES (?, ?, ?)", [(d[0], d[1], v.tobytes()) for d, v in zip(part, vectors)])
    con.commit()
    con.close()


def phrases_in(question: str) -> list[str]:
    """Word groups of a question that could name a stored value. Used when no model has picked them out."""
    tokens = re.findall(r"[A-Za-z0-9&'.-]+", question)
    out = []
    for size in (4, 3, 2, 1):
        for i in range(len(tokens) - size + 1):
            part = tokens[i:i + size]
            if part[0].lower() not in STOP and part[-1].lower() not in STOP and len("".join(part)) >= 2:
                out.append(" ".join(part))
    return out
