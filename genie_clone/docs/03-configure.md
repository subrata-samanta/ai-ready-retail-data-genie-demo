# 3. Configure

Everything is set with environment variables. The defaults run the FreshCart demo on DuckDB.

## Connect a model

`GENIE_LLM` picks the provider. Left at `auto`, it uses Databricks Model Serving when the warehouse is Databricks, the Anthropic API when
`ANTHROPIC_API_KEY` is set, and an OpenAI-compatible server when `GENIE_LLM_BASE_URL` is set. Otherwise there is no model.

Claude through the Anthropic API:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
export GENIE_LLM=anthropic
export GENIE_MODEL=<model id>            # python -m genie_clone models lists them
```

Without `GENIE_MODEL` the newest Opus model is used. That is fine for a first try. In production, set it, so that a new model does not change answers
before you have run the benchmark on it.

Databricks Model Serving, signed in through the Databricks SDK (`databricks auth login`, or automatically inside Databricks Apps):

```bash
export GENIE_LLM=databricks
export GENIE_MODEL=<name of the serving endpoint>
```

Any server that speaks the OpenAI chat format, such as vLLM, Ollama or llama.cpp:

```bash
export GENIE_LLM=openai
export GENIE_LLM_BASE_URL=http://localhost:8000/v1
export GENIE_MODEL=<model name>
export GENIE_LLM_API_KEY=<key>           # only if the server needs one
```

The server has to support `response_format` with a JSON schema.

Use the strongest model you can for `GENIE_MODEL`: it writes and judges the SQL. `GENIE_FAST_MODEL` can be a smaller and cheaper one. It reads the
question and writes the summary. Run the benchmark before and after you change it, because a misread question cannot be repaired later.

## Use your own data

1. Make a space file. Export an existing Genie space, or copy `freshcart_assistant.space.yml` and edit it. The agent accepts both the
   bundle format and the serialized space that the Genie API returns.
2. Point the settings to it:

   ```bash
   export GENIE_WAREHOUSE=databricks
   export DATABRICKS_WAREHOUSE_ID=<id>
   export GENIE_CATALOG=<catalog>
   export GENIE_SPACE_FILE=/path/to/your.space.yml
   export GENIE_METRIC_VIEW_DIR=/path/to/metric/view/yaml
   export GENIE_TITLE="Finance assistant"
   ```

3. Run `python -m genie_clone index`, then ask something with `python -m genie_clone ask "..."`.

The metric view folder is optional on Databricks. With it the agent knows synonyms and formats; without it, it reads names, types and comments from the
catalog. DuckDB needs it, because the formulas come from there. Name each file after its metric view. The views have to be in a schema called `semantic`; for
any other schema the agent reads the catalog instead.

To include every table of a schema, list it with a star. Tables that you also list by name keep their own settings:

```yaml
data_sources:
  tables:
    - identifier: main.sales.*
    - identifier: main.sales.dim_store
      description: [One row per store]
      column_configs:
        - column_name: store_name
          enable_entity_matching: true
          synonyms: [shop, branch]
```

A star brings in all columns and matches no values, so list your main tables by name. Metric views are never included by a star.

What improves answers most, in order: metric views for every number people argue about, comments on tables and columns, verified example
queries for the questions asked most, entity matching on the names people type, and short instructions for the rest.

## All settings

| Variable | Default | Meaning |
|---|---|---|
| `GENIE_WAREHOUSE` | `duckdb` | `duckdb` or `databricks` |
| `GENIE_DUCKDB_PATH` | `genie_clone/var/freshcart.duckdb` | The local database. Its file name is the catalog name |
| `DATABRICKS_WAREHOUSE_ID` | | The SQL warehouse, when on Databricks |
| `GENIE_CATALOG` | `freshcart` | Replaces `${var.catalog}` in the space file |
| `GENIE_SPACE_FILE` | the FreshCart space | Tables, instructions, examples, benchmarks |
| `GENIE_METRIC_VIEW_DIR` | `semantic/` | Metric view YAML files |
| `GENIE_TITLE` | FreshCart Sales & Stock Assistant | Shown in the app |
| `GENIE_AS_OF_DATE` | today | A fixed "today", for data that stands still. The demo uses 2026-09-27 |
| `GENIE_LLM` | `auto` | `anthropic`, `databricks`, `openai`, `none` or `auto` |
| `GENIE_MODEL` | | Writes and judges SQL |
| `GENIE_FAST_MODEL` | same as `GENIE_MODEL` | Reads questions, writes summaries |
| `GENIE_LLM_BASE_URL` | | For `openai` |
| `GENIE_LLM_API_KEY` | | For `openai`, if the server needs one |
| `GENIE_EMBED_MODEL` | | Adds search by meaning in large catalogs (`databricks` and `openai` only) |
| `GENIE_LLM_TIMEOUT_S` | `180` | Seconds before a model call is given up |
| `GENIE_MAX_LLM_CALLS` | `32` | Model calls at the same time, per app process |
| `GENIE_ROW_LIMIT` | `5000` | Rows an answer holds. The CSV download goes up to 100,000 |
| `GENIE_QUERY_TIMEOUT_S` | `120` | Seconds before a query is stopped |
| `GENIE_QPM` | `20` | Questions per person per minute |
| `GENIE_SCHEMA_BUDGET` | `60000` | Characters of schema in a prompt before tables are picked by search |
| `GENIE_MAX_VALUES` | `100000` | Stored values indexed per column, most frequent first |
| `GENIE_STORE_URL` | a SQLite file in `genie_clone/var` | Any SQLAlchemy URL; Postgres when several copies of the app run |
| `ENDPOINT_NAME` | | Lakebase endpoint. When set, each connection gets a fresh sign-in token |
| `GENIE_INDEX_DIR` | `genie_clone/var` | Where the search index is kept |
| `GENIE_EDITORS` | | Comma-separated emails that may add knowledge. Empty means everyone on DuckDB and nobody on Databricks |
| `GENIE_USER_AUTH` | `on` | `off` runs all queries as the app instead of as each person. See [Security](08-security.md) |

## Refresh the index

The index is built once for each version of the space and is not updated when data changes. New stores or products appear in value matching
after `python -m genie_clone index`; run it nightly if names change often. A missing name does not break a question. The query may still be right, only
without a spelling suggestion.
