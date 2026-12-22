"""Settings, all read from environment variables so the same code runs on a laptop and in Databricks Apps."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
VAR_DIR = HERE / "var"                       # local database, search index and chat history (not committed)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


@dataclass
class Settings:
    # ---- data -------------------------------------------------------------------------------
    warehouse: str = field(default_factory=lambda: _env("GENIE_WAREHOUSE", "duckdb"))          # duckdb | databricks
    duckdb_path: str = field(default_factory=lambda: _env("GENIE_DUCKDB_PATH", str(VAR_DIR / "freshcart.duckdb")))
    catalog: str = field(default_factory=lambda: _env("GENIE_CATALOG", "freshcart"))
    space_file: str = field(default_factory=lambda: _env(
        "GENIE_SPACE_FILE", str(ROOT / "genie_bundle" / "resources" / "freshcart_assistant.space.yml")))
    metric_view_dir: str = field(default_factory=lambda: _env("GENIE_METRIC_VIEW_DIR", str(ROOT / "semantic")))
    title: str = field(default_factory=lambda: _env("GENIE_TITLE", "FreshCart Sales & Stock Assistant"))
    as_of_date: str = field(default_factory=lambda: _env("GENIE_AS_OF_DATE"))                   # empty = today
    # ---- model ------------------------------------------------------------------------------
    llm: str = field(default_factory=lambda: _env("GENIE_LLM", "auto"))      # auto | anthropic | databricks | openai | none
    model: str = field(default_factory=lambda: _env("GENIE_MODEL"))                             # writes and judges SQL
    fast_model: str = field(default_factory=lambda: _env("GENIE_FAST_MODEL"))                   # routing and summaries
    llm_base_url: str = field(default_factory=lambda: _env("GENIE_LLM_BASE_URL"))               # for openai-compatible servers
    embed_model: str = field(default_factory=lambda: _env("GENIE_EMBED_MODEL"))                 # optional, for large catalogs
    llm_timeout_s: float = field(default_factory=lambda: float(_env("GENIE_LLM_TIMEOUT_S", "180")))
    max_llm_calls: int = field(default_factory=lambda: int(_env("GENIE_MAX_LLM_CALLS", "32")))  # in flight, per process
    # ---- limits -----------------------------------------------------------------------------
    row_limit: int = field(default_factory=lambda: int(_env("GENIE_ROW_LIMIT", "5000")))
    query_timeout_s: float = field(default_factory=lambda: float(_env("GENIE_QUERY_TIMEOUT_S", "120")))
    questions_per_minute: int = field(default_factory=lambda: int(_env("GENIE_QPM", "20")))     # per user
    schema_budget: int = field(default_factory=lambda: int(_env("GENIE_SCHEMA_BUDGET", "60000")))  # characters of schema in a prompt
    max_values_per_column: int = field(default_factory=lambda: int(_env("GENIE_MAX_VALUES", "100000")))
    # ---- state ------------------------------------------------------------------------------
    store_url: str = field(default_factory=lambda: _env("GENIE_STORE_URL", f"sqlite:///{VAR_DIR / 'chat.db'}"))
    index_dir: str = field(default_factory=lambda: _env("GENIE_INDEX_DIR", str(VAR_DIR)))
    editors: str = field(default_factory=lambda: _env("GENIE_EDITORS"))      # comma-separated emails; empty = everyone (local)

    def can_edit(self, user: str) -> bool:
        allowed = {e.strip().lower() for e in self.editors.split(",") if e.strip()}
        return user.lower() in allowed if allowed else self.warehouse == "duckdb"
