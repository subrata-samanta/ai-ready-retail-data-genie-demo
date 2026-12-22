"""Build the local stand-in for the Databricks catalog: gold tables, comments and the trusted function in DuckDB.

    python -m genie_clone build                 # the demo data (145,866 sales lines)
    python -m genie_clone build --scale 700     # the same facts repeated 700 times, about 100 million sales lines

Types, comments and keys come from contracts/gold/*.yml, the files that also generate the Databricks tables.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from pathlib import Path

import yaml

from freshcart import config as C

FACTS = {"fct_sales_line": ("sales_line_id", "transaction_id"), "fct_inventory_daily": ()}
DUCK_TYPES = {"STRING": "VARCHAR", "INT": "INTEGER"}


def _lit(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _function_comments() -> tuple[str, str]:
    text = (C.ROOT / "databricks" / "semantic" / "03_fn_like_for_like_sales.sql").read_text(encoding="utf-8")
    params = "; ".join(f"{n}: {c}" for n, c in re.findall(r"^\s+(p_\w+) \w+ COMMENT '(.*?)'$", text, re.M))
    return re.search(r"^COMMENT '(.*?)'$", text, re.M).group(1), params


def build(path: str, scale: int = 1, verbose: bool = True) -> None:
    import duckdb
    import pandas as pd
    if not (C.WAREHOUSE_DIR / "gold.db").exists():
        from freshcart import pipeline
        pipeline.run(full_refresh=True, verbose=False)
    t0, target = time.time(), Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".build-{os.getpid()}" / target.name       # same stem: it is the catalog name
    tmp.parent.mkdir()
    try:
        lite = sqlite3.connect(C.WAREHOUSE_DIR / "gold.db")
        con = duckdb.connect(str(tmp))
        con.execute("CREATE SCHEMA gold; CREATE SCHEMA semantic; SET preserve_insertion_order = false")
        for contract in sorted(C.CONTRACTS_DIR.glob("gold/*.yml")):
            spec = yaml.safe_load(contract.read_text(encoding="utf-8"))
            table, cols = spec["table"], spec["columns"]
            con.register("src", pd.read_sql_query(f"SELECT * FROM {table}", lite))
            exprs, ids = [], FACTS.get(table, ())
            for c in cols:
                kind = DUCK_TYPES.get(c["type"], c["type"])
                value = f"(i || '-' || {c['name']})" if scale > 1 and c["name"] in ids else c["name"]
                exprs.append(f"CAST({value} AS {kind}) AS {c['name']}")
            repeat = f", range({scale}) AS r(i)" if scale > 1 and table in FACTS else ""
            con.execute(f"CREATE TABLE gold.{table} AS SELECT {', '.join(exprs)} FROM src{repeat}")
            con.execute(f"COMMENT ON TABLE gold.{table} IS {_lit(' '.join(spec['comment'].split()))}")
            for c in cols:
                con.execute(f"COMMENT ON COLUMN gold.{table}.{c['name']} IS {_lit(c.get('comment', ''))}")
            con.unregister("src")
            if verbose:
                print(f"  gold.{table:<22} {con.execute(f'SELECT COUNT(*) FROM gold.{table}').fetchall()[0][0]:>13,} rows")
        body = (C.SEMANTIC_DIR / "fn_like_for_like_sales.local.sql").read_text(encoding="utf-8")
        body = re.sub(r"--.*", "", body).replace(":p_fiscal_year", "p_fiscal_year")
        body = re.sub(r"\bgold\.", f"{target.stem}.gold.", body)
        con.execute(f"CREATE MACRO semantic.fn_like_for_like_sales(p_fiscal_year) AS TABLE {body}")
        comment, params = _function_comments()
        con.execute(f"COMMENT ON MACRO TABLE semantic.fn_like_for_like_sales IS {_lit(comment + chr(10) + 'Parameters: ' + params)}")
        con.close()
        os.replace(tmp, target)
    finally:
        for left in tmp.parent.iterdir():
            left.unlink()
        tmp.parent.rmdir()
    if verbose:
        print(f"Built {target} in {time.time() - t0:.1f}s ({target.stat().st_size / 1e6:,.0f} MB)")
