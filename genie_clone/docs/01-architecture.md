# 1. Architecture

## The parts

```mermaid
flowchart LR
  U(["Business user"]) --> APP["Streamlit app<br/>app.py"]
  subgraph AGENT["Agent (agent.py)"]
    direction TB
    UND["Understand<br/>route, rewrite follow-ups"]
    CTX["Collect context<br/>tables, values, examples"]
    GEN["Write 2 to 4 queries<br/>in parallel"]
    CHK["Check, run, repair"]
    VOTE["Compare results<br/>vote, then judge"]
    ANS["Summarize<br/>check the numbers"]
    UND --> CTX --> GEN --> CHK --> VOTE --> ANS
  end
  APP --> UND
  ANS --> APP
  SPACE["Space file + metric views<br/>space.py"] --> CTX
  IDX[("Search index<br/>SQLite file<br/>index.py")] --> CTX
  IDX --> CHK
  LLM["Language model<br/>llm.py"] --- AGENT
  CHK --> WH[("SQL warehouse<br/>Databricks or DuckDB<br/>warehouse.py")]
  APP <--> ST[("Chats, feedback, added knowledge<br/>SQLite or Postgres<br/>store.py")]
  ST --> SPACE
```

The language model never touches the database. It returns text. The guard parses that text, refuses anything that is not one
read-only query on the space's own tables, and only then does the warehouse see it.

## One question, step by step

Take "Sales for the boston seaprt store this year".

1. If the question matches a verified example word for word, or the same first question was answered before with high confidence
   on the same knowledge and the same day, the stored SQL runs again and steps 2 to 5 are skipped. Only SQL is stored, never rows, so everybody still
   gets their own rows.
2. The model reads the question with the schema. It decides whether the data can answer it, whether to ask something back, and how
   a follow-up such as "and by region?" reads as a full question. It also picks out names: here "boston seaprt". If the rewritten question has lost a name
   that was typed, the rewrite is dropped. A small model turned "only Canada" back into the previous question about the Northeast.
3. The search index finds stored values that look like those names: `store_name = 'FreshCart Boston Seaport'`. In a large catalog it
   also picks the tables that go into the prompt.
4. Two queries are written at the same time from different instructions. Each one is checked by the guard and run. Problems go back
   to the model with a suggested fix, at most twice.
5. If both results say the same thing, that is the answer. If not, two more queries are written and the largest group of equal
   results wins. When there is still no majority, the model compares the candidates twice, in opposite order.
6. The rows appear on screen. Then the model writes a short summary. Every number in it is looked up in the result, and a summary
   with a number that is not there is rewritten once and then dropped.

A normal question takes four model calls, of which three are in sequence. A hard one takes up to about ten.

## Files

| File | Job |
|---|---|
| `app.py` | The five pages of the Streamlit app |
| `agent.py` | The steps above; yields progress, then rows, then the answer |
| `prompts.py` | Every prompt in one place |
| `llm.py` | Claude, Databricks Model Serving, or an OpenAI-compatible server |
| `space.py` | Reads the Genie space file, metric views, comments and knowledge added in the app |
| `index.py` | Finds stored values, tables and examples; one SQLite file |
| `guard.py` | Decides whether a query may run, and explains what is wrong with it |
| `warehouse.py` | Runs queries on Databricks or DuckDB, with limits and a short result cache |
| `metric_views.py` | Turns `MEASURE()` into plain SQL for DuckDB. Not used on Databricks |
| `compare.py` | Whether two results say the same thing |
| `charts.py` | Picks and draws the chart by rule |
| `store.py` | Chats, feedback, review requests, added knowledge |
| `bench.py`, `scale.py` | Accuracy and scaling measurements |
| `local_build.py` | Builds the DuckDB copy of the FreshCart gold layer |

## Why it is built this way

There is no agent framework, vector database or message queue. The agent is a fixed sequence of steps with one loop (repair) and one branch
(disagreement), so plain Python shows what happens and in what order. The index is a file because it is small and read-only:
a million names take 238 MB and are searched in about half a second.

The agent always writes Databricks SQL, also on a laptop. For DuckDB, `metric_views.py` compiles `MEASURE()` from the same YAML that
defines the metric view on Databricks, and sqlglot translates the dialect. What you test locally is therefore the SQL that runs
in production.
